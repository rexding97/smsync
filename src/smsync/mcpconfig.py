"""~/.config/smsync/mcp.json: local MCP servers and groups, in MCPHub's own format.

The file is a subset of MCPHub's ``mcp_settings.json``, so `smsync hub connect` can push it to a
hub as it is and `smsync hub disconnect` can pull a hub back into it:

    {
      "mcpServers": {"github": {"type": "streamable-http", "url": "...", "headers": {...}},
                     "fs": {"command": "npx", "args": ["-y", "..."], "env": {...}}},
      "groups": [{"id": "...", "name": "common", "description": "",
                  "servers": [{"name": "github", "tools": "all"}]}],
      "smsync": {"localOnly": ["fs"]}
    }

In local mode the groups here are *the* groups (skills are published to them, see ``localhub.py``).
With a hub, groups live on the hub and this file only keeps the servers that run on this machine
(``localOnly``) and which hub group's endpoint shows them.

The file may hold secrets in plain text (it is local and mode 600). Every change made by smsync
is preceded by a backup in ``<data>/backups/`` under the migration or ``-mcp-json`` directory.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import transfer
from .util import SmsyncError, check_private, config_dir, write_json

SERVER_NAME_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


def mcp_path() -> Path:
    return config_dir() / "mcp.json"


def valid_server_name(name: str) -> bool:
    # Names may contain dashes. The gateway checks the complete exposed tool name for collisions.
    return bool(name) and len(name) <= 64 and set(name) <= SERVER_NAME_CHARS and name[0] not in "._-"


def server_kind(cfg: dict) -> str:
    """stdio | http | sse | unknown"""
    if cfg.get("command"):
        return "stdio"
    t = str(cfg.get("type") or "").lower()
    if cfg.get("url"):
        return "sse" if t == "sse" else "http"
    return "unknown"


def group_server_names(group: dict) -> list[str]:
    out = []
    for s in group.get("servers") or []:
        n = s if isinstance(s, str) else (s or {}).get("name")
        if n:
            out.append(str(n))
    return out


def group_bindings(group: dict) -> Iterator[tuple[str, str | dict]]:
    """Reject malformed bindings during migration so they cannot silently change access."""
    entries = group.get("servers")
    if entries is None:
        return
    if not isinstance(entries, list):
        raise SmsyncError(f"invalid server list in group {group.get('name')}")
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else entry
        if not isinstance(name, str) or not name.strip():
            raise SmsyncError(f"invalid server binding in group {group.get('name')}")
        yield name, entry


def group_tools(group: dict, server: str) -> str | list[str] | None:
    """Canonical tool selection. None means unbound, [] deliberately enables no tools."""
    matches = [entry for name, entry in group_bindings(group) if name == server]
    if not matches:
        return None
    if len(matches) > 1:
        raise SmsyncError(f"{server}: duplicate binding in group {group.get('name')}")
    entry = matches[0]
    tools = None if isinstance(entry, str) else entry.get("tools")
    if tools in (None, "all"):
        return "all"
    if not isinstance(tools, list) or not all(isinstance(t, str) and t.strip() for t in tools):
        raise SmsyncError(f"{server}: invalid tool selection in group {group.get('name')}")
    return sorted(set(tools))


def set_group_tools(group: dict, server: str, tools: str | list[str]) -> None:
    """Change only this binding's tools, preserving other MCP capabilities."""
    if group.get("servers") is None:
        group["servers"] = []
    entries = group["servers"]
    new = {"name": server, "tools": tools, "prompts": "all", "resources": "all"}
    for index, entry in enumerate(entries):
        if (entry if isinstance(entry, str) else entry.get("name")) == server:
            entries[index] = new if isinstance(entry, str) else dict(entry, tools=tools)
            return
    entries.append(new)


class McpConfig:
    def __init__(self, path: Path | None = None):
        self.path = path or mcp_path()
        self.doc: dict[str, Any] = {}
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> None:
        if not self.path.exists():
            self.doc = {}
        else:
            check_private(self.path)
            try:
                self.doc = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            except ValueError as e:
                raise SmsyncError(f"{self.path}: invalid JSON: {e}") from None
            if not isinstance(self.doc, dict):
                raise SmsyncError(f"{self.path}: top level must be an object")
        self.doc.setdefault("mcpServers", {})
        self.doc.setdefault("groups", [])
        if not isinstance(self.doc["mcpServers"], dict) or not isinstance(self.doc["groups"], list):
            raise SmsyncError(f"{self.path}: 'mcpServers' must be an object and 'groups' a list")

    def save(self) -> None:
        if self.path.exists():
            transfer.backup(transfer.backup_dir("mcp-json"), {"mcp.json": self.path.read_bytes()})
        write_json(self.path, self.doc, mode=0o600)

    def mtime(self) -> float:
        try:
            return self.path.stat().st_mtime
        except FileNotFoundError:
            return 0.0

    # ------------------------------------------------------------------ servers
    @property
    def servers(self) -> dict[str, dict]:
        return self.doc["mcpServers"]

    def local_only(self) -> list[str]:
        return list((self.doc.get("smsync") or {}).get("localOnly") or [])

    def set_local_only(self, name: str, on: bool) -> None:
        box = self.doc.setdefault("smsync", {})
        cur = [n for n in box.get("localOnly") or [] if n != name]
        if on:
            cur.append(name)
        box["localOnly"] = sorted(cur)

    def add_server(self, name: str, cfg: dict, replace: bool = False) -> str:
        if not valid_server_name(name):
            raise SmsyncError(f"invalid server name {name!r}: use letters, digits, '_', '.' and '-'")
        if server_kind(cfg) == "unknown":
            raise SmsyncError(f"server {name!r} needs a 'command' (stdio) or a 'url' (http/sse)")
        if name in self.servers:
            if self.servers[name] == cfg:
                return "unchanged"
            if not replace:
                raise SmsyncError(f"server {name!r} already exists (pass --replace)")
            self.servers[name] = cfg
            return "updated"
        self.servers[name] = cfg
        return "added"

    def remove_server(self, name: str) -> None:
        if name not in self.servers:
            raise SmsyncError(f"no server named {name!r}")
        del self.servers[name]
        for g in self.groups:
            g["servers"] = [s for s in g.get("servers") or [] if (s if isinstance(s, str) else s.get("name")) != name]
        self.set_local_only(name, False)

    # ------------------------------------------------------------------ groups
    @property
    def groups(self) -> list[dict]:
        return self.doc["groups"]

    def group(self, name: str) -> dict | None:
        return next((g for g in self.groups if g.get("name") == name), None)

    def group_by_id(self, gid: str) -> dict | None:
        return next((g for g in self.groups if g.get("id") == gid), None)

    def ensure_group(self, name: str, description: str = "") -> tuple[dict, bool]:
        g = self.group(name)
        if g is not None:
            if not g.get("id"):
                g["id"] = str(uuid.uuid4())
            return g, False
        g = {"id": str(uuid.uuid4()), "name": name, "description": description, "servers": []}
        self.groups.append(g)
        return g, True

    def bind(self, group: str, server: str) -> bool:
        g = self.group(group)
        if g is None:
            raise SmsyncError(f"group {group!r} does not exist")
        if server not in self.servers:
            raise SmsyncError(f"server {server!r} is not defined (smsync mcp add {server} ...)")
        if server in group_server_names(g):
            return False
        g.setdefault("servers", []).append({"name": server, "tools": "all"})
        return True

    def unbind(self, group: str, server: str) -> bool:
        g = self.group(group)
        if g is None:
            raise SmsyncError(f"group {group!r} does not exist")
        before = group_server_names(g)
        g["servers"] = [s for s in g.get("servers") or [] if (s if isinstance(s, str) else s.get("name")) != server]
        return server in before

    def servers_of(self, group: str) -> dict[str, dict]:
        g = self.group(group)
        if g is None:
            return {}
        return {n: self.servers[n] for n in group_server_names(g) if n in self.servers}
