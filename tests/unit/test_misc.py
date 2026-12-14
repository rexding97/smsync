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
        self.assertEqual(t.claude_links, self.root.resolve() / ".claude" / "skills")
        self.assertTrue(t.claude_links_relative)
        self.assertTrue(t.key.startswith("project-"))
        self.assertEqual(pc.clients, {"claude": True, "kimi": True, "opencode": True})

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
    def test_version_and_help(self):
        with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as cm:
            main(["--version"])
        self.assertEqual(cm.exception.code, 0)

    def test_errors_are_friendly(self):
        with redirect_stdout(StringIO()), mock.patch("sys.stderr", new=StringIO()) as err:
            rc = main(["status"])
        self.assertEqual(rc, 1)
        self.assertIn("smsync: error:", err.getvalue())

    def test_skill_install_uses_bundled_skill(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["skill", "install", "--dir", str(self.root / "sk")]), 0)
        text = (self.root / "sk" / "smsync" / "SKILL.md").read_text()
        self.assertEqual(frontmatter_name(text), "smsync")


if __name__ == "__main__":
    unittest.main()
