"""Small shared helpers: paths, logging, hashing, atomic writes."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

APP = "smsync"


class SmsyncError(Exception):
    """Expected, user-facing error (printed without a traceback)."""


# ----------------------------------------------------------------- paths
def _xdg(var: str, default: str) -> Path:
    v = os.environ.get(var)
    return Path(v).expanduser() if v else Path(default).expanduser()


def config_dir() -> Path:
    if os.environ.get("SMSYNC_CONFIG_DIR"):
        return Path(os.environ["SMSYNC_CONFIG_DIR"]).expanduser()
    return _xdg("XDG_CONFIG_HOME", "~/.config") / APP


def data_dir() -> Path:
    if os.environ.get("SMSYNC_DATA_DIR"):
        return Path(os.environ["SMSYNC_DATA_DIR"]).expanduser()
    return _xdg("XDG_DATA_HOME", "~/.local/share") / APP


def expand(p: str | os.PathLike | None) -> Path | None:
    if p is None:
        return None
    return Path(os.path.expandvars(str(p))).expanduser()


# ----------------------------------------------------------------- logging
_verbose = False


def set_verbose(v: bool) -> None:
    global _verbose
    _verbose = v


def log(*parts: Any) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


def debug(*parts: Any) -> None:
    if _verbose:
        log("debug:", *parts)


def warn(*parts: Any) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "warning:", *parts, file=sys.stderr, flush=True)


# ----------------------------------------------------------------- hashing
def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def digest_map(m: dict[str, str] | None) -> str | None:
    if m is None:
        return None
    return sha256_bytes(json.dumps(m, sort_keys=True).encode())


def match_any(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) for p in patterns)


# ----------------------------------------------------------------- files
def atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def write_json(path: Path, obj: Any, mode: int | None = None) -> None:
    atomic_write(path, json_bytes(obj), mode)


def check_private(path: Path) -> None:
    """Warn when a secrets file is readable by group/others."""
    try:
        if path.stat().st_mode & 0o077:
            warn(f"{path} is accessible by other users; run: chmod 600 {path}")
    except FileNotFoundError:
        pass
