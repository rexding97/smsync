"""Manage this machine's MCP server configuration and imports."""

from __future__ import annotations

import sys

from . import clients, mcpimport
from .cli_agents import _chosen_clients, _client_target, _confirm
from .cli_runtime import _gateway_hub
from .config import load_user_config
from .mcpconfig import McpConfig, group_server_names, server_kind
from .util import SmsyncError, log, warn


# ------------------------------------------------------------------ MCP servers
def _default_group(cfg, given: str | None) -> str:
    gv = cfg.global_view()
    g = given or (gv.groups[0] if gv else None)
    if not g:
        raise SmsyncError("no --group given and no [global] groups configured")
    return g


def _mcp_group(cfg, mc: McpConfig, name: str, hub_factory) -> None:
    """Make sure `name` can hold this machine's servers (local: must exist; hub: mirrored locally)."""
    if mc.group(name) is not None:
        return
    if cfg.local:
        raise SmsyncError(f"group {name!r} does not exist (smsync group create {name})")
    if name not in {g["name"] for g in hub_factory(cfg).list_groups()}:
        raise SmsyncError(f"group {name!r} does not exist on the hub (smsync group create {name})")
    mc.ensure_group(name)


def _kv(items: list[str] | None, sep: str, what: str) -> dict[str, str]:
    out = {}
    for it in items or []:
        if sep not in it:
            raise SmsyncError(f"--{what} expects KEY{sep}VALUE, got {it!r}")
        k, v = it.split(sep, 1)
        out[k.strip()] = v.strip()
    return out


def cmd_mcp_list(a) -> int:
    cfg = load_user_config()
    mc = McpConfig()
    local_only = set(mc.local_only())
    if not mc.servers:
        print(f"no MCP servers in {mc.path} (smsync mcp add, smsync import mcp)")
    for n, c in sorted(mc.servers.items()):
        groups = [g["name"] for g in mc.groups if n in group_server_names(g)]
        what = c.get("command", "") + " " + " ".join(c.get("args") or []) if c.get("command") else c.get("url", "")
        flags = ("" if c.get("enabled", True) is not False else " [disabled]") + (
            " [this machine only]" if n in local_only and not cfg.local else ""
        )
        print(f"{n}\t{server_kind(c)}\tgroups={','.join(groups) or '-'}\t{what.strip()[:70]}{flags}")
    if cfg.gateway:
        print(f"\ngateway: {cfg.gateway_url}/mcp/<group>" + ("" if cfg.local else "  (+ the hub's groups)"))
    return 0


def add_server(a, hub_factory) -> int:
    cfg = load_user_config()
    mc = McpConfig()
    cmd = list(a.command or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if bool(cmd) == bool(a.url):
        raise SmsyncError("give either a command (smsync mcp add NAME -- npx -y pkg) or --url URL")
    if cmd:
        server: dict = {"command": cmd[0], "args": cmd[1:]}
        env = _kv(a.env, "=", "env")
        if env:
            server["env"] = env
    else:
        server = {"type": "streamable-http", "url": a.url}
        headers = _kv(a.header, ":", "header")
        if headers:
            server["headers"] = headers
    group = _default_group(cfg, a.group)
    _mcp_group(cfg, mc, group, hub_factory)
    st = mc.add_server(a.name, server, replace=a.replace)
    mc.bind(group, a.name)
    if not cfg.local:
        mc.set_local_only(a.name, True)
    mc.save()
    log(f"{a.name}: {st}, in group {group} ({mc.path})")
    if not cfg.gateway:
        log("note: the gateway is off (`gateway = false` under [mcp]); agents reach this server only through it")
    else:
        log(f"agents connected to {cfg.gateway_url}/mcp/{group} see its tools as {a.name}-<tool>")
    return 0


def cmd_mcp_remove(a) -> int:
    mc = McpConfig()
    mc.remove_server(a.name)
    mc.save()
    log(f"removed {a.name} from {mc.path}")
    return 0


def _gateway_for_cli(cfg):
    from .gateway import Gateway

    return Gateway(hub=_gateway_hub(cfg) if not cfg.local else None)


def cmd_mcp_tools(a) -> int:
    """Start a group's servers and list their tools: a quick end-to-end check."""
    cfg = load_user_config()
    gw = _gateway_for_cli(cfg)
    incomplete = False
    try:
        groups = [a.group] if a.group else (gw.group_names() or [_default_group(cfg, None)])
        for g in groups:
            if not gw.has_group(g):
                raise SmsyncError(f"no group {g!r} (groups: {', '.join(gw.group_names()) or '-'})")
            tools, failed = gw.list_tools(g)
            print(f"{g}: {len(tools)} tool(s)")
            for t in tools:
                print(f"  {t['name']}")
            for f in failed:
                incomplete = True
                print(f"  ! {f}")
    finally:
        gw.close()
    return 2 if incomplete else 0


def cmd_mcp_serve(a) -> int:
    """stdio MCP server for one group (for agents launched without the service)."""
    from .gateway import serve_stdio

    real_out = sys.stdout.buffer
    sys.stdout = sys.stderr  # logs must never reach the protocol stream
    cfg = load_user_config()
    gw = _gateway_for_cli(cfg)
    if not gw.has_group(a.group):
        raise SmsyncError(f"no group {a.group!r} (groups: {', '.join(gw.group_names()) or '-'})")
    serve_stdio(gw, a.group, sys.stdin.buffer, real_out)
    return 0


def import_servers(a, hub_factory) -> int:
    cfg = load_user_config()
    mc = McpConfig()
    group = _default_group(cfg, a.group)
    _mcp_group(cfg, mc, group, hub_factory)
    ours = {cfg.mcp_server_name} | {
        f"{cfg.mcp_server_name}-{g}" for g in (cfg.global_view().groups if cfg.global_view() else [])
    }
    ours.add(f"{cfg.mcp_server_name}-{group}")
    urls = [cfg.gateway_url] + ([cfg.hub_url.rstrip("/") + "/mcp/"] if cfg.hub_url else [])
    only = _chosen_clients(a)
    found, notes = mcpimport.scan(ours, urls, only)
    for n in notes:
        log(f"note: {n}")
    if not found:
        log("no MCP servers to import in the agents' user configs")
        return 0
    items = mcpimport.plan(found, mc, a.prefer)
    print("\n".join(mcpimport.describe(items)))
    blocked = any(it.status in ("conflict", "exists", "skip") for it in items.values())
    todo = [it for it in items.values() if it.status in ("add", "same")]
    if a.dry_run or not todo:
        log("dry run: nothing changed" if a.dry_run else "nothing to import")
        return 3 if blocked else 0
    keep = a.keep or not cfg.gateway
    if not cfg.gateway and not a.keep:
        warn("the gateway is off (`gateway = false`): the servers are imported, but left in the agents too")
    if not a.yes:
        if not sys.stdin.isatty():
            log("not a terminal: pass --yes to import (or --dry-run to only look)")
            return 1
        what = "" if keep else " and replace them in the agents by the gateway entry"
        if not _confirm(f"import {len(todo)} server(s) into group {group}{what}?"):
            return 1
    remove = mcpimport.apply(items, mc, group, local_only=not cfg.local)
    log(f"imported {len(todo)} server(s) into {mc.path} (group {group})")
    if keep:
        return 3 if blocked else 0
    touched = sorted({f.agent for f in remove if f.removable})
    if touched:
        base, env_var = _client_target(cfg)
        gv = cfg.global_view()
        routes = list(dict.fromkeys([*(gv.active_groups if gv else []), group]))
        results = clients.write_user(touched, base, routes, env_var, cfg.mcp_server_name)
        if set(touched) != {r[0] for r in results}:
            raise SmsyncError("missing gateway client entry; original servers kept")
        for client, where, st in results:
            log(f"{client:9} {st:10} {where}")
            if set(st.split(",")) - {"added", "updated", "unchanged"}:
                raise SmsyncError(f"{client}: gateway entry not confirmed; originals kept")
    if not mcpimport.remove_from_agents(remove):
        return 2
    log(f"agents now reach these servers through {cfg.gateway_url}/mcp/{group} (the service must run)")
    return 3 if blocked else 0
