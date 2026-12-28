"""Local undo log for a Hub migration, valid until the backend switch."""

from __future__ import annotations

from pathlib import Path

from . import coordination, transfer
from .config import credentials_path
from .localfs import SkillDir, interrupted_edit, safe_rel, valid_name
from .localhub import registry_path
from .mcpconfig import mcp_path
from .util import SmsyncError, atomic_write, config_dir, data_dir, json_bytes, sha256_bytes, write_json


def _paths() -> dict[str, Path]:
    return {p.name: p for p in (mcp_path(), credentials_path(), registry_path(), data_dir() / "state/store.json")}


def _scope(store: SkillDir) -> str:
    return sha256_bytes(json_bytes([str(config_dir().resolve()), str(store.root.resolve()), store.exclude_files]))


def _root(record: dict) -> Path:
    name = record["snapshot"]
    if not valid_name(name):
        raise SmsyncError("invalid migration backup name")
    return data_dir() / "backups" / name


def begin(direction: str, url: str, store: SkillDir) -> None:
    scope = _scope(store)
    if coordination.pending().get("scope", scope) != scope:
        raise SmsyncError("restore the original config directory, store and exclusions before resuming")
    coordination.begin(direction, url, snapshot=transfer.backup_dir(direction).name, scope=scope, files={}, skills={})


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _digest(data: bytes | None) -> str | None:
    return sha256_bytes(data) if data is not None else None


def _changed(name: str) -> SmsyncError:
    return SmsyncError(f"{name}: changed during migration; save edits elsewhere and restore the expected copy first")


def save_json(path: Path, obj: dict) -> None:
    """Record both sides before the atomic replace, keeping the first backup across retries."""
    record = coordination.pending()
    old = _read(path)
    data = json_bytes(obj)
    if old == data:
        return
    if "snapshot" in record:
        if _paths().get(path.name) != path:
            raise SmsyncError(f"unexpected migration path: {path}")
        entry = record["files"].get(path.name)
        current = _digest(old)
        if entry is None:
            if old is not None:
                transfer.backup(_root(record) / "state", {path.name: old})
            entry = record["files"][path.name] = {"before": current}
        elif current not in (entry["before"], entry["previous"], entry["target"]):
            raise _changed(path.name)
        entry.update(previous=current, target=sha256_bytes(data))
        write_json(coordination.journal_path(), record, 0o600)
    elif old is not None and path.name in ("mcp.json", "local-registry.json"):
        transfer.backup(transfer.backup_dir("mcp-json" if path.name == "mcp.json" else "disconnect"), {path.name: old})
    if _read(path) != old:
        raise _changed(path.name)
    atomic_write(path, data, 0o600)


def write_skill(store: SkillDir, name: str, old: dict, files: dict, fallback: Path) -> Path:
    record = coordination.pending()
    before, target = transfer.digests(old), transfer.digests(files)
    dest = fallback / name
    if "snapshot" in record:
        dest = _root(record) / "local" / name
        entry = record["skills"].get(name)
        if entry is None:
            transfer.backup(dest, old)
            record["skills"][name] = {"before": before, "target": target, "existed": store.path(name).exists()}
            write_json(coordination.journal_path(), record, 0o600)
        elif entry["target"] != target or interrupted_edit(entry, before):
            raise SmsyncError(f"{name}: changed since interruption; preview smsync hub cancel --dry-run")
    else:
        transfer.backup(dest, old)
    if record:
        coordination.writing(name, before, target)
    if store.scan(name) != before:
        raise _changed(name)
    store.write_skill(name, files)
    return dest


def switched(record: dict, local: bool) -> bool:
    return record.get("step") == "verified" and local == (record["direction"] == "disconnect")


def _check_skill(store: SkillDir, name: str, entry: dict) -> dict:
    if not valid_name(name) or not all(safe_rel(p) for p in entry["before"]):
        raise SmsyncError("invalid skill path in migration record")
    actual = store.scan(name)
    if interrupted_edit(entry, actual):
        raise _changed(name)
    return actual


def _check_file(path: Path, entry: dict) -> str | None:
    actual = _digest(_read(path))
    if actual not in (entry["before"], entry["previous"], entry["target"]):
        raise _changed(path.name)
    return actual


def cancel(record: dict, store: SkillDir, *, apply: bool) -> None:
    """Validate the full batch before touching anything. Retrying an interrupted undo is safe."""
    if "snapshot" not in record:
        raise SmsyncError("no recovery snapshot for this older migration; " + coordination.guidance(record))
    if _scope(store) != record["scope"]:
        raise SmsyncError("restore the original config directory, store and exclusions before cancelling")
    root = _root(record)
    skills, files = {}, {}
    for name, entry in record["skills"].items():
        _check_skill(store, name, entry)
        saved = {p: _read(root / "local" / name / p) for p in entry["before"]}
        if any(b is None for b in saved.values()) or transfer.digests(saved) != entry["before"]:
            raise SmsyncError(f"{name}: missing or damaged migration backup in {root}")
        skills[name] = saved
    for name, entry in record["files"].items():
        if name not in _paths():
            raise SmsyncError("unknown file in migration record")
        path = _paths()[name]
        _check_file(path, entry)
        saved = _read(root / "state" / name)
        if _digest(saved) != entry["before"]:
            raise SmsyncError(f"{name}: missing or damaged migration backup in {root}")
        files[path] = saved
    if not apply:
        return
    coordination.checkpoint("cancelling")
    for name, content in skills.items():
        entry = record["skills"][name]
        if _check_skill(store, name, entry) != entry["before"]:
            store.write_skill(name, content)
        directory = store.path(name)
        if not entry["existed"] and directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()
        if store.scan(name) != entry["before"]:
            raise SmsyncError(f"{name}: recovery verification failed")
    for path, data in files.items():
        entry = record["files"][path.name]
        if _check_file(path, entry) != entry["before"]:
            if data is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, data, 0o600)
        if _read(path) != data:
            raise SmsyncError(f"{path}: recovery verification failed")
    coordination.finish()
