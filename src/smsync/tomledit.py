"""Edit one string-list key of a hand-written TOML file in place (comments and layout are kept).

Used by `smsync skill off/on` (``exclude``) and `smsync group off/on` (``disabled_groups``). Only
single-line arrays are rewritten; a multi-line array is refused with a message saying what to change.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from .util import SmsyncError, atomic_write

_HEADER = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")


def _table_of(line: str) -> str | None:
    m = _HEADER.match(line)
    return m.group(1).strip() if m else None


def _render(values: list[str]) -> str:
    return "[" + ", ".join(json.dumps(v, ensure_ascii=False) for v in values) + "]"


def set_list(path: Path, table: str | None, key: str, values: list[str]) -> None:
    """Set `key = [...]` in `[table]` (None = top level, before the first table)."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    current: str | None = None
    start = None  # index of the first line of the target table's body
    end = len(lines)  # index where the target table ends
    key_re = re.compile(rf"^(\s*){re.escape(key)}\s*=\s*(.*)$")
    hit = None
    if table is None:
        start = 0
    for i, line in enumerate(lines):
        t = _table_of(line) if not line.lstrip().startswith("#") else None
        if t is not None:
            if current == table or (table is None and current is None):
                end = i
                break
            current = t
            if t == table:
                start = i + 1
            continue
        if start is not None and (current == table) and hit is None:
            m = key_re.match(line.rstrip("\n").rstrip("\r"))
            if m:
                hit = i
    if start is None:
        raise SmsyncError(f"{path}: no [{table}] table")
    new_value = _render(values)
    if hit is not None:
        line = lines[hit]
        m = key_re.match(line.rstrip("\r\n"))
        rest = m.group(2)
        if rest.lstrip().startswith("[") and "]" not in rest:
            raise SmsyncError(f"{path}: `{key}` is a multi-line array; set it by hand to {key} = {new_value}")
        # keep a trailing comment
        comment = ""
        close = rest.find("]")
        if close != -1 and "#" in rest[close:]:
            comment = "  " + rest[close:][rest[close:].index("#") :].rstrip()
        nl = "\n" if line.endswith("\n") else ""
        lines[hit] = f"{m.group(1)}{key} = {new_value}{comment}{nl}"
    else:
        # insert after the last non-blank line of the table
        j = end
        while j > start and not lines[j - 1].strip():
            j -= 1
        if j > 0 and not lines[j - 1].endswith("\n"):
            lines[j - 1] += "\n"
        lines.insert(j, f"{key} = {new_value}\n")
    out = "".join(lines)
    try:
        doc = tomllib.loads(out)
    except tomllib.TOMLDecodeError as e:  # never write a file smsync cannot read back
        raise SmsyncError(f"{path}: editing `{key}` would break the file ({e}); change it by hand") from None
    box = doc.get(table, {}) if table else doc
    if box.get(key) != values:
        raise SmsyncError(f"{path}: could not set `{key}`; set it by hand to {key} = {new_value}")
    atomic_write(path, out.encode("utf-8"))


def set_scalar(path: Path, key: str, value: str | bool | None) -> None:
    set_scalars(path, {key: value})


def set_scalars(path: Path, values: dict[str, str | bool | None]) -> None:
    """Validate the complete backend change before replacing the config once."""
    text = path.read_text(encoding="utf-8")
    for key, value in values.items():
        text = _edit_scalar(path, text, key, value)
    atomic_write(path, text.encode("utf-8"))


def _edit_scalar(path: Path, text: str, key: str, value: str | bool | None) -> str:
    lines = text.splitlines(keepends=True)
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    first_table = next((i for i, ln in enumerate(lines) if _table_of(ln) is not None), len(lines))
    hit = next((i for i in range(first_table) if key_re.match(lines[i])), None)
    new = None if value is None else f"{key} = {json.dumps(value)}\n"
    if hit is not None:
        if new is None:
            lines[hit] = "# " + lines[hit]
        else:
            lines[hit] = new
    elif new is not None:
        # after the last top-level line that is not blank (keeps leading comments on top)
        j = first_table
        while j > 0 and not lines[j - 1].strip():
            j -= 1
        if j > 0 and not lines[j - 1].endswith("\n"):
            lines[j - 1] += "\n"
        lines.insert(j, new)
    out = "".join(lines)
    try:
        doc = tomllib.loads(out)
    except tomllib.TOMLDecodeError as e:
        raise SmsyncError(f"{path}: setting `{key}` would break the file ({e}); change it by hand") from None
    if doc.get(key) != value:
        raise SmsyncError(f"{path}: could not set `{key}`; set it by hand")
    return out


def get_list(path: Path, table: str | None, key: str) -> list[str]:
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    box = doc.get(table, {}) if table else doc
    v = box.get(key) or []
    return [v] if isinstance(v, str) else [str(x) for x in v]
