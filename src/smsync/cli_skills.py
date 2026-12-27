"""Bundled skill installation, source updates and view visibility commands."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from . import sources as srcmod
from . import tomledit, transfer
from .cli_runtime import _resolve_project
from .config import (
    PROJECT_FILE,
    load_user_config,
    user_config_path,
)
from .history import History
from .localfs import SkillDir
from .util import SmsyncError, atomic_write, log, warn


def bundled_skill() -> str:
    try:
        return (resources.files("smsync") / "data" / "SKILL.md").read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError):
        dev = Path(__file__).resolve().parents[2] / "skills" / "smsync" / "SKILL.md"
        return dev.read_text(encoding="utf-8")


def cmd_skill_install(a) -> int:
    cfg = load_user_config() if user_config_path().exists() else None
    d = (
        Path(a.dir).expanduser()
        if a.dir
        else (cfg.global_view().dir if cfg and cfg.global_view() else Path("~/.agents/skills").expanduser())
    )
    p = d / "smsync" / "SKILL.md"
    atomic_write(p, bundled_skill().encode(), 0o644)
    log(f"installed the smsync skill to {p}")
    return 0


def _store_dir(cfg) -> SkillDir:
    return SkillDir(cfg.store_dir, cfg.exclude_files)


def cmd_skill_check(a) -> int:
    cfg = load_user_config()
    src = srcmod.Sources()
    names = [a.name] if a.name else sorted(src.skills)
    if not names:
        print("no skill has a recorded source (smsync skill add, smsync import skills, smsync skill source)")
        return 0
    store = _store_dir(cfg)
    available = set(store.names())
    for n in names:
        rec = src.get(n)
        if rec is None:
            print(f"{n}\tno recorded source")
            continue
        try:
            latest = srcmod.resolve_commit(rec["repo"], rec.get("ref"))
        except SmsyncError as e:
            print(f"{n}\t{rec['repo']}\tERROR {e}")
            continue
        local = "edited here" if n in available and rec.get("base") and store.scan(n) != rec["base"] else ""
        if rec.get("commit") == latest:
            state = "up to date"
        else:
            state = f"update available ({(rec.get('commit') or '?')[:7]} -> {latest[:7]})"
        print(f"{n}\t{rec['repo']}\t{state}" + (f"\t{local}" if local else ""))
    return 0


def cmd_skill_update(a) -> int:
    """Bring skills up to date with their source; local edits are never overwritten silently."""
    cfg = load_user_config()
    src = srcmod.Sources()
    names = a.names or sorted(src.skills)
    store = _store_dir(cfg)
    hist = History(cfg.store_dir, cfg.history)
    backups = transfer.backup_dir("update")
    changed = 0
    failed = blocked = False
    available = set(store.names())
    for n in names:
        rec = src.get(n)
        if rec is None:
            warn(f"{n}: no recorded source (smsync skill source {n} OWNER/REPO[@SKILL])")
            failed = True
            continue
        if n not in available:
            warn(f"{n}: not in the store (is it in one of your groups?)")
            failed = True
            continue
        spec = srcmod.Spec(rec["repo"], n, rec.get("ref"), rec.get("path"))
        latest = srcmod.resolve_commit(spec.repo, spec.ref)
        if rec.get("commit") == latest and not a.force:
            log(f"{n}: up to date ({latest[:7]})")
            continue
        _name, commit, path, files = srcmod.fetch(spec, latest)
        if _name != n:
            raise SmsyncError(f"{n}: source now declares {_name!r}; review it before updating")
        files = {p: b for p, b in files.items() if not store.excluded(p)}
        if "SKILL.md" not in files:
            raise SmsyncError(f"{n}: missing SKILL.md")
        U, S, B = srcmod.digests(files), store.scan(n), rec.get("base")
        if U == S:
            log(f"{n}: content already matches {spec.repo}@{commit[:7]}")
        elif B is not None and S != B and not a.force:
            warn(
                f"{n}: edited here since it was fetched, and {spec.repo} changed too; not overwriting. "
                f"Merge by hand, or `smsync skill update {n} --force` (the old files are backed up)"
            )
            blocked = True
            continue
        else:
            hist.commit("edit " + n)
            before = store.read_all(n)
            transfer.backup(backups / n, before)
            if transfer.digests(before) != S or store.scan(n) != S:
                raise SmsyncError(f"{n}: changed during update; retry after review")
            store.write_skill(n, files)
            if store.scan(n) != U:
                raise SmsyncError(f"{n}: update verification failed; original saved at {backups / n}")
            log(f"{n}: updated to {spec.repo}@{commit[:7]} ({len(files)} files); the next sync publishes it")
            changed += 1
        src.set(n, spec.repo, spec.ref, path, commit, U)
        src.save()
    if changed:
        hist.commit("update " + ", ".join(a.names or []) if a.names else "skill update")
    return 2 if failed else 3 if blocked else 0


def cmd_skill_source(a) -> int:
    """Record (or with --clear forget) where a skill comes from, for `skill check/update`."""
    cfg = load_user_config()
    src = srcmod.Sources()
    if a.clear:
        src.drop(a.name)
        src.save()
        log(f"{a.name}: source forgotten")
        return 0
    if not a.spec:
        rec = src.get(a.name)
        print(
            f"{a.name}: "
            + (f"{rec['repo']} path={rec.get('path')!r} commit={rec.get('commit')}" if rec else "no source")
        )
        return 0
    spec = srcmod.parse_spec(a.spec)
    if spec.skill is None and spec.path is None:
        spec.skill = a.name
    store = _store_dir(cfg)
    if a.name not in store.names():
        raise SmsyncError(f"{a.name!r} is not in the store")
    name, commit, path, files = srcmod.fetch(spec)
    if name != a.name:
        raise SmsyncError(f"{spec.label()} is a skill named {name!r}, not {a.name!r}")
    same = srcmod.digests(files) == store.scan(a.name)
    # matching content: up to date at that commit. Otherwise the local copy counts as unmodified
    # (base = local) and the next `skill update` replaces it with the upstream version.
    src.set(a.name, spec.repo, spec.ref, path, commit if same else None, store.scan(a.name))
    src.save()
    log(
        f"{a.name}: source {spec.repo} ({path or 'repository root'})"
        + ("" if same else "; differs from upstream, `smsync skill update` will fetch it")
    )
    return 0


def _view_file(a, cfg) -> tuple[Path, str | None]:
    """(file, table) holding the [global] or the project view settings."""
    if getattr(a, "project", None):
        root = _resolve_project(a.project)
        return root / PROJECT_FILE, None
    return cfg.path, "global"


def cmd_skill_off(a, on: bool = False) -> int:
    cfg = load_user_config()
    path, table = _view_file(a, cfg)
    cur = tomledit.get_list(path, table, "exclude")
    if on:
        if a.name not in cur:
            hits = [p for p in cur if __import__("fnmatch").fnmatch(a.name, p)]
            if hits:
                raise SmsyncError(f"{a.name} is hidden by the pattern(s) {hits} in `exclude` of {path}; edit them")
            log(f"{a.name} is not off in {path}")
            return 0
        new = [x for x in cur if x != a.name]
    else:
        if a.name in cur:
            log(f"{a.name} is already off in {path}")
            return 0
        new = cur + [a.name]
    tomledit.set_list(path, table, "exclude", new)
    where = "this project" if table is None else "your personal view"
    log(f"{a.name}: {'on' if on else 'off'} in {where} ({path}); applied on the next sync")
    return 0


def cmd_skill_on(a) -> int:
    return cmd_skill_off(a, on=True)


def cmd_group_off(a, on: bool = False) -> int:
    cfg = load_user_config()
    path, table = _view_file(a, cfg)
    groups = tomledit.get_list(path, table, "groups")
    if a.name not in groups:
        raise SmsyncError(f"{a.name!r} is not one of the groups {groups} in {path}")
    if not on and groups and groups[0] == a.name:
        raise SmsyncError(f"{a.name!r} is the first group (it owns new skills) and cannot be turned off")
    cur = tomledit.get_list(path, table, "disabled_groups")
    new = [g for g in cur if g != a.name] if on else (cur if a.name in cur else cur + [a.name])
    if new == cur:
        log(f"group {a.name} is already {'on' if on else 'off'} in {path}")
        return 0
    tomledit.set_list(path, table, "disabled_groups", new)
    log(
        f"group {a.name}: {'on' if on else 'off'} in {path}; its skills "
        + ("come back" if on else "stay in the store but leave this view")
        + " on the next sync"
    )
    return 0


def cmd_group_on(a) -> int:
    return cmd_group_off(a, on=True)
