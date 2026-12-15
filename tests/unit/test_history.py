import shutil
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_sync import Base

from smsync.history import History
from smsync.sync import Syncer
from smsync.util import SmsyncError


def subjects(h: History, name=None) -> list[str]:
    out = h.log(name, False, 100)
    return [line.split("  ", 2)[2] for line in out.splitlines() if line.strip()]


@unittest.skipUnless(shutil.which("git"), "git not installed")
class HistoryTest(Base):
    def setUp(self):
        super().setUp()
        for m in (self.a, self.b):
            m.new_syncer = self._history_syncer(m)

    def _history_syncer(self, m):
        def new_syncer(debounce=False, dry=False, force=None):
            m.syncer = Syncer(
                m.hub,
                m.views,
                m.store,
                m.exclude_files,
                max_delete=m.max_delete,
                dry_run=dry,
                debounce=debounce,
                force_upload=force,
                state_root=m.state,
                history=True,
            )
            return m.syncer

        return new_syncer

    def hist(self, m) -> History:
        return History(m.store)

    def test_commits_local_edits_and_sync_actions(self):
        self.a.write("alpha", "v1")
        self.a.sync()
        self.b.sync()
        self.a.write("alpha", "v2")
        self.a.sync()
        self.b.sync()
        a, b = subjects(self.hist(self.a)), subjects(self.hist(self.b))
        self.assertEqual(a[0], "edit alpha")
        self.assertEqual(a[-1], "initial snapshot")  # local edit recorded before the upload
        self.assertEqual(b, ["download alpha", "initial snapshot"])
        self.assertIn("v2", (self.b.store / "alpha" / "SKILL.md").read_text())

    def test_existing_store_starts_with_initial_snapshot(self):
        self.a.write("alpha")
        self.a.sync()
        shutil.rmtree(self.a.store / ".git")
        self.a.sync()
        self.assertEqual(subjects(self.hist(self.a)), ["initial snapshot"])

    def test_no_commit_without_changes(self):
        self.a.write("alpha")
        self.a.sync()
        n = len(subjects(self.hist(self.a)))
        self.a.sync()
        self.a.sync()
        self.assertEqual(len(subjects(self.hist(self.a))), n)

    def test_hub_overwrite_keeps_previous_local_version(self):
        self.a.write("alpha", "v1")
        self.a.sync()
        self.b.sync()
        self.b.write("alpha", "from-b")
        self.b.sync()
        self.a.sync()  # a downloads b's version; a's v1 must stay in a's history
        log = self.hist(self.a).log("alpha", True, 10)
        self.assertIn("from-b", log)
        self.assertIn("v1", log)

    def test_restore_uploads_old_version_everywhere(self):
        self.a.write("alpha", "v1")
        self.a.sync()
        self.b.sync()
        self.a.write("alpha", "v2", extra={"notes.md": "added in v2"})
        self.a.sync()
        self.b.sync()
        h = self.hist(self.a)
        first = h.log("alpha", False, 100).splitlines()[-1].split()[0]
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            h.restore("alpha", first)
        self.assertFalse((self.a.store / "alpha" / "notes.md").exists())  # files added later are removed
        self.assertTrue(subjects(h)[0].startswith("restore alpha to "))
        self.a.sync()
        self.b.sync()
        self.assertIn("v1", self.b.read("alpha"))
        self.assertFalse((self.b.store / "alpha" / "notes.md").exists())

    def test_restore_unknown_revision_fails(self):
        self.a.write("alpha")
        self.a.sync()
        with self.assertRaises(SmsyncError):
            self.hist(self.a).restore("beta", "HEAD")

    def test_dry_run_and_disabled_do_not_create_repo(self):
        self.a.write("alpha")
        self.a.sync(dry=True)
        self.assertFalse((self.a.store / ".git").exists())
        History(self.a.store, enabled=False).commit("x")
        self.assertFalse((self.a.store / ".git").exists())

    def test_git_dir_is_not_a_skill(self):
        self.a.write("alpha")
        self.a.sync()
        self.a.sync()
        self.assertEqual(sorted(s["name"] for s in self.hub.list_skills()), ["alpha"])
        self.assertFalse((self.a.dir / ".git").exists())


if __name__ == "__main__":
    unittest.main()
