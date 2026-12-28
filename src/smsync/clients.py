"""Write MCP client configs that point AI agents at an MCPHub group.

Which agents exist, where their files live and what an entry looks like is declared in
`agents.py`; this module does the editing. No secret is ever written: every entry references an
environment variable that holds a group-scoped MCPHub key (see `smsync key`), so generated project
files are safe to commit. Only the entries smsync names are touched; everything else in a file is
kept, and files smsync cannot edit safely (YAML, TOML arrays, JSONC) get a snippet to paste instead.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from . import agents, transfer
from .util import SmsyncError, atomic_write, log

CLIENTS = tuple(agents.MCP_AGENTS)


def group_url(hub_url: str, group: str) -> str:
    return f"{hub_url.rstrip('/')}/mcp/{group}"


def _mcp(client: str) -> agents.Mcp:
    a = agents.get(client)
    if a.mcp is None:
        raise SmsyncError(f"{a.name}: smsync does not write MCP config for it ({a.no_mcp})")
    return a.mcp


NOAUTH = "SMSYNC_NOAUTH_PLACEHOLDER"


def make_entry(m: agents.Mcp, name: str, url: str, env_var: str | None) -> dict:
    """An agent's entry for `url`. env_var None = no key at all (the local gateway without a token):
    every field that would carry the key (headers, bearer env var, auth table, ...) is left out."""
    if env_var:
        return m.entry(name, url, env_var)
    return {k: x for k, x in m.entry(name, url, NOAUTH).items() if NOAUTH not in str(x)}


def entry_for(client: str, url: str, env_var: str | None, name: str = "smsync") -> dict:
    return make_entry(_mcp(client), name, url, env_var)


def project_paths(root: Path) -> dict[str, Path]:
    return {k: root / a.mcp.project for k, a in agents.AGENTS.items() if a.mcp and a.mcp.project}


def user_paths() -> dict[str, Path]:
    return {k: a.mcp.user() for k, a in agents.AGENTS.items() if a.mcp and a.mcp.user}


# ------------------------------------------------------------------ snippets
def _yaml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return json.dumps(v, ensure_ascii=False)  # a JSON string is a valid YAML double-quoted scalar


def _yaml(obj, indent: int = 0) -> list[str]:
    pad = "  " * indent
    out = []
    for k, v in obj.items():
        if isinstance(v, dict):
            out += [f"{pad}{k}:"] + _yaml(v, indent + 1)
        elif isinstance(v, list):
            out.append(f"{pad}{k}: [{', '.join(_yaml_scalar(x) for x in v)}]")
        else:
            out.append(f"{pad}{k}: {_yaml_scalar(v)}")
    return out


def snippet(client: str, entries: dict[str, dict]) -> str:
    """Text to paste into the client's file for these {name: entry} servers."""
    m = _mcp(client)
    if m.render:
        return m.render(entries)
    if m.fmt == "yaml":
        doc: dict = {}
        box = doc
        for k in m.container:
            box = box.setdefault(k, {})
        box.update(entries)
        return "\n".join(_yaml(doc)) + "\n"
    if m.fmt == "toml-array":
        return "\n".join(_toml_table(m.container, None, e, array=True) for e in entries.values())
    if m.fmt == "toml":
        return "\n".join(_toml_table(m.container, n, e) for n, e in entries.items())
    doc = {}
    box = doc
    for k in m.container:
        box = box.setdefault(k, {})
    box.update(entries)
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


# ------------------------------------------------------------------ JSON
def merge_entry(path: Path, client: str, name: str, entry: dict | None, dry: bool = False) -> str:
    """Insert/replace (or remove when entry is None) one server entry. Returns a status word."""
    return _merge_entries(path, client, {name: entry}, dry)


def remove_if_unchanged(path: Path, client: str, name: str, original: dict) -> str:
    """Check the exact entry in the same snapshot we will edit, including client-only fields."""
    m = _mcp(client)
    if m.user is None or m.user() != path:
        raise SmsyncError("client config path changed since scan; original kept")
    return _merge_entries(path, client, {name: None}, False, expected={name: original})


def _merge_entries(
    path: Path, client: str, entries: dict[str, dict | None], dry: bool, *, expected: dict | None = None
) -> str:
    m = _mcp(client)
    original_bytes = path.read_bytes() if path.exists() else None
    raw = (original_bytes or b"").decode("utf-8")
    if expected is not None:
        doc = tomllib.loads(raw) if m.fmt == "toml" else json.loads(raw or "{}")
        box = _dig(doc, m.container)
        if not isinstance(box, dict) or any(box.get(k) != v for k, v in expected.items()):
            raise SmsyncError(
                "entry changed since scan; original kept. Compare the entries with `smsync import mcp --dry-run`"
            )
    text = raw
    statuses = []
    for name, entry in entries.items():
        if m.fmt == "toml":
            status, text = _edit_toml(path, text, name, entry, m.container)
        else:
            status, text = _edit_json(path, text, client, name, entry)
        statuses.append(status)
    if not dry and text != raw:
        _write_with_backup(path, text, original_bytes)
    return statuses[0] if len(set(statuses)) == 1 else ",".join(statuses)


def _edit_json(path: Path, raw: str, client: str, name: str, entry: dict | None) -> tuple[str, str]:
    m = _mcp(client)
    if m.fmt != "json":
        raise SmsyncError(
            f"{path}: smsync does not edit {m.fmt} files; paste this by hand:\n{snippet(client, {name: entry})}"
        )
    if raw.strip():
        try:
            doc = json.loads(raw)
        except ValueError:
            raise SmsyncError(
                f"{path} is not plain JSON (comments/JSONC?); add this entry by hand:\n{snippet(client, {name: entry})}"
            ) from None
    else:
        doc = dict(m.new_doc)
    if not isinstance(doc, dict):
        raise SmsyncError(f"{path}: top level is not a JSON object; fix or remove the file first")
    box = doc
    for k in m.container:
        box = box.setdefault(k, {})
        if not isinstance(box, dict):
            raise SmsyncError(f"{path}: '{k}' is not an object")
    if entry is None:
        if name not in box:
            return "absent", raw
        del box[name]
        status = "removed"
    else:
        if box.get(name) == entry:
            return "unchanged", raw
        status = "updated" if name in box else "added"
        box[name] = entry
    return status, json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def _write_with_backup(path: Path, text: str, original_bytes: bytes | None) -> None:
    if original_bytes is not None:
        transfer.backup(transfer.backup_dir("client-config"), {path.parent.name + "__" + path.name: original_bytes})
        mode = path.stat().st_mode & 0o7777
    else:
        mode = 0o644
    if (path.read_bytes() if path.exists() else None) != original_bytes:
        raise SmsyncError(f"{path}: changed during update; retry after review")
    atomic_write(path, text.encode(), mode)


# ------------------------------------------------------------------ TOML
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_HEADER = re.compile(r"^\s*\[\[?\s*(?P<path>[^\]]*?)\s*\]\]?\s*(#.*)?$")


def _toml_key(k: str) -> str:
    return k if _BARE_KEY.fullmatch(k) else json.dumps(k)


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v)  # a JSON string is a valid TOML basic string
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise ValueError(f"unsupported TOML value: {v!r}")


def _toml_table(container: tuple[str, ...], name: str | None, entry: dict, array: bool = False) -> str:
    path = ".".join(_toml_key(k) for k in (*container, *([name] if name else [])))
    lines = [f"[[{path}]]" if array else f"[{path}]"]
    sub = []
    for k, v in entry.items():
        if array and isinstance(v, dict):  # [[a]] + [a.auth] reads better than an inline table
            sub += ["", f"[{path}.{_toml_key(k)}]"] + [f"{_toml_key(x)} = {_toml_value(y)}" for x, y in v.items()]
        else:
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
    return "\n".join(lines + sub) + "\n"


def _header_path(line: str) -> list[str] | None:
    """Dotted key path of a table header line, or None when the line is not a header."""
    m = _HEADER.match(line)
    if not m:
        return None
    try:
        doc = tomllib.loads(f"{m.group('path')} = 0")
    except tomllib.TOMLDecodeError:
        return None
    out = []
    while isinstance(doc, dict) and len(doc) == 1:
        k, doc = next(iter(doc.items()))
        out.append(k)
    return out


def _dig(doc: dict, keys: tuple[str, ...]):
    for k in keys:
        if not isinstance(doc, dict):
            return None
        doc = doc.get(k, {})
    return doc


def merge_toml_entry(
    path: Path, name: str, entry: dict | None, dry: bool = False, container: tuple[str, ...] = ("mcp_servers",)
) -> str:
    """Insert/replace/remove the `[<container>.<name>]` table, leaving the rest of the file as written.

    Only that table (and its sub-tables) is rewritten; comments and formatting elsewhere survive.
    The result is re-parsed and must equal the expected document, otherwise nothing is written.
    """
    original_bytes = path.read_bytes() if path.exists() else None
    raw = (original_bytes or b"").decode("utf-8")
    status, text = _edit_toml(path, raw, name, entry, container)
    if not dry and raw != text:
        _write_with_backup(path, text, original_bytes)
    return status


def _edit_toml(path: Path, raw: str, name: str, entry: dict | None, container: tuple[str, ...]) -> tuple[str, str]:
    where = ".".join((*container, name))
    manual = _toml_table(container, name, entry) if entry is not None else f"(remove [{where}])"
    try:
        doc = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as e:
        raise SmsyncError(f"{path}: invalid TOML ({e}); add this by hand:\n{manual}") from None
    servers = _dig(doc, container)
    if not isinstance(servers, dict):
        raise SmsyncError(f"{path}: '{'.'.join(container)}' is not a table")
    if entry is None and name not in servers:
        return "absent", raw
    if entry is not None and servers.get(name) == entry:
        return "unchanged", raw
    status = "removed" if entry is None else ("updated" if name in servers else "added")

    ours_path = [*container, name]
    out: list[str] = []
    ours = placed = False
    for line in raw.splitlines(keepends=True):
        hp = _header_path(line)
        if hp is not None:
            ours = hp[: len(ours_path)] == ours_path
            if ours and not placed:
                placed = True
                if entry is not None:
                    out.append(_toml_table(container, name, entry) + "\n")
        if not ours:
            out.append(line)
    text = "".join(out)
    if text.strip():
        text = text.rstrip("\n") + "\n"
    if entry is not None and not placed:
        text += ("\n" if text.strip() else "") + _toml_table(container, name, entry)

    def prune(d: dict) -> dict:  # tables left empty by a removal are not worth comparing
        return {k: (prune(v) if isinstance(v, dict) else v) for k, v in d.items() if v != {}}

    expected = copy.deepcopy(doc)
    box = expected
    for k in container:
        box = box.setdefault(k, {})
    if entry is None:
        box.pop(name, None)
    else:
        box[name] = entry
    try:
        got = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        got = None
    if got is None or prune(got) != prune(expected):
        raise SmsyncError(f"{path}: could not edit [{where}] safely; change it by hand:\n{manual}")
    return status, text


# ------------------------------------------------------------------ writers
def server_entries(name: str, groups: list[str]) -> list[tuple[str, str]]:
    """(entry name, group) pairs: the first group gets `name`, the others `name-<group>`."""
    return [(name if i == 0 else f"{name}-{g}", g) for i, g in enumerate(groups)]


def _write(client: str, path: Path, name: str, hub_url: str, groups: list[str], env_var: str | None, dry: bool) -> str:
    """All of one client's entries into one file; returns the combined status."""
    m = _mcp(client)
    entries = {n: make_entry(m, n, group_url(hub_url, g), env_var) for n, g in server_entries(name, groups)}
    if m.fmt not in ("json", "toml"):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        urls = [e.get("url") or e.get("uri") for e in entries.values()]
        if text and all(u in text for u in urls):
            return "present"  # good enough for a file smsync only ever suggests edits to
        log(f"{agents.get(client).name}: add this to {path} by hand:\n{snippet(client, entries)}")
        return "manual"
    return _merge_entries(path, client, entries, dry)


def write_project(
    root: Path, enabled: dict, hub_url: str, groups: list[str] | str, env_var: str, name: str, dry: bool = False
) -> list[tuple[str, Path, str]]:
    groups = [groups] if isinstance(groups, str) else groups
    out = []
    for client, path in project_paths(root).items():
        if enabled.get(client):
            out.append((client, path, _write(client, path, name, hub_url, groups, env_var, dry)))
    return out


def write_user(
    clients: list[str], hub_url: str, groups: list[str] | str, env_var: str, name: str, dry: bool = False
) -> list[tuple[str, str, str]]:
    groups = [groups] if isinstance(groups, str) else groups
    out = []
    for client in clients:
        m = _mcp(client)
        if m.user_cli:
            for entry_name, g in server_entries(name, groups):
                entry = make_entry(m, entry_name, group_url(hub_url, g), env_var)
                out.append((client, f"claude mcp {entry_name} (user scope)", _claude_user(entry_name, entry, dry)))
        elif m.user:
            path = m.user()
            out.append((client, str(path), _write(client, path, name, hub_url, groups, env_var, dry)))
    return out


def _claude_user(name: str, entry: dict, dry: bool) -> str:
    """Claude Code keeps user-scope servers in ~/.claude.json; use its CLI instead of editing that file."""
    cmd = ["claude", "mcp", "add-json", "--scope", "user", name, json.dumps(entry)]
    if not shutil.which("claude"):
        log("claude CLI not found; run this yourself:", " ".join(cmd[:-1]), f"'{cmd[-1]}'")
        return "manual"
    old = _claude_user_entry(name)
    if old is None:
        exists = subprocess.run(["claude", "mcp", "get", name], capture_output=True).returncode == 0
        if exists:  # defined elsewhere (or ~/.claude.json unreadable): leave it alone
            log(f"Claude Code already has an MCP server named {name!r} outside the user scope; leaving it")
            return "exists"
    elif old == entry:
        return "unchanged"
    if dry:
        return "would update" if old is not None else "would run claude mcp add-json"
    if old is not None:
        r = subprocess.run(["claude", "mcp", "remove", "--scope", "user", name], capture_output=True, text=True)
        if r.returncode != 0:
            raise SmsyncError(f"claude mcp remove failed: {r.stderr.strip() or r.stdout.strip()}")
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        if old is not None:  # never leave the user without the entry they had
            subprocess.run(["claude", "mcp", "add-json", "--scope", "user", name, json.dumps(old)], capture_output=True)
        raise SmsyncError(f"claude mcp add-json failed: {r.stderr.strip() or r.stdout.strip()}")
    return "updated" if old is not None else "added"


def claude_config_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home()) / ".claude.json"


def _claude_user_entry(name: str) -> dict | None:
    """The user-scope entry in Claude Code's active configuration."""
    path = claude_config_path()
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        return None
    e = servers.get(name)
    return e if isinstance(e, dict) else None
