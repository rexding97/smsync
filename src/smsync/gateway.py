"""The local MCP gateway: every group's MCP servers behind one endpoint, stdlib only.

    agents ──> http://127.0.0.1:<port>/mcp/<group>   (the service; same path as on MCPHub)
           or  smsync mcp serve <group>                (stdio, for agents/setups without the service)

A group endpoint aggregates the *tools* of the group's servers (``mcp.json``). Tools are named
``<server>-<tool>`` like MCPHub does, so connecting a hub later does not rename anything an agent
has permission rules for. Calls use the same unambiguous tool names as discovery.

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

import threading
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, NamedTuple

from . import __version__
from .gateway_transport import HttpGateway, _err, serve_stdio
from .mcpconfig import McpConfig, group_server_names, server_kind
from .upstreams import LATEST, PROTOCOL_VERSIONS, HttpUpstream, StdioUpstream, Upstream, UpstreamError, expand_vars
from .util import SmsyncError, data_dir, warn


class _Exposure(NamedTuple):
    prefix: str
    tools: list[str] | None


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
        self.discovery_timeout = 10.0
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="smsync-list")
        self.closed = False
        self.counters = {"calls": 0, "active": 0, "errors": 0, "discovery_errors": 0}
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
        retired = []
        with self.lock:
            if self.closed:
                return
            self.mtime = mt
            self.groups = {g["name"]: g for g in mc.groups if g.get("name")}
            wanted = {n: c for n, c in mc.servers.items() if c.get("enabled", True) is not False}
            for n in list(self.upstreams):
                if n not in wanted or self.upstreams[n].cfg != wanted[n]:
                    retired.append(self.upstreams.pop(n))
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

        for u in retired:
            u.close()

    def set_hub(self, hub: tuple[str, str] | None) -> None:
        with self.lock:
            if hub == self.hub:
                return
            retired = self.hub_upstreams
            self.hub_upstreams = {}
            self.hub = hub
        for u in retired.values():
            u.close()

    def group_names(self) -> list[str]:
        return sorted(self.groups)

    def describe(self) -> str:
        """'groups: a, b' plus the hub in hybrid mode (whose groups are served too, by name)."""
        text = f"local groups: {', '.join(self.group_names()) or '-'}"
        if self.hub:
            text += f"; hub: {self.hub[0]} (its groups are served as well)"
        return text

    def _members(self, group: str) -> list[tuple[Upstream, _Exposure]]:
        """Tool names and permissions belong to each binding, even for a shared upstream."""
        out: list[tuple[Upstream, _Exposure]] = []
        with self.lock:
            g = self.groups.get(group)
            if g is not None:
                for entry in g.get("servers") or []:
                    name = entry if isinstance(entry, str) else (entry or {}).get("name")
                    u = self.upstreams.get(name or "")
                    if u is not None:
                        binding = {} if isinstance(entry, str) else entry
                        tools = binding.get("tools")
                        alias = (binding.get("alias") or "").strip() or name
                        prefix = "" if binding.get("preserveToolNames") is True else f"{alias}-"
                        out.append((u, _Exposure(prefix, None if tools in (None, "all") else list(tools))))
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
                out.append((hu, _Exposure("", None)))
            elif g is None:
                raise KeyError(group)
        return out

    def has_group(self, group: str) -> bool:
        return group in self.groups or self.hub is not None

    # ------------------------------------------------------------------ MCP methods
    def stats(self) -> dict[str, int]:
        with self.lock:
            return {**self.counters, "upstreams": len(self.upstreams) + len(self.hub_upstreams)}

    def _discover(self, members: list[tuple[Upstream, _Exposure]]) -> tuple[dict, set[str], list[str]]:
        """Share each in-flight list operation. Keep configured order even when replies race."""
        jobs = {}
        available = {}
        with self.lock:
            if self.closed:
                raise UpstreamError("gateway closed")
            for u, _ in members:
                if u.tools_cache is not None:
                    available[u] = u.tools_cache
                else:
                    if u.discovery is None or u.discovery.done():
                        u.discovery = self.pool.submit(u.list_tools)
                    jobs[u] = u.discovery
        done, _ = wait(jobs.values(), timeout=self.discovery_timeout)
        failed = []
        for u, job in jobs.items():
            if job not in done:
                failed.append(f"{u.name}: tool discovery timed out")
                continue
            try:
                available[u] = job.result()
            except Exception as exc:
                failed.append(f"{u.name}: {exc}")
        routes = {}
        conflicts = set()
        unavailable = set()
        for u, (prefix, allow) in members:
            tools = available.get(u)
            if tools is not None:
                u.last_tool_names = frozenset(t["name"] for t in tools)
            # Previous names only reserve routes. A failed member never serves cached tools.
            entries = tools if tools is not None else ({"name": n} for n in u.last_tool_names)
            for tool in entries:
                raw = tool["name"]
                name = prefix + raw
                if allow is not None and raw not in allow and f"{u.name}-{raw}" not in allow:
                    continue
                if tools is None:
                    unavailable.add(name)
                    continue
                if name in routes:
                    conflicts.add(name)
                routes[name] = (u, raw, dict(tool, name=name))
        conflicts.update(unavailable.intersection(routes))
        for name in sorted(conflicts):
            del routes[name]
            failed.append(f"ambiguous tool {name}; rename a server or restrict its tools")
        with self.lock:
            self.counters["discovery_errors"] += len(failed)
        return routes, conflicts, failed

    def list_tools(self, group: str) -> tuple[list[dict], list[str]]:
        routes, _, failed = self._discover(self._members(group))
        return [tool for _, _, tool in routes.values()], failed

    def call_tool(self, group: str, name: str, arguments: dict, meta: dict | None = None) -> dict:
        with self.lock:
            self.counters["calls"] += 1
            self.counters["active"] += 1
        ok = False
        try:
            # Direct calls also check the catalog. Unrelated slow servers cannot delay a call.
            members = [(u, binding) for u, binding in self._members(group) if name.startswith(binding.prefix)]
            if not members:
                raise KeyError(name)
            routes, conflicts, failed = self._discover(members)
            if name in conflicts:
                raise UpstreamError(f"ambiguous tool {name} in group {group}")
            if name not in routes:
                if failed:
                    raise UpstreamError(failed[0])
                raise UpstreamError(f"tool {name} is not enabled in group {group}")
            upstream, raw, _ = routes[name]
            result = upstream.call_tool(raw, arguments, meta)
            ok = not result.get("isError")
            return result
        finally:
            with self.lock:
                self.counters["active"] -= 1
                self.counters["errors"] += int(not ok)

    def instructions(self, group: str) -> str | None:
        g = self.groups.get(group) or {}
        return g.get("instructions") or None

    def reap(self) -> None:
        """Stop stdio servers nobody used for a while."""
        with self.lock:
            ups = list(self.upstreams.values())
        for u in ups:
            if isinstance(u, StdioUpstream):
                u.reap(self.idle)

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            ups = list(self.upstreams.values()) + list(self.hub_upstreams.values())
        self.pool.shutdown(wait=False, cancel_futures=True)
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


def group_tools_summary(gateway: Gateway, group: str) -> list[str]:
    tools, failed = gateway.list_tools(group)
    lines = [f"{t['name']}" for t in tools]
    lines += [f"! {f}" for f in failed]
    return lines


__all__ = [
    "Gateway",
    "HttpGateway",
    "UpstreamError",
    "Upstream",
    "StdioUpstream",
    "HttpUpstream",
    "serve_stdio",
    "group_server_names",
    "expand_vars",
]
