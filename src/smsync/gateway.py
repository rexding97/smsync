"""The local MCP gateway: every group's MCP servers behind one endpoint, stdlib only.

    agents ──> http://127.0.0.1:<port>/mcp/<group>   (the service; same path as on MCPHub)
           or  smsync mcp serve <group>                (stdio, for agents/setups without the service)

A group endpoint aggregates the *tools* of the group's servers (``mcp.json``). Tools are named
``<server>-<tool>`` like MCPHub does, so connecting a hub later does not rename anything an agent
has permission rules for. Calls are routed by the longest server name that prefixes the tool name.

Upstreams:

* stdio: started on first use, kept running and shared by every group and client, restarted with
  backoff when they die, stopped after ``idle_minutes`` without use;
* streamable HTTP: JSON or SSE responses, ``Mcp-Session-Id`` kept, re-initialized when the server
  forgets the session. (The old HTTP+SSE transport is not supported.)
* hybrid mode (a hub is configured and ``gateway = true``): the hub's ``/mcp/<group>`` is one more
  upstream whose tools are passed through unchanged, next to this machine's own servers.

Security: listens on 127.0.0.1 only; requests must carry a loopback ``Host`` and no foreign
``Origin`` (DNS rebinding); with ``local_token = true`` a bearer token is required as well.
Values in server configs may reference environment variables as ``${VAR}``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .mcpconfig import McpConfig, group_server_names, server_kind
from .util import SmsyncError, data_dir, log, warn

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST = PROTOCOL_VERSIONS[0]
CLIENT_INFO = {"name": "smsync-gateway", "version": __version__}
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class UpstreamError(Exception):
    pass


def expand_vars(v: Any, env: dict[str, str] | None = None) -> Any:
    env = os.environ if env is None else env
    if isinstance(v, str):
        return _VAR.sub(lambda m: env.get(m.group(1), ""), v)
    if isinstance(v, list):
        return [expand_vars(x, env) for x in v]
    if isinstance(v, dict):
        return {k: expand_vars(x, env) for k, x in v.items()}
    return v


def _rpc(method: str, params: dict | None, mid: Any = None) -> dict:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if mid is not None:
        msg["id"] = mid
    return msg


def _init_params() -> dict:
    return {"protocolVersion": LATEST, "capabilities": {}, "clientInfo": CLIENT_INFO}


# ====================================================================== upstreams
class Upstream:
    """One MCP server the gateway talks to."""

    prefix = True  # tools are exposed as "<name>-<tool>"

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self.lock = threading.Lock()
        self.tools_cache: list[dict] | None = None
        self.last_used = time.time()
        self.error: str | None = None

    def request(self, method: str, params: dict | None, timeout: float) -> dict:
        raise NotImplementedError

    def list_tools(self) -> list[dict]:
        if self.tools_cache is not None:
            return self.tools_cache
        tools: list[dict] = []
        cursor = None
        for _ in range(50):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {}, 60)
            tools += [t for t in res.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = res.get("nextCursor")
            if not cursor:
                break
        self.tools_cache = tools
        return tools

    def call_tool(self, tool: str, arguments: dict, meta: dict | None = None) -> dict:
        params: dict[str, Any] = {"name": tool, "arguments": arguments or {}}
        if meta:
            params["_meta"] = meta
        return self.request("tools/call", params, float(self.cfg.get("timeout") or 600))

    def close(self) -> None:
        pass

    def idle(self, seconds: float) -> bool:
        return time.time() - self.last_used > seconds


class StdioUpstream(Upstream):
    def __init__(self, name: str, cfg: dict, log_dir: Path):
        super().__init__(name, cfg)
        self.proc: subprocess.Popen | None = None
        self.pending: dict[int, dict] = {}
        self.events: dict[int, threading.Event] = {}
        self.next_id = 1
        self.write_lock = threading.Lock()
        self.fail_count = 0
        self.retry_at = 0.0
        self.log_path = log_dir / f"mcp-{name}.log"
        self.server_caps: dict = {}

    # ------------------------------------------------------------------ process
    def _start(self) -> None:
        if time.time() < self.retry_at:
            raise UpstreamError(f"{self.name}: restarting after a crash, retry in {int(self.retry_at - time.time())}s")
        c = expand_vars(self.cfg)
        cmd = [str(c["command"])] + [str(a) for a in c.get("args") or []]
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (c.get("env") or {}).items()})
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self.log_path.exists() and self.log_path.stat().st_size > 2_000_000:
            self.log_path.replace(self.log_path.with_suffix(".log.1"))
        errf = open(self.log_path, "ab")  # noqa: SIM115 - owned by the child process
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errf,
                env=env,
                cwd=c.get("cwd") or None,
                start_new_session=True,
            )
        except OSError as e:
            self._failed(f"cannot start {cmd[0]!r}: {e}")
            raise UpstreamError(self.error) from None
        finally:
            errf.close()
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True, name=f"mcp-{self.name}").start()
        try:
            res = self._send("initialize", _init_params(), 60)
        except UpstreamError as e:
            self._kill()
            self._failed(str(e))
            raise
        self.server_caps = res.get("capabilities") or {}
        self._notify("notifications/initialized")
        self.fail_count = 0
        self.error = None
        log(f"[gateway] started {self.name} (pid {self.proc.pid})")

    def _failed(self, why: str) -> None:
        self.fail_count += 1
        self.retry_at = time.time() + min(60, 2 ** min(self.fail_count, 6))
        self.error = why
        warn(f"[gateway] {self.name}: {why}")

    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _kill(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
        except Exception:
            pass
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    def _reader(self, proc: subprocess.Popen) -> None:
        for raw in proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if not isinstance(m, dict):
                    continue
                if "method" in m:
                    self._server_message(m)
                elif "id" in m and m["id"] in self.events:
                    self.pending[m["id"]] = m
                    self.events[m["id"]].set()
        # the process is gone: wake every waiter
        for mid, ev in list(self.events.items()):
            self.pending.setdefault(mid, {"error": {"code": -32000, "message": f"{self.name} exited"}})
            ev.set()

    def _server_message(self, m: dict) -> None:
        method = m.get("method")
        if method == "notifications/tools/list_changed":
            self.tools_cache = None
        elif "id" in m:  # a request from the server (ping, roots/list, sampling ...)
            if method == "ping":
                self._write({"jsonrpc": "2.0", "id": m["id"], "result": {}})
            elif method == "roots/list":
                self._write({"jsonrpc": "2.0", "id": m["id"], "result": {"roots": []}})
            else:
                err = {"code": -32601, "message": f"{method} is not supported by the smsync gateway"}
                self._write({"jsonrpc": "2.0", "id": m["id"], "error": err})

    def _write(self, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode()
        with self.write_lock:
            if not self._alive():
                raise UpstreamError(f"{self.name} is not running")
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise UpstreamError(f"{self.name}: {e}") from None

    def _notify(self, method: str, params: dict | None = None) -> None:
        self._write(_rpc(method, params))

    def _send(self, method: str, params: dict | None, timeout: float) -> dict:
        with self.write_lock:
            mid = self.next_id
            self.next_id += 1
        ev = threading.Event()
        self.events[mid] = ev
        try:
            self._write(_rpc(method, params, mid))
            if not ev.wait(timeout):
                try:
                    self._notify("notifications/cancelled", {"requestId": mid, "reason": "timeout"})
                except UpstreamError:
                    pass
                raise UpstreamError(f"{self.name}: {method} timed out after {int(timeout)}s")
            resp = self.pending.pop(mid, {})
        finally:
            self.events.pop(mid, None)
            self.pending.pop(mid, None)
        if "error" in resp:
            e = resp["error"] or {}
            raise UpstreamError(f"{self.name}: {e.get('message') or e}")
        return resp.get("result") or {}

    def request(self, method: str, params: dict | None, timeout: float) -> dict:
        self.last_used = time.time()
        with self.lock:
            if not self._alive():
                if self.proc is not None:  # it ran fine before: restart now (failed starts back off)
                    warn(
                        f"[gateway] {self.name} exited with code {self.proc.returncode} "
                        f"(see {self.log_path}); restarting"
                    )
                    self.proc = None
                    self.tools_cache = None
                self._start()
        return self._send(method, params, timeout)

    def close(self) -> None:
        with self.lock:
            if self._alive():
                log(f"[gateway] stopping {self.name}")
            self._kill()
            self.tools_cache = None


class HttpUpstream(Upstream):
    """Streamable HTTP MCP server (JSON or SSE responses)."""

    def __init__(self, name: str, cfg: dict, prefix: bool = True):
        super().__init__(name, cfg)
        self.prefix = prefix
        self.session: str | None = None
        self.protocol: str | None = None
        self.next_id = 1

    def _headers(self) -> dict:
        c = expand_vars(self.cfg)
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"smsync/{__version__}",
        }
        h.update({str(k): str(v) for k, v in (c.get("headers") or {}).items()})
        if self.session:
            h["Mcp-Session-Id"] = self.session
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        return h

    def _post(self, msg: dict, timeout: float) -> dict | None:
        url = expand_vars(self.cfg["url"])
        req = urllib.request.Request(url, data=json.dumps(msg).encode(), headers=self._headers(), method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            body = " ".join(e.read()[:400].decode(errors="replace").split())[:120]
            if e.code == 404 and self.session:
                raise _SessionGone() from None
            raise UpstreamError(f"{self.name}: HTTP {e.code} {body}") from None
        except urllib.error.URLError as e:
            raise UpstreamError(f"{self.name}: cannot reach {url}: {e.reason}") from None
        except TimeoutError:
            raise UpstreamError(f"{self.name}: timed out after {int(timeout)}s") from None
        with resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session = sid
            if "id" not in msg:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                return self._read_sse(resp, msg["id"])
            raw = resp.read()
        if not raw:
            raise UpstreamError(f"{self.name}: empty response to {msg.get('method')}")
        data = json.loads(raw)
        if isinstance(data, list):
            data = next((d for d in data if isinstance(d, dict) and d.get("id") == msg["id"]), {})
        return data

    def _read_sse(self, resp, mid) -> dict:
        data_lines: list[str] = []
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                try:
                    m = json.loads("\n".join(data_lines))
                except ValueError:
                    m = None
                data_lines = []
                for x in m if isinstance(m, list) else [m]:
                    if isinstance(x, dict) and x.get("id") == mid and ("result" in x or "error" in x):
                        return x
                    if isinstance(x, dict) and x.get("method") == "notifications/tools/list_changed":
                        self.tools_cache = None
        raise UpstreamError(f"{self.name}: the event stream ended without a response")

    def _initialize(self, timeout: float) -> None:
        self.session, self.protocol = None, None
        res = self._post(_rpc("initialize", _init_params(), self._id()), timeout) or {}
        if "error" in res:
            raise UpstreamError(f"{self.name}: initialize failed: {res['error'].get('message')}")
        self.protocol = (res.get("result") or {}).get("protocolVersion") or LATEST
        self._post(_rpc("notifications/initialized", None), timeout)
        self.error = None

    def _id(self) -> int:
        with self.lock:
            i = self.next_id
            self.next_id += 1
            return i

    def request(self, method: str, params: dict | None, timeout: float) -> dict:
        self.last_used = time.time()
        for attempt in (1, 2):
            try:
                if self.protocol is None:
                    self._initialize(min(timeout, 60))
                res = self._post(_rpc(method, params, self._id()), timeout) or {}
            except _SessionGone:
                self.protocol = None
                if attempt == 2:
                    raise UpstreamError(f"{self.name}: session expired") from None
                continue
            except UpstreamError as e:
                self.error = str(e)
                raise
            if "error" in res:
                e = res["error"] or {}
                raise UpstreamError(f"{self.name}: {e.get('message') or e}")
            return res.get("result") or {}
        raise UpstreamError(f"{self.name}: no response")

    def close(self) -> None:
        if self.session:
            try:
                req = urllib.request.Request(expand_vars(self.cfg["url"]), headers=self._headers(), method="DELETE")
                urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass
        self.session, self.protocol, self.tools_cache = None, None, None


class _SessionGone(Exception):
    pass


# ====================================================================== gateway core
class Gateway:
    """Groups -> upstreams. Thread-safe; shared by the HTTP and stdio front ends."""

    def __init__(self, mcp_path: Path | None = None, hub: tuple[str, str] | None = None, idle_minutes: float = 15):
        self.mcp_path = mcp_path
        self.hub = hub  # (hub_url, bearer token) in hybrid mode
        self.idle = idle_minutes * 60
        self.lock = threading.Lock()
        self.upstreams: dict[str, Upstream] = {}
        self.hub_upstreams: dict[str, HttpUpstream] = {}
        self.groups: dict[str, dict] = {}
        self.mtime = -1.0
        self.log_dir = data_dir() / "logs"
        self.reload()

    # ------------------------------------------------------------------ configuration
    def reload(self, force: bool = False) -> None:
        from .mcpconfig import mcp_path

        try:
            mt = (self.mcp_path or mcp_path()).stat().st_mtime
        except FileNotFoundError:
            mt = 0.0
        if mt == self.mtime and not force:
            return
        try:
            mc = McpConfig(self.mcp_path)
        except SmsyncError as e:  # a half-edited file: keep serving the last good configuration
            warn(f"[gateway] {e}")
            self.mtime = mt
            return
        with self.lock:
            self.mtime = mt
            self.groups = {g["name"]: g for g in mc.groups if g.get("name")}
            wanted = {n: c for n, c in mc.servers.items() if c.get("enabled", True) is not False}
            for n in list(self.upstreams):
                if n not in wanted or self.upstreams[n].cfg != wanted[n]:
                    self.upstreams.pop(n).close()
            for n, c in wanted.items():
                if n in self.upstreams:
                    continue
                kind = server_kind(c)
                if kind == "stdio":
                    self.upstreams[n] = StdioUpstream(n, c, self.log_dir)
                elif kind == "http":
                    self.upstreams[n] = HttpUpstream(n, c)
                else:
                    warn(f"[gateway] {n}: {kind} servers are not supported (use stdio or streamable HTTP)")

    def set_hub(self, hub: tuple[str, str] | None) -> None:
        with self.lock:
            if hub != self.hub:
                for u in self.hub_upstreams.values():
                    u.close()
                self.hub_upstreams = {}
                self.hub = hub

    def group_names(self) -> list[str]:
        return sorted(self.groups)

    def describe(self) -> str:
        """'groups: a, b' plus the hub in hybrid mode (whose groups are served too, by name)."""
        text = f"local groups: {', '.join(self.group_names()) or '-'}"
        if self.hub:
            text += f"; hub: {self.hub[0]} (its groups are served as well)"
        return text

    def _members(self, group: str) -> list[tuple[Upstream, Any]]:
        """(upstream, tool whitelist or None) for a group; KeyError if the group is unknown."""
        out: list[tuple[Upstream, Any]] = []
        with self.lock:
            g = self.groups.get(group)
            if g is not None:
                for entry in g.get("servers") or []:
                    name = entry if isinstance(entry, str) else (entry or {}).get("name")
                    u = self.upstreams.get(name or "")
                    if u is not None:
                        tools = None if isinstance(entry, str) else entry.get("tools")
                        out.append((u, None if tools in (None, "all") else list(tools)))
            if self.hub is not None:
                hu = self.hub_upstreams.get(group)
                if hu is None:
                    url, token = self.hub
                    hu = HttpUpstream(
                        f"hub:{group}",
                        {"url": f"{url}/mcp/{group}", "headers": {"Authorization": f"Bearer {token}"}},
                        prefix=False,
                    )
                    self.hub_upstreams[group] = hu
                out.append((hu, None))
            elif g is None:
                raise KeyError(group)
        return out

    def has_group(self, group: str) -> bool:
        return group in self.groups or self.hub is not None

    # ------------------------------------------------------------------ MCP methods
    def list_tools(self, group: str) -> tuple[list[dict], list[str]]:
        """All tools of a group (prefixed), and the servers that failed."""
        tools: list[dict] = []
        failed: list[str] = []
        for u, allow in self._members(group):
            try:
                ts = u.list_tools()
            except UpstreamError as e:
                failed.append(f"{u.name}: {e}")
                continue
            for t in ts:
                if allow is not None and t["name"] not in allow and f"{u.name}-{t['name']}" not in allow:
                    continue
                t2 = dict(t)
                if u.prefix:
                    t2["name"] = f"{u.name}-{t['name']}"
                tools.append(t2)
        return tools, failed

    def call_tool(self, group: str, name: str, arguments: dict, meta: dict | None = None) -> dict:
        members = self._members(group)
        local = sorted((m for m in members if m[0].prefix), key=lambda m: -len(m[0].name))
        for u, allow in local:
            if name.startswith(u.name + "-"):
                tool = name[len(u.name) + 1 :]
                if allow is not None and tool not in allow and name not in allow:
                    raise UpstreamError(f"tool {name} is not enabled in group {group}")
                return u.call_tool(tool, arguments, meta)
        hub = [u for u, _ in members if not u.prefix]
        if hub:
            return hub[0].call_tool(name, arguments, meta)
        raise KeyError(name)

    def instructions(self, group: str) -> str | None:
        g = self.groups.get(group) or {}
        return g.get("instructions") or None

    def reap(self) -> None:
        """Stop stdio servers nobody used for a while."""
        with self.lock:
            ups = list(self.upstreams.values())
        for u in ups:
            if isinstance(u, StdioUpstream) and u._alive() and u.idle(self.idle):
                u.close()

    def close(self) -> None:
        with self.lock:
            ups = list(self.upstreams.values()) + list(self.hub_upstreams.values())
        for u in ups:
            u.close()

    # ------------------------------------------------------------------ JSON-RPC
    def handle(self, group: str, msg: Any) -> Any:
        """Answer one JSON-RPC message (or batch) for a group; None for notifications."""
        if isinstance(msg, list):
            out = [r for r in (self.handle(group, m) for m in msg) if r is not None]
            return out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        mid = msg.get("id")
        method = msg.get("method")
        if method is None or mid is None:  # notification or a response to us: nothing to say
            return None
        params = msg.get("params") or {}
        try:
            result = self._dispatch(group, method, params)
        except KeyError as e:
            return _err(mid, -32602, f"unknown tool or group: {e.args[0]}")
        except UpstreamError as e:
            if method == "tools/call":  # tool errors are results the model can see
                return {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"content": [{"type": "text", "text": str(e)}], "isError": True},
                }
            return _err(mid, -32603, str(e))
        except _NoMethod:
            return _err(mid, -32601, f"method {method} not supported")
        except Exception as e:  # never let a bug take the gateway down
            return _err(mid, -32603, f"gateway error: {e!r}")
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _dispatch(self, group: str, method: str, params: dict) -> dict:
        if method == "initialize":
            asked = str(params.get("protocolVersion") or "")
            res = {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else LATEST,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": f"smsync-{group}", "version": __version__},
            }
            text = self.instructions(group)
            if text:
                res["instructions"] = text
            return res
        if method == "ping":
            return {}
        if method == "tools/list":
            tools, failed = self.list_tools(group)
            for f in failed:
                warn(f"[gateway] {group}: {f}")
            return {"tools": tools}
        if method == "tools/call":
            name = str(params.get("name") or "")
            return self.call_tool(group, name, params.get("arguments") or {}, params.get("_meta"))
        if method in ("resources/list", "resources/templates/list"):
            return {"resources": []} if method == "resources/list" else {"resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        if method == "logging/setLevel":
            return {}
        raise _NoMethod()


class _NoMethod(Exception):
    pass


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
            self._send(200, f"ok smsync {__version__}; {self.gateway.describe()}\n".encode())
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
        resp = self.gateway.handle(group, msg)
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
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="smsync-gateway")
        self.reaper = threading.Thread(target=self._reap, daemon=True, name="smsync-gateway-reaper")

    def start(self) -> None:
        self.thread.start()
        self.reaper.start()
        log(f"[gateway] serving http://127.0.0.1:{self.port}/mcp/<group> ({self.gateway.describe()})")

    def _reap(self) -> None:
        while True:
            time.sleep(30)
            try:
                self.gateway.reload()
                self.gateway.reap()
            except Exception as e:
                warn(f"[gateway] {e!r}")

    def set_token(self, token: str | None) -> None:
        self.httpd.RequestHandlerClass.token = token

    def stop(self) -> None:
        self.httpd.shutdown()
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
                threading.Thread(target=work, args=(msg,), daemon=True).start()
            else:
                work(msg)
    finally:
        gateway.close()


def group_tools_summary(gateway: Gateway, group: str) -> list[str]:
    tools, failed = gateway.list_tools(group)
    lines = [f"{t['name']}" for t in tools]
    lines += [f"! {f}" for f in failed]
    return lines


__all__ = ["Gateway", "HttpGateway", "serve_stdio", "group_server_names", "expand_vars"]
