import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from smsync import clients
from smsync.cli import main
from smsync.config import load_project, load_user_config, write_project_file, write_user_config
from smsync.localfs import SkillDir, frontmatter_name
from smsync.util import SmsyncError


class Tmp(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.env = mock.patch.dict(
            os.environ, {"SMSYNC_CONFIG_DIR": str(self.root / "cfg"), "SMSYNC_DATA_DIR": str(self.root / "data")}
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._t.cleanup()


class ClientTests(Tmp):
    def test_import_rechecks_toml_entry_and_config_location(self):
        from smsync import mcpimport

        path = self.root / "config.toml"
        raw = '[mcp_servers.demo]\ncommand="test"\n'
        path.write_text(raw)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            found, _ = mcpimport.scan(set(), [], ["codex"])
            self.assertEqual(len(found), 1)
            path.write_text(raw + "startup_timeout_sec = 15\n")
            with self.assertRaisesRegex(SmsyncError, "changed"):
                clients.remove_if_unchanged(path, "codex", "demo", found[0].original)
            self.assertIn("startup_timeout_sec", path.read_text())
            path.write_text(raw)
            with (
                mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "new")}),
                self.assertRaisesRegex(SmsyncError, "path changed"),
            ):
                clients.remove_if_unchanged(path, "codex", "demo", found[0].original)
            self.assertEqual(path.read_text(), raw)

    def test_client_edit_during_backup_is_preserved(self):
        path = self.root / "config.toml"
        path.write_text('[mcp_servers.demo]\ncommand="test"\n')

        def edit(*args):
            path.write_text("# newer version\n")

        with (
            mock.patch("smsync.clients.transfer.backup", side_effect=edit),
            self.assertRaisesRegex(SmsyncError, "changed"),
        ):
            clients.merge_entry(path, "codex", "demo", None)
        self.assertEqual(path.read_text(), "# newer version\n")

    def test_import_rechecks_claude_user_entry_before_invoking_cli(self):
        from smsync import mcpimport

        path = self.root / ".claude.json"
        path.write_text(json.dumps({"mcpServers": {"demo": {"command": "old"}}}))
        with (
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root)}),
            mock.patch("shutil.which", return_value="/fake/claude"),
            mock.patch("subprocess.run") as run,
            mock.patch("smsync.mcpimport.warn") as warn,
        ):
            found, _ = mcpimport.scan(set(), [], ["claude"])
            self.assertEqual(len(found), 1)
            path.write_text(json.dumps({"mcpServers": {"demo": {"command": "new"}}}))
            self.assertFalse(mcpimport.remove_from_agents(found))
            warn.assert_called_once()
            run.assert_not_called()

    def test_multigroup_backup_is_original(self):
        for client, rel, original in [("claude", ".mcp.json", "{}"), ("codex", ".codex/config.toml", "# custom")]:
            path = self.root / rel
            path.parent.mkdir(exist_ok=True)
            path.write_text(original)
            clients.write_project(self.root, {client: True}, "https://h", ["one", "two"], "V", "smsync")
            backups = (self.root / "data/backups").rglob("*__" + path.name)
            self.assertEqual([p.read_text() for p in backups], [original])

    def test_project_configs_reference_env_var_only(self):
        res = clients.write_project(
            self.root,
            {"claude": True, "kimi": True, "opencode": True},
            "https://hub.example",
            "proj",
            "SMSYNC_MCP_TOKEN",
            "smsync",
        )
        self.assertEqual([r[2] for r in res], ["added"] * 3)
        claude = json.loads((self.root / ".mcp.json").read_text())["mcpServers"]["smsync"]
        self.assertEqual(claude["url"], "https://hub.example/mcp/proj")
        self.assertEqual(claude["headers"]["Authorization"], "Bearer ${SMSYNC_MCP_TOKEN}")
        kimi = json.loads((self.root / ".kimi-code" / "mcp.json").read_text())["mcpServers"]["smsync"]
        self.assertEqual(kimi, {"url": "https://hub.example/mcp/proj", "bearerTokenEnvVar": "SMSYNC_MCP_TOKEN"})
        oc = json.loads((self.root / "opencode.json").read_text())
        self.assertEqual(oc["mcp"]["smsync"]["headers"]["Authorization"], "Bearer {env:SMSYNC_MCP_TOKEN}")
        self.assertIn("$schema", oc)

    def test_merge_preserves_other_entries_and_mode(self):
        p = self.root / ".kimi-code" / "mcp.json"
        p.parent.mkdir()
        p.write_text(json.dumps({"mcpServers": {"github": {"command": "npx"}}, "other": 1}))
        os.chmod(p, 0o600)
        clients.merge_entry(p, "kimi", "smsync", {"url": "u", "bearerTokenEnvVar": "X"})
        d = json.loads(p.read_text())
        self.assertEqual(d["mcpServers"]["github"], {"command": "npx"})
        self.assertEqual(d["other"], 1)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(clients.merge_entry(p, "kimi", "smsync", {"url": "u", "bearerTokenEnvVar": "X"}), "unchanged")
        self.assertEqual(clients.merge_entry(p, "kimi", "smsync", None), "removed")

    def test_jsonc_is_refused_not_clobbered(self):
        p = self.root / "opencode.json"
        p.write_text('{ // comment\n "model": "x" }')
        with self.assertRaises(SmsyncError):
            clients.merge_entry(p, "opencode", "smsync", {"url": "u"})
        self.assertIn("comment", p.read_text())

    def test_multiple_groups_get_one_entry_each(self):
        clients.write_project(self.root, {"kimi": True}, "https://h", ["proj", "ml"], "V", "smsync")
        d = json.loads((self.root / ".kimi-code" / "mcp.json").read_text())["mcpServers"]
        self.assertEqual(d["smsync"]["url"], "https://h/mcp/proj")
        self.assertEqual(d["smsync-ml"]["url"], "https://h/mcp/ml")

    def test_codex_project_toml(self):
        import tomllib

        res = clients.write_project(self.root, {"codex": True}, "https://h", ["proj", "ml"], "V", "smsync")
        self.assertEqual([r[2] for r in res], ["added"])
        d = tomllib.loads((self.root / ".codex" / "config.toml").read_text())["mcp_servers"]
        self.assertEqual(d["smsync"], {"url": "https://h/mcp/proj", "bearer_token_env_var": "V"})
        self.assertEqual(d["smsync-ml"]["url"], "https://h/mcp/ml")
        res = clients.write_project(self.root, {"codex": True}, "https://h", ["proj", "ml"], "V", "smsync")
        self.assertEqual([r[2] for r in res], ["unchanged"])

    def test_codex_toml_edit_keeps_rest_of_file(self):
        import tomllib

        p = self.root / "config.toml"
        original = (
            '# my codex config\nmodel = "gpt-5"\n\n'
            '[mcp_servers.smsync]\nurl = "https://old/mcp/g"\nbearer_token_env_var = "V"\n\n'
            '[mcp_servers.smsync.env]\nX = "1"\n\n'
            '[mcp_servers.github]\ncommand = "npx"  # keep me\n\n'
            '[projects."/a b"]\ntrust_level = "trusted"\n'
        )
        p.write_text(original)
        os.chmod(p, 0o600)
        new = {"url": "https://new/mcp/g", "bearer_token_env_var": "V"}
        self.assertEqual(clients.merge_entry(p, "codex", "smsync", new), "updated")
        text = p.read_text()
        d = tomllib.loads(text)
        self.assertEqual(d["mcp_servers"]["smsync"], new)
        self.assertEqual(d["mcp_servers"]["github"], {"command": "npx"})
        self.assertEqual(d["projects"]["/a b"]["trust_level"], "trusted")
        self.assertIn("# my codex config", text)
        self.assertIn("# keep me", text)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(clients.merge_entry(p, "codex", "smsync", new), "unchanged")
        self.assertEqual(clients.merge_entry(p, "codex", "smsync", None), "removed")
        self.assertNotIn("smsync", tomllib.loads(p.read_text())["mcp_servers"])
        self.assertEqual(clients.merge_entry(p, "codex", "smsync", None), "absent")

    def test_codex_refuses_what_it_cannot_edit_safely(self):
        p = self.root / "config.toml"
        p.write_text('mcp_servers = { smsync = { url = "u" } }\n')  # inline table: no header to replace
        with self.assertRaises(SmsyncError):
            clients.merge_entry(p, "codex", "smsync", {"url": "v", "bearer_token_env_var": "V"})
        self.assertEqual(p.read_text(), 'mcp_servers = { smsync = { url = "u" } }\n')
        p.write_text("not = [valid\n")
        with self.assertRaises(SmsyncError):
            clients.merge_entry(p, "codex", "smsync", {"url": "v", "bearer_token_env_var": "V"})

    def test_codex_user_path_follows_codex_home(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "ch")}):
            self.assertEqual(clients.user_paths()["codex"], self.root / "ch" / "config.toml")

    def test_every_agent_entry_references_the_env_var_only(self):
        from smsync import agents

        for key, ag in agents.AGENTS.items():
            if not ag.mcp:
                self.assertTrue(ag.no_mcp, key)
                continue
            e = ag.mcp.entry("smsync", "https://h/mcp/g", "MY_VAR")
            text = json.dumps(e)
            self.assertIn("MY_VAR", text, key)
            self.assertIn("https://h/mcp/g", text, key)
            snippet = clients.snippet(key, {"smsync": e})
            self.assertIn("MY_VAR", snippet, key)

    def test_json_agents_with_nested_or_dotted_containers(self):
        clients.write_project(self.root, {"pi": True, "amp": True, "droid": True}, "https://h", "g", "V", "smsync")
        pi = json.loads((self.root / ".pi" / "mcp.json").read_text())["mcpServers"]["smsync"]
        self.assertEqual(pi, {"url": "https://h/mcp/g", "headers": {"Authorization": "Bearer ${V}"}})
        amp = json.loads((self.root / ".amp" / "settings.json").read_text())
        self.assertIn("smsync", amp["amp.mcpServers"])  # a flat dotted key, not nested objects
        droid = json.loads((self.root / ".factory" / "mcp.json").read_text())["mcpServers"]["smsync"]
        self.assertEqual(droid["type"], "http")

    def test_grok_toml_inline_headers(self):
        import tomllib

        clients.write_project(self.root, {"grok": True}, "https://h", "g", "V", "smsync")
        text = (self.root / ".grok" / "config.toml").read_text()
        d = tomllib.loads(text)["mcp_servers"]["smsync"]
        self.assertEqual(d["headers"], {"Authorization": "Bearer ${V}"})
        res = clients.write_project(self.root, {"grok": True}, "https://h", "g", "V", "smsync")
        self.assertEqual(res[0][2], "unchanged")

    def test_yaml_agents_get_a_snippet_and_files_stay_untouched(self):
        home = self.root / "hermes"
        home.mkdir()
        (home / "config.yaml").write_text("model: x\n")
        out = StringIO()
        with (
            mock.patch.dict(os.environ, {"HERMES_HOME": str(home)}),
            redirect_stdout(out),
            mock.patch("sys.stderr", out),
        ):
            res = clients.write_user(["hermes"], "https://h", ["g", "ml"], "V", "smsync")
        self.assertEqual(res[0][2], "manual")
        self.assertEqual((home / "config.yaml").read_text(), "model: x\n")
        self.assertIn('Authorization: "Bearer ${V}"', out.getvalue())
        self.assertIn("smsync-ml:", out.getvalue())
        (home / "config.yaml").write_text(
            "mcp_servers:\n  smsync:\n    url: https://h/mcp/g\n  x:\n    url: https://h/mcp/ml\n"
        )
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(home)}):
            self.assertEqual(clients.write_user(["hermes"], "https://h", ["g", "ml"], "V", "smsync")[0][2], "present")

    def test_vibe_snippet_is_an_array_of_tables(self):
        import tomllib

        e = clients.entry_for("vibe", "https://h/mcp/g", "V", "smsync")
        d = tomllib.loads(clients.snippet("vibe", {"smsync": e}))
        self.assertEqual(d["mcp_servers"][0]["auth"]["api_key_env"], "V")
        self.assertEqual(d["mcp_servers"][0]["name"], "smsync")

    def test_agents_without_env_support_are_refused(self):
        with self.assertRaises(SmsyncError):
            clients.entry_for("openhands", "u", "V")

    def test_dry_run_does_not_write(self):
        clients.write_project(self.root, {"claude": True}, "https://h", "g", "V", "smsync", dry=True)
        self.assertFalse((self.root / ".mcp.json").exists())


class ConfigTests(Tmp):
    def test_user_config_roundtrip(self):
        p = write_user_config("https://hub.example/", "common")
        cfg = load_user_config(p)
        self.assertEqual(cfg.hub_url, "https://hub.example")
        v = cfg.global_view()
        self.assertEqual(v.groups, ["common"])
        self.assertEqual(v.materialize, "link")
        self.assertEqual(v.dir, Path("~/.agents/skills").expanduser())
        self.assertEqual(v.key, "global")

    def test_agents_list_drives_skill_links(self):
        p = write_user_config("https://hub.example/", "common")
        self.assertIn('agents = "auto"', p.read_text())  # new configs follow detection
        p.write_text(p.read_text().replace('agents = "auto"', 'agents = ["pi", "hermes"]'))
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root / "h")}):
            v = load_user_config(p).global_view()
        self.assertEqual(v.links, [self.root / "h" / "skills"])
        p.write_text(p.read_text().replace('agents = ["pi", "hermes"]', 'agents = ["nope"]'))
        with self.assertRaises(SmsyncError):
            load_user_config(p)

    def _fake_machine(self):
        """A HOME with Kiro's dir and a PATH with only a `gemini` command."""
        home, bin_ = self.root / "home", self.root / "bin"
        (home / ".kiro").mkdir(parents=True)
        bin_.mkdir()
        (bin_ / "gemini").write_text("#!/bin/sh\n")
        os.chmod(bin_ / "gemini", 0o755)
        return mock.patch.dict(os.environ, {"HOME": str(home), "PATH": str(bin_)})

    def test_detection_uses_commands_and_agent_specific_files(self):
        from smsync import agents

        with self._fake_machine():
            self.assertEqual(agents.detected(), ["gemini", "kiro"])
            self.assertEqual(agents.detect("gemini"), ["command gemini"])
            self.assertEqual(agents.detect("kiro"), ["~/.kiro"])
            (Path.home() / ".gemini").mkdir()  # shared by Gemini CLI and Antigravity: not a signal
            self.assertNotIn("antigravity", agents.detected())
            self.assertEqual(agents.resolve(["auto", "trae", "kiro"]), ["gemini", "kiro", "trae"])

    def test_auto_agents_link_detected_skill_dirs(self):
        p = self.root / "c.toml"
        p.write_text('hub_url = "https://h"\nagents = "auto"\n[global]\ngroups = ["common"]\n')
        with self._fake_machine():
            cfg = load_user_config(p)
            self.assertTrue(cfg.agents_auto)
            self.assertEqual(cfg.agents, ["gemini", "kiro"])
            self.assertEqual(cfg.global_view().links, [Path.home() / ".kiro" / "skills"])  # gemini reads .agents

    def test_old_config_without_agents_keeps_claude_links(self):
        p = self.root / "old.toml"
        p.write_text('hub_url = "https://h"\n[global]\ngroups = ["common"]\nclaude_links = "~/cl"\n')
        v = load_user_config(p).global_view()
        self.assertEqual(v.links, [Path("~/cl").expanduser()])
        p.write_text('hub_url = "https://h"\n[global]\ngroups = ["common"]\nclaude_links = ""\n')
        self.assertEqual(load_user_config(p).global_view().links, [])

    def test_legacy_single_group_key(self):
        p = self.root / "c.toml"
        p.write_text('hub_url = "https://h"\n[global]\ngroup = "common"\n')
        self.assertEqual(load_user_config(p).global_view().groups, ["common"])

    def test_pull_view_is_always_copy(self):
        p = self.root / "c.toml"
        p.write_text('hub_url = "https://h"\n[global]\ngroups = ["a"]\nmode = "pull"\n')
        self.assertEqual(load_user_config(p).global_view().materialize, "copy")

    def test_project_file(self):
        write_project_file(self.root, ["proj", "ml"])
        pc = load_project(self.root)
        t = pc.view()
        self.assertEqual(t.groups, ["proj", "ml"])
        self.assertEqual(t.materialize, "copy")
        self.assertEqual(t.dir, self.root.resolve() / ".agents" / "skills")
        self.assertEqual(t.links, [self.root.resolve() / ".claude" / "skills"])
        self.assertTrue(t.links_relative)
        self.assertTrue(t.key.startswith("project-"))
        self.assertEqual(pc.clients, {"claude": True, "kimi": True, "opencode": True, "codex": True})

    def test_project_rejects_escaping_skills_dir(self):
        (self.root / "smsync.toml").write_text('group = "g"\nskills_dir = "../outside"\n')
        with self.assertRaises(SmsyncError):
            load_project(self.root)

    def test_bad_mode(self):
        (self.root / "smsync.toml").write_text('groups = ["g"]\nmode = "push"\n')
        with self.assertRaises(SmsyncError):
            load_project(self.root)


class LocalFsTests(Tmp):
    def test_scan_excludes_and_frontmatter(self):
        d = self.root / "s" / "x"
        (d / "__pycache__").mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: x\ndescription: d\n---\nbody")
        (d / "__pycache__" / "a.pyc").write_bytes(b"\0")
        (d / ".DS_Store").write_bytes(b"\0")
        sd = SkillDir(self.root / "s", [".git", "__pycache__", "*.pyc", ".DS_Store"])
        self.assertEqual(sd.names(), ["x"])
        self.assertEqual(list(sd.scan("x")), ["SKILL.md"])
        self.assertEqual(sd.declared_name("x"), "x")
        self.assertIsNone(frontmatter_name("no frontmatter"))

    def test_write_skill_keeps_excluded_and_cleans_empty_dirs(self):
        sd = SkillDir(self.root / "s", ["__pycache__"])
        sd.write_skill("x", {"SKILL.md": b"a", "sub/f.txt": b"b"})
        (self.root / "s/x/__pycache__").mkdir()
        sd.write_skill("x", {"SKILL.md": b"a2"})
        self.assertFalse((self.root / "s/x/sub").exists())
        self.assertTrue((self.root / "s/x/__pycache__").exists())
        self.assertEqual((self.root / "s/x/SKILL.md").read_bytes(), b"a2")


class CliTests(Tmp):
    def test_status_lists_interrupted_transfers_without_file_contents(self):
        write_user_config("https://hub.example", "common")
        state = self.root / "data/state"
        state.mkdir(parents=True)
        (state / "store.json").write_text(
            json.dumps(
                {
                    "downloads": {"alpha": {"before": {"private-file": "digest"}}},
                    "imports": {"beta": {"view": "global"}},
                    "races": {"gamma": True},
                }
            )
        )
        (state / "view-global.json").write_text(json.dumps({"copies": {"delta": {}}}))
        with mock.patch("smsync.cli.service.status", return_value="active"), redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["status", "--json"]), 0)
        status = json.loads(out.getvalue())
        self.assertEqual(status["recovery"]["downloads"], ["alpha"])
        self.assertEqual(status["recovery"]["imports"], {"beta": "global"})
        self.assertEqual(status["recovery"]["paused"], ["gamma"])
        self.assertEqual(status["views"][0]["copies"], ["delta"])
        self.assertIn("smsync sync --dry-run --resume gamma", str(status["next_steps"]))
        self.assertNotIn("private-file", out.getvalue())
        with mock.patch("smsync.cli.service.status", return_value="active"), redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["status"]), 0)
        for name in ("alpha", "beta", "gamma", "delta"):
            self.assertIn(name, out.getvalue())

    def test_sync_preview_returns_blocked_on_name_collision(self):
        from tests.unit.fakehub import FakeHub

        hub = FakeHub()
        hub.add_group("common")
        hub.put_skill("alpha", {"SKILL.md": b"remote"})
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.root)}),
            mock.patch("smsync.cli.Hub", return_value=hub),
            redirect_stdout(StringIO()),
            mock.patch("sys.stderr", StringIO()) as err,
        ):
            write_user_config("https://hub.example", "common")
            skill = self.root / ".agents/skills/alpha"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: alpha\n---\nlocal")
            self.assertEqual(main(["sync", "--dry-run"]), 3)
            self.assertIn("1 blocked", err.getvalue())

    def test_sync_failure_exit_code(self):
        from tests.unit.fakehub import FakeHub

        hub = FakeHub()
        hub.add_group("common")
        hub.put_skill("alpha", {"SKILL.md": b"alpha"}, list(hub.groups))
        hub.content.clear()
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.root)}),
            mock.patch("smsync.cli.Hub", return_value=hub),
            redirect_stdout(StringIO()),
            mock.patch("sys.stderr", StringIO()) as err,
        ):
            write_user_config("https://hub.example", "common")
            self.assertEqual(main(["sync"]), 2)
            self.assertIn("download alpha failed", err.getvalue())

    def test_version_and_help(self):
        with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as cm:
            main(["--version"])
        self.assertEqual(cm.exception.code, 0)

    def test_errors_are_friendly(self):
        with redirect_stdout(StringIO()), mock.patch("sys.stderr", new=StringIO()) as err:
            rc = main(["status"])
        self.assertEqual(rc, 1)
        self.assertIn("smsync: error:", err.getvalue())

    def test_clients_write_asks_before_changing_files(self):
        from smsync.config import write_user_config as wuc

        p = wuc("https://hub.example", "common")
        p.write_text(p.read_text().replace('agents = "auto"', 'agents = ["kimi"]'))
        kimi = self.root / "kimi"
        with (
            mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(kimi)}),
            mock.patch("sys.stdin.isatty", return_value=True),
            redirect_stdout(StringIO()),
            mock.patch("sys.stderr", StringIO()),
        ):
            with mock.patch("builtins.input", return_value="n"):
                self.assertEqual(main(["clients", "write", "--user"]), 1)
            self.assertFalse((kimi / "mcp.json").exists())
            with mock.patch("builtins.input", return_value="y"):
                self.assertEqual(main(["clients", "write", "--user"]), 0)
            self.assertTrue((kimi / "mcp.json").exists())
            with mock.patch("builtins.input", side_effect=AssertionError("asked although nothing changes")):
                self.assertEqual(main(["clients", "write", "--user"]), 0)

    def test_claude_dry_run_reports_an_entry_defined_elsewhere(self):
        ok = mock.Mock(returncode=0)
        with (
            mock.patch("shutil.which", return_value="/bin/claude"),
            mock.patch("smsync.clients._claude_user_entry", return_value=None),
            mock.patch("subprocess.run", return_value=ok) as run,
        ):
            res = clients.write_user(["claude"], "https://h", ["g"], "V", "smsync", dry=True)
        self.assertEqual(res[0][2], "exists")
        self.assertEqual(run.call_args[0][0][:3], ["claude", "mcp", "get"])  # looked, never added

    def _claude(self, existing, dry=False, add_rc=0):
        cfgdir = self.root / "claudecfg"
        cfgdir.mkdir(exist_ok=True)
        servers = {"smsync": existing} if existing is not None else {}
        (cfgdir / ".claude.json").write_text(json.dumps({"mcpServers": servers}))
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            rc = add_rc if cmd[2] == "add-json" and len(calls) == 2 else 0
            return mock.Mock(returncode=rc, stderr="boom", stdout="")

        with (
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(cfgdir)}),
            mock.patch("shutil.which", return_value="/bin/claude"),
            mock.patch("subprocess.run", side_effect=run),
        ):
            try:
                res = clients.write_user(["claude"], "http://127.0.0.1:1", ["g"], None, "smsync", dry=dry)[0][2]
            except Exception as e:
                res = e
        return res, calls

    def test_claude_entry_pointing_elsewhere_is_replaced(self):
        old = {"type": "http", "url": "http://hub/mcp/g", "headers": {"Authorization": "Bearer ${V}"}}
        res, calls = self._claude(old, dry=True)
        self.assertEqual((res, calls), ("would update", []))
        res, calls = self._claude(old)
        self.assertEqual(res, "updated")
        self.assertEqual([c[2] for c in calls], ["remove", "add-json"])
        self.assertEqual(json.loads(calls[1][-1])["url"], "http://127.0.0.1:1/mcp/g")

    def test_claude_same_entry_is_unchanged(self):
        new = clients.make_entry(clients._mcp("claude"), "smsync", "http://127.0.0.1:1/mcp/g", None)
        res, calls = self._claude(new)
        self.assertEqual((res, calls), ("unchanged", []))

    def test_claude_failed_add_puts_the_old_entry_back(self):
        old = {"type": "http", "url": "http://hub/mcp/g"}
        res, calls = self._claude(old, add_rc=1)
        self.assertIsInstance(res, Exception)
        self.assertEqual([c[2] for c in calls], ["remove", "add-json", "add-json"])
        self.assertEqual(json.loads(calls[2][-1]), old)

    def test_skill_install_uses_bundled_skill(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["skill", "install", "--dir", str(self.root / "sk")]), 0)
        text = (self.root / "sk" / "smsync" / "SKILL.md").read_text()
        self.assertEqual(frontmatter_name(text), "smsync")


if __name__ == "__main__":
    unittest.main()
