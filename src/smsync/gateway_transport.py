"""Loopback HTTP server and line-oriented stdio transport for the local gateway."""

from __future__ import annotations

import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

from . import __version__
from .upstreams import hub_route
from .util import SmsyncError, log, warn

if TYPE_CHECKING:
    from .gateway import Gateway


def _err(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


# ====================================================================== HTTP front end
_GROUP_PATH = re.compile(r"^/mcp/([^/?#]+)/?(?:\?.*)?$")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


class _Handler(BaseHTTPRequestHandler):
    server_version = f"smsync/{__version__}"
    gateway: Gateway
    token: str | None = None
    port: int = 0

    def log_message(self, fmt, *args):  # quiet: the daemon log is for sync events
        pass

    def _send(self, code: int, body: Any = None, headers: dict | None = None) -> None:
        data = (
            b""
            if body is None
            else (json.dumps(body, ensure_ascii=False).encode() if not isinstance(body, bytes) else body)
        )
        try:
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            if body is not None:
                self.send_header("Content-Type", "application/json" if not isinstance(body, bytes) else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):  # the client went away; nothing to answer
            self.close_connection = True

    def _allowed(self, token: bool = True) -> bool:
        host = (self.headers.get("Host") or "").lower()
        hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        if hostname not in LOOPBACK_HOSTS:
            self._send(403, b"forbidden host\n")
            return False
        origin = self.headers.get("Origin")
        if origin and not re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", origin):
            self._send(403, b"forbidden origin\n")
            return False
        if self.token and token and self.headers.get("Authorization", "") != f"Bearer {self.token}":
            self._send(401, b"unauthorized\n", {"WWW-Authenticate": "Bearer"})
            return False
        return True

    def do_GET(self):
        if self.path.rstrip("/") == "/healthz":
            if not self._allowed(token=False):
                return
            stats = " ".join(f"{k}={v}" for k, v in self.gateway.stats().items())
            self._send(200, f"ok smsync {__version__} {stats}\n".encode())
            return
        if not self._allowed():
            return
        if _GROUP_PATH.match(self.path):
            self._send(405, None, {"Allow": "POST, DELETE"})  # no server-initiated stream offered
            return
        self._send(404, b"not found\n")

    def do_DELETE(self):
        if not self._allowed():
            return
        self._send(200 if _GROUP_PATH.match(self.path) else 404)

    def do_POST(self):
        if not self._allowed():
            return
        m = _GROUP_PATH.match(self.path)
        if not m:
            self._send(404, b"not found; use /mcp/<group>\n")
            return
        group = m.group(1)
        self.gateway.reload()
        if not self.gateway.has_group(group):
            self._send(404, {"error": f"no group {group!r}; groups: {self.gateway.group_names()}"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(n) or b"null")
        except (ValueError, OSError):
            self._send(400, _err(None, -32700, "parse error"))
            return
        routes = self.headers.get_all("X-MCP-Route") or []
        route = routes[0].strip() if routes else None
        if len(routes) > 1 or (route is not None and ("," in route or not re.fullmatch(r"[ -~]{1,256}", route))):
            self._send(400, {"error": "expected one non-empty X-MCP-Route value without commas"})
            return
        token = hub_route.set(route)
        try:
            resp = self.gateway.handle(group, msg)
        finally:
            hub_route.reset(token)
        headers = {}
        is_init = isinstance(msg, dict) and msg.get("method") == "initialize"
        if is_init:
            headers["Mcp-Session-Id"] = uuid.uuid4().hex
        if resp is None:
            self._send(202, None, headers)
        else:
            self._send(200, resp, headers)


class HttpGateway:
    """The gateway's HTTP server, run in background threads by the daemon."""

    def __init__(self, gateway: Gateway, port: int, token: str | None = None):
        self.gateway = gateway
        self.port = port
        handler = type("Handler", (_Handler,), {"gateway": gateway, "token": token, "port": port})
        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
        except OSError as e:
            raise SmsyncError(
                f"gateway: cannot listen on 127.0.0.1:{port} ({e.strerror}); change `port` under [mcp] "
                "in the config and run `smsync clients write --user` again"
            ) from None
        self.httpd.daemon_threads = True
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.httpd.serve_forever, args=(0.1,), daemon=True, name="smsync-gateway")
        self.reaper = threading.Thread(target=self._reap, daemon=True, name="smsync-gateway-reaper")

    def start(self) -> None:
        self.thread.start()
        self.reaper.start()
        log(f"[gateway] serving http://127.0.0.1:{self.port}/mcp/<group> ({self.gateway.describe()})")

    def _reap(self) -> None:
        while not self.stopping.wait(30):
            try:
                self.gateway.reload()
                self.gateway.reap()
            except Exception as e:
                warn(f"[gateway] {e!r}")

    def set_token(self, token: str | None) -> None:
        self.httpd.RequestHandlerClass.token = token

    def stop(self) -> None:
        self.stopping.set()
        if self.thread.is_alive():
            self.httpd.shutdown()
            self.thread.join()
        if self.reaper.is_alive():
            self.reaper.join()
        self.httpd.server_close()
        self.gateway.close()


# ====================================================================== stdio front end
def serve_stdio(gateway: Gateway, group: str, stdin=None, stdout=None) -> None:
    """`smsync mcp serve GROUP`: newline-delimited JSON-RPC on stdin/stdout."""
    import sys

    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    out_lock = threading.Lock()

    def reply(resp: Any) -> None:
        if resp is None:
            return
        with out_lock:
            stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
            stdout.flush()

    def work(msg: Any) -> None:
        reply(gateway.handle(group, msg))

    calls = ThreadPoolExecutor(max_workers=8, thread_name_prefix="smsync-call")
    try:
        for raw in stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                reply(_err(None, -32700, "parse error"))
                continue
            gateway.reload()
            # tool calls may take long: answer them in parallel, like a server would
            if isinstance(msg, dict) and msg.get("method") == "tools/call":
                calls.submit(work, msg)
            else:
                work(msg)
    finally:
        calls.shutdown(wait=True)
        gateway.close()
