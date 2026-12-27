"""Local skills directory: scanning, hashing, writing."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path, PurePosixPath

from .util import atomic_write, match_any, sha256_bytes

_FM = re.compile(r"^﻿?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)
# Skill names become directory names: keep them boring.
VALID_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def valid_name(name: str) -> bool:
    return bool(VALID_NAME.match(name)) and ".." not in name


def safe_rel(rel: str) -> bool:
    """True if `rel` is a plain relative POSIX path that stays inside its root."""
    if not rel or "\\" in rel or "\x00" in rel or rel.startswith("/"):
        return False
    parts = PurePosixPath(rel).parts
    return bool(parts) and all(p not in ("", ".", "..") for p in parts) and not re.match(r"^[A-Za-z]:", rel)


def frontmatter_name(text: str) -> str | None:
    m = _FM.match(text)
    if not m:
        return None
    for line in m.group(1).splitlines():
        if line.startswith("name:"):
            return line[5:].strip().strip("'\"") or None
    return None


def interrupted_edit(record: dict, current: dict[str, str]) -> bool:
    """A partially applied write can contain only old or intended values, including absence."""
    before, target = record["before"], record["target"]
    return any(
        current.get(path) not in (before.get(path), target.get(path))
        for path in current.keys() | before.keys() | target.keys()
    )


class SkillDir:
    def __init__(self, root: Path, exclude_files: list[str]):
        self.root = root
        self.exclude_files = exclude_files

    def excluded(self, rel: str) -> bool:
        parts = rel.split("/")
        return match_any(rel, self.exclude_files) or any(match_any(p, self.exclude_files) for p in parts)

    def path(self, name: str) -> Path:
        if not valid_name(name):
            raise ValueError(f"invalid skill name {name!r}")
        return self.root / name

    def dirs(self) -> list[str]:
        """Every visible sub-directory, valid skill or not."""
        if not self.root.is_dir():
            return []
        return sorted(e for e in os.listdir(self.root) if not e.startswith(".") and (self.root / e).is_dir())

    def names(self) -> list[str]:
        """Directories that are valid skills (valid name + SKILL.md)."""
        return [n for n in self.dirs() if valid_name(n) and (self.path(n) / "SKILL.md").is_file()]

    def files(self, name: str) -> list[str]:
        root = self.path(name)
        out: list[str] = []
        seen: set[tuple[int, int]] = set()
        for dp, dns, fns in os.walk(root, followlinks=True):
            st = os.stat(dp)
            if (st.st_dev, st.st_ino) in seen:  # symlink loop
                dns[:] = []
                continue
            seen.add((st.st_dev, st.st_ino))
            reld = os.path.relpath(dp, root).replace(os.sep, "/")
            dns[:] = sorted(d for d in dns if not self.excluded(d if reld == "." else f"{reld}/{d}"))
            for f in sorted(fns):
                rel = f if reld == "." else f"{reld}/{f}"
                if not self.excluded(rel) and os.path.isfile(os.path.join(dp, f)):
                    out.append(rel)
        return out

    def scan(self, name: str) -> dict[str, str]:
        root = self.path(name)
        return {rel: sha256_bytes((root / rel).read_bytes()) for rel in self.files(name)}

    def read_all(self, name: str, rels=None) -> dict[str, bytes]:
        root = self.path(name)
        return {rel: (root / rel).read_bytes() for rel in (rels if rels is not None else self.files(name))}

    def declared_name(self, name: str) -> str | None:
        try:
            return frontmatter_name((self.path(name) / "SKILL.md").read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            return None

    def write_skill(self, name: str, files: dict[str, bytes], keep: set[str] | frozenset = frozenset()) -> None:
        """Make the skill dir contain exactly `files` (+ `keep` + excluded files), editing in place.

        In-place edits keep directory symlinks, file modes and excluded files intact.
        """
        bad = [r for r in files if not safe_rel(r)]
        if bad:
            raise ValueError(f"refusing unsafe paths from the hub: {bad}")
        root = self.path(name)
        root.mkdir(parents=True, exist_ok=True)
        real_root = root.resolve()
        for rel, data in files.items():
            dst = root / rel
            if not str(dst.resolve()).startswith(str(real_root) + os.sep):
                raise ValueError(f"refusing to write outside {root}: {rel}")
            if dst.is_file():
                if dst.read_bytes() == data:
                    continue
                mode = dst.stat().st_mode & 0o7777
            else:
                mode = 0o755 if data.startswith(b"#!") else 0o644
            atomic_write(dst, data, mode)
        for rel in set(self.files(name)) - set(files) - set(keep):
            (root / rel).unlink()
        for dp, _dns, _fns in sorted(os.walk(root), key=lambda t: -len(t[0])):
            rel = os.path.relpath(dp, root).replace(os.sep, "/")
            if Path(dp) != root and not self.excluded(rel) and not os.listdir(dp):
                os.rmdir(dp)

    def remove_skill(self, name: str) -> None:
        p = self.path(name)
        if p.is_symlink():
            p.unlink()
        elif p.exists():
            shutil.rmtree(p)
