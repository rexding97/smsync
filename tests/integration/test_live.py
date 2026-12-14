"""Live test against a real MCPHub. Skipped unless SMSYNC_IT_HUB is set.

    SMSYNC_IT_HUB=https://hub.example  SMSYNC_IT_API_KEY=...            python -m unittest tests.integration.test_live
    SMSYNC_IT_HUB=https://hub.example  SMSYNC_IT_USERNAME=.. SMSYNC_IT_PASSWORD=..  python -m unittest ...

Everything it creates is named `zz-test-*` and removed at the end, also on failure.
"""

import json
import os
import ssl
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from smsync import clients
from smsync.config import DEFAULT_EXCLUDE_FILES, View
from smsync.hub import Credentials, Hub, file_digests
from smsync.sync import Syncer

HUB = os.environ.get("SMSYNC_IT_HUB")


def _mcp_status(url: str, token: str) -> tuple[int, list[str]]:
    """initialize + tools/list against an MCP endpoint; returns (status, tool names)."""
    ctx = ssl.create_default_context()
    hdr = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }

    def post(body, sid=None):
        h = dict(hdr, **({"Mcp-Session-Id": sid} if sid else {}))
        r = urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), h), context=ctx, timeout=30)
        text = r.read().decode()
        data = next((json.loads(ln[5:]) for ln in text.splitlines() if ln.startswith("data:")), None)
        return r.headers.get("Mcp-Session-Id") or sid, data if data is not None else (
            json.loads(text) if text else None
        )

    try:
        sid, _ = post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "smsync-it", "version": "0"},
                },
            }
        )
        post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        _, tl = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, sid)
        return 200, [t["name"] for t in tl["result"]["tools"]]
    except urllib.error.HTTPError as e:
        return e.code, []


@unittest.skipUnless(HUB, "set SMSYNC_IT_HUB (+ SMSYNC_IT_API_KEY or SMSYNC_IT_USERNAME/PASSWORD)")
class LiveHubTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub(
            HUB,
            Credentials(
                api_key=os.environ.get("SMSYNC_IT_API_KEY"),
                username=os.environ.get("SMSYNC_IT_USERNAME"),
                password=os.environ.get("SMSYNC_IT_PASSWORD"),
            ),
        )
        cls.tag = "zz-test-" + uuid.uuid4().hex[:6]
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.g1 = cls.hub.create_group(cls.tag + "-g1", "smsync integration test", "tools", "it instructions v0")
        cls.g2 = cls.hub.create_group(cls.tag + "-g2", "smsync integration test", "tools")
        cls.keys = []

    @classmethod
    def tearDownClass(cls):
        for s in cls.hub.list_skills():
            if s["name"].startswith(cls.tag):
                cls.hub.delete_skill(s["id"])
        for k in cls.keys:
            cls.hub.delete_key(k)
        for g in (cls.g1, cls.g2):
            cls.hub.delete_group(g["id"])
        leftovers = [s["name"] for s in cls.hub.list_skills() if s["name"].startswith("zz-test-")]
        leftovers += [g["name"] for g in cls.hub.list_groups() if g["name"].startswith("zz-test-")]
        cls.tmp.cleanup()
        assert not leftovers, leftovers

    def machine(self, name, *views):
        """views: (kind, groups) with kind 'personal' (link view) or 'project' (copy view)."""
        r = self.root / name
        vs = []
        for kind, groups in views:
            if kind == "personal":
                vs.append(View("global", r / "skills", [g["name"] for g in groups], claude_links=r / "claude"))
            else:
                pr = r / "proj"
                vs.append(
                    View(
                        str(pr),
                        pr / ".agents" / "skills",
                        [g["name"] for g in groups],
                        materialize="copy",
                        project_root=pr,
                    )
                )
        return Syncer(
            self.hub, vs, r / "store", list(DEFAULT_EXCLUDE_FILES), max_delete=5, debounce=False, state_root=r / "state"
        )

    def cycle(self, s):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return [(a.kind, a.name) for a in s.cycle()]

    def write(self, view, name, body, extra=None):
        d = view.dir / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: smsync IT\n---\n{body}\n")
        for rel, data in (extra or {}).items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_bytes(data)

    def skill(self, n):
        return next((s for s in self.hub.list_skills() if s["name"] == n), None)

    def test_full_flow(self):
        n = self.tag + "-alpha"
        a = self.machine("a", ("personal", [self.g1]))
        b = self.machine("b", ("personal", [self.g1]))
        av, bv = a.views[0].v, b.views[0].v

        # new skill in a's personal view -> store -> hub, published to g1 -> b downloads
        self.write(av, n, "v1", {"scripts/run.sh": b"#!/bin/sh\necho ok\n"})
        self.assertEqual(self.cycle(a), [("upload-new", n)])
        self.assertTrue((av.dir / n).is_symlink())
        s = self.skill(n)
        self.assertEqual(s["groupIds"], [self.g1["id"]])
        self.assertTrue(s["enabled"])
        self.assertEqual(self.cycle(b), [("download", n)])
        self.assertTrue(os.access(bv.dir / n / "scripts/run.sh", os.X_OK))
        self.assertEqual((self.cycle(a), self.cycle(b)), ([], []))

        # edit through b's link, a downloads
        self.write(bv, n, "v2")
        self.assertEqual(self.cycle(b), [("upload", n)])
        self.assertEqual(self.cycle(a), [("download", n)])
        self.assertIn("v2", (av.dir / n / "SKILL.md").read_text())

        # project on machine p: primary g2 + shared g1 -> the g1 skill appears as a real copy
        p = self.machine("p", ("project", [self.g2, self.g1]))
        pv = p.views[0].v
        self.assertEqual(self.cycle(p), [("download", n)])
        self.assertFalse((pv.dir / n).is_symlink())
        # deleting a shared skill in the project restores it, the hub is untouched
        import shutil

        shutil.rmtree(pv.dir / n)
        self.cycle(p)
        self.assertTrue((pv.dir / n / "SKILL.md").is_file())
        self.assertEqual(self.skill(n)["groupIds"], [self.g1["id"]])
        # a new project skill goes to g2 only
        m = self.tag + "-proj"
        self.write(pv, m, "p1")
        self.assertIn(("upload-new", m), self.cycle(p))
        self.assertEqual(self.skill(m)["groupIds"], [self.g2["id"]])
        self.assertFalse((av.dir / m).exists())

        # binary file: upload works, download is skipped but never deleted on the hub
        self.write(av, n, "v3", {"blob.bin": bytes(range(256))})
        self.assertEqual(self.cycle(a), [("upload", n)])
        self.assertEqual(self.cycle(b), [("download", n)])
        self.assertFalse((bv.dir / n / "blob.bin").exists())
        self.assertEqual(self.cycle(b), [])
        self.assertIn("blob.bin", file_digests(self.skill(n)))

        # instructions
        f = self.root / "instructions.md"
        f.write_text("call mcphub_list_skills first")
        av.instructions_file = f
        self.cycle(a)
        g = next(g for g in self.hub.list_groups() if g["id"] == self.g1["id"])
        self.assertEqual(g.get("instructions"), "call mcphub_list_skills first")

        # group-scoped MCP key: sees the group's skill tools, nothing else
        k = self.hub.create_key(self.tag + "-mcp", "groups", [self.g1["id"]])
        self.keys.append(k["id"])
        st, tools = _mcp_status(f"{HUB}/mcp/{self.g1['name']}", k["token"])
        self.assertEqual(st, 200)
        self.assertIn("mcphub_list_skills", tools)
        self.assertEqual(_mcp_status(f"{HUB}/mcp/{self.g2['name']}", k["token"])[0], 401)
        self.hub.update_key(
            next(x for x in self.hub.list_keys() if x["id"] == k["id"]), allowedGroups=[self.g1["id"], self.g2["id"]]
        )
        self.assertEqual(_mcp_status(f"{HUB}/mcp/{self.g2['name']}", k["token"])[0], 200)
        self.assertEqual(clients.group_url(HUB, self.g1["name"]), f"{HUB.rstrip('/')}/mcp/{self.g1['name']}")

        # delete in a's view -> deleted on the hub (no other group) -> gone on b and in the project
        os.unlink(av.dir / n)
        self.assertEqual(self.cycle(a), [("unpublish", n)])
        self.assertIsNone(self.skill(n))
        self.assertIn(("delete-store", n), self.cycle(b))
        self.assertFalse(os.path.lexists(bv.dir / n))
        acts = self.cycle(p)
        self.assertIn(("delete-store", n), acts)
        self.assertFalse((pv.dir / n).exists())


if __name__ == "__main__":
    unittest.main()
