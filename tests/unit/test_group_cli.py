import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakehub import FakeHub

from smsync.cli import _skill_import_url, main
from smsync.config import write_user_config
from smsync.util import SmsyncError

SKILL = "---\nname: {n}\ndescription: test skill {n}\n---\n# {n}\n"


class CliBase(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "SMSYNC_CONFIG_DIR": str(self.root / "cfg"),
                "SMSYNC_DATA_DIR": str(self.root / "data"),
                "HOME": str(self.root / "home"),
            },
        )
        self.env.start()
        write_user_config("https://hub.example", "common")
        self.hub = FakeHub()

    def tearDown(self):
        self.env.stop()
        self._t.cleanup()

    def run_cli(self, argv):
        out, err = StringIO(), StringIO()
        with mock.patch("smsync.cli._hub", return_value=self.hub), redirect_stdout(out), mock.patch("sys.stderr", err):
            rc = main(argv)
        return rc, out.getvalue(), err.getvalue()

    def skill_files(self, name: str) -> dict[str, bytes]:
        return {"SKILL.md": SKILL.format(n=name).encode(), "reference.md": b"details"}


class GroupDeliveryTests(CliBase):
    def test_group_create_defaults_to_skills_delivery_off(self):
        rc, _, err = self.run_cli(["group", "create", "work"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.hub.groups_by_name()["work"]["skillsDelivery"], "off")

    def test_group_create_can_opt_into_delivery(self):
        rc, _, err = self.run_cli(["group", "create", "work", "--delivery", "both"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.hub.groups_by_name()["work"]["skillsDelivery"], "both")


class GroupBindTests(CliBase):
    def setUp(self):
        super().setUp()
        self.hub.add_group("work")
        self.hub.add_server("siyuan")
        self.hub.add_server("github")

    def servers(self, group="work"):
        return self.hub.groups_by_name()[group]["servers"]

    def test_bind_adds_server_with_all_tools_by_default(self):
        rc, _, err = self.run_cli(["group", "bind", "work", "siyuan"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.servers(), [{"name": "siyuan", "tools": "all", "prompts": "all", "resources": "all"}])

    def test_bind_tools_sets_and_updates_whitelist(self):
        self.assertEqual(self.run_cli(["group", "bind", "work", "siyuan", "--tools", "search, sql"])[0], 0)
        self.assertEqual(self.servers()[0]["tools"], ["search", "sql"])
        self.assertEqual(self.run_cli(["group", "bind", "work", "siyuan", "--tools", "search"])[0], 0)
        self.assertEqual(self.servers()[0]["tools"], ["search"])
        self.assertEqual(self.run_cli(["group", "bind", "work", "siyuan", "--tools", "all"])[0], 0)
        self.assertEqual(self.servers()[0]["tools"], "all")

    def test_bind_existing_without_tools_keeps_whitelist_without_api_write(self):
        self.run_cli(["group", "bind", "work", "siyuan", "--tools", "search"])
        calls = list(self.hub.calls)
        rc, out, _ = self.run_cli(["group", "bind", "work", "siyuan"])
        self.assertEqual(rc, 0)
        self.assertIn("already bound", out)
        self.assertNotIn("group work", self.hub.calls[len(calls) :])
        self.assertEqual(self.servers()[0]["tools"], ["search"])

    def test_bind_unknown_server_or_group_fails(self):
        rc, _, err = self.run_cli(["group", "bind", "work", "nope"])
        self.assertEqual(rc, 1)
        self.assertIn("not registered", err)
        rc, _, err = self.run_cli(["group", "bind", "missing", "siyuan"])
        self.assertEqual(rc, 1)
        self.assertIn("does not exist", err)
        self.assertEqual(self.servers(), [])

    def test_bind_tools_validates_against_hub_server_tools(self):
        self.hub.servers["siyuan"]["tools"] = [{"name": "search"}, {"name": "sql"}]
        rc, _, err = self.run_cli(["group", "bind", "work", "siyuan", "--tools", "search,nope"])
        self.assertEqual(rc, 1)
        self.assertIn("has no tools nope", err)
        self.assertEqual(self.servers(), [])
        self.assertEqual(self.run_cli(["group", "bind", "work", "siyuan", "--tools", "search"])[0], 0)
        self.assertEqual(self.servers()[0]["tools"], ["search"])

    def test_unbind_removes_only_the_named_server(self):
        self.run_cli(["group", "bind", "work", "siyuan"])
        self.run_cli(["group", "bind", "work", "github"])
        rc, _, err = self.run_cli(["group", "unbind", "work", "siyuan"])
        self.assertEqual(rc, 0, err)
        self.assertEqual([s["name"] for s in self.servers()], ["github"])
        rc, _, err = self.run_cli(["group", "unbind", "work", "siyuan"])
        self.assertEqual(rc, 1)
        self.assertIn("not bound", err)

    def test_group_list_shows_server_tool_counts(self):
        self.run_cli(["group", "bind", "work", "siyuan", "--tools", "search,sql"])
        self.run_cli(["group", "bind", "work", "github"])
        rc, out, _ = self.run_cli(["group", "list"])
        self.assertEqual(rc, 0)
        self.assertIn("servers=siyuan(tools=2),github(tools=all)", out)
        self.assertIn("delivery=both", out)


class SkillAddTests(CliBase):
    def setUp(self):
        super().setUp()
        self.common = self.hub.add_group("common")
        self.work = self.hub.add_group("work")
        self.hub.add_import("https://skills.sh/acme/tools/demo", "demo", self.skill_files("demo"))
        self.hub.add_import("https://skills.sh/acme/tools/other", "other", self.skill_files("other"))
        self.hub.add_import(
            "https://skills.sh/acme/tools/fonts", "fonts", {**self.skill_files("fonts"), "font.ttf": b"\x00\x01\xff"}
        )
        self.hub.add_import("https://skills.sh/acme/tools/mismatch", "wrong", self.skill_files("wrong"))

    def test_import_url_parser(self):
        self.assertEqual(_skill_import_url("acme/tools@demo"), ("https://skills.sh/acme/tools/demo", "demo"))
        self.assertEqual(_skill_import_url("acme/tools"), ("https://skills.sh/acme/tools/tools", "tools"))
        self.assertEqual(
            _skill_import_url("https://skills.sh/acme/tools/demo"), ("https://skills.sh/acme/tools/demo", "demo")
        )
        self.assertEqual(
            _skill_import_url("https://github.com/acme/repo/tree/main/skills/demo"),
            ("https://github.com/acme/repo/tree/main/skills/demo", "demo"),
        )
        for bad in ("acme", "acme/tools@Bad_Name", "https://github.com/acme/repo", "https://example.com/x"):
            with self.assertRaises(SmsyncError):
                _skill_import_url(bad)

    def test_add_publishes_to_requested_group(self):
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@demo", "--group", "work"])
        self.assertEqual(rc, 0, err)
        sk = self.hub.by_name("demo")
        self.assertEqual(sk["groupIds"], [self.work["id"]])
        self.assertTrue(sk["enabled"])
        self.assertFalse(sk["global"])
        self.assertIn("import https://skills.sh/acme/tools/demo", self.hub.calls)

    def test_add_defaults_to_global_primary_group(self):
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@other"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.hub.by_name("other")["groupIds"], [self.common["id"]])

    def test_add_refuses_existing_skill_without_calling_import(self):
        self.hub.put_skill("demo", self.skill_files("demo"), groups=[self.common["id"]])
        self.hub.calls.clear()
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@demo"])
        self.assertEqual(rc, 1)
        self.assertIn("already exists", err)
        self.assertFalse(any(c.startswith("import ") for c in self.hub.calls))

    def test_add_refuses_name_mismatch_and_rolls_back(self):
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@mismatch"])
        self.assertEqual(rc, 1)
        self.assertIn("expected", err)
        self.assertIsNone(self.hub.by_name("wrong"))

    def test_add_refuses_binary_files_and_rolls_back_unless_allowed(self):
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@fonts"])
        self.assertEqual(rc, 1)
        self.assertIn("binary files", err)
        self.assertIsNone(self.hub.by_name("fonts"))
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@fonts", "--allow-binary"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.hub.by_name("fonts")["groupIds"], [self.common["id"]])

    def test_add_unknown_group_or_url_fails(self):
        rc, _, err = self.run_cli(["skill", "add", "acme/tools@demo", "--group", "nope"])
        self.assertEqual(rc, 1)
        self.assertIn("does not exist", err)
        rc, _, err = self.run_cli(["skill", "add", "acme/unknown@demo"])
        self.assertEqual(rc, 1)
        self.assertIn("no fake import source", err)


if __name__ == "__main__":
    unittest.main()
