"""Version history of the local store: the store directory is a git repository.

Every sync cycle commits twice, only when something changed:

* before the cycle: edits made on this machine since the last cycle ("edit NAME"), so a download
  can never overwrite a local version that is not in the history;
* after the cycle: what the sync did ("download NAME", "upload NAME", "delete-store NAME", ...).

Commits are local; nothing is pushed. Git is optional: without it (or with ``history = false``)
the store works exactly as before.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from pathlib import Path

from .util import SmsyncError, warn

GITIGNORE = "__pycache__/\n*.pyc\n.DS_Store\n*.swp\n*~\n.smsync-*\n"


def host() -> str:
    return socket.gethostname().split(".")[0] or "localhost"


class History:
    def __init__(self, root: Path, enabled: bool = True, dry_run: bool = False):
        self.root = root
        self.enabled = enabled and not dry_run and shutil.which("git") is not None
        self.failed = False  # warn only once per process

    # ------------------------------------------------------------------ git plumbing
    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")
        cmd = [
            "git",
            "-c", f"user.name=smsync@{host()}",
            "-c", f"user.email=smsync@{host()}",
            "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.quotepath=false",
            *args,
        ]  # fmt: skip
        r = subprocess.run(cmd, cwd=self.root, env=env, capture_output=True, text=True)
        if check and r.returncode != 0:
            raise SmsyncError(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
        return r

    def ensure(self) -> bool:
        if not self.enabled or not self.root.is_dir():
            return False
        if not (self.root / ".git").exists():
            self.git("init", "-q")
            self.git("symbolic-ref", "HEAD", "refs/heads/main")
            (self.root / ".gitignore").write_text(GITIGNORE)
        return True

    # ------------------------------------------------------------------ commits
    def changed_skills(self) -> list[str]:
        r = self.git("status", "--porcelain", "-z", "--untracked-files=all")
        names = set()
        for entry in r.stdout.split("\0"):
            path = entry[3:]
            if path and "/" in path:
                names.add(path.split("/", 1)[0])
        return sorted(names)

    def commit(self, subject: str) -> bool:
        """Commit everything in the store if anything changed. Never raises."""
        try:
            if not self.ensure():
                return False
            self.git("add", "-A")
            if self.git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return False
            if self.git("rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
                subject = "initial snapshot"
            self.git("commit", "-q", "-m", f"{subject}\n\nhost: {host()}")
            return True
        except Exception as e:  # history must never break syncing
            if not self.failed:
                warn(f"[history] commit failed (history paused for this run): {e}")
                self.failed = True
            self.enabled = False
            return False

    def snapshot_local(self) -> bool:
        """Before a cycle: record edits made on this machine."""
        if not self.ensure():
            return False
        try:
            names = self.changed_skills()
        except Exception:
            names = []
        if not names:
            return False
        return self.commit("edit " + ", ".join(names))

    def record(self, actions: list) -> bool:
        """After a cycle: record what the sync changed."""
        if not self.ensure():
            return False
        kinds = [str(a) for a in actions]
        try:
            names = self.changed_skills()
        except Exception:
            names = []
        if not names and not kinds:
            return False
        return self.commit("; ".join(kinds) if kinds else "sync " + ", ".join(names))

    def record_variant(self, name: str, files: dict[str, bytes], subject: str) -> str | None:
        """Commit `files` as skill NAME without touching the working tree; returns the short commit.

        `smsync import` keeps every copy it did not choose this way: the copy becomes a commit that
        `smsync restore NAME REV` can bring back. The next cycle's snapshot commits the real content
        on top again. Never raises (history is a convenience).
        """
        import tempfile

        try:
            if self.enabled:
                self.root.mkdir(parents=True, exist_ok=True)
            if not self.ensure():
                return None
            self.commit("edit " + name)  # whatever is in the store now is in the history first
            with tempfile.TemporaryDirectory() as td:
                env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
                env.update(GIT_INDEX_FILE=os.path.join(td, "index"), GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")

                def g(*args: str, data: bytes | None = None) -> str:
                    cmd = [
                        "git",
                        "-c", f"user.name=smsync@{host()}",
                        "-c", f"user.email=smsync@{host()}",
                        "-c", "commit.gpgsign=false",
                        *args,
                    ]  # fmt: skip
                    r = subprocess.run(cmd, cwd=self.root, env=env, input=data, capture_output=True)
                    if r.returncode != 0:
                        raise SmsyncError(f"git {args[0]} failed: {r.stderr.decode(errors='replace').strip()}")
                    return r.stdout.decode().strip()

                has_head = self.git("rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0
                if has_head:
                    g("read-tree", "HEAD")
                    g("rm", "-r", "-q", "--cached", "--ignore-unmatch", f"{name}/")
                for rel in sorted(files):
                    if "\n" in rel or rel.startswith("/") or ".." in rel.split("/"):
                        continue
                    blob = g("hash-object", "-w", "--stdin", data=files[rel])
                    mode = "100755" if files[rel].startswith(b"#!") else "100644"
                    g("update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}/{rel}")
                tree = g("write-tree")
                if has_head and tree == g("rev-parse", "HEAD^{tree}"):
                    return g("rev-parse", "--short", "HEAD")  # that exact content is already there
                args = ["commit-tree", tree, "-m", f"{subject}\n\nhost: {host()}"]
                if has_head:
                    args[2:2] = ["-p", "HEAD"]
                commit = g(*args)
                g("update-ref", "HEAD", commit)
            # the working tree still holds the current content; bring the real index in step with HEAD
            self.git("read-tree", "HEAD", check=False)
            return commit[:7]
        except Exception as e:
            warn(f"[history] could not record {name} ({subject}): {e}")
            return None

    # ------------------------------------------------------------------ user commands
    def log(self, name: str | None, patch: bool, limit: int) -> str:
        if not self.ensure():
            raise SmsyncError("no history (git missing or `history = false`)")
        if self.git("rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
            return ""
        args = ["log", f"-n{limit}", "--date=format:%Y-%m-%d %H:%M", "--format=%h  %ad  %s"]
        if patch:
            args += ["-p", "--stat"]
        if name:
            args += ["--", f"{name}/"]
        return self.git(*args).stdout

    def restore(self, name: str, rev: str) -> None:
        """Put NAME back to its content at REV; the next sync uploads it."""
        if not self.ensure():
            raise SmsyncError("no history (git missing or `history = false`)")
        if self.git("cat-file", "-e", f"{rev}:{name}/SKILL.md", check=False).returncode != 0:
            raise SmsyncError(f"{name} does not exist at {rev} (see `smsync history {name}`)")
        self.commit("edit " + name)  # keep the current version in the history first
        target = self.root / name
        if target.exists():
            shutil.rmtree(target)
        self.git("checkout", rev, "--", f"{name}/")
        short = self.git("rev-parse", "--short", rev).stdout.strip()
        self.commit(f"restore {name} to {short}")
