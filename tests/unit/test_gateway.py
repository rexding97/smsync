import http.client
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from smsync.gateway import Gateway, HttpGateway, expand_vars, serve_stdio
from smsync.mcpconfig import McpConfig

FAKE = str(Path(__file__).resolve().parent / "fake_mcp_server.py")


def call(gw, group, method, params=None, mid=1):
    return gw.handle(group, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


class GatewayBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"SMSYNC_DATA_DIR": str(self.root / "data"), "FAKE_SUFFIX": "!"})
        self.env.start()
        self.path = self.root / "mcp.json"
        mc = McpConfig(self.path)
        mc.add_server("fake", {"command": sys.executable, "args": [FAKE], "env": {"FAKE_SUFFIX": "${FAKE_SUFFIX}"}})
        mc.add_server("fake-two", {"command": sys.executable, "args": [FAKE]})
        mc.ensure_group("common")
        mc.ensure_group("small")
        mc.bind("common", "fake")
        mc.bind("common", "fake-two")
        mc.bind("small", "fake")
        mc.group("small")["servers"][0]["tools"] = ["echo"]
        mc.save()
        self.err = StringIO()
        self._r = redirect_stderr(self.err)
        self._o = redirect_stdout(StringIO())
        self._r.__enter__()
        self._o.__enter__()
        self.gw = Gateway(self.path)

    def tearDown(self):
        self.gw.close()
        self._o.__exit__(None, None, None)
        self._r.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()


class GatewayCoreTests(GatewayBase):
    def test_initialize_and_prefixed_tools(self):
        r = call(self.gw, "common", "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        names = [t["name"] for t in call(self.gw, "common", "tools/list")["result"]["tools"]]
        self.assertIn("fake-echo", names)
        self.assertIn("fake-two-echo", names)
        self.assertEqual(len(names), 6)

    def test_routing_uses_the_longest_server_name_and_env_vars_expand(self):
        r = call(self.gw, "common", "tools/call", {"name": "fake-two-add", "arguments": {"a": 2, "b": 3}})
        self.assertEqual(r["result"]["content"][0]["text"], "5")
        r = call(self.gw, "common", "tools/call", {"name": "fake-echo", "arguments": {"text": "hi"}})
        self.assertEqual(r["result"]["content"][0]["text"], "hi!")

    def test_group_whitelist(self):
        names = [t["name"] for t in call(self.gw, "small", "tools/list")["result"]["tools"]]
        self.assertEqual(names, ["fake-echo"])
        r = call(self.gw, "small", "tools/call", {"name": "fake-add", "arguments": {"a": 1, "b": 1}})
        self.assertTrue(r["result"]["isError"])

    def test_unknown_tool_group_and_method(self):
        self.assertEqual(call(self.gw, "common", "tools/call", {"name": "nope-x"})["error"]["code"], -32602)
        self.assertEqual(call(self.gw, "nogroup", "tools/list")["error"]["code"], -32602)
        self.assertEqual(call(self.gw, "common", "sampling/createMessage")["error"]["code"], -32601)
        self.assertIsNone(self.gw.handle("common", {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_crashed_server_is_restarted_after_backoff(self):
        r = call(self.gw, "common", "tools/call", {"name": "fake-crash"})
        self.assertTrue(r["result"]["isError"])
        up = self.gw.upstreams["fake"]
        up.retry_at = 0  # skip the backoff wait
        r = call(self.gw, "common", "tools/call", {"name": "fake-echo", "arguments": {"text": "back"}})
        self.assertEqual(r["result"]["content"][0]["text"], "back!")

    def test_reload_picks_up_new_servers(self):
        mc = McpConfig(self.path)
        mc.add_server("third", {"command": sys.executable, "args": [FAKE]})
        mc.bind("small", "third")
        mc.save()
        os.utime(self.path, (1, 1))  # make sure the mtime differs
        self.gw.reload()
        names = [t["name"] for t in call(self.gw, "small", "tools/list")["result"]["tools"]]
        self.assertIn("third-add", names)

    def test_stdio_front_end(self):
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        out = BytesIO()
        serve_stdio(self.gw, "small", BytesIO(b"\n".join(json.dumps(x).encode() for x in lines) + b"\n"), out)
        resps = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in resps], [1, 2])
        self.assertEqual([t["name"] for t in resps[1]["result"]["tools"]], ["fake-echo"])

    def test_expand_vars(self):
        self.assertEqual(expand_vars({"a": ["${X}-${MISSING}"]}, {"X": "1"}), {"a": ["1-"]})


class HttpGatewayTests(GatewayBase):
    def setUp(self):
        super().setUp()
        self.http = HttpGateway(self.gw, 0)
        self.port = self.http.httpd.server_address[1]
        self.http.thread.start()

    def tearDown(self):
        self.http.httpd.shutdown()
        self.http.httpd.server_close()
        super().tearDown()

    def post(self, path, body, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        h.update(headers or {})
        c.request("POST", path, json.dumps(body), h)
        r = c.getresponse()
        data = r.read()
        return r.status, (json.loads(data) if data and r.getheader("Content-Type") == "application/json" else data), r

    def test_http_round_trip(self):
        st, body, r = self.post("/mcp/common", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(st, 200)
        self.assertTrue(r.getheader("Mcp-Session-Id"))
        st, body, _ = self.post("/mcp/common", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(st, 202)
        st, body, _ = self.post(
            "/mcp/common",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "fake-echo", "arguments": {"text": "x"}},
            },
        )
        self.assertEqual(body["result"]["content"][0]["text"], "x!")
        st, body, _ = self.post("/mcp/nope", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual(st, 404)

    def test_dns_rebinding_and_origin_are_refused(self):
        st, _, _ = self.post("/mcp/common", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Host": "evil.example:80"})
        self.assertEqual(st, 403)
        st, _, _ = self.post(
            "/mcp/common", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Origin": "https://evil.example"}
        )
        self.assertEqual(st, 403)
        st, _, _ = self.post(
            "/mcp/common", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Origin": "http://localhost:3000"}
        )
        self.assertEqual(st, 200)

    def test_token(self):
        self.http.set_token("s3cret")
        st, _, _ = self.post("/mcp/common", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(st, 401)
        st, _, _ = self.post(
            "/mcp/common", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Authorization": "Bearer s3cret"}
        )
        self.assertEqual(st, 200)

    def test_http_upstream_and_hybrid_pass_through(self):
        # a second gateway that treats this one as its "hub": tools pass through unprefixed
        other = self.root / "other.json"
        mc = McpConfig(other)
        mc.ensure_group("common")
        mc.add_server("web", {"type": "streamable-http", "url": f"http://127.0.0.1:{self.port}/mcp/small"})
        mc.bind("common", "web")
        mc.save()
        gw2 = Gateway(other, hub=(f"http://127.0.0.1:{self.port}", "unused"))
        try:
            names = sorted(t["name"] for t in call(gw2, "common", "tools/list")["result"]["tools"])
            self.assertIn("web-fake-echo", names)  # a local http server: prefixed
            self.assertIn("fake-two-add", names)  # the hub group's tools: as they are
            r = call(gw2, "common", "tools/call", {"name": "web-fake-echo", "arguments": {"text": "a"}})
            self.assertEqual(r["result"]["content"][0]["text"], "a!")
            r = call(gw2, "common", "tools/call", {"name": "fake-two-add", "arguments": {"a": 1, "b": 2}})
            self.assertEqual(r["result"]["content"][0]["text"], "3")
        finally:
            gw2.close()


class McpImportTests(unittest.TestCase):
    def test_to_hub_converts_agent_formats(self):
        from smsync.mcpimport import to_hub

        self.assertEqual(
            to_hub({"type": "local", "command": ["npx", "-y", "pkg"], "environment": {"K": "{env:K}"}}),
            {"command": "npx", "args": ["-y", "pkg"], "env": {"K": "${K}"}},
        )
        self.assertEqual(
            to_hub({"url": "https://x/mcp", "bearerTokenEnvVar": "TOK"}),
            {"type": "streamable-http", "url": "https://x/mcp", "headers": {"Authorization": "Bearer ${TOK}"}},
        )
        self.assertEqual(
            to_hub({"httpUrl": "https://x/mcp", "headers": {"Authorization": "Bearer ${env:T}"}})["headers"],
            {"Authorization": "Bearer ${T}"},
        )
        self.assertEqual(to_hub({"type": "sse", "url": "https://x/sse"})["type"], "sse")
        self.assertEqual(to_hub({"command": "x", "disabled": True})["enabled"], False)
        self.assertIsNone(to_hub({"foo": 1}))


if __name__ == "__main__":
    unittest.main()
