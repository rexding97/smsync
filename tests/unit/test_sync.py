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

from smsync.config import DEFAULT_EXCLUDE_FILES, View
from smsync.sync import Syncer

SK = "---\nname: {n}\ndescription: test skill {n}\n---\n# {body}\n"


def write_skill(d: Path, name: str, body: str = "v1", extra=None) -> None:
    p = d / name
    p.mkdir(parents=True, exist_ok=True)
    (p / "SKILL.md").write_text(SK.format(n=name, body=body))
    for rel, data in (extra or {}).items():
        f = p / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data if isinstance(data, bytes) else data.encode())


class Machine:
    """One computer: a store, a personal view and optional project views."""

    def __init__(self, root: Path, hub: FakeHub, groups=("common",), materialize="link"):
        self.root = root
        self.hub = hub
        self.store = root / "store"
        self.state = root / "state"
        self.dir = root / "skills"
        self.links = root / "claude"
        self.exclude_files = list(DEFAULT_EXCLUDE_FILES)
        self.views = [
            View(label="global", dir=self.dir, groups=list(groups), materialize=materialize, links=[self.links])
        ]
        self.syncer = None
        self.max_delete = 2

    @property
    def personal(self) -> View:
        return self.views[0]

    def project(self, name: str, groups, mode="sync") -> View:
        root = self.root / "projects" / name
        root.mkdir(parents=True, exist_ok=True)
        v = View(
            label=str(root),
            dir=root / ".agents" / "skills",
            groups=list(groups),
            mode=mode,
            materialize="copy",
            links=[root / ".claude" / "skills"],
            links_relative=True,
            project_root=root,
        )
        self.views.append(v)
        return v

    def new_syncer(self, debounce=False, dry=False, force=None):
        old = self.syncer
        self.syncer = Syncer(
            self.hub,
            self.views,
            self.store,
            self.exclude_files,
            max_delete=self.max_delete,
            dry_run=dry,
            debounce=debounce,
            force_upload=force,
            state_root=self.state,
        )
        if old and debounce:
            self.syncer.adopt_runtime(old)
        return self.syncer

    def sync(self, debounce=False, dry=False, keep=False, force=None):
        s = self.syncer if (keep and self.syncer) else self.new_syncer(debounce, dry, force)
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            acts = s.cycle()
        self.last_out, self.last_err = out.getvalue(), err.getvalue()
        return [(a.kind, a.name) for a in acts]

    def write(self, name, body="v1", extra=None, view=None):
        write_skill((view or self.personal).dir, name, body, extra)

    def read(self, name, rel="SKILL.md", view=None):
        return ((view or self.personal).dir / name / rel).read_text()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = FakeHub()
        self.g = self.hub.add_group("common")
        self.a = Machine(self.root / "a", self.hub)
        self.b = Machine(self.root / "b", self.hub)

    def tearDown(self):
        self.tmp.cleanup()

    def hub_text(self, name, rel="SKILL.md"):
        s = self.hub.by_name(name)
        return self.hub.content[s["id"]][rel].decode()

    def backups(self, m, text):
        return any(text in p.read_text() for p in (m.state / "backups").rglob("SKILL.md"))

    def kinds(self, acts):
        return sorted({k for k, _ in acts})


class PersonalViewTests(Base):
    def test_new_skill_moves_into_store_and_publishes(self):
        self.a.write("alpha", extra={"scripts/run.sh": "#!/bin/sh\necho hi\n"})
        acts = self.a.sync()
        self.assertIn(("upload-new", "alpha"), acts)
        self.assertTrue((self.a.dir / "alpha").is_symlink())
        self.assertTrue((self.a.store / "alpha" / "SKILL.md").is_file())
        s = self.hub.by_name("alpha")
        self.assertEqual(s["groupIds"], [self.g["id"]])
        self.assertTrue(s["enabled"])
        self.assertIn(("download", "alpha"), self.b.sync())
        self.assertTrue((self.b.dir / "alpha").is_symlink())
        self.assertEqual(self.b.read("alpha"), self.a.read("alpha"))
        self.assertTrue(os.access(self.b.dir / "alpha" / "scripts" / "run.sh", os.X_OK))
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(self.b.sync(), [])

    def test_edit_through_link_propagates(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="from-b"))
        self.assertEqual(self.b.sync(), [("upload", "alpha")])
        self.assertEqual(self.a.sync(), [("download", "alpha")])
        self.assertIn("from-b", self.a.read("alpha"))

    def test_file_removal_propagates(self):
        self.a.write("alpha", extra={"extra.md": "x"})
        self.a.sync()
        self.b.sync()
        (self.a.dir / "alpha" / "extra.md").unlink()
        self.assertEqual(self.a.sync(), [("upload", "alpha")])
        self.b.sync()
        self.assertFalse((self.b.dir / "alpha" / "extra.md").exists())

    def test_conflict_keeps_local_and_backs_up_hub(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        (self.a.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="from-a"))
        self.a.sync()
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="from-b"))
        self.assertEqual(self.b.sync(), [("conflict", "alpha")])
        self.assertIn("from-b", self.hub_text("alpha"))
        self.assertTrue(self.backups(self.b, "from-a"))

    def test_migration_adopts_identical_dirs_without_download(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.write("alpha")  # an old real copy, identical to the hub
        uploads = sum(c.startswith("upload") for c in self.hub.calls)
        self.assertEqual(self.b.sync(), [])
        self.assertTrue((self.b.dir / "alpha").is_symlink())
        self.assertTrue((self.b.store / "alpha" / "SKILL.md").is_file())
        self.assertEqual(sum(c.startswith("upload") for c in self.hub.calls), uploads)

    def test_first_contact_stale_dir_hub_wins_with_backup(self):
        self.a.write("alpha", "hub-version")
        self.a.sync()
        self.b.write("alpha", "stale-local")
        self.b.sync()
        self.assertTrue((self.b.dir / "alpha").is_symlink())
        self.assertIn("hub-version", self.b.read("alpha"))
        self.assertTrue(self.backups(self.b, "stale-local"))
        self.assertIn("hub-version", self.hub_text("alpha"))

    def test_new_machine_restores_everything(self):
        for n in ("alpha", "beta", "gamma"):
            self.a.write(n)
        self.a.sync()
        acts = self.b.sync()
        self.assertEqual(sorted(n for k, n in acts if k == "download"), ["alpha", "beta", "gamma"])
        self.assertEqual(sorted(os.listdir(self.b.dir)), ["alpha", "beta", "gamma"])
        self.assertEqual(sorted(os.listdir(self.b.links)), ["alpha", "beta", "gamma"])

    def test_copy_mode_personal_view(self):
        self.b.personal.materialize = "copy"
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.assertFalse((self.b.dir / "alpha").is_symlink())
        self.b.write("alpha", "edited-copy")
        self.assertEqual(self.b.sync(), [("upload", "alpha")])
        self.assertIn("edited-copy", self.hub_text("alpha"))

    # ---------------------------------------------------------------- deletion
    def test_local_delete_deletes_hub_when_no_other_group(self):
        self.a.write("alpha")
        self.a.sync()
        os.unlink(self.a.dir / "alpha")
        self.assertEqual(self.a.sync(), [("unpublish", "alpha")])
        self.assertIsNone(self.hub.by_name("alpha"))
        self.assertFalse((self.a.store / "alpha").exists())
        self.assertTrue(self.backups(self.a, "v1"))
        self.assertFalse(os.path.lexists(self.a.links / "alpha"))
        self.assertEqual(self.a.sync(), [])

    def test_local_delete_only_unpublishes_when_in_other_groups(self):
        other = self.hub.add_group("other")
        self.a.write("alpha")
        self.a.sync()
        s = self.hub.by_name("alpha")
        self.hub.set_publication(s, groupIds=[self.g["id"], other["id"]])
        os.unlink(self.a.dir / "alpha")
        self.assertEqual(self.a.sync(), [("unpublish", "alpha")])
        self.assertEqual(self.hub.by_name("alpha")["groupIds"], [other["id"]])

    def test_removed_from_group_on_hub_removes_locally(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        self.hub.set_publication(self.hub.by_name("alpha"), groupIds=[])
        acts = self.b.sync()
        self.assertIn(("delete-store", "alpha"), acts)
        self.assertFalse(os.path.lexists(self.b.dir / "alpha"))
        self.assertFalse((self.b.store / "alpha").exists())
        self.assertIsNotNone(self.hub.by_name("alpha"))

    def test_mass_delete_guard(self):
        for n in ("a1", "a2", "a3"):
            self.a.write(n)
        self.a.sync()
        for n in ("a1", "a2", "a3"):
            os.unlink(self.a.dir / n)
        self.assertEqual(self.a.sync(), [])
        self.assertIn("SAFETY", self.a.last_err)
        self.assertEqual(len(self.hub.skills), 3)
        self.a.max_delete = 3
        self.assertEqual(len(self.a.sync()), 3)
        self.assertEqual(self.hub.skills, {})

    def test_destructive_steps_need_two_cycles(self):
        self.a.write("alpha")
        self.a.sync()
        self.a.new_syncer(debounce=True)
        os.unlink(self.a.dir / "alpha")
        self.assertEqual(self.a.sync(keep=True), [])
        self.assertIsNotNone(self.hub.by_name("alpha"))
        self.assertEqual(self.a.sync(keep=True), [("unpublish", "alpha")])
        self.assertIsNone(self.hub.by_name("alpha"))

    def test_missing_skill_md_is_not_a_deletion(self):
        self.a.write("alpha")
        self.a.sync()
        (self.a.dir / "alpha" / "SKILL.md").unlink()  # e.g. an editor's save-by-rename
        self.assertEqual(self.a.sync(), [])
        self.assertIsNotNone(self.hub.by_name("alpha"))

    def test_missing_view_root_skips_view(self):
        self.a.write("alpha")
        self.a.sync()
        self.a.dir.rename(self.root / "moved")
        self.assertEqual(self.a.sync(), [])
        self.assertIsNotNone(self.hub.by_name("alpha"))
        self.assertIn("missing", self.a.last_err)

    def test_deleting_unpublished_new_skill(self):
        self.a.write("alpha", "<<<")
        (self.a.dir / "alpha" / "SKILL.md").write_text(SK.format(n="wrong-name", body="x"))
        self.a.sync()  # moved into the store, upload refused (name mismatch)
        self.assertIsNone(self.hub.by_name("alpha"))
        os.unlink(self.a.dir / "alpha")
        self.a.sync()
        self.assertFalse((self.a.store / "alpha").exists())
        self.assertTrue(self.backups(self.a, "wrong-name"))

    # ---------------------------------------------------------------- misc
    def test_only_subscribed_groups_are_synced(self):
        other = self.hub.add_group("other")
        self.hub.put_skill("foreign", {"SKILL.md": SK.format(n="foreign", body="x").encode()}, [other["id"]])
        self.assertEqual(self.b.sync(), [])
        self.assertFalse((self.b.store / "foreign").exists())

    def test_identical_skill_outside_group_is_adopted(self):
        self.hub.put_skill("alpha", {"SKILL.md": SK.format(n="alpha", body="v1").encode()}, [])
        self.a.write("alpha")
        self.assertEqual(self.a.sync(), [("publish", "alpha")])
        self.assertEqual(self.hub.by_name("alpha")["groupIds"], [self.g["id"]])

    def test_name_collision_is_not_overwritten(self):
        self.hub.put_skill("alpha", {"SKILL.md": SK.format(n="alpha", body="theirs").encode()}, [])
        self.a.write("alpha", "mine")
        self.assertEqual(self.a.sync(), [])
        self.assertIn("theirs", self.hub_text("alpha"))
        self.assertIn("different hub skill", self.a.last_err)

    def test_frontmatter_name_mismatch_blocks_upload(self):
        self.a.write("alpha")
        (self.a.dir / "alpha" / "SKILL.md").write_text(SK.format(n="other", body="x"))
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(self.hub.skills, {})
        self.assertIn("must equal the directory name", self.a.last_err)

    def test_missing_primary_group_skips_view(self):
        self.a.personal.groups = ["nope"]
        self.a.write("alpha")
        self.assertEqual(self.a.sync(), [])
        self.assertIn("does not exist", self.a.last_err)
        self.assertTrue((self.a.dir / "alpha").is_dir())
        self.assertFalse((self.a.dir / "alpha").is_symlink())

    def test_include_exclude(self):
        self.a.personal.exclude = ["private-*"]
        self.a.write("private-x")
        self.a.write("public-y")
        self.assertEqual(self.a.sync(), [("upload-new", "public-y")])
        self.assertFalse((self.a.dir / "private-x").is_symlink())

    def test_debounce_waits_for_stable_content(self):
        self.a.write("alpha")
        self.a.new_syncer(debounce=True)
        self.assertEqual(self.a.sync(keep=True), [])
        (self.a.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="v2"))
        self.assertEqual(self.a.sync(keep=True), [])
        self.assertEqual(self.a.sync(keep=True), [("upload-new", "alpha")])

    def test_dry_run_changes_nothing(self):
        self.a.write("alpha")
        self.a.sync(dry=True)
        self.assertEqual(self.hub.skills, {})
        self.assertFalse((self.a.dir / "alpha").is_symlink())
        self.assertFalse((self.a.state / "state").exists())
        self.b.sync(dry=True)
        self.a.sync()
        self.b.sync(dry=True)
        self.assertFalse(self.b.store.exists())
        self.assertIn("DOWNLOAD alpha", self.b.last_out)

    def test_claude_links_and_dangling_cleanup(self):
        self.a.write("alpha")
        self.a.sync()
        link = self.a.links / "alpha"
        self.assertEqual(os.readlink(link), str(self.a.dir / "alpha"))
        self.assertEqual((link / "SKILL.md").read_text(), self.a.read("alpha"))
        os.unlink(self.a.dir / "alpha")
        self.a.sync()
        self.assertFalse(os.path.lexists(link))

    def test_links_into_several_agent_dirs(self):
        other = self.root / "kiro-skills"
        self.a.personal.links.append(other)
        self.a.write("alpha")
        self.a.sync()
        self.assertEqual(os.readlink(other / "alpha"), str(self.a.dir / "alpha"))
        self.assertTrue((self.a.links / "alpha").is_symlink())
        (other / "mine").mkdir()  # the agent's own skills are left alone
        os.unlink(self.a.dir / "alpha")
        self.a.sync()
        self.assertFalse(os.path.lexists(other / "alpha"))
        self.assertTrue((other / "mine").is_dir())

    def test_existing_real_dir_in_claude_links_is_untouched(self):
        (self.a.links / "alpha").mkdir(parents=True)
        self.a.write("alpha")
        self.a.sync()
        self.assertFalse((self.a.links / "alpha").is_symlink())

    def test_foreign_symlink_in_view_is_left_alone(self):
        elsewhere = self.root / "elsewhere"
        write_skill(elsewhere, "alpha")
        self.a.dir.mkdir(parents=True)
        os.symlink(elsewhere / "alpha", self.a.dir / "alpha")
        self.assertEqual(self.a.sync(), [])
        self.assertEqual(os.readlink(self.a.dir / "alpha"), str(elsewhere / "alpha"))


class ProjectViewTests(Base):
    def setUp(self):
        super().setUp()
        self.proj = self.hub.add_group("proj")
        self.ml = self.hub.add_group("ml")

    def test_project_new_skill_goes_to_primary_group_as_real_copy(self):
        p = self.a.project("p", ["proj", "ml"])
        self.a.write("deploy", view=p)
        self.assertIn(("upload-new", "deploy"), self.a.sync())
        self.assertEqual(self.hub.by_name("deploy")["groupIds"], [self.proj["id"]])
        self.assertFalse((p.dir / "deploy").is_symlink())
        self.assertEqual(os.readlink(p.links[0] / "deploy"), os.path.join("..", "..", ".agents", "skills", "deploy"))
        self.assertFalse(os.path.lexists(self.a.dir / "deploy"))  # not in the personal view

    def test_shared_group_skill_appears_in_several_projects(self):
        self.hub.put_skill("train", {"SKILL.md": SK.format(n="train", body="v1").encode()}, [self.ml["id"]])
        p1 = self.a.project("p1", ["proj", "ml"])
        p2 = self.a.project("p2", ["other-missing", "ml"])  # primary missing: skipped
        p3 = self.a.project("p3", ["ml"])
        self.a.sync()
        self.assertTrue((p1.dir / "train" / "SKILL.md").is_file())
        self.assertTrue((p3.dir / "train" / "SKILL.md").is_file())
        self.assertFalse((p2.dir / "train").exists())
        self.assertFalse(os.path.lexists(self.a.dir / "train"))
        # edit in one project -> store -> hub -> the other project
        self.a.write("train", "edited-in-p1", view=p1)
        self.assertIn(("upload", "train"), self.a.sync())
        self.assertIn("edited-in-p1", self.hub_text("train"))
        self.a.sync()
        self.assertIn("edited-in-p1", self.a.read("train", view=p3))

    def test_deleting_shared_skill_in_project_restores_it(self):
        self.hub.put_skill("train", {"SKILL.md": SK.format(n="train", body="v1").encode()}, [self.ml["id"]])
        p = self.a.project("p", ["proj", "ml"])
        self.a.sync()
        import shutil

        shutil.rmtree(p.dir / "train")
        self.a.sync()
        self.assertTrue((p.dir / "train" / "SKILL.md").is_file())
        self.assertIn("comes from group(s) ['ml']", self.a.last_err)
        self.assertEqual(self.hub.by_name("train")["groupIds"], [self.ml["id"]])

    def test_personal_and_project_share_one_store_copy(self):
        self.a.personal.groups = ["common", "ml"]
        self.hub.put_skill("train", {"SKILL.md": SK.format(n="train", body="v1").encode()}, [self.ml["id"]])
        p = self.a.project("p", ["proj", "ml"])
        self.a.sync()
        self.assertTrue((self.a.dir / "train").is_symlink())
        (self.a.dir / "train" / "SKILL.md").write_text(SK.format(n="train", body="via-personal"))
        self.a.sync()
        self.assertIn("via-personal", self.hub_text("train"))
        self.assertIn("via-personal", self.a.read("train", view=p))

    def test_clone_on_second_machine_uses_committed_copies(self):
        pa = self.a.project("p", ["proj"])
        self.a.write("deploy", view=pa)
        self.a.sync()
        pb = self.b.project("p", ["proj"])
        self.b.write("deploy", view=pb)  # the committed copy from git
        uploads = sum(c.startswith("upload") for c in self.hub.calls)
        self.b.sync()
        self.assertEqual(sum(c.startswith("upload") for c in self.hub.calls), uploads)
        self.assertEqual(self.b.sync(), [])

    def test_clone_with_stale_copy_store_wins(self):
        pa = self.a.project("p", ["proj"])
        self.a.write("deploy", "new", view=pa)
        self.a.sync()
        pb = self.b.project("p", ["proj"])
        self.b.write("deploy", "old-commit", view=pb)
        self.b.sync()
        self.assertIn("new", self.b.read("deploy", view=pb))
        self.assertTrue(self.backups(self.b, "old-commit"))

    def test_project_delete_removes_from_primary(self):
        p = self.a.project("p", ["proj"])
        self.a.write("deploy", view=p)
        self.a.sync()
        import shutil

        shutil.rmtree(p.dir / "deploy")
        self.assertIn(("unpublish", "deploy"), self.a.sync())
        self.assertIsNone(self.hub.by_name("deploy"))

    def test_hub_removal_removes_project_copy_with_backup(self):
        p = self.a.project("p", ["proj"])
        self.a.write("deploy", view=p)
        self.a.sync()
        self.hub.set_publication(self.hub.by_name("deploy"), groupIds=[])
        acts = self.a.sync()
        self.assertIn(("remove", "deploy"), acts)
        self.assertFalse((p.dir / "deploy").exists())

    def test_pull_project_never_uploads(self):
        self.hub.put_skill("train", {"SKILL.md": SK.format(n="train", body="v1").encode()}, [self.ml["id"]])
        p = self.a.project("p", ["ml"], mode="pull")
        self.a.sync()
        self.a.write("train", "local-edit", view=p)
        self.a.write("brand-new", view=p)
        self.assertEqual(self.a.sync(), [])
        self.assertIn("v1", self.hub_text("train"))
        self.assertIsNone(self.hub.by_name("brand-new"))
        # hub change overwrites the pull view (with backup)
        s = self.hub.by_name("train")
        self.hub.upload_skill("train", {"SKILL.md": SK.format(n="train", body="v2").encode()})
        del s
        self.a.sync()
        self.assertIn("v2", self.a.read("train", view=p))
        self.assertTrue(self.backups(self.a, "local-edit"))

    def test_instructions_pushed_once(self):
        p = self.a.project("p", ["proj"])
        p.instructions_file = p.project_root / "AGENTS-hub.md"
        p.instructions_file.write_text("use the deploy skill")
        self.a.sync()
        self.assertEqual(self.proj["instructions"], "use the deploy skill")
        n = self.hub.calls.count("group proj")
        self.a.sync()
        self.assertEqual(self.hub.calls.count("group proj"), n)


class SafetyRegressionTests(Base):
    def _raw_hub_skill(self, name, files, groups=None):
        s = self.hub.put_skill("zz-placeholder", files, groups=groups or [self.g["id"]])
        self.hub.skills[s["id"]]["name"] = name
        return s

    def test_hub_path_traversal_is_rejected(self):
        self._raw_hub_skill("evil", {"SKILL.md": SK.format(n="evil", body="x").encode(), "../../escape.txt": b"x"})
        self.assertEqual(self.b.sync(), [])
        self.assertFalse(any(self.root.rglob("escape.txt")))
        self.assertIn("unsafe", self.b.last_err)

    def test_invalid_hub_skill_name_is_rejected(self):
        for bad in ("..", ".hidden", "a/b"):
            self._raw_hub_skill(bad, {"SKILL.md": b"---\nname: x\n---\n"})
        self.assertEqual(self.b.sync(), [])
        self.assertFalse(self.b.store.exists() and os.listdir(self.b.store))

    def test_hub_skill_without_skill_md_is_left_alone(self):
        self._raw_hub_skill("broken", {"README.md": b"hi"})
        self.assertEqual(self.b.sync(), [])
        self.assertIsNotNone(self.hub.by_name("broken"))
        self.a.write("alpha")
        self.a.sync()
        sk = self.hub.by_name("alpha")
        self.hub.skills[sk["id"]]["files"] = []
        self.assertEqual(self.a.sync(), [])
        self.assertTrue((self.a.dir / "alpha" / "SKILL.md").exists())

    def test_stale_binary_does_not_loop_or_revert(self):
        v1, v2 = bytes(range(256)), bytes(range(255, -1, -1))
        self.a.write("alpha", extra={"blob.bin": v1})
        self.a.sync()
        self.b.sync()
        self.assertFalse((self.b.dir / "alpha" / "blob.bin").exists())
        self.assertEqual(self.b.sync(), [])
        (self.b.dir / "alpha" / "blob.bin").write_bytes(v1)  # copied by hand
        self.assertEqual(self.b.sync(), [])
        (self.a.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="v2"))
        (self.a.dir / "alpha" / "blob.bin").write_bytes(v2)
        self.a.sync()
        self.assertEqual(self.b.sync(), [("download", "alpha")])
        self.assertEqual((self.b.dir / "alpha" / "blob.bin").read_bytes(), v1)
        for _ in range(3):
            self.assertEqual(self.b.sync(), [])
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="edit-on-b"))
        self.assertEqual(self.b.sync(), [])
        self.assertIn("force-upload", self.b.last_err)
        self.assertEqual(self.hub.content[self.hub.by_name("alpha")["id"]]["blob.bin"], v2)
        self.assertEqual(self.b.sync(force={"alpha"}), [("upload", "alpha")])

    def test_upload_without_hub_only_binary_is_blocked(self):
        self.a.write("alpha", extra={"blob.bin": bytes(range(256))})
        self.a.sync()
        self.b.sync()
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="edit"))
        self.assertEqual(self.b.sync(), [])
        self.assertIn("blob.bin", self.hub.content[self.hub.by_name("alpha")["id"]])

    def test_blocked_conflict_writes_no_backup(self):
        self.a.write("alpha")
        self.a.sync()
        self.b.sync()
        (self.a.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="from-a"))
        self.a.sync()
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="other-name", body="x"))
        for _ in range(3):
            self.assertEqual(self.b.sync(), [])
        self.assertFalse((self.b.state / "backups").exists())

    def test_exclude_files_mismatch_keeps_hub_files(self):
        self.a.exclude_files = []
        self.a.write("alpha", extra={"notes.tmp": "keep me"})
        self.a.sync()
        self.b.exclude_files = ["*.tmp"]
        self.assertEqual(self.b.sync(), [("download", "alpha")])
        self.assertFalse((self.b.dir / "alpha" / "notes.tmp").exists())
        self.assertEqual(self.b.sync(), [])
        (self.b.dir / "alpha" / "SKILL.md").write_text(SK.format(n="alpha", body="edit-on-b"))
        self.assertEqual(self.b.sync(), [("upload", "alpha")])
        self.assertEqual(self.hub_text("alpha", "notes.tmp"), "keep me")
        self.assertEqual(self.a.sync(), [("download", "alpha")])
        self.assertEqual(self.a.read("alpha", "notes.tmp"), "keep me")

    def test_view_removal_guard(self):
        p = self.a.project("p", ["common"])
        for n in ("x1", "x2", "x3"):
            self.a.write(n, view=p)
        self.a.sync()
        for n in ("x1", "x2", "x3"):
            self.hub.set_publication(self.hub.by_name(n), groupIds=[])
        self.a.sync()
        self.assertIn("SAFETY", self.a.last_err)
        self.assertTrue((p.dir / "x1").exists())


if __name__ == "__main__":
    unittest.main()
