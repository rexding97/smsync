"""The local skill store <-> MCPHub: three-way merge of skill contents.

The store (default ``~/.local/share/smsync/store``) holds exactly one copy of every hub skill that
is in at least one *subscribed* group (the union of the groups of all views). Views (see
``views.py``) show subsets of it. Group membership is owned by the hub; the store only changes it
when a view asks to (``Intent``): a skill created in a view is published to the view's primary
group, a skill deleted in a view is removed from that group.

For every skill name the store compares:

    S  store files now
    H  hub files, if the hub skill is in a subscribed group (else None)
    B  base = both sides after the last successful sync

    S == H                 in sync (record the base)
    S == B, H != B         hub changed            -> download
    H == B, S != B         local change           -> upload
    both changed           conflict               -> back up the hub copy, upload the local one
    no base, both exist    first contact          -> hub wins, back up the local copy
    only S, no base        new local skill        -> upload + publish (needs a publish intent)
    only H                 new / missing locally  -> download
    only S, S == B         left all subscribed groups or deleted on the hub -> drop from the store
    only S, S != B         edited after it left   -> publish again to the groups it was in

Safety: everything overwritten or deleted is backed up; destructive steps must be planned in two
consecutive cycles (daemon) and are capped by ``max_delete``; names and paths from the hub are
validated; hub skills without SKILL.md are ignored; binary files (the hub API cannot serve them)
are never dropped or reverted by an upload.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .hub import BinaryFile, Hub, file_digests  # Hub or LocalHub (same API)
from .localfs import SkillDir, safe_rel, valid_name
from .util import digest_map, log, read_json, warn, write_json

DESTRUCTIVE = {"delete-store", "unpublish"}
UPLOADS = {"upload", "conflict", "upload-new", "republish"}


@dataclass
class Action:
    kind: str
    name: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.kind} {self.name}" + (f" ({self.detail})" if self.detail else "")


@dataclass(frozen=True)
class Intent:
    """A membership change requested by a view."""

    kind: str  # "publish" | "unpublish"
    name: str
    group_id: str
    group: str  # group name, for messages
    view: str  # view label, for messages


def skill_problem(sk: dict) -> str | None:
    """Why a hub skill must not be touched, or None."""
    if not valid_name(sk.get("name") or ""):
        return f"invalid skill name {sk.get('name')!r}"
    paths = [f.get("path", "") for f in sk.get("files") or []]
    if "SKILL.md" not in paths:
        return "hub copy has no SKILL.md (empty or broken file list)"
    bad = [p for p in paths if not safe_rel(p)]
    if bad:
        return f"hub copy has unsafe file paths {bad}"
    return None


class Store:
    def __init__(
        self,
        hub: Hub,
        root: Path,
        exclude_files: list[str],
        state_root: Path,
        max_delete: int = 2,
        dry_run: bool = False,
        debounce: bool = True,
        force_upload: set[str] | None = None,
    ):
        self.hub = hub
        self.local = SkillDir(root, exclude_files)
        self.max_delete = max_delete
        self.dry = dry_run
        self.debounce = debounce
        self.force_upload = force_upload or set()
        self.state_root = state_root
        self.state_path = state_root / "state" / "store.json"
        self.backup_root = state_root / "backups"
        self.state = read_json(self.state_path, None) or {"skills": {}}
        self.state.setdefault("skills", {})
        self.pending: dict[str, str] = {}  # upload debounce: name -> digest seen last cycle
        self.pending_destructive: set[tuple] = set()
        self.warned: dict[str, str] = {}
        self.catalog: dict[str, dict] = {}  # name -> hub skill in a subscribed group (after cycle)
        self.bad: set[str] = set()  # subscribed hub skills that are invalid or ambiguous
        self.blocked: set[str] = set()

    # ------------------------------------------------------------------ helpers
    def save(self) -> None:
        if not self.dry:
            write_json(self.state_path, self.state)

    def warn_once(self, name: str, key: str, *msg) -> None:
        if self.warned.get(name) != key:
            warn("[store]", *msg)
            self.warned[name] = key

    def _log(self, *msg) -> None:
        log(("DRY-RUN " if self.dry else "") + "[store]", *msg)

    def hub_map(self, sk: dict) -> dict[str, str]:
        """Hub file digests, minus files this machine excludes."""
        return {p: d for p, d in file_digests(sk).items() if not self.local.excluded(p)}

    def backup(self, reason: str, name: str, files: dict[str, bytes], where: str = "store") -> None:
        if self.dry or not files:
            return
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 1_000_000:06d}"
        d = self.backup_root / f"{stamp}-{reason}" / where / name
        for rel, data in files.items():
            if not safe_rel(rel):
                continue
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        log(f"  backup -> {d}")

    def hub_files(self, sk: dict) -> tuple[dict[str, bytes], dict[str, str]]:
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

    def _record(self, name: str, sk: dict, base: dict, gids: set[str], binary_missing: dict | None = None) -> None:
        ent = {"id": sk["id"], "base": base, "groups": sorted(set(sk.get("groupIds") or []) & gids)}
        if binary_missing:
            ent["binary_missing"] = binary_missing
        self.state["skills"][name] = ent

    def scan(self, name: str) -> dict[str, str] | None:
        """Store digests, with unservable binaries judged as the hub's copy."""
        if name not in self.local.names():
            return None
        s = self.local.scan(name)
        st = self.state["skills"].get(name) or {}
        for p, d in (st.get("binary_missing") or {}).items():
            s[p] = d
        return s

    # ------------------------------------------------------------------ catalog
    def build_catalog(self, hub_skills: list[dict], gids: set[str]) -> dict[str, dict]:
        """Hub skills in a subscribed group, by name. Invalid and ambiguous ones are left out."""
        cat: dict[str, dict] = {}
        bad: set[str] = set()
        for s in hub_skills:
            if not set(s.get("groupIds") or []) & gids:
                continue
            name = s.get("name") or ""
            why = skill_problem(s)
            if why:
                self.warn_once(name, "hub:" + why, f"{name!r}: {why}; skipped")
                bad.add(name)
            elif name in cat:
                self.warn_once(name, "dupe", f"{name}: several hub skills with this name are subscribed; skipped")
                bad.add(name)
            cat[name] = s
        for n in bad:
            cat.pop(n, None)
        self.bad = bad
        return cat

    # ------------------------------------------------------------------ upload checks
    def _uploadable(self, name: str, sk: dict | None) -> tuple[bool, dict[str, bytes]]:
        """Check an upload is safe. Returns (ok, extra hub-only files to carry over)."""
        declared = self.local.declared_name(name)
        if declared != name:
            self.warn_once(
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
            self.warn_once(
                name,
                "binary:" + str(digest_map(real)),
                f"{name}: not uploading, it would drop or revert hub-only binary files: {problems}. Copy the hub "
                f"version into {self.local.path(name)}, or run `smsync sync --force-upload {name}` to publish "
                "the local files as they are.",
            )
            return False, {}
        return True, extra

    # ------------------------------------------------------------------ actions
    def _upload(self, name: str, sk: dict | None, add: list[str], gids: set[str], extra: dict[str, bytes]) -> dict:
        real = self.local.scan(name)
        local = getattr(self.hub, "kind", "hub") == "local"
        self._log("ADD" if local and sk is None else "UPLOAD", name, f"({len(real)} files)")
        if self.dry:
            return sk or {"id": "?", "name": name, "groupIds": add}
        payload = self.local.read_all(name, real)
        payload.update({p: b for p, b in extra.items() if p not in payload})
        data = self.hub.upload_skill(name, payload)
        if data.get("name") != name:
            warn(f"[store] {name}: hub stored it as {data.get('name')!r}")
        groups = list(data.get("groupIds") or [])
        new = [g for g in add if g not in groups]
        if new:
            data = self.hub.set_publication(data, groupIds=groups + new, enabled=True)
            self._log(f"  published to {len(new)} group(s)")
        if self.hub_map(data) != real:
            warn(f"[store] {name}: hub digests differ from local after upload")
        self._record(name, data, real, gids)
        self.warned.pop(name, None)
        return data

    def _download(self, name: str, sk: dict, gids: set[str]) -> None:
        H = self.hub_map(sk)
        self._log("DOWNLOAD", name, f"({len(H)} files)")
        if self.dry:
            return
        files, skipped = self.hub_files(sk)
        files = {p: b for p, b in files.items() if not self.local.excluded(p)}
        skipped = {p: d for p, d in skipped.items() if not self.local.excluded(p)}
        self.local.write_skill(name, files, keep=set(skipped))
        real = self.local.scan(name)
        missing = {p: d for p, d in skipped.items() if real.get(p) != d}
        if missing:
            warn(
                f"[store] {name}: the hub API cannot serve binary files; copy these into "
                f"{self.local.path(name)} from another machine or the MCPHub UI: {sorted(missing)}"
            )
        self._record(name, sk, H, gids, missing)

    def drop(self, name: str, why: str, reason: str = "deleted-store") -> None:
        """Remove a skill from the store (with backup)."""
        self._log("DROP", name, f"({why})")
        if self.dry:
            return
        if name in self.local.names() or self.local.path(name).exists():
            self.backup(reason, name, self.local.read_all(name) if name in self.local.names() else {})
            self.local.remove_skill(name)
        self.state["skills"].pop(name, None)

    def _publish(self, name: str, sk: dict, gid: str, group: str) -> dict:
        self._log("PUBLISH", name, f"-> group {group}")
        if self.dry:
            return sk
        return self.hub.set_publication(sk, groupIds=list(sk.get("groupIds") or []) + [gid], enabled=True)

    def _unpublish(self, name: str, sk: dict, gid: str, group: str, gids: set[str]) -> None:
        remaining = [g for g in sk.get("groupIds") or [] if g != gid]
        if remaining or sk.get("global"):
            self._log("UNPUBLISH", name, f"(removed from group {group}; still in {len(remaining)} other group(s))")
            if not self.dry:
                self.hub.set_publication(sk, groupIds=remaining)
        else:
            self._log("DELETE HUB", name, f"(deleted from group {group}, it was in no other group)")
            if not self.dry:
                self.backup("deleted-hub", name, self.hub_files(sk)[0], where="hub")
                self.hub.delete_skill(sk["id"])
        if not set(remaining) & gids:
            self.drop(name, "no subscribed group left")

    # ------------------------------------------------------------------ planning
    def plan(self, hub_skills: list[dict], gids: set[str], intents: list[Intent]) -> list[tuple]:
        by_id = {s["id"]: s for s in hub_skills}
        cat = self.catalog
        publish_to: dict[str, list[str]] = {}
        for it in intents:
            if it.kind == "publish":
                publish_to.setdefault(it.name, []).append(it.group_id)
        local_names = set(self.local.names())
        for d in set(self.local.dirs()) - local_names:
            self.warn_once(d, "nodir", f"{self.local.root / d}: not a valid skill (no SKILL.md); left alone")
        names = sorted(
            n
            for n in local_names | set(self.state["skills"]) | set(cat)
            if valid_name(n) and n not in self.bad and n not in (set(self.local.dirs()) - local_names)
        )
        plan: list[tuple] = []
        for name in names:
            st = self.state["skills"].get(name)
            sk = cat.get(name)
            S = self.scan(name) if name in local_names else None
            H = self.hub_map(sk) if sk else None
            B = st.get("base") if st else None
            if S is not None and H is not None:
                if S == H:
                    plan.append(("adopt", name, sk, S))
                elif B is None:
                    plan.append(("download-backup", name, sk))
                elif S == B:
                    plan.append(("download", name, sk))
                elif H == B:
                    plan.append(("upload", name, sk, []))
                else:
                    plan.append(("conflict", name, sk, []))
            elif S is not None:
                if st is None:
                    targets = publish_to.get(name)
                    if not targets:
                        self.warn_once(
                            name, "orphan", f"{self.local.path(name)} is in the store but in no view or group; ignored"
                        )
                        continue
                    others = [s for s in hub_skills if s.get("name") == name and not skill_problem(s)]
                    if others:
                        o = others[0]
                        if self.hub_map(o) == S:
                            plan.append(("adopt-publish", name, o, targets))
                        else:
                            self.warn_once(
                                name,
                                "collision",
                                f"{name}: a different hub skill already uses this name (outside your groups); "
                                "rename the local skill or add the hub one to a group you use",
                            )
                    else:
                        plan.append(("upload-new", name, None, targets))
                elif S == B:
                    gone = by_id.get(st.get("id") or "")
                    why = "removed from your groups on the hub" if gone else "deleted on the hub"
                    plan.append(("delete-store", name, why))
                else:
                    back = [g for g in st.get("groups") or [] if g in gids] or publish_to.get(name) or []
                    if not back:
                        self.warn_once(
                            name, "stranded", f"{name}: left all your groups on the hub but has local edits; kept"
                        )
                        continue
                    hub_obj = by_id.get(st.get("id") or "")
                    changed = hub_obj is not None and self.hub_map(hub_obj) != B
                    plan.append(("conflict" if changed else "republish", name, hub_obj, back))
            elif H is not None:
                plan.append(("download", name, sk))
            elif st is not None:
                plan.append(("forget", name))
        return plan

    # ------------------------------------------------------------------ cycle
    def cycle(self, hub_skills: list[dict], gids: set[str], intents: list[Intent]) -> list[Action]:
        self.catalog = self.build_catalog(hub_skills, gids)
        plan = self.plan(hub_skills, gids, intents)
        destructive = [("step",) + p[:2] for p in plan if p[0] in DESTRUCTIVE]
        unpubs = [it for it in intents if it.kind == "unpublish"]
        destructive += [("intent", it.name, it.group_id) for it in unpubs]
        allowed: set[tuple] = set(destructive)
        if len(destructive) > self.max_delete:
            self.warn_once(
                "*safety*",
                str(sorted(destructive)),
                f"SAFETY: {len(destructive)} deletions planned (> max_delete={self.max_delete}); skipping them: "
                f"{sorted({d[1] for d in destructive})}. If intended, run "
                f"`smsync sync --max-delete {len(destructive)}`",
            )
            allowed = set()
        if self.debounce:  # a destructive step must show up in two consecutive cycles
            now = set(destructive)
            allowed &= self.pending_destructive
            self.pending_destructive = now
        self.blocked = {d[1] for d in destructive if d not in allowed}

        done: list[Action] = []
        seen: dict[str, str] = {}
        published: set[tuple[str, str]] = set()
        for step in plan:
            kind, name = step[0], step[1]
            if kind in DESTRUCTIVE and ("step", kind, name) not in allowed:
                continue
            try:
                if kind == "adopt":
                    sk, S = step[2], step[3]
                    st = self.state["skills"].get(name) or {}
                    groups = sorted(set(sk.get("groupIds") or []) & gids)
                    if (st.get("id"), st.get("base"), st.get("groups")) != (sk["id"], S, groups) and not self.dry:
                        real = self.local.scan(name)
                        old = st.get("binary_missing") or {}
                        self._record(name, sk, S, gids, {p: d for p, d in old.items() if real.get(p) != d})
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
                        self.backup("replaced-hub", name, self.hub_files(step[2])[0], where="hub")
                    data = self._upload(name, step[2], step[3], gids, extra)
                    published |= {(name, g) for g in data.get("groupIds") or []}
                    done.append(Action(kind, name))
                elif kind == "adopt-publish":
                    sk = step[2]
                    self._log("ADOPT", name, "(identical skill already on the hub)")
                    for g in step[3]:
                        if g not in (sk.get("groupIds") or []):
                            sk = self._publish(name, sk, g, g)
                    published |= {(name, g) for g in step[3]}
                    if not self.dry:
                        self._record(name, sk, self.hub_map(sk), gids)
                    done.append(Action("publish", name))
                elif kind in ("download", "download-backup"):
                    if kind == "download-backup":
                        self._log("FIRST CONTACT", name, "(store and hub differ; hub wins, backing up the store copy)")
                        self.backup("replaced-store", name, self.local.read_all(name))
                    self._download(name, step[2], gids)
                    done.append(Action("download", name))
                elif kind == "delete-store":
                    self.drop(name, step[2])
                    done.append(Action(kind, name, step[2]))
                elif kind == "forget" and not self.dry:
                    self.state["skills"].pop(name, None)
            except Exception as e:  # keep going with the other skills
                warn(f"[store] {kind} {name} failed: {e}")
            self.save()

        # membership changes requested by views
        fresh: dict[str, dict] | None = None
        for it in intents:
            if (it.name, it.group_id) in published:
                continue
            key = ("intent", it.name, it.group_id)
            if it.kind == "unpublish" and key not in allowed:
                continue
            try:
                if fresh is None:
                    fresh = {} if self.dry else {s["name"]: s for s in self.hub.list_skills()}
                st = self.state["skills"].get(it.name) or {}
                sk = next((s for s in fresh.values() if s["id"] == st.get("id")), None) or fresh.get(it.name)
                if sk is None or skill_problem(sk):
                    continue
                has = it.group_id in (sk.get("groupIds") or [])
                if it.kind == "publish" and not has and st:
                    self._publish(it.name, sk, it.group_id, it.group)
                    done.append(Action("publish", it.name, it.group))
                elif it.kind == "unpublish" and has:
                    self._unpublish(it.name, sk, it.group_id, it.group, gids)
                    done.append(Action("unpublish", it.name, it.group))
            except Exception as e:
                warn(f"[store] {it.kind} {it.name} failed: {e}")
            self.save()
        self.pending = seen
        self.save()
        return done
