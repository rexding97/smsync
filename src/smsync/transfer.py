"""Shared checks for file transfers and recoverable overwrites."""

from __future__ import annotations

import errno
import filecmp
import os
import shutil
import time
from pathlib import Path

from .hub import BinaryFile, file_digests
from .localfs import safe_rel
from .util import SmsyncError, data_dir, sha256_bytes


def backup_dir(reason: str, root: Path | None = None) -> Path:
    return (root or data_dir() / "backups") / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}-{reason}"


def backup(dest: Path, files: dict[str, bytes]) -> None:
    for rel, content in files.items():
        if not safe_rel(rel):
            raise SmsyncError(f"invalid backup path {rel!r}")
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as fh:
            fh.write(content)
    for rel, content in files.items():
        if (dest / rel).read_bytes() != content:
            raise SmsyncError(f"backup verification failed for {rel}")


def archive(source: Path, dest: Path) -> None:
    """Preserve an entire directory, including excluded files and symlinks."""
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest.parent.chmod(0o700)
    if dest.exists():
        raise SmsyncError(f"backup already exists at {dest}")
    try:
        source.rename(dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise

        def copy_checked(src, dst):
            result = shutil.copy2(src, dst)
            if not filecmp.cmp(src, dst, shallow=False):
                raise SmsyncError(f"backup verification failed for {src}")
            return result

        shutil.copytree(source, dest, symlinks=True, copy_function=copy_checked)
        shutil.rmtree(source)


def hub_files(hub, skill: dict) -> tuple[dict[str, bytes], dict[str, str]]:
    files, missing = {}, {}
    for path, digest in file_digests(skill).items():
        if not safe_rel(path):
            raise SmsyncError(f"invalid Hub file path {path!r}")
        try:
            data = hub.get_file(skill["id"], path)
        except BinaryFile:
            missing[path] = digest
            continue
        if sha256_bytes(data) != digest:
            raise SmsyncError(f"digest mismatch for {path}; retry sync with fresh Hub metadata")
        files[path] = data
    return files, missing


def complete_files(hub, skill: dict, local: dict[str, bytes]) -> dict[str, bytes]:
    files, missing = hub_files(hub, skill)
    for path, digest in missing.items():
        if path not in local or sha256_bytes(local[path]) != digest:
            raise SmsyncError(f"{skill['name']}: incomplete backup, missing matching {path}")
        files[path] = local[path]
    if "SKILL.md" not in files:
        raise SmsyncError(f"{skill['name']}: no SKILL.md")
    return files


def digests(files: dict[str, bytes]) -> dict[str, str]:
    return {rel: sha256_bytes(content) for rel, content in files.items()}
