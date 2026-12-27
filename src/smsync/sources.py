"""Where skills came from, and fetching them again: `smsync skill add / check / update / source`.

Records live in ``<data>/state/sources.json``::

    {"skills": {"NAME": {"repo": "owner/repo", "ref": "main" | null, "path": "skills/NAME",
                         "commit": "<sha>", "base": {"SKILL.md": "<sha256>", ...}}}}

``base`` is the content as fetched at ``commit``: `update` compares it with the store (local edits?)
and with the new upstream content, and never overwrites local edits silently.

Fetching avoids the GitHub REST API (60 requests/hour without a token, often exhausted behind
shared proxies): the commit comes from ``git ls-remote``, the files from the codeload tarball of
that exact commit. Sources installed by the skills.sh CLI (``npx skills``) are picked up from its
lock files (``~/.agents/.skill-lock.json``, ``$XDG_STATE_HOME/skills/.skill-lock.json`` and a
project's ``skills-lock.json``).
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from . import __version__
from .localfs import frontmatter_name, safe_rel, valid_name
from .util import SmsyncError, data_dir, read_json, sha256_bytes, write_json

MAX_TARBALL = 200 * 1024 * 1024
MAX_SKILL_BYTES = 20 * 1024 * 1024
_SHA = re.compile(r"^[0-9a-f]{40}$")


@dataclass
class Spec:
    repo: str  # owner/repo
    skill: str | None  # skill name (None: the repo's only skill, or one named like the repo)
    ref: str | None = None  # branch/tag/commit; None = default branch
    path: str | None = None  # directory inside the repo, if known

    def label(self) -> str:
        return f"{self.repo}@{self.skill}" if self.skill else self.repo

    def url(self) -> str:
        if self.path is not None:
            return f"https://github.com/{self.repo}/tree/{self.ref or 'HEAD'}/{self.path}".rstrip("/")
        return f"https://github.com/{self.repo}"


def parse_spec(spec: str) -> Spec:
    """OWNER/REPO[@SKILL], https://skills.sh/OWNER/REPO/SKILL, https://github.com/O/R[/tree/REF/DIR]."""
    s = spec.strip()
    if s.startswith(("https://skills.sh/", "https://www.skills.sh/")):
        parts = [p for p in s.split("://", 1)[1].split("/", 1)[1].strip("/").split("/") if p]
        if len(parts) != 3:
            raise SmsyncError("expected a skills.sh URL like https://skills.sh/OWNER/REPO/SKILL")
        return Spec(f"{parts[0]}/{parts[1]}", unquote(parts[2]))
    if s.startswith("https://github.com/"):
        parts = [unquote(p) for p in s.split("https://github.com/", 1)[1].strip("/").split("/") if p]
        if len(parts) < 2:
            raise SmsyncError("expected https://github.com/OWNER/REPO[/tree/REF/DIRECTORY]")
        repo = f"{parts[0]}/{parts[1].removesuffix('.git')}"
        if len(parts) == 2:
            return Spec(repo, None)
        if parts[2] != "tree" or len(parts) < 4:
            raise SmsyncError("expected a GitHub directory URL like https://github.com/OWNER/REPO/tree/REF/DIRECTORY")
        path = "/".join(parts[4:])
        return Spec(repo, PurePosixPath(path).name if path else None, parts[3], path)
    m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})(?:@([A-Za-z0-9][A-Za-z0-9._-]*))?", s)
    if not m or ".." in m.group(2):
        raise SmsyncError("expected OWNER/REPO[@SKILL], a skills.sh URL or a GitHub URL")
    return Spec(f"{m.group(1)}/{m.group(2)}", m.group(3))


# ------------------------------------------------------------------ fetching
def resolve_commit(repo: str, ref: str | None) -> str:
    if ref and _SHA.match(ref):
        return ref
    url = f"https://github.com/{repo}.git"
    try:
        r = subprocess.run(
            ["git", "ls-remote", url, ref or "HEAD"],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except FileNotFoundError:
        raise SmsyncError("git is needed to look up GitHub commits") from None
    except subprocess.TimeoutExpired:
        raise SmsyncError(f"git ls-remote {url} timed out") from None
    if r.returncode != 0:
        raise SmsyncError(f"cannot read {url}: {(r.stderr or r.stdout).strip()}")
    lines = [ln.split("\t") for ln in r.stdout.splitlines() if "\t" in ln]
    if not lines:
        raise SmsyncError(f"{repo}: no ref {ref or 'HEAD'!r}")
    if ref:  # prefer an exact branch, then a tag (peeled ^{} first)
        for want in (f"refs/heads/{ref}", f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", ref):
            for sha, name in lines:
                if name == want:
                    return sha
    return lines[0][0]


def _download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"smsync/{__version__}"})
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok and url.startswith("https://codeload.github.com/"):
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read(MAX_TARBALL + 1)
    except urllib.error.HTTPError as e:
        raise SmsyncError(f"download failed: {url} (HTTP {e.code})") from None
    except urllib.error.URLError as e:
        raise SmsyncError(f"download failed: {url} ({e.reason})") from None
    if len(data) > MAX_TARBALL:
        raise SmsyncError(f"{url}: archive larger than {MAX_TARBALL // 2**20} MB")
    return data


def repo_files(repo: str, commit: str) -> dict[str, bytes]:
    """Every regular file of the repo at `commit`, by POSIX path."""
    data = _download(f"https://codeload.github.com/{repo}/tar.gz/{commit}")
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            parts = m.name.split("/", 1)
            if len(parts) != 2 or not safe_rel(parts[1]):
                continue
            fh = tf.extractfile(m)
            if fh is not None:
                out[parts[1]] = fh.read()
    return out


def find_skill_dir(files: dict[str, bytes], skill: str | None, repo: str) -> str:
    """The directory (relative, "" = repo root) holding the wanted skill's SKILL.md."""
    dirs = {}
    for p, b in files.items():
        if PurePosixPath(p).name == "SKILL.md":
            d = str(PurePosixPath(p).parent)
            dirs["" if d == "." else d] = frontmatter_name(b.decode("utf-8", "replace"))
    if not dirs:
        raise SmsyncError(f"{repo}: no SKILL.md in the repository")
    want = skill or PurePosixPath(repo).name
    by_name = [d for d, n in dirs.items() if n == want]
    by_dir = [d for d in dirs if PurePosixPath(d).name == want]
    for cands in (by_name, by_dir):
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:  # prefer the shortest path (skills/x over examples/skills/x)
            return sorted(cands, key=lambda d: (d.count("/"), d))[0]
    if skill is None and len(dirs) == 1:
        return next(iter(dirs))
    names = sorted(n or d for d, n in dirs.items())
    raise SmsyncError(f"{repo}: no skill named {want!r}; skills there: {', '.join(names)}")


def fetch(spec: Spec, commit: str | None = None) -> tuple[str, str, str, dict[str, bytes]]:
    """Returns (skill name, commit, path in repo, files)."""
    commit = commit or resolve_commit(spec.repo, spec.ref)
    files = repo_files(spec.repo, commit)
    path = spec.path if spec.path is not None else find_skill_dir(files, spec.skill, spec.repo)
    prefix = f"{path}/" if path else ""
    if f"{prefix}SKILL.md" not in files:
        raise SmsyncError(f"{spec.repo}@{commit[:7]}: no SKILL.md in {path or 'the repository root'}")
    skill = {p[len(prefix) :]: b for p, b in files.items() if p.startswith(prefix)}
    skill = {p: b for p, b in skill.items() if not p.startswith(".git/")}
    if sum(len(b) for b in skill.values()) > MAX_SKILL_BYTES:
        raise SmsyncError(f"{spec.label()}: skill larger than {MAX_SKILL_BYTES // 2**20} MB")
    name = frontmatter_name(skill["SKILL.md"].decode("utf-8", "replace")) or ""
    if not valid_name(name):
        raise SmsyncError(f"{spec.label()}: SKILL.md has no valid 'name' ({name!r})")
    return name, commit, path, skill


def digests(files: dict[str, bytes]) -> dict[str, str]:
    return {p: sha256_bytes(b) for p, b in files.items()}


# ------------------------------------------------------------------ records
def sources_path() -> Path:
    return data_dir() / "state" / "sources.json"


class Sources:
    def __init__(self, path: Path | None = None):
        self.path = path or sources_path()
        self.doc = read_json(self.path, None) or {}
        self.doc.setdefault("skills", {})

    @property
    def skills(self) -> dict[str, dict]:
        return self.doc["skills"]

    def get(self, name: str) -> dict | None:
        return self.skills.get(name)

    def set(self, name: str, repo: str, ref: str | None, path: str, commit: str | None, base: dict | None) -> None:
        self.skills[name] = {"repo": repo, "ref": ref, "path": path, "commit": commit, "base": base}

    def drop(self, name: str) -> None:
        self.skills.pop(name, None)

    def save(self) -> None:
        write_json(self.path, self.doc)


# ------------------------------------------------------------------ skills.sh lock files
def skills_cli_locks(project_dirs: list[Path] | None = None) -> list[Path]:
    out = [Path.home() / ".agents" / ".skill-lock.json"]
    if os.environ.get("XDG_STATE_HOME"):
        out.append(Path(os.environ["XDG_STATE_HOME"]).expanduser() / "skills" / ".skill-lock.json")
    for d in project_dirs or []:
        out.append(d / "skills-lock.json")
    return [p for p in out if p.is_file()]


def from_skills_cli_lock(paths: list[Path]) -> dict[str, dict]:
    """{skill name: {repo, ref, path, commit}} for GitHub entries of skills.sh lock files."""
    out: dict[str, dict] = {}
    for p in paths:
        doc = read_json(p, {}) or {}
        for name, e in (doc.get("skills") or {}).items():
            if not isinstance(e, dict) or str(e.get("sourceType") or "") != "github":
                continue
            src = str(e.get("source") or "")
            if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", src):
                continue
            sp = str(e.get("skillPath") or "")
            if sp.endswith("SKILL.md"):
                sp = str(PurePosixPath(sp).parent)
            sp = "" if sp in (".", "") else sp.strip("/")
            out[name] = {"repo": src, "ref": e.get("ref") or None, "path": sp, "commit": e.get("commit") or None}
    return out
