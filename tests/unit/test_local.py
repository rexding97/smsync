"""Local mode: the sync engine against LocalHub (no MCPHub), plus the local-only commands."""

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_sync import Machine, write_skill

from smsync import tomledit
from smsync.cli import main
from smsync.config import View, load_user_config
from smsync.history import History
from smsync.importer import apply, choose, scan
from smsync.localhub import LocalHub
from smsync.mcpconfig import McpConfig, group_server_names
from smsync.sources import Sources, find_skill_dir, from_skills_cli_lock, parse_spec
from smsync.util import SmsyncError


class LocalBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "SMSYNC_CONFIG_DIR": str(self.root / "cfg"),
                "SMSYNC_DATA_DIR": str(self.root / "data"),
                "HOME": str(self.root / "home"),
            },
        )
        self.env.start()
        (self.root / "home").mkdir()
        self.mcp = McpConfig(self.root / "cfg" / "mcp.json")
        self.m = Machine(self.root / "m", None)
        self.hub = LocalHub(self.m.store, self.m.exclude_files, self.mcp, self.root / "m" / "registry.json")
        self.m.hub = self.hub
        self.common = self.hub.create_group("common")
        self.work = self.hub.create_group("work")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def groups_of(self, name):
        sk = next(s for s in self.hub.list_skills() if s["name"] == name)
        return sorted(g["name"] for g in self.hub.list_groups() if g["id"] in sk["groupIds"])


class BackendContractTests(LocalBase):
    def test_upload_publish_replace_and_remove(self):
        from fakehub import FakeHub

        from smsync.hub import VersionConflict, file_digests
        from smsync.transfer import digests

        for backend in (self.hub, FakeHub()):
            with self.subTest(backend=type(backend).__name__):
                group = backend.create_group("contract")
                first = backend.upload_skill("demo", {"SKILL.md": b"old", "gone": b"remove"})
                pub = backend.set_publication(first, groupIds=[group["id"]], enabled=True)
                files = {"SKILL.md": b"new", "docs/intro": b"hello"}
                after = backend.upload_skill("demo", files, expected_version=pub["version"])
                self.assertEqual(after["id"], first["id"])
                self.assertEqual(after["groupIds"], [group["id"]])
                self.assertEqual(file_digests(after), digests(files))
                self.assertEqual(backend.get_file(after["id"], "docs/intro"), b"hello")
                with self.assertRaises(VersionConflict):
                    backend.upload_skill("demo", {"SKILL.md": b"stale"}, expected_version=pub["version"])
                self.assertEqual(file_digests(backend.list_skills()[0]), digests(files))
                backend.delete_skill(first["id"])
                self.assertFalse(backend.list_skills())


class LocalSyncTests(LocalBase):
    def test_preview_is_read_only_while_editor_replaces_skill(self):
        self.m.write("alpha")
        self.m.sync()
        registry = self.hub.registry_path.read_bytes()
        md = self.m.store / "alpha/SKILL.md"
        md.rename(md.with_suffix(".tmp"))
        self.m.sync(dry=True)
        self.assertEqual(self.hub.registry_path.read_bytes(), registry)
        md.with_suffix(".tmp").rename(md)
        self.hub.reload()
        self.m.sync()
        self.assertTrue(md.exists())
        self.assertEqual(self.groups_of("alpha"), ["common"])

    def test_new_skill_is_published_to_the_primary_group(self):
        self.m.write("alpha", extra={"scripts/run.sh": "#!/bin/sh\necho hi\n"})
        acts = self.m.sync()
        self.assertIn(("upload-new", "alpha"), acts)
        self.assertTrue((self.m.dir / "alpha").is_symlink())
        self.assertTrue((self.m.store / "alpha" / "SKILL.md").is_file())
        self.assertTrue((self.m.links / "alpha").is_symlink())
        self.assertEqual(self.groups_of("alpha"), ["common"])
        self.assertEqual(self.m.sync(), [])  # nothing left to do: the store is the local hub

    def test_edit_through_the_link_needs_no_upload(self):
        self.m.write("alpha")
        self.m.sync()
        (self.m.dir / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: x\n---\nv2\n")
        self.assertEqual(self.m.sync(), [])
        self.assertIn("v2", (self.m.store / "alpha" / "SKILL.md").read_text())

    def test_delete_in_view_unpublishes_and_drops_with_backup(self):
        self.m.write("alpha")
        self.m.sync()
        os.unlink(self.m.dir / "alpha")
        acts = self.m.sync()
        self.assertIn(("unpublish", "alpha"), acts)
        self.assertFalse((self.m.store / "alpha").exists())
        self.assertEqual(self.hub.list_skills(), [])
        self.assertTrue(any((self.m.state / "backups").rglob("SKILL.md")))

    def test_skill_in_second_group_survives_removal_from_primary(self):
        self.m.personal.groups = ["common", "work"]
        self.m.write("alpha")
        self.m.sync()
        sk = next(s for s in self.hub.list_skills() if s["name"] == "alpha")
        self.hub.set_publication(sk, groupIds=sk["groupIds"] + [self.work["id"]])
        os.unlink(self.m.dir / "alpha")
        self.m.sync()
        self.m.sync()  # the next cycle restores it from the shared group
        self.assertEqual(self.groups_of("alpha"), ["work"])
        self.assertTrue((self.m.dir / "alpha").is_symlink())  # still shown through "work"

    def test_disabled_group_hides_skills_but_keeps_them_in_the_store(self):
        self.m.personal.groups = ["common", "work"]
        self.m.write("alpha")
        self.m.sync()
        sk = next(s for s in self.hub.list_skills() if s["name"] == "alpha")
        self.hub.set_publication(sk, groupIds=[self.work["id"]])
        self.m.sync()
        self.assertTrue((self.m.dir / "alpha").is_symlink())
        self.m.personal.disabled_groups = ["work"]
        self.m.sync()
        self.assertFalse(os.path.lexists(self.m.dir / "alpha"))
        self.assertFalse(os.path.lexists(self.m.links / "alpha"))
        self.assertTrue((self.m.store / "alpha" / "SKILL.md").is_file())
        self.assertEqual(self.groups_of("alpha"), ["work"])
        self.m.personal.disabled_groups = []
        self.m.sync()
        self.assertTrue((self.m.dir / "alpha").is_symlink())

    def test_exclude_hides_a_skill(self):
        self.m.write("alpha")
        self.m.sync()
        self.m.personal.exclude = ["alpha"]
        self.m.sync()
        self.assertFalse(os.path.lexists(self.m.dir / "alpha"))
        self.assertTrue((self.m.store / "alpha").is_dir())
        self.assertEqual(self.groups_of("alpha"), ["common"])

    def test_project_view_copies_and_publishes_to_its_group(self):
        self.hub.create_group("proj")
        pv = self.m.project("p", ["proj", "common"])
        self.m.write("alpha")
        write_skill(pv.dir, "beta")
        self.m.sync()
        self.assertEqual(self.groups_of("beta"), ["proj"])
        self.assertTrue((pv.dir / "alpha").is_dir() and not (pv.dir / "alpha").is_symlink())
        self.assertFalse(os.path.lexists(self.m.dir / "beta"))

    def test_registry_forgets_skills_removed_from_the_store(self):
        self.m.write("alpha")
        self.m.sync()
        import shutil

        shutil.rmtree(self.m.store / "alpha")
        self.assertEqual(self.hub.list_skills(), [])


class TomlEditTests(unittest.TestCase):
    def test_set_and_insert_lists_keep_comments(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            p.write_text('top = 1\n\n[global]  # mine\ngroups = ["a", "b"]   # note\nexclude = []\n\n[mcp]\nx = 1\n')
            tomledit.set_list(p, "global", "exclude", ["foo"])
            tomledit.set_list(p, "global", "disabled_groups", ["b"])
            tomledit.set_list(p, None, "exclude", ["bar"])
            text = p.read_text()
            self.assertIn('groups = ["a", "b"]   # note', text)
            self.assertIn("[global]  # mine", text)
            self.assertEqual(tomledit.get_list(p, "global", "exclude"), ["foo"])
            self.assertEqual(tomledit.get_list(p, "global", "disabled_groups"), ["b"])
            self.assertEqual(tomledit.get_list(p, None, "exclude"), ["bar"])
            self.assertEqual(tomledit.get_list(p, "mcp", "exclude"), [])

    def test_multiline_array_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            p.write_text('[global]\nexclude = [\n  "a",\n]\n')
            with self.assertRaises(SmsyncError):
                tomledit.set_list(p, "global", "exclude", ["b"])


class ImportTests(LocalBase):
    def test_import_preserves_files_omitted_from_sync(self):
        self.m.exclude_files = ["*.tmp"]
        write_skill(self.claude, "alpha", extra={"private.tmp": "local only"})
        self.run_import()
        self.assertFalse((self.view.dir / "alpha/private.tmp").exists())
        self.assertTrue(any(p.read_bytes() == b"local only" for p in (self.root / "data/backups").rglob("private.tmp")))

    def test_import_saves_store_even_without_git(self):
        self.hist = History(self.m.store, False)
        write_skill(self.m.store, "alpha", "before")
        write_skill(self.claude, "alpha", "after")
        self.run_import("claude")
        self.assertTrue(any("before" in p.read_text() for p in (self.root / "data/backups").rglob("SKILL.md")))

    def test_import_rechecks_source_before_removing_it(self):
        write_skill(self.claude, "alpha")
        items = scan(self.view, self.m.store, self.m.exclude_files, [])
        write_skill(self.claude, "alpha", "new edit")
        with self.assertRaisesRegex(SmsyncError, "changed"):
            apply(items, self.view, self.m.store, self.m.exclude_files, self.hist)
        self.assertIn("new edit", (self.claude / "alpha/SKILL.md").read_text())

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.view = View(label="global", dir=self.home / ".agents" / "skills", groups=["common"])
        self.claude = self.home / ".claude" / "skills"
        self.kimi = self.home / ".kimi-code" / "skills"
        self.hist = History(self.m.store, True)

    def run_import(self, prefer=None):
        items = scan(self.view, self.m.store, self.m.exclude_files, [])
        for it in items.values():
            choose(it, prefer, interactive=False)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            n = apply(items, self.view, self.m.store, self.m.exclude_files, self.hist, Sources())
        return items, n

    def test_identical_copies_dedupe_and_originals_become_links_or_go(self):
        write_skill(self.claude, "alpha")
        write_skill(self.kimi, "alpha")
        items, n = self.run_import()
        self.assertEqual(n, 1)
        self.assertTrue((self.view.dir / "alpha" / "SKILL.md").is_file())
        self.assertTrue((self.claude / "alpha").is_symlink())  # Claude Code: link to the view
        self.assertFalse(os.path.lexists(self.kimi / "alpha"))  # Kimi reads ~/.agents/skills itself
        self.assertTrue(any((self.root / "data" / "backups").rglob("SKILL.md")))

    def test_conflict_is_skipped_without_a_choice(self):
        write_skill(self.claude, "alpha", "from claude")
        write_skill(self.kimi, "alpha", "from kimi")
        items, n = self.run_import()
        self.assertEqual(n, 0)
        self.assertIn("differ", items["alpha"].skip)
        self.assertTrue((self.claude / "alpha").is_dir() and not (self.claude / "alpha").is_symlink())

    def test_conflict_with_prefer_keeps_the_choice_and_the_other_version_in_history(self):
        write_skill(self.claude, "alpha", "from claude")
        write_skill(self.kimi, "alpha", "from kimi")
        items, n = self.run_import(prefer="claude")
        self.assertEqual(n, 1)
        self.assertIn("from claude", (self.view.dir / "alpha" / "SKILL.md").read_text())
        log = self.hist.log("alpha", False, 10)
        self.assertIn("version from kimi (not chosen)", log)
        rev = log.split()[0]
        self.assertIn("from kimi", self.hist.git("show", f"{rev}:alpha/SKILL.md").stdout)

    def test_skills_cli_lock_source_is_recorded(self):
        write_skill(self.claude, "alpha")
        lock = self.home / ".agents" / ".skill-lock.json"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(
            json.dumps(
                {
                    "version": 3,
                    "skills": {
                        "alpha": {
                            "source": "acme/tools",
                            "sourceType": "github",
                            "sourceUrl": "https://github.com/acme/tools.git",
                            "skillPath": "skills/alpha/SKILL.md",
                            "commit": "b" * 40,
                        }
                    },
                }
            )
        )
        self.run_import()
        rec = Sources().get("alpha")
        self.assertEqual((rec["repo"], rec["path"], rec["commit"]), ("acme/tools", "skills/alpha", "b" * 40))


class SourcesTests(unittest.TestCase):
    def test_find_skill_dir(self):
        sk = lambda n: f"---\nname: {n}\ndescription: d\n---\n".encode()  # noqa: E731
        files = {"skills/a/SKILL.md": sk("a"), "examples/skills/a/SKILL.md": sk("a"), "x/SKILL.md": sk("b")}
        self.assertEqual(find_skill_dir(files, "a", "o/r"), "skills/a")
        self.assertEqual(find_skill_dir(files, "b", "o/r"), "x")
        with self.assertRaises(SmsyncError):
            find_skill_dir(files, "c", "o/r")
        self.assertEqual(find_skill_dir({"SKILL.md": sk("r")}, None, "o/r"), "")

    def test_lock_parsing_ignores_non_github(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "skills-lock.json"
            p.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "skills": {
                            "a": {"source": "o/r", "sourceType": "github", "skillPath": "SKILL.md"},
                            "b": {"source": "./x", "sourceType": "local"},
                        },
                    }
                )
            )
            got = from_skills_cli_lock([p])
            self.assertEqual(got, {"a": {"repo": "o/r", "ref": None, "path": "", "commit": None}})

    def test_spec_with_tree_ref(self):
        s = parse_spec("https://github.com/o/r/tree/v1.2/skills/x")
        self.assertEqual((s.repo, s.ref, s.path, s.skill), ("o/r", "v1.2", "skills/x", "x"))


class LocalCliTests(LocalBase):
    def test_interrupted_connect_blocks_writes_and_resumes(self):
        from fakehub import FakeHub

        hub = FakeHub()
        hub.public_config = lambda: {}
        self.run_cli(["init"])
        cfg = load_user_config()
        write_skill(cfg.global_view().dir, "alpha")
        self.run_cli(["sync"])
        args = ["hub", "connect", "https://example.invalid", "--yes"]
        with mock.patch("smsync.cli.Hub", return_value=hub), mock.patch.dict(os.environ, {"SMSYNC_API_KEY": "test"}):
            with mock.patch.object(hub, "set_publication", side_effect=SmsyncError("interrupted")):
                self.assertNotEqual(self.run_cli(args)[0], 0)
            self.assertTrue(load_user_config().local)
            self.assertIn("connect", self.run_cli(["status", "--json"])[1])
            self.assertNotEqual(self.run_cli(["sync"])[0], 0)
            self.assertEqual(self.run_cli(args)[0], 0)
            self.assertFalse(load_user_config().local)
            self.assertEqual(len(hub.skills), 1)
            self.assertEqual(hub.by_name("alpha")["groupIds"], [hub.groups_by_name()["common"]["id"]])
            self.assertIsNone(json.loads(self.run_cli(["status", "--json"])[1])["migration"])
            self.assertEqual(self.run_cli(["hub", "disconnect", "--dry-run"])[0], 0)
            self.assertFalse(load_user_config().local)
            with mock.patch("smsync.tomledit.set_scalar", side_effect=OSError("interrupted")):
                self.assertEqual(self.run_cli(["hub", "disconnect", "--yes"])[0], 2)
            self.assertFalse(load_user_config().local)
            self.assertIn("disconnect", self.run_cli(["status", "--json"])[1])
            self.assertEqual(self.run_cli(["hub", "disconnect", "--yes"])[0], 0)
            self.assertTrue(load_user_config().local)

    def test_migration_after_config_replace_resumes_only_on_same_hub(self):
        from fakehub import FakeHub

        hub = FakeHub()
        hub.public_config = lambda: {}
        self.run_cli(["init"])
        args = ["hub", "connect", "https://example.invalid", "--yes"]
        with mock.patch("smsync.cli.Hub", return_value=hub), mock.patch.dict(os.environ, {"SMSYNC_API_KEY": "test"}):
            with mock.patch("smsync.coordination.finish", side_effect=OSError("crash")):
                self.assertEqual(self.run_cli(args)[0], 2)
            self.assertFalse(load_user_config().local)
            self.assertNotEqual(self.run_cli(["hub", "connect", "https://different.invalid", "--yes"])[0], 0)
            self.assertEqual(self.run_cli(args)[0], 0)
            self.assertIsNone(json.loads(self.run_cli(["status", "--json"])[1])["migration"])

    def test_daemon_reloads_foreground_state_between_cycles(self):
        self.run_cli(["init"])
        cfg = load_user_config()
        calls = []

        def between_cycles(_):
            calls.append(True)
            if len(calls) == 1:
                write_skill(cfg.global_view().dir, "extra")
                self.assertEqual(self.run_cli(["sync"])[0], 0)
                self.assertEqual(self.run_cli(["group", "create", "new"])[0], 0)
                return
            raise KeyboardInterrupt

        with (
            mock.patch("smsync.cli_runtime.time.sleep", side_effect=between_cycles),
            mock.patch("smsync.cli_runtime._GatewayRunner.apply"),
        ):
            rc, _, err = self.run_cli(["daemon"])
        self.assertEqual(rc, 130)
        self.assertNotIn("cycle failed", err)
        self.assertNotIn("cycle crashed", err)
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(McpConfig().group("new"))
        self.assertEqual(json.loads(self.run_cli(["status", "--json"])[1])["store"]["skills"], 1)
        self.assertTrue((cfg.store_dir / "extra/SKILL.md").is_file())

    def test_writer_lock_keeps_migration_and_commands_serial(self):
        import fcntl

        self.run_cli(["init"])
        path = self.root / "data/lock"
        path.parent.mkdir(exist_ok=True)
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rc, _, _ = self.run_cli(["group", "create", "other"])
            self.assertNotEqual(rc, 0)
            self.assertIsNone(McpConfig().group("other"))
            self.assertEqual(self.run_cli(["status", "--json"])[0], 0)

    def test_mcp_import_routes_target_before_removing_original(self):
        self.run_cli(["init"])
        self.run_cli(["group", "create", "work"])
        root = self.root / "kimi"
        root.mkdir()
        path = root / "mcp.json"
        path.write_text(json.dumps({"mcpServers": {"demo": {"command": "demo"}}}))
        with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(root)}):
            args = ["import", "mcp", "--clients", "kimi", "--group", "work", "--yes"]
            with mock.patch("smsync.clients.write_user", side_effect=SmsyncError("offline")):
                self.assertNotEqual(self.run_cli(args)[0], 0)
            self.assertIn("demo", json.loads(path.read_text())["mcpServers"])
            self.assertEqual(self.run_cli(args)[0], 0)
        self.assertIn("/mcp/work", path.read_text())
        self.assertNotIn("demo", json.loads(path.read_text())["mcpServers"])

    def test_connect_preview_cannot_create_a_key(self):
        self.run_cli(["init"])
        with (
            mock.patch("smsync.cli.Hub") as hub,
            mock.patch("smsync.cli.resolve_credentials") as creds,
            mock.patch("sys.stdin", StringIO("test\\n")),
        ):
            creds.return_value.api_key = None
            rc, _, _ = self.run_cli(
                ["hub", "connect", "https://example.invalid", "--username", "test", "--password-stdin", "--dry-run"]
            )
            hub.return_value.create_key.assert_not_called()
            self.assertEqual(rc, 0)

    def run_cli(self, argv):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(argv)
        return rc, out.getvalue(), err.getvalue()

    def setUp(self):
        super().setUp()
        (self.root / "cfg" / "mcp.json").unlink()

    def test_init_local_then_groups_skills_and_toggles(self):
        rc, out, err = self.run_cli(["init"])
        self.assertEqual(rc, 0, err)
        cfg = load_user_config()
        self.assertTrue(cfg.local and cfg.gateway)
        self.assertEqual(cfg.gateway_port, 27027)
        self.assertEqual([g["name"] for g in McpConfig().groups], ["common"])
        self.assertEqual(self.run_cli(["group", "create", "work"])[0], 0)
        tomledit.set_list(cfg.path, "global", "groups", ["common", "work"])
        write_skill(cfg.global_view().dir, "alpha")
        rc, out, err = self.run_cli(["sync"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cli(["skill", "groups", "alpha", "--add", "work"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cli(["skill", "list"])
        self.assertIn("alpha\tgroups=common,work", out)
        # off / on
        self.assertEqual(self.run_cli(["skill", "off", "alpha"])[0], 0)
        self.assertEqual(load_user_config().global_view().exclude, ["alpha"])
        self.assertEqual(self.run_cli(["skill", "on", "alpha"])[0], 0)
        self.assertEqual(load_user_config().global_view().exclude, [])
        self.assertEqual(self.run_cli(["group", "off", "work"])[0], 0)
        self.assertEqual(load_user_config().global_view().disabled_groups, ["work"])
        rc, _, err = self.run_cli(["group", "off", "common"])
        self.assertEqual(rc, 1)
        self.assertIn("first group", err)
        self.assertEqual(self.run_cli(["group", "on", "work"])[0], 0)
        self.assertEqual(load_user_config().global_view().disabled_groups, [])

    def test_skill_add_and_update_never_overwrite_local_edits_silently(self):
        self.run_cli(["init"])
        upstream = {"v": "v1", "commit": "a" * 40}

        def fake_fetch(spec, commit=None):
            body = f"---\nname: demo\ndescription: d\n---\n{upstream['v']}\n".encode()
            return "demo", upstream["commit"], "skills/demo", {"SKILL.md": body}

        with (
            mock.patch("smsync.cli.srcmod.fetch", side_effect=fake_fetch),
            mock.patch("smsync.cli.srcmod.resolve_commit", side_effect=lambda repo, ref: upstream["commit"]),
        ):
            rc, out, err = self.run_cli(["skill", "add", "acme/tools@demo"])
            self.assertEqual(rc, 0, err)
            cfg = load_user_config()
            store_md = cfg.store_dir / "demo" / "SKILL.md"
            self.assertIn("v1", store_md.read_text())
            self.run_cli(["sync"])
            self.assertTrue((cfg.global_view().dir / "demo").is_symlink())
            # upstream moves on, no local edits: update
            upstream.update(v="v2", commit="b" * 40)
            rc, out, err = self.run_cli(["skill", "check"])
            self.assertIn("update available", out)
            self.assertEqual(self.run_cli(["skill", "update"])[0], 0)
            self.assertIn("v2", store_md.read_text())
            # local edit + upstream change: refused, then --force
            store_md.write_text("---\nname: demo\ndescription: d\n---\nmine\n")
            upstream.update(v="v3", commit="c" * 40)
            rc, out, err = self.run_cli(["skill", "update", "demo"])
            self.assertEqual(rc, 3)
            self.assertIn("not overwriting", err)
            self.assertIn("mine", store_md.read_text())
            self.assertEqual(self.run_cli(["skill", "update", "demo", "--force"])[0], 0)
            self.assertIn("v3", store_md.read_text())
            self.assertTrue(
                any("mine" in p.read_text() for p in (self.root / "data/backups").glob("*-update/demo/SKILL.md"))
            )
            self.assertIn("mine", History(cfg.store_dir).git("log", "-p", "--", "demo/").stdout)

    def test_hub_only_commands_explain_local_mode(self):
        self.run_cli(["init"])
        rc, _, err = self.run_cli(["login", "--username", "x", "--password-stdin"])
        self.assertEqual(rc, 1)
        self.assertIn("local mode", err)


if __name__ == "__main__":
    unittest.main()


class HubConnectTests(LocalBase):
    def test_connect_checks_publication_before_removing_shared_servers(self):
        with (
            mock.patch.object(self.fake, "set_publication", return_value={}),
            self.assertRaisesRegex(SmsyncError, "verification"),
        ):
            self.apply(self.plan())
        self.assertIn("web", McpConfig(self.mcp.path).servers)

    def test_disconnect_respects_excludes_and_preserves_local_only_files(self):
        from smsync.hubconnect import disconnect
        from smsync.localfs import SkillDir

        path = self.m.store / "alpha/private.tmp"
        path.write_bytes(b"local only")
        self.fake.put_skill("alpha", {"SKILL.md": b"updated", "private.tmp": b"remote"}, [self.hcommon["id"]])
        disconnect(self.fake, self.hub, ["common"], SkillDir(self.m.store, ["*.tmp"]))
        self.assertEqual(path.read_bytes(), b"local only")

    def test_disconnect_detects_membership_change_during_read(self):
        from smsync.hubconnect import disconnect
        from smsync.localfs import SkillDir

        store = SkillDir(self.m.store, [])
        before = store.scan("alpha")
        self.fake.put_skill("alpha", {"SKILL.md": b"updated"}, [self.hcommon["id"]])
        get_file = self.fake.get_file

        def changed(sid, path):
            self.fake.skills[sid]["groupIds"] = []
            return get_file(sid, path)

        with (
            mock.patch.object(self.fake, "get_file", side_effect=changed),
            self.assertRaisesRegex(SmsyncError, "changed"),
        ):
            disconnect(self.fake, self.hub, ["common"], store)
        self.assertEqual(store.scan("alpha"), before)

    def test_disconnect_stops_before_writing_if_later_file_is_missing(self):
        from smsync.hubconnect import disconnect
        from smsync.localfs import SkillDir

        store = SkillDir(self.m.store, [])
        original = store.scan("alpha")
        self.fake.put_skill("alpha", {"SKILL.md": b"updated"}, [self.hcommon["id"]])
        self.fake.put_skill("beta", {"SKILL.md": b"updated", "bin": b"\0"}, [self.hcommon["id"]])
        with self.assertRaisesRegex(SmsyncError, "incomplete backup"):
            disconnect(self.fake, self.hub, ["common"], store, migration_url="test")
        self.assertEqual(store.scan("alpha"), original)
        self.assertFalse((self.root / "data/state/migration.json").exists())

    def test_connect_rechecks_new_remote_copy_after_preview(self):
        plan = self.plan()
        sk = self.fake.put_skill("alpha", {"SKILL.md": b"created elsewhere"}, [self.hcommon["id"]])
        with self.assertRaisesRegex(SmsyncError, "changed"):
            self.apply(plan)
        self.assertEqual(self.fake.content[sk["id"]]["SKILL.md"], b"created elsewhere")

    def test_prefer_local_requires_complete_remote_backup(self):
        self.fake.put_skill("alpha", {"SKILL.md": b"remote", "bin": b"\0"}, [self.hcommon["id"]])
        p = self.plan()
        p.conflicts[0].choice = "local"
        with self.assertRaisesRegex(SmsyncError, "incomplete backup"):
            self.apply(p)
        self.assertIn("bin", self.fake.content[self.fake.by_name("alpha")["id"]])

    def test_skip_survives_backend_switch_and_restart(self):
        self.fake.put_skill("alpha", {"SKILL.md": b"remote"}, [self.hcommon["id"]])
        p = self.plan()
        p.conflicts[0].choice = "skip"
        self.apply(p)
        self.m.state = self.root / "data"
        self.m.hub = self.fake
        for _ in range(2):
            self.m.sync()
            self.assertIn("v1", self.m.read("alpha"))
        self.m.sync(resume={"alpha"})
        self.assertEqual(self.m.read("alpha"), "remote")

    def test_disconnect_fetches_new_and_stale_skills(self):
        from smsync.hubconnect import disconnect
        from smsync.localfs import SkillDir

        for name in ("alpha", "new"):
            self.fake.put_skill(name, {"SKILL.md": b"updated"}, [self.hcommon["id"]])
        disconnect(self.fake, self.hub, ["common"], SkillDir(self.m.store, []))
        for name in ("alpha", "new"):
            self.assertEqual((self.m.store / name / "SKILL.md").read_bytes(), b"updated")

    """local mode -> FakeHub and back."""

    def setUp(self):
        super().setUp()
        from fakehub import FakeHub

        self.fake = FakeHub()
        self.hcommon = self.fake.add_group("common")
        self.mcp.add_server("files", {"command": "fs-server", "args": ["~/work"]})
        self.mcp.add_server(
            "web", {"type": "streamable-http", "url": "https://x/mcp", "headers": {"Authorization": "Bearer s"}}
        )
        self.mcp.bind("common", "files")
        self.mcp.bind("common", "web")
        self.mcp.save()
        self.m.write("alpha")
        self.m.write("beta")
        self.m.sync()

    def plan(self, **kw):
        from smsync.hubconnect import plan_connect

        return plan_connect(
            self.hub, self.fake, set(kw.get("share", [])), set(kw.get("keep", [])), kw.get("all", False)
        )

    def apply(self, plan):
        from smsync.hubconnect import apply_connect
        from smsync.localfs import SkillDir

        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            apply_connect(
                plan, self.hub, self.fake, SkillDir(self.m.store, self.m.exclude_files), History(self.m.store)
            )

    def test_connect_moves_groups_skills_and_shared_servers(self):
        self.fake.put_skill("beta", {"SKILL.md": (self.m.store / "beta" / "SKILL.md").read_bytes()}, groups=[])
        p = self.plan()
        self.assertEqual(p.create_groups, ["work"])
        acts = {s.name: s.action for s in p.skills}
        self.assertEqual(acts, {"alpha": "upload", "beta": "same"})
        share = {s.name: s.share for s in p.servers}
        self.assertEqual(share, {"files": False, "web": True})  # stdio stays, http is shared
        self.assertEqual(next(s for s in p.servers if s.name == "web").secrets, ["headers.Authorization"])
        self.apply(p)
        self.assertIn("work", self.fake.groups_by_name())
        self.assertEqual(self.fake.by_name("alpha")["groupIds"], [self.hcommon["id"]])
        self.assertEqual(self.fake.by_name("beta")["groupIds"], [self.hcommon["id"]])
        self.assertEqual(self.fake.servers["web"]["config"]["url"], "https://x/mcp")
        self.assertEqual(self.fake.groups_by_name()["common"]["servers"][0]["name"], "web")
        mc = McpConfig(self.mcp.path)
        self.assertEqual(sorted(mc.servers), ["files"])  # the hub serves "web" now
        self.assertEqual(mc.local_only(), ["files"])
        # the store then syncs with the hub without changes
        self.m.hub = self.fake
        self.assertEqual(self.m.sync(), [])

    def test_conflicts_need_a_choice_and_keep_the_loser(self):
        self.fake.put_skill(
            "alpha", {"SKILL.md": b"---\nname: alpha\ndescription: hub\n---\nhub\n"}, groups=[self.hcommon["id"]]
        )
        p = self.plan()
        self.assertEqual([c.name for c in p.conflicts], ["alpha"])
        self.apply(p)  # no choice: skipped, nothing overwritten
        self.assertIn("hub", self.fake.content[self.fake.by_name("alpha")["id"]]["SKILL.md"].decode())
        p = self.plan()
        p.conflicts[0].choice = "hub"
        self.apply(p)
        self.assertIn("hub", (self.m.store / "alpha" / "SKILL.md").read_text())
        log = History(self.m.store).log("alpha", False, 5)
        self.assertIn("took the hub's version of alpha", log)
        older = log.splitlines()[1].split()[0]  # the local version, one commit before
        self.assertIn("v1", History(self.m.store).git("show", f"{older}:alpha/SKILL.md").stdout)

    def test_disconnect_copies_groups_membership_and_servers(self):
        from smsync.hubconnect import disconnect
        from smsync.localfs import SkillDir

        p = self.plan(all=True)
        self.apply(p)
        self.m.hub = self.fake
        self.m.sync()
        # back to local: wipe local state first to prove it is rebuilt from the hub
        self.mcp.doc = {}
        self.mcp.load()
        self.mcp.doc["mcpServers"], self.mcp.doc["groups"] = {}, []
        self.mcp.save()
        local = LocalHub(
            self.m.store, self.m.exclude_files, McpConfig(self.mcp.path), self.root / "m" / "registry2.json"
        )
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            counts = disconnect(self.fake, local, ["common"], SkillDir(self.m.store, self.m.exclude_files))
        self.assertEqual(counts, {"groups": 1, "skills": 2, "servers": 2})
        mc = McpConfig(self.mcp.path)
        self.assertEqual(sorted(mc.servers), ["files", "web"])
        self.assertEqual(sorted(group_server_names(mc.group("common"))), ["files", "web"])
        self.m.hub = local
        self.assertEqual(self.m.sync(), [])
        self.assertEqual(sorted(s["name"] for s in local.list_skills()), ["alpha", "beta"])
