import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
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
    def test_group_aliases_and_preserved_tool_names_apply_to_lists_and_calls(self):
        mc = McpConfig(self.path)
        mc.group("common")["servers"] = [
            {"name": "fake", "alias": "fast", "tools": ["echo"]},
            {"name": "fake-two", "preserveToolNames": True, "tools": ["add"]},
        ]
        mc.save()
        self.gw.reload(force=True)
        tools, errors = self.gw.list_tools("common")
        self.assertEqual(errors, [])
        self.assertEqual([t["name"] for t in tools], ["fast-echo", "add"])
        self.assertEqual(self.gw.call_tool("common", "fast-echo", {"text": "x"})["content"][0]["text"], "x!")
        self.assertEqual(self.gw.call_tool("common", "add", {"a": 4, "b": 3})["content"][0]["text"], "7")
        self.assertEqual([t["name"] for t in self.gw.list_tools("small")[0]], ["fake-echo"])

    def test_http_session_cleanup_waits_for_active_request(self):
        from smsync.gateway import HttpUpstream

        upstream = HttpUpstream("test", {"url": "https://example.invalid"})
        upstream.protocol = "2025-06-18"
        upstream.session = "temporary"
        started, release = threading.Event(), threading.Event()

        def paused(*args):
            started.set()
            release.wait(2)
            return {"result": {"ok": True}}

        with (
            mock.patch.object(upstream, "_post", side_effect=paused),
            mock.patch("urllib.request.urlopen") as close,
            ThreadPoolExecutor(1) as pool,
        ):
            pending = pool.submit(upstream.call_tool, "echo", {})
            try:
                self.assertTrue(started.wait(1))
                upstream.close()
                close.assert_not_called()
            finally:
                release.set()
            self.assertTrue(pending.result(timeout=2)["ok"])
            close.assert_called_once()

    def test_repeated_start_stop_joins_both_threads(self):
        for _ in range(4):
            http = HttpGateway(Gateway(self.path), 0)
            http.start()
            http.stop()
            self.assertFalse(http.thread.is_alive())
            self.assertFalse(http.reaper.is_alive())

    def test_reaper_preserves_active_call(self):
        self.gw.list_tools("small")
        up = self.gw.upstreams["fake"]
        entered, release = threading.Event(), threading.Event()
        send = up._send

        def paused(*args):
            entered.set()
            release.wait(3)
            return send(*args)

        with mock.patch.object(up, "_send", side_effect=paused), ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.gw.call_tool, "small", "fake-echo", {"text": "long"})
            try:
                self.assertTrue(entered.wait(2))
                self.gw.idle = 0
                self.gw.reap()
                self.assertTrue(up._alive())
            finally:
                release.set()
            self.assertEqual(result.result(2)["content"][0]["text"], "long!")
        self.gw.reap()
        self.assertFalse(up._alive())

    def test_duplicate_tool_routes_rejected_even_before_first_list(self):
        a, b = self.gw.upstreams.values()
        a.tools_cache = [{"name": "two-echo"}, {"name": "echo"}]
        b.tools_cache = [{"name": "echo"}]
        r = call(self.gw, "common", "tools/call", {"name": "fake-two-echo"})
        self.assertTrue(r["result"].get("isError"))
        tools, errors = self.gw.list_tools("common")
        self.assertEqual([t["name"] for t in tools], ["fake-echo"])
        self.assertIn("fake-two-echo", str(errors))
        b.tools_cache = []
        with mock.patch.object(a, "call_tool", return_value={}) as invoke:
            self.gw.call_tool("common", "fake-two-echo", {})
            invoke.assert_called_once_with("two-echo", {}, None)

    def test_offline_member_does_not_resolve_known_collision(self):
        from smsync.gateway import UpstreamError

        a, b = self.gw.upstreams.values()
        a.tools_cache = [{"name": "two-echo"}, {"name": "healthy"}]
        b.tools_cache = [{"name": "echo"}]
        self.assertIn("ambiguous", str(self.gw.list_tools("common")[1]))
        b.tools_cache = None
        with (
            mock.patch.object(b, "list_tools", side_effect=UpstreamError("offline")),
            mock.patch.object(a, "call_tool", return_value={}) as invoke,
        ):
            tools, errors = self.gw.list_tools("common")
            self.assertEqual([t["name"] for t in tools], ["fake-healthy"])
            self.assertIn("fake-two-echo", str(errors))
            with self.assertRaisesRegex(UpstreamError, "ambiguous"):
                self.gw.call_tool("common", "fake-two-echo", {})
            invoke.assert_not_called()
            self.gw.call_tool("common", "fake-healthy", {})
            invoke.assert_called_once()
        b.tools_cache = []
        self.assertIn("fake-two-echo", [t["name"] for t in self.gw.list_tools("common")[0]])

    def test_hybrid_timeout_keeps_known_collision_and_respects_allowlist(self):
        from smsync.gateway import UpstreamError

        self.gw.set_hub(("https://example.invalid", "test"))
        a, b = self.gw.upstreams.values()
        a.tools_cache = [{"name": "echo"}, {"name": "ok"}]
        b.tools_cache = []
        remote, _ = self.gw._members("common")[-1]
        remote.tools_cache = [{"name": "fake-echo"}]
        self.assertIn("ambiguous", str(self.gw.list_tools("common")[1]))
        remote.tools_cache = None
        self.gw.discovery_timeout = 0.02
        release = threading.Event()
        with (
            mock.patch.object(remote, "list_tools", side_effect=lambda: release.wait(2) and []),
            mock.patch.object(a, "call_tool") as invoke,
        ):
            try:
                tools, errors = self.gw.list_tools("common")
                self.assertIn("timed out", str(errors))
                self.assertEqual([t["name"] for t in tools], ["fake-ok"])
                with self.assertRaisesRegex(UpstreamError, "ambiguous"):
                    self.gw.call_tool("common", "fake-echo", {})
                invoke.assert_not_called()
                self.gw.groups["common"]["servers"][0]["tools"] = ["ok"]
                self.assertNotIn("ambiguous", str(self.gw.list_tools("common")[1]))
            finally:
                release.set()

    def test_slow_discovery_is_shared_and_other_server_remains_available(self):
        self.gw.discovery_timeout = 0.2
        slow, fast = self.gw.upstreams.values()
        release = threading.Event()

        def blocked():
            release.wait(2)
            return [{"name": "delayed"}]

        with (
            mock.patch.object(slow, "list_tools", side_effect=blocked) as fetch,
            mock.patch.object(fast, "list_tools", return_value=[{"name": "ready"}]),
            ThreadPoolExecutor(4) as pool,
        ):
            try:
                jobs = [pool.submit(self.gw.list_tools, "common") for _ in range(4)]
                for job in jobs:
                    tools, failed = job.result(timeout=1)
                    self.assertEqual([t["name"] for t in tools], ["fake-two-ready"])
                    self.assertTrue(failed)
                self.assertEqual(fetch.call_count, 1)
            finally:
                release.set()

    def test_parallel_calls_across_reload_cycles(self):
        with ThreadPoolExecutor(6) as pool:
            for _ in range(10):
                self.gw.reload(force=True)
                jobs = [pool.submit(self.gw.call_tool, "common", "fake-echo", {"text": str(i)}) for i in range(12)]
                for i, job in enumerate(jobs):
                    self.assertEqual(job.result(3)["content"][0]["text"], str(i) + "!")
        self.assertEqual(self.gw.stats()["calls"], 120)
        self.assertEqual(self.gw.stats()["active"], 0)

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

    def test_stdio_drains_calls_on_eof(self):
        req = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "fake-echo"}}
        data = b"".join(json.dumps(dict(req, id=i)).encode() + b"\n" for i in range(32))
        out = BytesIO()
        serve_stdio(self.gw, "small", BytesIO(data), out)
        rows = [json.loads(raw) for raw in out.getvalue().splitlines()]
        self.assertEqual(sorted(row["id"] for row in rows), list(range(32)))
        self.assertFalse(any(row.get("result", {}).get("isError") for row in rows))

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
    def test_hub_route_applies_only_to_the_current_http_tool_call(self):
        self.gw.set_hub(("https://example.invalid", "test"))
        sent = []

        def send(req, timeout):
            msg = json.loads(req.data)
            method = msg["method"]
            sent.append((method, req.get_header("X-mcp-route"), req.get_header("X-unrelated")))
            result = {"tools": [{"name": "find"}]} if method == "tools/list" else {}
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.headers = {"Content-Type": "application/json"}
            response.read.return_value = json.dumps({"id": msg.get("id"), "result": result}).encode()
            return response

        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "find"}}
        with mock.patch("urllib.request.urlopen", side_effect=send):
            for route in ("eu", "asia", None):
                headers = {"X-MCP-Route": route, "X-Unrelated": "omit"} if route else {}
                status, body, _ = self.post("/mcp/remote", msg, headers)
                self.assertEqual((status, body.get("result")), (200, {}))
            self.assertEqual(self.post("/mcp/remote", msg, {"X-MCP-Route": "a,b"})[0], 400)
        self.assertEqual([r for m, r, _ in sent if m == "tools/call"], ["eu", "asia", None])
        self.assertTrue(all(r is None for m, r, _ in sent if m != "tools/call"))
        self.assertTrue(all(other is None for _, _, other in sent))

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

    def test_health_counters_and_hybrid_collision(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", "/healthz")
            body = conn.getresponse().read().decode()
        finally:
            conn.close()
        self.assertIn("active=0", body)
        self.assertNotIn("common", body)
        hybrid = Gateway(self.path, hub=(f"http://127.0.0.1:{self.port}", "unused"))
        try:
            tools, failed = hybrid.list_tools("small")
            self.assertEqual(tools, [])
            self.assertIn("fake-echo", str(failed))
            self.assertTrue(call(hybrid, "small", "tools/call", {"name": "fake-echo"})["result"]["isError"])
        finally:
            hybrid.close()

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
