import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakehub import FakeHub

from smsync.config import View
from smsync.keys import sync_mcp_key_scope


class KeyScopeTests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.common = self.hub.add_group("common")
        self.proj = self.hub.add_group("proj")
        self.ml = self.hub.add_group("ml")
        self.key = self.hub.create_key("smsync-mcp@h", "groups", [self.common["id"]])
        self.creds = {"mcp_key_id": self.key["id"], "mcp_token": self.key["token"]}
        self.views = [View("global", Path("/x"), ["common"])]

    def scope(self):
        return sorted(self.hub.keys[self.key["id"]]["allowedGroups"])

    def test_already_correct(self):
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds), ("ok", []))
        self.assertNotIn("key smsync-mcp@h", self.hub.calls)

    def test_new_project_widens_then_removal_narrows(self):
        self.views.append(View("p", Path("/p"), ["proj", "ml"]))
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds)[0], "updated")
        self.assertEqual(self.scope(), sorted([self.common["id"], self.proj["id"], self.ml["id"]]))
        self.views.pop()
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds)[0], "updated")
        self.assertEqual(self.scope(), [self.common["id"]])

    def test_missing_group_is_reported_and_added_later(self):
        self.views.append(View("p", Path("/p"), ["later"]))
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds), ("ok", ["later"]))
        later = self.hub.add_group("later")
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds), ("updated", []))
        self.assertIn(later["id"], self.scope())

    def test_never_creates_or_touches_manual_keys(self):
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, {}), ("none", []))
        self.hub.keys[self.key["id"]]["accessType"] = "all"
        self.views.append(View("p", Path("/p"), ["proj"]))
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds)[0], "manual")
        self.assertEqual(self.hub.keys[self.key["id"]]["accessType"], "all")
        del self.hub.keys[self.key["id"]]
        self.assertEqual(sync_mcp_key_scope(self.hub, self.views, self.creds)[0], "gone")
        self.assertEqual(len(self.hub.keys), 0)


if __name__ == "__main__":
    unittest.main()
