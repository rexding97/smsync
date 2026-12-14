"""The sync engine: one Target (local dir <-> MCPHub group), three-way merge.

For every skill name the engine compares three file-digest maps:

    L  local files now
    H  files of the hub skill *as a member of the target group* (None if not in the group)
    B  base = what both sides looked like after the last successful sync

    L == H                    in sync (just record the base)
    L == B, H != B            hub changed           -> download
    H == B, L != B            local changed         -> upload
    both changed              conflict              -> back up the hub copy, upload local
    no base, both exist       first contact         -> hub wins, back up the local copy
    only local, no base       new local skill       -> upload + publish to the group
    only hub,   no base       new hub skill         -> download
    local gone, H == B        deleted locally       -> remove from the group
                                                       (delete on the hub only if no group/global left)
    hub gone,   L == B        removed from group /  -> delete local copy
                              deleted on the hub

Safety rules:
* every overwrite or delete of either side is backed up first;
* destructive steps must be planned in two consecutive cycles (daemon) and are capped by `max_delete`;
* skill names and file paths coming from the hub are validated before touching the disk;
* directories without SKILL.md, hub skills without SKILL.md, and a missing skills root are never
  interpreted as deletions;
* binary files (which the hub API cannot serve) are never dropped or reverted by an upload.

Modes: sync (both ways), pull (hub -> local only), push (local -> hub only), off.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Target
from .hub import BinaryFile, Hub, file_digests
from .localfs import SkillDir, safe_rel, valid_name
from .util import data_dir, digest_map, log, match_any, read_json, sha256_bytes, warn, write_json

DESTRUCTIVE = {"delete-local", "remove-from-group"}
UPLOADS = {"upload", "conflict"}


@dataclass
class Action:
    kind: str
    name: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.kind} {self.name}" + (f" ({self.detail})" if self.detail else "")


class Engine:
    def __init__(
        self,
        hub: Hub,
        target: Target,
        dry_run: bool = False,
        debounce: bool = True,
        state_root: Path | None = None,
        force_upload: set[str] | None = None,
    ):
        self.hub = hub
        self.t = target
        self.dry = dry_run
        self.debounce = debounce
        self.force_upload = force_upload or set()
        self.local = SkillDir(target.dir, target.exclude_files)
        root = state_root or data_dir()
        self.state_path = root / "state" / f"{target.state_key}.json"
        self.backup_root = root / "backups"
        self.state = read_json(self.state_path, None) or {"skills": {}}
        self.state.setdefault("skills", {})
        self.pending: dict[str, str] = {}  # upload debounce: name -> local digest seen last cycle
        self.pending_destructive: set[tuple[str, str]] = set()  # destructive steps planned last cycle
        self.warned: dict[str, str] = {}  # name -> reason key, to avoid log spam

    # ------------------------------------------------------------------ helpers
    def _save(self) -> None:
        if not self.dry:
            write_json(self.state_path, self.state)

    def _wanted(self, name: str) -> bool:
        return match_any(name, self.t.include) and not match_any(name, self.t.exclude)

    def _warn_once(self, name: str, key: str, *msg) -> None:
        if self.warned.get(name) != key:
            warn(f"[{self.t.label}]", *msg)
            self.warned[name] = key

    def _log(self, *msg) -> None:
        log(("DRY-RUN " if self.dry else "") + f"[{self._short_label()}]", *msg)

    def _short_label(self) -> str:
        return "global" if self.t.project_root is None else self.t.project_root.name

    def _hub_map(self, sk: dict) -> dict[str, str]:
        """Hub file digests, minus files this machine excludes."""
        return {p: d for p, d in file_digests(sk).items() if not self.local.excluded(p)}

    def _hub_skill_ok(self, sk: dict) -> str | None:
        """Return a reason when a hub skill must not be touched, else None."""
        if not valid_name(sk.get("name") or ""):
            return f"invalid skill name {sk.get('name')!r}"
        paths = [f.get("path", "") for f in sk.get("files") or []]
        if "SKILL.md" not in paths:
            return "hub copy has no SKILL.md (empty or broken file list)"
        bad = [p for p in paths if not safe_rel(p)]
        if bad:
            return f"hub copy has unsafe file paths {bad}"
        return None

    def _backup(self, reason: str, name: str, files: dict[str, bytes]) -> None:
        if self.dry or not files:
            return
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 1_000_000:06d}"
        d = self.backup_root / f"{stamp}-{reason}" / self.t.state_key / name
        for rel, data in files.items():
            if not safe_rel(rel):
                continue
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        self._log(f"  backup -> {d}")

    def _hub_files(self, sk: dict) -> tuple[dict[str, bytes], dict[str, str]]:
        """({path: bytes} for text files, {path: digest} for binaries the API cannot serve)."""
        files, skipped = {}, {}
        for f in sk.get("files") or []:
            p = f["path"]
            if not safe_rel(p):
                continue
            try:
                files[p] = self.hub.get_file(sk["id"], p)
            except BinaryFile:
                skipped[p] = f["digest"].split(":", 1)[-1]
        return files, skipped

    def _record(self, name: str, sid: str, base: dict, binary_missing: dict | None = None) -> None:
        ent = {"id": sid, "base": base}
        if binary_missing:
            ent["binary_missing"] = binary_missing
        self.state["skills"][name] = ent

    # ------------------------------------------------------------------ upload checks
    def _uploadable(self, name: str, sk: dict | None) -> tuple[bool, dict[str, bytes]]:
        """Check an upload is safe. Returns (ok, extra hub-only files to carry over)."""
        declared = self.local.declared_name(name)
        if declared != name:
            self._warn_once(
                name, f"name:{declared}", f"{name}: SKILL.md 'name' is {declared!r}; it must equal the directory name"
            )
            return False, {}
        if sk is None:
            return True, {}
        force = name in self.force_upload
        real = self.local.scan(name)
        hub = file_digests(sk)
        st = self.state["skills"].get(name) or {}
        problems, extra = [], {}
        for p, d in (st.get("binary_missing") or {}).items():
            if p in real and real[p] != hub.get(p, d) and not force:
                problems.append(f"{p} (local copy differs from the hub's newer binary)")
        for p in sorted(set(hub) - set(real)):
            excluded = self.local.excluded(p)
            try:
                data = self.hub.get_file(sk["id"], p) if safe_rel(p) else None
            except BinaryFile:
                if not force:
                    problems.append(f"{p} (binary, exists only on the hub)")
                continue
            if excluded and data is not None:
                extra[p] = data  # this machine ignores the file; keep the hub's copy
        if problems:
            self._warn_once(
                name,
                "binary:" + str(digest_map(real)),
                f"{name}: not uploading, it would drop or revert hub-only binary files: {problems}. Copy the hub "
                f"version into {self.local.path(name)}, or run `smsync sync --force-upload {name}` to publish "
                "the local files as they are.",
            )
            return False, {}
        return True, extra

    # ------------------------------------------------------------------ actions
    def _upload(self, name: str, sk: dict | None, gid: str, extra: dict[str, bytes]) -> None:
        real = self.local.scan(name)
        self._log("UPLOAD", name, f"({len(real)} files)")
        if self.dry:
            return
        payload = self.local.read_all(name, real)
        payload.update({p: b for p, b in extra.items() if p not in payload})
        data = self.hub.upload_skill(name, payload)
        if data.get("name") != name:
            warn(f"{name}: hub stored it as {data.get('name')!r}")
        groups = list(data.get("groupIds") or [])
        if gid not in groups or not data.get("enabled"):
            data = self.hub.set_publication(data, groupIds=groups + ([gid] if gid not in groups else []), enabled=True)
            self._log(f"  published to group {self.t.group}")
        if self._hub_map(data) != real:
            warn(f"{name}: hub digests differ from local after upload")
        self._record(name, data["id"], real)
        self.warned.pop(name, None)

    def _download(self, name: str, sk: dict) -> None:
        H = self._hub_map(sk)
        self._log("DOWNLOAD", name, f"({len(H)} files)")
        if self.dry:
            return
        files, skipped = self._hub_files(sk)
        files = {p: b for p, b in files.items() if not self.local.excluded(p)}
        skipped = {p: d for p, d in skipped.items() if not self.local.excluded(p)}
        self.local.write_skill(name, files, keep=set(skipped))
        real = self.local.scan(name)
        missing = {p: d for p, d in skipped.items() if real.get(p) != d}
        if missing:
            warn(
                f"[{self.t.label}] {name}: the hub API cannot serve binary files; copy these from another "
                f"machine or the MCPHub UI: {sorted(missing)}"
            )
        self._record(name, sk["id"], H, missing)

    def _delete_local(self, name: str, why: str) -> None:
        self._log("DELETE LOCAL", name, f"({why})")
        if self.dry:
            return
        self._backup("deleted-local", name, self.local.read_all(name))
        self.local.remove_skill(name)
        self.state["skills"].pop(name, None)

    def _remove_from_group(self, name: str, sk: dict, gid: str) -> None:
        remaining = [g for g in sk.get("groupIds") or [] if g != gid]
        if remaining or sk.get("global"):
            self._log(
                "UNPUBLISH",
                name,
                f"(deleted locally; removed from group {self.t.group}, still in {len(remaining)} other group(s))",
            )
            if not self.dry:
                self.hub.set_publication(sk, groupIds=remaining)
        else:
            self._log("DELETE HUB", name, "(deleted locally; it was in no other group)")
            if not self.dry:
                self._backup("deleted-hub", name, self._hub_files(sk)[0])
                self.hub.delete_skill(sk["id"])
        if not self.dry:
            self.state["skills"].pop(name, None)

    def _add_to_group(self, name: str, sk: dict, gid: str) -> None:
        self._log("ADOPT", name, f"(identical skill already on the hub; adding it to group {self.t.group})")
        if self.dry:
            return
        self.hub.set_publication(sk, groupIds=list(sk.get("groupIds") or []) + [gid], enabled=True)
        self._record(name, sk["id"], self._hub_map(sk))

    # ------------------------------------------------------------------ planning
    def plan(self, hub_skills: list[dict], gid: str) -> list[tuple]:
        by_id = {s["id"]: s for s in hub_skills}
        in_group: dict[str, dict] = {}
        skip: set[str] = set()
        for s in hub_skills:
            if gid not in (s.get("groupIds") or []):
                continue
            name = s.get("name") or ""
            why = self._hub_skill_ok(s)
            if why:
                self._warn_once(name, "hub:" + why, f"{name!r} in group {self.t.group}: {why}; skipped")
                skip.add(name)
            elif name in in_group:
                self._warn_once(name, "dupe", f"{name}: several hub skills with this name are in the group; skipped")
                skip.add(name)
            in_group[name] = s

        local_dirs = set(self.local.dirs())
        local_names = set(self.local.names())
        for d in local_dirs - local_names:
            if self._wanted(d):
                self._warn_once(
                    d, "nodir", f"{self.t.dir / d}: not a valid skill (needs a valid name and SKILL.md); left alone"
                )
        skip |= local_dirs - local_names  # present but invalid: never treat as deleted
        names = sorted(
            n
            for n in local_names | set(self.state["skills"]) | set(in_group)
            if self._wanted(n) and n not in skip and valid_name(n)
        )
        mode = self.t.mode
        plan: list[tuple] = []
        for name in names:
            st = self.state["skills"].get(name)
            sk = by_id.get(st["id"]) if st and st.get("id") else None
            if sk is None:
                sk = in_group.get(name)
            if sk is not None and self._hub_skill_ok(sk):
                continue
            member = sk is not None and gid in (sk.get("groupIds") or [])
            H = self._hub_map(sk) if member else None
            L = self.local.scan(name) if name in local_names else None
            B = st.get("base") if st else None
            if L is not None and st and st.get("binary_missing"):
                for p, d in st["binary_missing"].items():
                    L[p] = d  # unservable binary: judge the skill as if this machine had the hub's copy

            if L is not None and H is not None:
                if L == H:
                    plan.append(("adopt-state", name, sk, L))
                elif mode == "push":
                    plan.append(("conflict" if B is None or H != B else "upload", name, sk))
                elif mode == "pull":
                    if B is not None and H == B:
                        self._warn_once(
                            name, "pull-local:" + str(digest_map(L)), f"{name}: changed locally but mode is 'pull'"
                        )
                    else:
                        plan.append(("download-backup" if B is None or L != B else "download", name, sk))
                elif B is None:
                    plan.append(("download-backup", name, sk))
                elif L == B:
                    plan.append(("download", name, sk))
                elif H == B:
                    plan.append(("upload", name, sk))
                else:
                    plan.append(("conflict", name, sk))
            elif L is not None:  # not (or no longer) a member of the group
                if st is None:
                    if mode == "pull":
                        continue
                    others = [s for s in hub_skills if s.get("name") == name]
                    if others:
                        o = others[0]
                        if self._hub_map(o) == L:
                            plan.append(("add-to-group", name, o))
                        else:
                            self._warn_once(
                                name,
                                "collision",
                                f"{name}: a different hub skill already uses this name (not in group "
                                f"{self.t.group}); rename the local skill or add the hub one to the group",
                            )
                    else:
                        plan.append(("upload", name, None))
                elif L == B and mode != "push":
                    why = "removed from the group on the hub" if sk else "deleted on the hub"
                    plan.append(("delete-local", name, why))
                elif mode != "pull":
                    # changed locally after the hub-side removal: publish again (back up a changed hub copy)
                    changed = sk is not None and self._hub_map(sk) != B
                    plan.append(("conflict" if changed else "upload", name, sk))
            elif H is not None:
                if mode == "push":
                    if st is not None and H == B:
                        plan.append(("remove-from-group", name, sk))
                elif st is None or H != B or mode == "pull":
                    plan.append(("download", name, sk))  # pull mode restores locally deleted skills
                else:
                    plan.append(("remove-from-group", name, sk))
            elif st is not None:
                plan.append(("forget", name))
        return plan

    # ------------------------------------------------------------------ cycle
    def cycle(self, hub_skills: list[dict], groups_by_name: dict[str, dict]) -> list[Action]:
        group = groups_by_name.get(self.t.group)
        if group is None:
            self._warn_once(
                "*group*",
                "missing",
                f"MCPHub group {self.t.group!r} does not exist; create it with `smsync group create` (target skipped)",
            )
            return []
        if not self.t.dir.is_dir() and self.state["skills"]:
            self._warn_once(
                "*root*",
                "missing",
                f"{self.t.dir} is missing but {len(self.state['skills'])} skills were synced from it; "
                "target skipped (restore the directory, or delete the target's state to start over)",
            )
            return []
        gid = group["id"]
        if self.state.get("group_id") not in (None, gid):
            warn(
                f"[{self.t.label}] group {self.t.group!r} differs from the one last synced (changed or recreated); "
                "starting with fresh state: local skills will be published to it"
            )
            self.state["skills"] = {}
        self.state["group_id"] = gid

        plan = self.plan(hub_skills, gid)
        destructive = [p for p in plan if p[0] in DESTRUCTIVE]
        if len(destructive) > self.t.max_delete:
            self._warn_once(
                "*safety*",
                str(digest_map({p[1]: p[0] for p in destructive})),
                f"SAFETY: {len(destructive)} deletions planned (> max_delete={self.t.max_delete}); "
                f"skipping them: {[p[1] for p in destructive]}. If intended, run "
                f"`smsync sync --max-delete {len(destructive)}`",
            )
            plan = [p for p in plan if p[0] not in DESTRUCTIVE]
        if self.debounce:  # a destructive step must show up in two consecutive cycles
            now = {(p[0], p[1]) for p in plan if p[0] in DESTRUCTIVE}
            plan = [p for p in plan if p[0] not in DESTRUCTIVE or (p[0], p[1]) in self.pending_destructive]
            self.pending_destructive = now

        done: list[Action] = []
        seen: dict[str, str] = {}
        for step in plan:
            kind, name = step[0], step[1]
            try:
                if kind == "adopt-state":
                    sk, L = step[2], step[3]
                    st = self.state["skills"].get(name) or {}
                    if (st.get("id") != sk["id"] or st.get("base") != L) and not self.dry:
                        real = self.local.scan(name)
                        old = st.get("binary_missing") or {}
                        self._record(name, sk["id"], L, {p: d for p, d in old.items() if real.get(p) != d})
                    continue
                if kind in UPLOADS:
                    dig = str(digest_map(self.local.scan(name)))
                    if self.debounce and self.pending.get(name) != dig:
                        seen[name] = dig
                        continue
                    ok, extra = self._uploadable(name, step[2])
                    if not ok:
                        continue
                    if kind == "conflict":
                        self._log(
                            "CONFLICT", name, "(the hub copy changed too; keeping local, backing up the hub copy)"
                        )
                        self._backup("replaced-hub", name, self._hub_files(step[2])[0])
                    self._upload(name, step[2], gid, extra)
                    done.append(Action(kind, name))
                elif kind == "download":
                    self._download(name, step[2])
                    done.append(Action(kind, name))
                elif kind == "download-backup":
                    self._log("FIRST CONTACT", name, "(local and hub differ; hub wins, backing up local copy)")
                    self._backup("replaced-local", name, self.local.read_all(name))
                    self._download(name, step[2])
                    done.append(Action("download", name, "local copy backed up"))
                elif kind == "add-to-group":
                    self._add_to_group(name, step[2], gid)
                    done.append(Action(kind, name))
                elif kind == "delete-local":
                    self._delete_local(name, step[2])
                    done.append(Action(kind, name, step[2]))
                elif kind == "remove-from-group":
                    self._remove_from_group(name, step[2], gid)
                    done.append(Action(kind, name))
                elif kind == "forget" and not self.dry:
                    self.state["skills"].pop(name, None)
            except Exception as e:  # keep going with the other skills
                warn(f"[{self.t.label}] {kind} {name} failed: {e}")
            self._save()
        self.pending = seen
        self._push_instructions(group)
        self._save()
        self._link_claude()
        return done

    # ------------------------------------------------------------------ extras
    def _push_instructions(self, group: dict) -> None:
        f = self.t.instructions_file
        if not f or self.t.mode not in ("sync", "push"):
            return
        try:
            text = f.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._warn_once("*instructions*", "missing", f"instructions file {f} not found")
            return
        sha = sha256_bytes(text.encode())
        if group.get("instructions") == text or (
            self.state.get("instructions_sha") == sha and "instructions" not in group
        ):
            if not self.dry:
                self.state["instructions_sha"] = sha
            return
        self._log("INSTRUCTIONS", f"-> group {self.t.group} ({len(text)} chars from {f.name})")
        if not self.dry:
            self.hub.update_group(group["id"], instructions=text)
            self.state["instructions_sha"] = sha

    def _link_claude(self) -> None:
        cdir = self.t.claude_links
        if not cdir or self.dry:
            return
        names = [n for n in self.local.names() if self._wanted(n)]
        if names:
            cdir.mkdir(parents=True, exist_ok=True)
        elif not cdir.is_dir():
            return
        for name in names:
            link, src = cdir / name, self.local.path(name)
            if link.is_symlink() and not link.exists():
                link.unlink()
            if not os.path.lexists(link):
                target = os.path.relpath(src, cdir) if self.t.claude_links_relative else str(src)
                os.symlink(target, link)
                self._log("LINK", link, "->", target)
        roots = {str(self.local.root) + os.sep}
        if self.local.root.exists():
            roots.add(str(self.local.root.resolve()) + os.sep)
        for entry in os.listdir(cdir):
            p = cdir / entry
            if p.is_symlink() and not p.exists():
                dest = os.path.normpath(os.path.join(cdir, os.readlink(p)))
                if any(dest.startswith(r) for r in roots):
                    p.unlink()
                    self._log("UNLINK dangling", p)
