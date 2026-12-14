"""Write MCP client configs (Claude Code, Kimi Code, OpenCode) that point at an MCPHub group.

No secret is ever written: every client references an environment variable that holds a
group-scoped MCPHub key (see `smsync key`). Generated project files are safe to commit.
Only the entry named `server_name` is touched; everything else in the files is preserved.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .util import SmsyncError, atomic_write, data_dir, log

CLIENTS = ("claude", "kimi", "opencode")


def group_url(hub_url: str, group: str) -> str:
    return f"{hub_url.rstrip('/')}/mcp/{group}"


def entry_for(client: str, url: str, env_var: str) -> dict:
    if client == "claude":
        return {"type": "http", "url": url, "headers": {"Authorization": f"Bearer ${{{env_var}}}"}}
    if client == "kimi":
        return {"url": url, "bearerTokenEnvVar": env_var}
    if client == "opencode":
        return {
            "type": "remote",
            "url": url,
            "enabled": True,
            "headers": {"Authorization": f"Bearer {{env:{env_var}}}"},
        }
    raise ValueError(client)


def project_paths(root: Path) -> dict[str, Path]:
    return {"claude": root / ".mcp.json", "kimi": root / ".kimi-code" / "mcp.json", "opencode": root / "opencode.json"}


def user_paths() -> dict[str, Path]:
    kimi_home = Path(os.environ.get("KIMI_CODE_HOME", "~/.kimi-code")).expanduser()
    oc = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "opencode" / "opencode.json"
    return {"kimi": kimi_home / "mcp.json", "opencode": oc}


def _container_key(client: str) -> str:
    return "mcp" if client == "opencode" else "mcpServers"


def merge_entry(path: Path, client: str, name: str, entry: dict | None, dry: bool = False) -> str:
    """Insert/replace (or remove when entry is None) one server entry. Returns a status word."""
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    if raw.strip():
        try:
            doc = json.loads(raw)
        except ValueError:
            snippet = json.dumps({_container_key(client): {name: entry}}, indent=2)
            raise SmsyncError(
                f"{path} is not plain JSON (comments/JSONC?); add this entry by hand:\n{snippet}"
            ) from None
    else:
        doc = {}
    if not isinstance(doc, dict):
        raise SmsyncError(f"{path}: top level is not a JSON object; fix or remove the file first")
    if client == "opencode" and not raw.strip():
        doc["$schema"] = "https://opencode.ai/config.json"
    box = doc.setdefault(_container_key(client), {})
    if not isinstance(box, dict):
        raise SmsyncError(f"{path}: '{_container_key(client)}' is not an object")
    if entry is None:
        if name not in box:
            return "absent"
        del box[name]
        status = "removed"
    else:
        if box.get(name) == entry:
            return "unchanged"
        status = "updated" if name in box else "added"
        box[name] = entry
    if dry:
        return status
    if path.exists():
        bdir = data_dir() / "backups" / f"{time.strftime('%Y%m%d-%H%M%S')}-client-config"
        bdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, bdir / (path.parent.name + "__" + path.name))
        mode = path.stat().st_mode & 0o7777
    else:
        mode = 0o644
    atomic_write(path, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode(), mode)
    return status


def server_entries(name: str, groups: list[str]) -> list[tuple[str, str]]:
    """(entry name, group) pairs: the first group gets `name`, the others `name-<group>`."""
    return [(name if i == 0 else f"{name}-{g}", g) for i, g in enumerate(groups)]


def write_project(
    root: Path, enabled: dict, hub_url: str, groups: list[str] | str, env_var: str, name: str, dry: bool = False
) -> list[tuple[str, Path, str]]:
    groups = [groups] if isinstance(groups, str) else groups
    out = []
    for client, path in project_paths(root).items():
        if not enabled.get(client):
            continue
        for entry_name, g in server_entries(name, groups):
            entry = entry_for(client, group_url(hub_url, g), env_var)
            out.append((client, path, merge_entry(path, client, entry_name, entry, dry)))
    return out


def write_user(
    clients: list[str], hub_url: str, groups: list[str] | str, env_var: str, name: str, dry: bool = False
) -> list[tuple[str, str, str]]:
    groups = [groups] if isinstance(groups, str) else groups
    out = []
    paths = user_paths()
    for client in clients:
        for entry_name, g in server_entries(name, groups):
            entry = entry_for(client, group_url(hub_url, g), env_var)
            if client in paths:
                out.append((client, str(paths[client]), merge_entry(paths[client], client, entry_name, entry, dry)))
            elif client == "claude":
                out.append((client, f"claude mcp {entry_name} (user scope)", _claude_user(entry_name, entry, dry)))
    return out


def _claude_user(name: str, entry: dict, dry: bool) -> str:
    """Claude Code keeps user-scope servers in ~/.claude.json; use its CLI instead of editing that file."""
    cmd = ["claude", "mcp", "add-json", "--scope", "user", name, json.dumps(entry)]
    if not shutil.which("claude"):
        log("claude CLI not found; run this yourself:", " ".join(cmd[:-1]), f"'{cmd[-1]}'")
        return "manual"
    if dry:
        return "would run claude mcp add-json"
    if subprocess.run(["claude", "mcp", "get", name], capture_output=True).returncode == 0:
        # never remove a working entry just to re-add it: if add-json then failed, the user would lose it
        log(
            f"Claude Code already has an MCP server named {name!r}; leaving it. To replace it run:",
            f"claude mcp remove --scope user {name} &&",
            " ".join(cmd[:-1]),
            f"'{cmd[-1]}'",
        )
        return "exists"
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SmsyncError(f"claude mcp add-json failed: {r.stderr.strip() or r.stdout.strip()}")
    return "added"
