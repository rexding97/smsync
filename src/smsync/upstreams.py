"""MCP stdio process lifecycle, HTTP sessions and upstream tool catalogs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import __version__
from .util import log, warn

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST = PROTOCOL_VERSIONS[0]
CLIENT_INFO = {"name": "smsync-gateway", "version": __version__}
# HTTP workers share Hub sessions. A route belongs only to one caller's request.
hub_route: ContextVar[str | None] = ContextVar("hub_route", default=None)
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
        self.start_lock = threading.Lock()
        self.active = 0
        self.retired = False
        self.discovery: Future | None = None
        self.tools_cache: list[dict] | None = None
        # Cache invalidation must not release names that may still collide with a peer.
        self.last_tool_names: frozenset[str] = frozenset()
        self.last_used = time.monotonic()
        self.error: str | None = None

    def request(self, method: str, params: dict | None, timeout: float) -> dict:
        with self.lock:
            if self.retired:
                raise UpstreamError(f"{self.name}: configuration changed; retry")
            self.active += 1
        try:
            return self._request(method, params, timeout)
        finally:
            with self.lock:
                self.active -= 1
                self.last_used = time.monotonic()
                dispose = self.retired and not self.active
            if dispose:
                self._dispose()

    def _request(self, method: str, params: dict | None, timeout: float) -> dict:
        raise NotImplementedError

    def list_tools(self) -> list[dict]:
        if self.tools_cache is not None:
            return self.tools_cache
        tools: list[dict] = []
        cursor = None
        for _ in range(50):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {}, 60)
            tools += [
                t
                for t in res.get("tools") or []
                if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]
            ]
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
        """Reject new calls and let the last active request release the transport."""
        with self.lock:
            if self.retired:
                return
            self.retired = True
            if self.active:
                return
        self._dispose()

    def _dispose(self) -> None:
        pass

    def idle(self, seconds: float) -> bool:
        return time.monotonic() - self.last_used > seconds


class StdioUpstream(Upstream):
    def __init__(self, name: str, cfg: dict, log_dir: Path):
        super().__init__(name, cfg)
        self.proc: subprocess.Popen | None = None
        self.pending: dict[int, dict] = {}
        self.events: dict[int, tuple[subprocess.Popen, threading.Event]] = {}
        self.next_id = 1
        self.write_lock = threading.Lock()
        self.response_lock = threading.Lock()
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
                p.wait(timeout=5)
            except Exception:
                pass

    def _reader(self, proc: subprocess.Popen) -> None:
        try:
            for raw in proc.stdout:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                for m in msg if isinstance(msg, list) else [msg]:
                    if not isinstance(m, dict) or self.proc is not proc:
                        continue
                    if "method" in m:
                        self._server_message(m)
                    elif "id" in m:
                        with self.response_lock:
                            slot = self.events.get(m["id"])
                            if slot is not None and slot[0] is proc:
                                self.pending[m["id"]] = m
                                slot[1].set()
        except UpstreamError:
            pass
        finally:
            proc.stdout.close()
            with self.response_lock:
                # A previous process may exit after its replacement has already started.
                for mid, (owner, event) in list(self.events.items()):
                    if owner is proc:
                        self.pending.setdefault(mid, {"error": {"code": -32000, "message": f"{self.name} exited"}})
                        event.set()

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
        with self.response_lock:
            self.events[mid] = self.proc, ev
        try:
            self._write(_rpc(method, params, mid))
            if not ev.wait(timeout):
                try:
                    self._notify("notifications/cancelled", {"requestId": mid, "reason": "timeout"})
                except UpstreamError:
                    pass
                raise UpstreamError(f"{self.name}: {method} timed out after {int(timeout)}s")
            with self.response_lock:
                resp = self.pending.pop(mid, {})
        finally:
            with self.response_lock:
                self.events.pop(mid, None)
                self.pending.pop(mid, None)
        if "error" in resp:
            e = resp["error"] or {}
            raise UpstreamError(f"{self.name}: {e.get('message') or e}")
        return resp.get("result") or {}

    def _request(self, method: str, params: dict | None, timeout: float) -> dict:
        with self.start_lock:
            if not self._alive():
                if self.proc is not None:  # it ran fine before: restart now (failed starts back off)
                    warn(
                        f"[gateway] {self.name} exited with code {self.proc.returncode} "
                        f"(see {self.log_path}); restarting"
                    )
                    self._kill()
                    self.tools_cache = None
                self._start()
        return self._send(method, params, timeout)

    def reap(self, seconds: float) -> None:
        if not self.lock.acquire(blocking=False):
            return
        try:
            if not self.active and self._alive() and self.idle(seconds):
                self._kill()
                self.tools_cache = None
        finally:
            self.lock.release()

    def _dispose(self) -> None:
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
        headers = self._headers()
        if not self.prefix and msg.get("method") == "tools/call" and (route := hub_route.get()):
            headers["X-MCP-Route"] = route
        req = urllib.request.Request(url, data=json.dumps(msg).encode(), headers=headers, method="POST")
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

    def _request(self, method: str, params: dict | None, timeout: float) -> dict:
        for attempt in (1, 2):
            try:
                with self.start_lock:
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

    def _dispose(self) -> None:
        if self.session:
            try:
                req = urllib.request.Request(expand_vars(self.cfg["url"]), headers=self._headers(), method="DELETE")
                urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass
        self.session, self.protocol, self.tools_cache = None, None, None


class _SessionGone(Exception):
    pass
