import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakehub import FakeHub

from smsync.config import Target
from smsync.engine import Engine

SK = "---\nname: {n}\ndescription: test skill {n}\n---\n# {body}\n"


class Machine:
    """One computer: its own skills dir and its own smsync state."""

    def __init__(self, root: Path, hub: FakeHub, group: str, **kw):
        self.dir = root / "skills"
        self.links = root / "claude"
        self.state = root / "state"
        self.hub = hub
        self.target = Target(label=str(root), dir=self.dir, group=group, claude_links=self.links, **kw)
        self.engine = None

    def new_engine(self, debounce=False, dry=False):
        self.engine = Engine(self.hub, self.target, dry_run=dry, debounce=debounce, state_root=self.state)
        return self.engine

    def sync(self, debounce=False, dry=False, keep_engine=False):
        e = self.engine if (keep_engine and self.engine) else self.new_engine(debounce, dry)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err:
            acts = e.cycle(self.hub.list_skills(), self.hub.groups_by_name())
        self.last_err = err.getvalue()
        return [(a.kind, a.name) for a in acts]

    def write(self, name, body="v1", extra=None):
        d = self.dir / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(SK.format(n=name, body=body))
        for rel, data in (extra or {}).items():
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data if isinstance(data, bytes) else data.encode())

    def read(self, name, rel="SKILL.md"):
        return (self.dir / name / rel).read_text()


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = FakeHub()
        self.g = self.hub.add_group("common")
        self.a = Machine(self.root / "a", self.hub, "common")
        self.b = Machine(self.root / "b", self.hub, "common")

    def tearDown(self):
        self.tmp.cleanup()

    def hub_text(self, name, rel="SKILL.md"):
        s = self.hub.by_name(name)
        return self.hub.content[s["id"]][rel].decode()

    # ---------------------------------------------------------------- basics
    def test_upload_publish_download(self):
        self.a.write("alpha", extra={"scripts/run.sh": "#!/bin/sh\necho hi\n"})
        self.assertEqual(self.a.sync(), [("upload", "alpha")])
        s = self.hub.by_name("alpha")
        self.assertEqual(s["groupIds"], [self.g["id"]])
        self.assertTrue(s["enabled"])
        self.assertEqual(self.b.sync(), [("download", "alpha")])
        self.assertEqual(self.b.read("alpha"), self.a.read("alpha"))
        self.assertTrue(os.access(self.b.dir / "alpha" / "scripts" / "run.sh", os.X_OK))
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(self.b.sync(), [])

    def test_edit_propagates_both_ways(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.b.write("alpha", "v2")
        self.assertEqual(self.b.sync(), [("upload", "alpha")])
        self.assertEqual(self.a.sync(), [("download", "alpha")])
        self.assertIn("v2", self.a.read("alpha"))

    def test_file_removal_propagates(self):
        self.a.write("alpha", extra={"ref.md": "x"})
        self.a.sync()
        self.b.sync()
        (self.a.dir / "alpha" / "ref.md").unlink()
        self.a.sync()
        self.b.sync()
        self.assertFalse((self.b.dir / "alpha" / "ref.md").exists())

    def test_conflict_keeps_local_and_backs_up_hub(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.a.write("alpha", "from-a")
        self.a.sync()
        self.b.write("alpha", "from-b")
        self.assertEqual(self.b.sync(), [("conflict", "alpha")])
        self.assertIn("from-b", self.hub_text("alpha"))
        backups = list((self.b.state / "backups").rglob("SKILL.md"))
        self.assertTrue(any("from-a" in p.read_text() for p in backups))

    def test_first_contact_hub_wins_with_backup(self):
        self.a.write("alpha", "hub-version")
        self.a.sync()
        self.b.write("alpha", "stale-local")
        self.assertEqual(self.b.sync(), [("download", "alpha")])
        self.assertIn("hub-version", self.b.read("alpha"))
        self.assertTrue(any("stale-local" in p.read_text() for p in (self.b.state / "backups").rglob("SKILL.md")))

    # ---------------------------------------------------------------- deletion
    def test_local_delete_deletes_hub_when_no_other_group(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.a.engine.local.remove_skill("alpha")
        self.assertEqual(self.a.sync(), [("remove-from-group", "alpha")])
        self.assertIsNone(self.hub.by_name("alpha"))
        self.assertEqual(self.b.sync(), [("delete-local", "alpha")])
        self.assertFalse((self.b.dir / "alpha").exists())
        self.assertTrue(list((self.b.state / "backups").rglob("SKILL.md")))

    def test_local_delete_only_unpublishes_when_in_other_groups(self):
        other = self.hub.add_group("proj")
        self.a.write("alpha")
        self.a.sync()
        s = self.hub.by_name("alpha")
        self.hub.set_publication(s, groupIds=[self.g["id"], other["id"]])
        self.a.sync()
        self.a.engine.local.remove_skill("alpha")
        self.a.sync()
        s = self.hub.by_name("alpha")
        self.assertIsNotNone(s)
        self.assertEqual(s["groupIds"], [other["id"]])

    def test_removed_from_group_on_hub_deletes_local(self):
        self.a.write("alpha")
        self.a.sync()
        s = self.hub.by_name("alpha")
        self.hub.set_publication(s, groupIds=[])
        self.assertEqual(self.a.sync(), [("delete-local", "alpha")])

    def test_mass_delete_guard(self):
        for n in ("a1", "a2", "a3"):
            self.a.write(n)
        self.a.sync()
        for n in ("a1", "a2", "a3"):
            self.a.engine.local.remove_skill(n)
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(len(self.hub.skills), 3)
        self.assertIn("SAFETY", self.a.last_err)
        self.a.target.max_delete = 3
        self.assertEqual(len(self.a.sync()), 3)
        self.assertEqual(len(self.hub.skills), 0)

    def test_new_machine_restores_everything(self):
        for n in ("a1", "a2", "a3"):
            self.a.write(n)
        self.a.sync()
        self.assertEqual(sorted(self.b.sync()), [("download", "a1"), ("download", "a2"), ("download", "a3")])

    # ---------------------------------------------------------------- groups / names
    def test_only_group_members_are_synced(self):
        self.hub.put_skill("foreign", {"SKILL.md": SK.format(n="foreign", body="x").encode()}, groups=[])
        self.assertEqual(self.b.sync(), [])
        self.assertFalse((self.b.dir / "foreign").exists())

    def test_identical_skill_outside_group_is_adopted(self):
        text = SK.format(n="shared", body="same").encode()
        self.hub.put_skill("shared", {"SKILL.md": text}, groups=[])
        self.a.write("shared", "same")
        self.assertEqual(self.a.sync(), [("add-to-group", "shared")])
        self.assertIn(self.g["id"], self.hub.by_name("shared")["groupIds"])

    def test_name_collision_is_not_overwritten(self):
        self.hub.put_skill("shared", {"SKILL.md": SK.format(n="shared", body="theirs").encode()}, groups=[])
        self.a.write("shared", "mine")
        self.assertEqual(self.a.sync(), [])
        self.assertIn("theirs", self.hub_text("shared"))
        self.assertIn("different hub skill", self.a.last_err)

    def test_frontmatter_name_mismatch_blocks_upload(self):
        d = self.a.dir / "dirname"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(SK.format(n="othername", body="x"))
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(self.hub.skills, {})

    def test_missing_group_skips_target(self):
        m = Machine(self.root / "c", self.hub, "nope")
        m.write("x")
        self.assertEqual(m.sync(), [])
        self.assertIn("does not exist", m.last_err)

    def test_include_exclude(self):
        self.a.target.exclude = ["private-*"]
        self.a.write("private-notes")
        self.a.write("public")
        self.assertEqual(self.a.sync(), [("upload", "public")])

    # ---------------------------------------------------------------- modes
    def test_pull_mode_never_uploads(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.b.target.mode = "pull"
        self.b.write("alpha", "local-edit")
        self.assertEqual(self.b.sync(), [])
        self.assertNotIn("local-edit", self.hub_text("alpha"))
        self.b.engine.local.remove_skill("alpha")
        self.assertEqual(self.b.sync(), [("download", "alpha")])  # pull restores
        self.assertIsNotNone(self.hub.by_name("alpha"))

    def test_push_mode_never_downloads(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.target.mode = "push"
        self.assertEqual(self.b.sync(), [])
        self.assertFalse((self.b.dir / "alpha").exists())

    # ---------------------------------------------------------------- misc
    def test_debounce_waits_for_stable_content(self):
        self.a.write("alpha")
        e = self.a.new_engine(debounce=True)
        self.assertEqual(self.a.sync(keep_engine=True), [])
        self.a.write("alpha", "v2")
        self.assertEqual(self.a.sync(keep_engine=True), [])
        self.assertEqual(self.a.sync(keep_engine=True), [("upload", "alpha")])
        self.assertIs(self.a.engine, e)

    def test_dry_run_changes_nothing(self):
        self.a.write("alpha")
        self.assertEqual(self.a.sync(dry=True), [("upload", "alpha")])
        self.assertEqual(self.hub.skills, {})
        self.assertFalse((self.a.state / "state").exists())

    def test_binary_files_are_protected(self):
        blob = bytes(range(256)) * 4
        self.a.write("alpha", extra={"blob.bin": blob})
        self.a.sync()
        self.assertEqual(self.b.sync(), [("download", "alpha")])
        self.assertFalse((self.b.dir / "alpha" / "blob.bin").exists())
        self.assertEqual(self.b.sync(), [])  # no download loop
        self.b.write("alpha", "edit-without-binary")
        self.assertEqual(self.b.sync(), [])  # upload blocked
        self.assertIn("blob.bin", self.b.last_err)
        (self.b.dir / "alpha" / "blob.bin").write_bytes(blob)
        self.assertEqual(self.b.sync(), [("upload", "alpha")])
        self.assertIn("blob.bin", self.hub.content[self.hub.by_name("alpha")["id"]])

    def test_claude_links_absolute_and_dangling_cleanup(self):
        self.a.write("alpha")
        self.a.sync()
        link = self.a.links / "alpha"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(self.a.dir / "alpha"))
        self.a.engine.local.remove_skill("alpha")
        self.a.sync()
        self.assertFalse(os.path.lexists(link))

    def test_claude_links_relative_for_projects(self):
        self.a.target.claude_links_relative = True
        self.a.write("alpha")
        self.a.sync()
        self.assertFalse(os.path.isabs(os.readlink(self.a.links / "alpha")))
        self.assertTrue((self.a.links / "alpha" / "SKILL.md").exists())

    def test_existing_real_dir_in_links_is_untouched(self):
        (self.a.links / "alpha").mkdir(parents=True)
        self.a.write("alpha")
        self.a.sync()
        self.assertFalse((self.a.links / "alpha").is_symlink())

    def test_instructions_pushed_once(self):
        f = self.root / "instr.md"
        f.write_text("use mcphub_list_skills first")
        self.a.target.instructions_file = f
        self.a.sync()
        self.assertEqual(self.g["instructions"], "use mcphub_list_skills first")
        n = self.hub.calls.count("group common")
        self.a.sync()
        self.assertEqual(self.hub.calls.count("group common"), n)
        f.write_text("v2")
        self.a.sync()
        self.assertEqual(self.g["instructions"], "v2")

    def test_two_targets_share_a_skill_across_groups(self):
        proj = self.hub.add_group("proj")
        p = Machine(self.root / "proj", self.hub, "proj")
        self.a.write("alpha")
        self.a.sync()
        s = self.hub.by_name("alpha")
        self.hub.set_publication(s, groupIds=[self.g["id"], proj["id"]])
        self.assertEqual(p.sync(), [("download", "alpha")])
        p.write("alpha", "edited-in-project")
        self.assertEqual(p.sync(), [("upload", "alpha")])
        self.assertEqual(self.a.sync(), [("download", "alpha")])
        self.assertIn("edited-in-project", self.a.read("alpha"))

    def test_migrated_state_adopts_without_traffic(self):
        self.a.write("alpha")
        self.a.sync()
        (self.a.state / "state").rename(self.root / "old-state")
        uploads = sum(c.startswith("upload") for c in self.hub.calls)
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(sum(c.startswith("upload") for c in self.hub.calls), uploads)

    # ---------------------------------------------------------------- review regressions
    def _raw_hub_skill(self, name, files, groups=None):
        """Inject a hub skill without going through upload validation."""
        s = self.hub.put_skill("zz-placeholder", files, groups=groups or [self.g["id"]])
        self.hub.skills[s["id"]]["name"] = name
        return s

    def test_hub_path_traversal_is_rejected(self):
        self._raw_hub_skill("evil", {"SKILL.md": SK.format(n="evil", body="x").encode(), "../../escape.txt": b"x"})
        self.assertEqual(self.b.sync(), [])
        self.assertFalse((self.b.dir / "evil").exists())
        self.assertFalse(any(self.root.rglob("escape.txt")))
        self.assertIn("unsafe", self.b.last_err)

    def test_invalid_hub_skill_name_is_rejected(self):
        for bad in ("..", ".hidden", "a/b"):
            self._raw_hub_skill(bad, {"SKILL.md": b"---\nname: x\n---\n"})
        self.assertEqual(self.b.sync(), [])
        self.assertEqual(sorted(os.listdir(self.b.dir)) if self.b.dir.exists() else [], [])

    def test_hub_skill_without_skill_md_is_left_alone(self):
        self._raw_hub_skill("broken", {"README.md": b"hi"})
        self.assertEqual(self.b.sync(), [])
        self.assertIsNotNone(self.hub.by_name("broken"))
        self.a.write("alpha")
        self.a.sync()
        # a skill that later loses its file list on the hub must not wipe the local copy
        sk = self.hub.by_name("alpha")
        self.hub.skills[sk["id"]]["files"] = []
        self.assertEqual(self.a.sync(), [])
        self.assertTrue((self.a.dir / "alpha" / "SKILL.md").exists())

    def test_missing_skill_md_locally_is_not_a_deletion(self):
        self.a.write("alpha")
        self.a.sync()
        (self.a.dir / "alpha" / "SKILL.md").unlink()  # e.g. an editor's save-by-rename
        self.assertEqual(self.a.sync(), [])
        self.assertIsNotNone(self.hub.by_name("alpha"))

    def test_missing_root_skips_target(self):
        self.a.write("alpha")
        self.a.sync()
        self.a.dir.rename(self.root / "moved")
        self.assertEqual(self.a.sync(), [])
        self.assertIsNotNone(self.hub.by_name("alpha"))
        self.assertIn("missing", self.a.last_err)

    def test_destructive_steps_need_two_cycles(self):
        self.a.write("alpha")
        self.a.sync()
        self.a.new_engine(debounce=True)
        self.a.engine.local.remove_skill("alpha")
        self.assertEqual(self.a.sync(keep_engine=True), [])
        self.assertIsNotNone(self.hub.by_name("alpha"))
        self.assertEqual(self.a.sync(keep_engine=True), [("remove-from-group", "alpha")])
        self.assertIsNone(self.hub.by_name("alpha"))

    def test_stale_binary_does_not_loop_or_revert(self):
        v1, v2 = bytes(range(256)), bytes(range(255, -1, -1))
        self.a.write("alpha", extra={"blob.bin": v1})
        self.a.sync()
        self.b.sync()
        (self.b.dir / "alpha" / "blob.bin").write_bytes(v1)  # copied by hand
        self.assertEqual(self.b.sync(), [])
        self.a.write("alpha", "v2", extra={"blob.bin": v2})
        self.a.sync()
        self.assertEqual(self.b.sync(), [("download", "alpha")])  # text updated, blob cannot be
        self.assertEqual((self.b.dir / "alpha" / "blob.bin").read_bytes(), v1)
        for _ in range(3):
            self.assertEqual(self.b.sync(), [])  # no ping-pong
        self.b.write("alpha", "edit-on-b", extra={"blob.bin": v1})
        self.assertEqual(self.b.sync(), [])  # would revert the hub's newer blob
        self.assertIn("force-upload", self.b.last_err)
        self.assertEqual(self.hub.content[self.hub.by_name("alpha")["id"]]["blob.bin"], v2)

    def test_push_mode_does_not_drop_hub_only_binary(self):
        self.a.write("alpha", extra={"blob.bin": bytes(range(256))})
        self.a.sync()
        self.b.target.mode = "push"
        self.b.write("alpha", "local-only-text")
        self.assertEqual(self.b.sync(), [])
        self.assertIn("blob.bin", self.hub.content[self.hub.by_name("alpha")["id"]])

    def test_push_mode_first_contact_backs_up_hub(self):
        self.a.write("alpha", "hub-version")
        self.a.sync()
        self.b.target.mode = "push"
        self.b.write("alpha", "push-version")
        self.assertEqual(self.b.sync(), [("conflict", "alpha")])
        self.assertIn("push-version", self.hub_text("alpha"))
        self.assertTrue(any("hub-version" in p.read_text() for p in (self.b.state / "backups").rglob("SKILL.md")))

    def test_blocked_conflict_writes_no_backup(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.a.write("alpha", "from-a")
        self.a.sync()
        self.b.write("alpha", "from-b")
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="other-name", body="x"))
        for _ in range(3):
            self.assertEqual(self.b.sync(), [])
        self.assertFalse((self.b.state / "backups").exists())

    def test_exclude_files_mismatch_keeps_hub_files(self):
        self.a.target.exclude_files = []
        self.a.write("alpha", extra={"notes.tmp": "keep me"})
        self.a.sync()
        self.b.target.exclude_files = ["*.tmp"]
        self.assertEqual(self.b.sync(), [("download", "alpha")])
        self.assertFalse((self.b.dir / "alpha" / "notes.tmp").exists())
        self.assertEqual(self.b.sync(), [])
        self.b.write("alpha", "edit-on-b")
        self.assertEqual(self.b.sync(), [("upload", "alpha")])
        self.assertEqual(self.hub_text("alpha", "notes.tmp"), "keep me")
        self.assertEqual(self.a.sync(), [("download", "alpha")])
        self.assertEqual(self.a.read("alpha", "notes.tmp"), "keep me")

    def test_group_recreated_resets_state(self):
        self.a.write("alpha")
        self.a.sync()
        old = self.g["id"]
        del self.hub.groups[old]
        self.g = self.hub.add_group("common")
        self.assertEqual(self.a.sync(), [("add-to-group", "alpha")])
        self.assertIn("fresh state", self.a.last_err)
        self.assertIn(self.g["id"], self.hub.by_name("alpha")["groupIds"])


if __name__ == "__main__":
    unittest.main()
