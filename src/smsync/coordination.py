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
    return read_json(journal_path(), {}) or {}


def check_ready() -> None:
    record = pending()
    if record:
        raise SmsyncError(f"interrupted hub {record['direction']}; rerun that command with the same settings")


def check_target(direction: str, url: str) -> None:
    record = pending()
    identity = sha256_bytes(url.rstrip("/").encode())
    if record and (record["direction"] != direction or record["hub"] != identity):
        raise SmsyncError("different migration pending; resume the original Hub operation first")


def begin(direction: str, url: str) -> None:
    check_target(direction, url)
    if not pending():
        identity = sha256_bytes(url.rstrip("/").encode())
        write_json(journal_path(), {"direction": direction, "hub": identity, "step": "started"}, 0o600)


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
