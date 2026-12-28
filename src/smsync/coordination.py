"""Serialize local writers and keep incomplete backend switches visible across restarts."""

from __future__ import annotations

import fcntl
from contextlib import contextmanager

from .localfs import interrupted_edit
from .util import SmsyncError, data_dir, read_json, sha256_bytes, write_json


@contextmanager
def exclusive(name: str = "lock"):
    path = data_dir() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SmsyncError(f"another smsync writer holds {name}; retry after it finishes") from None
        yield


def journal_path():
    return data_dir() / "state" / "migration.json"


def pending() -> dict:
    path = journal_path()
    try:
        record = read_json(path)
    except ValueError:
        raise SmsyncError(f"unreadable migration record at {path}; restore it from backup before continuing") from None
    if record is None and not path.exists():
        return {}
    if (
        not isinstance(record, dict)
        or record.get("direction") not in ("connect", "disconnect")
        or not record.get("step")
        or not record.get("hub")
        or ("snapshot" in record and not {"scope", "skills", "files"} <= record.keys())
    ):
        raise SmsyncError(f"incomplete migration record at {path}; restore it from backup before continuing")
    return record


def guidance(record: dict, *, switched: bool | None = None) -> str:
    if record["step"] == "cancelling":
        return "finish local recovery with smsync hub cancel --dry-run, then smsync hub cancel --yes"
    resume = f"rerun smsync hub {record['direction']} with the same settings"
    if switched is None and record["step"] == "verified":
        return "check smsync status for the active backend and recovery steps"
    if switched:
        return "backend already switched; " + resume + " to finish"
    if "snapshot" not in record:
        return resume + " (older migration without a recovery snapshot)"
    return resume + " or preview offline recovery with smsync hub cancel --dry-run"


def check_ready() -> None:
    record = pending()
    if record:
        raise SmsyncError(f"interrupted hub {record['direction']}; {guidance(record)}")


def same_hub(record: dict, url: str) -> bool:
    return record["hub"] == sha256_bytes(url.rstrip("/").encode())


def check_target(direction: str, url: str) -> None:
    record = pending()
    if record.get("step") == "cancelling":
        raise SmsyncError(guidance(record))
    if record and (record["direction"] != direction or not same_hub(record, url)):
        raise SmsyncError("different migration pending; " + guidance(record))


def begin(direction: str, url: str, **details) -> None:
    check_target(direction, url)
    if not pending():
        identity = sha256_bytes(url.rstrip("/").encode())
        write_json(journal_path(), {"direction": direction, "hub": identity, "step": "started", **details}, 0o600)


def remote_change(action: str) -> None:
    """Keep confirmed remote operations visible for offline recovery. Never record credentials."""
    record = pending()
    if record:
        record.setdefault("remote", []).append(action)
        write_json(journal_path(), record, 0o600)


def checkpoint(step: str) -> None:
    record = pending()
    if record:
        record["step"] = step
        write_json(journal_path(), record, 0o600)


def finish() -> None:
    journal_path().unlink(missing_ok=True)


def writing(name: str, before: dict, target: dict) -> None:
    record = pending()
    record.update(step="writing", name=name, before=before, target=target)
    write_json(journal_path(), record, 0o600)


def partial(name: str, actual: dict, target: dict) -> bool:
    """Only accept mixtures of the interrupted file's old and intended versions."""
    record = pending()
    if record.get("name") != name or record.get("target") != target:
        return False
    return not interrupted_edit(record, actual)
