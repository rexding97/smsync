"""`smsync import mcp`: collect the MCP servers configured in each agent into ``mcp.json``.

Reads every agent's user-level MCP config that SMsync knows (JSON and TOML files; Claude Code's
``~/.claude.json``), converts each entry to MCPHub's format, dedupes, and adds them to a group.
Then (unless ``--keep``) the entries are removed from the agents, which get the one gateway
entry instead (``clients write``). YAML configs (Hermes, Goose) are read-only for SMsync: their
servers are listed, to be moved by hand.

Same name with different settings in two agents is a conflict: skipped unless ``--prefer AGENT``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import agents, clients
from .mcpconfig import McpConfig, server_kind, valid_server_name
from .util import log, warn

_ENVREF = re.compile(r"\$\{env:([A-Za-z_][A-Za-z0-9_]*)\}|\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


def _norm_refs(v):
    """`${env:VAR}` / `{env:VAR}` (VS Code, OpenCode) -> `${VAR}` (MCPHub, the gateway)."""
    if isinstance(v, str):
        return _ENVREF.sub(lambda m: "${" + (m.group(1) or m.group(2)) + "}", v)
    if isinstance(v, list):
        return [_norm_refs(x) for x in v]
    if isinstance(v, dict):
        return {k: _norm_refs(x) for k, x in v.items()}
    return v


def to_hub(entry: dict) -> dict | None:
    """One agent entry -> MCPHub server config (None if it is not a server SMsync understands)."""
    if not isinstance(entry, dict):
        return None
    e = _norm_refs(entry)
    out: dict = {}
    cmd = e.get("command") or e.get("cmd")
    args = list(e.get("args") or [])
    if isinstance(cmd, list) and cmd:
        cmd, args = cmd[0], list(cmd[1:]) + args
    if cmd:
        out = {"command": str(cmd), "args": [str(a) for a in args]}
        env = e.get("env") or e.get("environment") or e.get("envs")
        if isinstance(env, dict) and env:
            out["env"] = {str(k): str(v) for k, v in env.items()}
        if e.get("cwd"):
            out["cwd"] = str(e["cwd"])
    else:
        url = e.get("url") or e.get("httpUrl") or e.get("serverUrl") or e.get("uri")
        if not url:
            return None
        t = str(e.get("type") or e.get("transport") or "").lower()
        out = {"type": "sse" if t == "sse" else "streamable-http", "url": str(url)}
        headers = dict(e.get("headers") or e.get("http_headers") or {})
        var = e.get("bearerTokenEnvVar") or e.get("bearer_token_env_var")
        if var and "Authorization" not in headers:
            headers["Authorization"] = "Bearer ${" + str(var) + "}"
        if headers:
            out["headers"] = {str(k): str(v) for k, v in headers.items()}
    if e.get("disabled") is True or e.get("enabled") is False:
        out["enabled"] = False
    return out


@dataclass
class Found:
    agent: str
    name: str
    cfg: dict
    where: str  # file path or "claude mcp"
    removable: bool
    source: Path
    original: dict = field(repr=False)


@dataclass
class Item:
    name: str
    found: list[Found] = field(default_factory=list)
    chosen: Found | None = None
    status: str = ""  # add | same | conflict | exists | skip
    note: str = ""


def _dig(doc, keys):
    for k in keys:
        if not isinstance(doc, dict):
            return None
        doc = doc.get(k)
    return doc if isinstance(doc, dict) else None


def scan(our_names: set[str], our_urls: list[str], only: list[str] | None = None) -> tuple[list[Found], list[str]]:
    """Every server entry in the agents' user configs; plus notes for configs SMsync cannot read."""
    found: list[Found] = []
    notes: list[str] = []
    for k, a in agents.AGENTS.items():
        m = a.mcp
        if m is None or (only and k not in only):
            continue
        if m.user_cli:  # Claude Code: user scope lives in ~/.claude.json
            path = clients.claude_config_path()
            box = {}
            if path.is_file():
                try:
                    box = json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}
                except ValueError:
                    notes.append(f"{path}: not readable JSON; skipped")
            where, removable = "claude mcp (user scope)", bool(shutil.which("claude"))
        elif m.user and m.fmt in ("json", "toml"):
            path = m.user()
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8")
                doc = tomllib.loads(raw) if m.fmt == "toml" else json.loads(raw or "{}")
            except (ValueError, tomllib.TOMLDecodeError):
                notes.append(f"{path}: not plain {m.fmt.upper()} (comments?); move its servers by hand")
                continue
            box = _dig(doc, m.container) or {}
            where, removable = str(path), True
        else:
            if m.user and m.user().is_file():
                notes.append(f"{a.name}: {m.user()} is {m.fmt}; SMsync does not read it, move its servers by hand")
            continue
        for name, entry in box.items():
            if name in our_names or any(u in json.dumps(entry) for u in our_urls):
                continue  # SMsync's own entries
            cfg = to_hub(entry)
            if cfg is None:
                notes.append(f"{where}: {name!r} is not a server SMsync understands; left alone")
                continue
            found.append(Found(k, name, cfg, where, removable, path, entry))
    return found, notes


def plan(found: list[Found], mc: McpConfig, prefer: str | None) -> dict[str, Item]:
    items: dict[str, Item] = {}
    for f in found:
        items.setdefault(f.name, Item(f.name)).found.append(f)
    for it in items.values():
        cfgs = {json.dumps(f.cfg, sort_keys=True) for f in it.found}
        existing = mc.servers.get(it.name)
        if not valid_server_name(it.name):
            it.status, it.note = "skip", "invalid name for MCPHub/SMsync (letters, digits, _ . -)"
        elif server_kind(it.found[0].cfg) == "sse":
            it.status, it.note = "skip", "old HTTP+SSE transport; the gateway supports stdio and streamable HTTP"
            it.chosen = it.found[0]
        elif len(cfgs) == 1:
            it.chosen = it.found[0]
            if existing is not None:
                it.status = "same" if existing == it.chosen.cfg else "exists"
                if it.status == "exists":
                    it.note = "a different server with this name is already in mcp.json; kept that one"
            else:
                it.status = "add"
        else:
            hit = [f for f in it.found if f.agent == prefer]
            if hit:
                it.chosen, it.status = hit[0], ("add" if existing is None else "exists")
            else:
                it.status = "conflict"
                it.note = "settings differ between " + ", ".join(f.agent for f in it.found) + " (--prefer AGENT)"
    return items


def describe(items: dict[str, Item]) -> list[str]:
    out = []
    for n in sorted(items):
        it = items[n]
        agents_ = ", ".join(sorted({f.agent for f in it.found}))
        kind = server_kind(it.chosen.cfg) if it.chosen else "?"
        label = {"add": "add", "same": "known", "exists": "keep", "conflict": "conflict", "skip": "skip"}[it.status]
        out.append(f"  {label:8} {n:24} {kind:6} from {agents_}" + (f"  ({it.note})" if it.note else ""))
    return out


def apply(items: dict[str, Item], mc: McpConfig, group: str, local_only: bool) -> list[Found]:
    """Write the servers into mcp.json, bound to `group`. Returns the agent entries to remove."""
    remove: list[Found] = []
    for n in sorted(items):
        it = items[n]
        if it.status not in ("add", "same"):
            continue
        if it.status == "add":
            mc.add_server(n, it.chosen.cfg)
        mc.bind(group, n)
        if local_only:
            mc.set_local_only(n, True)
        remove += [
            f for f in it.found if json.dumps(f.cfg, sort_keys=True) == json.dumps(it.chosen.cfg, sort_keys=True)
        ]
    mc.save()
    return remove


def remove_from_agents(found: list[Found]) -> bool:
    """Take the imported entries out of the agents' configs (files are backed up first)."""
    success = True
    for f in found:
        if not f.removable:
            log(f"  {f.agent:9} keep       {f.name} in {f.where} (remove it by hand)")
            continue
        try:
            if agents.AGENTS[f.agent].mcp.user_cli:
                if clients.claude_config_path() != f.source or clients._claude_user_entry(f.name) != f.original:
                    warn(f"Claude: {f.name} changed since scan; kept. Review with `smsync import mcp --dry-run`")
                    success = False
                    continue
                r = subprocess.run(
                    ["claude", "mcp", "remove", "--scope", "user", f.name], capture_output=True, text=True
                )
                st = "removed" if r.returncode == 0 else f"failed: {(r.stderr or r.stdout).strip()}"
            else:
                st = clients.remove_if_unchanged(f.source, f.agent, f.name, f.original)
            if st not in ("removed", "absent"):
                success = False
            log(f"  {f.agent:9} {st:10} {f.name} ({f.where})")
        except Exception as e:
            success = False
            warn(f"{f.agent}: could not remove {f.name} from {f.where}: {e}")
    return success
