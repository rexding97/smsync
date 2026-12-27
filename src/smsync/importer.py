"""`smsync import skills`: collect the skills scattered over agent skill dirs into SMsync.

For every skill directory found in the agents' own skill dirs (``agents.skill_sources()``, plus
``--from DIR``) and in the personal view itself:

* identical copies count once; a name that also exists in the store is compared with it;
* copies that differ are a *conflict*: SMsync never picks one by modification time on its own
  (copies, clones and archives reset it). In a terminal it asks; otherwise the skill is skipped and
  listed, unless ``--prefer newest|store|<agent>`` decides;
* every copy that is not chosen is committed to the store history (``smsync restore NAME REV``
  brings it back) and backed up under ``<data>/backups/<stamp>-import/``;
* the chosen copy goes into the personal view (a new skill: the next sync publishes it to the
  view's first group) or over the store copy (a known skill: an ordinary edit);
* the originals are replaced by a symlink to the view, or removed where the agent reads
  ``~/.agents/skills`` anyway (a link there would show the skill twice).

Sources recorded by the skills.sh CLI (``npx skills``) lock files are carried over (``sources.py``).
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import agents, transfer
from .config import View
from .history import History
from .localfs import SkillDir, frontmatter_name, valid_name
from .sources import Sources, digests, from_skills_cli_lock, skills_cli_locks
from .util import SmsyncError, digest_map, log, warn


def _agents_skills() -> Path:
    return Path("~/.agents/skills").expanduser()


@dataclass
class Copy:
    label: str  # agent key, "store", "view" or a directory
    path: Path  # the skill directory as found (may be a symlink)
    files: dict[str, bytes]
    mtime: float
    kind: str  # "store" | "view" | "agent"
    reads_view: bool = False  # the agent also reads the view dir: remove instead of linking

    @property
    def digest(self) -> str:
        return str(digest_map(digests(self.files)))


@dataclass
class Item:
    name: str
    copies: list[Copy] = field(default_factory=list)
    chosen: Copy | None = None
    skip: str = ""  # reason when skipped

    def variants(self) -> dict[str, list[Copy]]:
        out: dict[str, list[Copy]] = {}
        for c in self.copies:
            out.setdefault(c.digest, []).append(c)
        return out

    @property
    def conflict(self) -> bool:
        return len(self.variants()) > 1


def _mtime(path: Path, rels) -> float:
    m = 0.0
    for r in rels:
        try:
            m = max(m, os.stat(path / r).st_mtime)
        except OSError:
            pass
    return m


def _short(p: Path) -> str:
    h = str(Path.home())
    s = str(p)
    return "~" + s[len(h) :] if s.startswith(h) else s


def scan(view: View, store_dir: Path, exclude_files: list[str], extra: list[Path]) -> dict[str, Item]:
    store = SkillDir(store_dir, exclude_files)
    real_store = os.path.realpath(store_dir)
    real_view = os.path.realpath(view.dir)
    items: dict[str, Item] = {}

    def add(name: str, c: Copy) -> None:
        items.setdefault(name, Item(name)).copies.append(c)

    sources = [(k, p, r) for k, p, r in agents.skill_sources()]
    sources += [(_short(p), p.expanduser(), False) for p in extra]
    for label, d, reads_view in sources:
        if not d.is_dir() or os.path.realpath(d) in (real_view, real_store):
            continue
        sd = SkillDir(d, exclude_files)
        for name in sd.names():
            p = d / name
            real = os.path.realpath(p)
            if real.startswith(real_store + os.sep) or real.startswith(real_view + os.sep):
                continue  # already managed by smsync
            if frontmatter_name((p / "SKILL.md").read_text(encoding="utf-8", errors="replace")) != name:
                warn(f"{p}: SKILL.md 'name' differs from the directory name; skipped")
                continue
            rels = sd.files(name)
            add(
                name,
                Copy(
                    label,
                    p,
                    sd.read_all(name, rels),
                    _mtime(p, rels),
                    "agent",
                    reads_view and view.dir == _agents_skills(),
                ),
            )
    # unmanaged real directories in the view itself (the next sync would publish them as they are)
    vd = SkillDir(view.dir, exclude_files)
    for name in vd.names():
        p = view.dir / name
        if p.is_symlink() or name not in items:
            continue
        rels = vd.files(name)
        add(name, Copy("view", p, vd.read_all(name, rels), _mtime(p, rels), "view"))
    store_names = set(store.names())
    for name in list(items):
        if name in store_names:
            rels = store.files(name)
            items[name].copies.insert(
                0, Copy("store", store.path(name), store.read_all(name, rels), _mtime(store.path(name), rels), "store")
            )
    for it in items.values():
        if not valid_name(it.name):
            it.skip = "invalid name"
        elif not it.conflict:
            it.chosen = it.copies[0]
    return items


def choose(it: Item, prefer: str | None, interactive: bool) -> None:
    """Pick the copy to keep for a conflicting item (or mark it skipped)."""
    if not it.conflict or it.skip:
        return
    variants = list(it.variants().values())
    if prefer == "newest":
        it.chosen = max(it.copies, key=lambda c: c.mtime)
        return
    if prefer:
        hit = [c for c in it.copies if c.label == prefer]
        if hit:
            it.chosen = hit[0]
            return
    if not interactive:
        it.skip = "copies differ (choose with --prefer newest|store|<agent>, or run it in a terminal)"
        return
    print(f"\n{it.name}: {len(variants)} different versions")
    base = set(variants[0][0].files)
    for i, group in enumerate(variants, 1):
        c = group[0]
        others = set(c.files) ^ base
        changed = [r for r in c.files if r in variants[0][0].files and c.files[r] != variants[0][0].files[r]]
        diff = f"{len(c.files)} files" + (
            f", differs in {', '.join(sorted(set(changed) | others)[:4])}" if i > 1 else ""
        )
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c.mtime)) if c.mtime else "?"
        where = ", ".join(f"{x.label} ({_short(x.path)})" for x in group)
        print(f"  {i}) {where}\n     modified {when}; {diff}")
    while True:
        try:
            ans = input(f"keep which version of {it.name}? [1-{len(variants)}, s = skip] ").strip().lower()
        except EOFError:
            ans = "s"
        if ans in ("s", "skip", ""):
            it.skip = "skipped"
            return
        if ans.isdigit() and 1 <= int(ans) <= len(variants):
            it.chosen = variants[int(ans) - 1][0]
            return


def describe(items: dict[str, Item]) -> list[str]:
    lines = []
    for name in sorted(items):
        it = items[name]
        srcs = ", ".join(sorted({c.label for c in it.copies if c.kind != "store"}))
        if it.skip:
            lines.append(f"  skip     {name:28} {it.skip} [{srcs}]")
        elif all(c.kind == "store" for c in it.copies):
            continue
        elif it.chosen and it.chosen.kind == "store" and not it.conflict:
            lines.append(f"  dedupe   {name:28} same as the store copy; replacing {srcs}")
        elif it.chosen:
            what = "update" if any(c.kind == "store" for c in it.copies) else "new"
            extra = (
                f" (kept {it.chosen.label}, {len(it.variants()) - 1} other version(s) go to history)"
                if it.conflict
                else ""
            )
            lines.append(f"  {what:8} {name:28} from {srcs}{extra}")
    return lines


def apply(
    items: dict[str, Item],
    view: View,
    store_dir: Path,
    exclude_files: list[str],
    history: History,
    sources: Sources | None = None,
) -> int:
    """Carry out the plan. Returns the number of skills imported."""
    store = SkillDir(store_dir, exclude_files)
    vd = SkillDir(view.dir, exclude_files)
    backup_root = transfer.backup_dir("import")
    lock_info = from_skills_cli_lock(skills_cli_locks())
    n = 0
    for name in sorted(items):
        it = items[name]
        if it.skip or it.chosen is None or all(c.kind == "store" for c in it.copies):
            continue
        chosen = it.chosen
        for i, c in enumerate(it.copies):
            if SkillDir(c.path.parent, exclude_files).read_all(name) != c.files:
                raise SmsyncError(f"{c.path} changed after scanning; preview again")
            if (c.kind == "agent" and c.path.is_symlink()) or (c.kind != "agent" and c.digest != chosen.digest):
                transfer.backup(backup_root / f"{i}-{c.kind}" / name, c.files)
        for kind, dest in (("store", store), ("view", vd)):
            if (
                not any(c.kind == kind for c in it.copies)
                and dest.path(name).exists()
                and (kind == "store" or not dest.path(name).is_symlink())
            ):
                raise SmsyncError(f"{dest.path(name)} changed after scanning; preview again")
        # 1. every version that is not kept goes to the history (and to the backups below)
        for dg, group in it.variants().items():
            if dg != chosen.digest:
                labels = ", ".join(c.label for c in group)
                rev = history.record_variant(name, group[0].files, f"import {name}: version from {labels} (not chosen)")
                if rev:
                    log(f"  {name}: version from {labels} kept in history as {rev} (smsync restore {name} {rev})")
        # 2. the chosen content into the store (known skill) or the view (new skill)
        in_store = any(c.kind == "store" for c in it.copies)
        if in_store:
            if chosen.kind != "store":
                store.write_skill(name, chosen.files)
        else:
            vp = view.dir / name
            if vp.is_symlink():
                vp.unlink()
            if not (vp.is_dir() and vd.read_all(name) == chosen.files):
                vd.write_skill(name, chosen.files)
        # 3. originals: back up, then link to the view or remove
        for i, c in enumerate(it.copies):
            if c.kind != "agent":
                continue
            if SkillDir(c.path.parent, exclude_files).read_all(name) != c.files:
                raise SmsyncError(f"{c.path} changed during import; original kept")
            if c.path.is_symlink():
                c.path.unlink()
            else:
                transfer.archive(c.path, backup_root / f"{i}-original" / name)
            if c.reads_view:
                log(f"  {name}: removed {_short(c.path)} ({c.label} reads {_short(view.dir)})")
            else:
                os.symlink(view.dir / name, c.path)
                log(f"  {name}: {_short(c.path)} -> {_short(view.dir / name)}")
        # 4. where it came from, if the skills.sh CLI knew
        if sources is not None and name in lock_info and sources.get(name) is None:
            li = lock_info[name]
            sources.set(name, li["repo"], li["ref"], li["path"], li["commit"], digests(chosen.files))
            log(f"  {name}: source {li['repo']}" + (f" @ {li['commit'][:7]}" if li.get("commit") else ""))
        n += 1
    if sources is not None:
        sources.save()
    if n:
        log(f"backups of the original copies: {backup_root}")
    return n
