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
validated; hub skills without SKILL.md are ignored; unavailable files are protected unless explicitly
overridden with --force-upload.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .hub import BinaryFile, Hub, VersionConflict, file_digests
from .localfs import SkillDir, interrupted_edit, safe_rel, valid_name
from .util import digest_map, log, read_json, sha256_bytes, warn, write_json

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


class PreviewDir(SkillDir):
    """Read pending view imports directly from their sources without touching the store."""

    def __init__(self, root: Path, exclude_files: list[str]):
        super().__init__(root, exclude_files)
        self.sources: dict[str, Path] = {}

    def path(self, name: str) -> Path:
        return self.sources.get(name, super().path(name))

    def dirs(self) -> list[str]:
        return sorted(set(super().dirs()) | self.sources.keys())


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
        self.local = (PreviewDir if dry_run else SkillDir)(root, exclude_files)
        self.max_delete = max_delete
        self.dry = dry_run
        self.debounce = debounce
        self.force_upload = force_upload or set()
        self.state_root = state_root
        self.state_path = state_root / "state" / "store.json"
        self.backup_root = state_root / "backups"
        self.state = read_json(self.state_path, None) or {"skills": {}}
        self.state.setdefault("skills", {})
        self.imports: dict[str, dict] = self.state.setdefault("imports", {})
        self.downloads: dict[str, dict] = self.state.setdefault("downloads", {})
        self.pending: dict[str, str] = {}  # upload debounce: name -> digest seen last cycle
        self.pending_destructive: set[tuple] = set()
        self.warned: dict[str, str] = {}
        self.catalog: dict[str, dict] = {}  # name -> hub skill in a subscribed group (after cycle)
        self.bad: set[str] = set()  # subscribed hub skills that are invalid or ambiguous
        self.failed: set[str] = set()
        self.blocked: set[str] = set()

    # ------------------------------------------------------------------ helpers
    def pause(self, name: str) -> None:
        """Persist a concurrent edit until resolved, including edits detected after the store cycle."""
        self.state.setdefault("races", {})[name] = True
        self.failed.add(name)
        self.save()

    def preview_import(self, name: str, source: Path) -> None:
        if isinstance(self.local, PreviewDir):
            self.local.sources[name] = source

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
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns()}"
        d = self.backup_root / f"{stamp}-{reason}" / where / name
        for rel, data in files.items():
            if not safe_rel(rel):
                continue
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        if reason == "deleted-hub":
            for rel, data in files.items():
                if (d / rel).read_bytes() != data:
                    raise OSError(f"backup verification failed for {rel}")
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
                if sha256_bytes(files[p]) != f["digest"].split(":", 1)[-1]:
                    raise ValueError(f"digest mismatch for {p}; retry sync with fresh Hub metadata")
            except BinaryFile:
                skipped[p] = f["digest"].split(":", 1)[-1]
        return files, skipped

    def _record(self, name: str, sk: dict, base: dict, gids: set[str], binary_missing: dict | None = None) -> None:
        ent = {"id": sk["id"], "base": base, "groups": sorted(set(sk.get("groupIds") or []) & gids)}
        if binary_missing:
            ent["binary_missing"] = binary_missing
        self.state["skills"][name] = ent
        self.state.get("races", {}).pop(name, None)

    def _effective(self, name: str, actual: dict[str, str]) -> dict[str, str]:
        """Ignore unavailable files for three-way comparison, but keep raw hashes for write checks."""
        st = self.state["skills"].get(name) or {}
        return actual | (st.get("binary_missing") or {})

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
    def _uploadable(self, name: str, sk: dict | None, real: dict[str, str]) -> tuple[bool, dict[str, bytes]]:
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
                    problems.append(f"{p} (binary or oversized, exists only on the hub)")
                continue
            if excluded and data is not None:
                extra[p] = data  # this machine ignores the file; keep the hub's copy
        if problems:
            self.warn_once(
                name,
                "binary:" + str(digest_map(real)),
                f"{name}: upload would drop or revert binary or oversized Hub files: {problems}. Copy the hub "
                f"version into {self.local.path(name)}, or run `smsync sync --force-upload {name}` to publish "
                "the local files as they are.",
            )
            return False, {}
        return True, extra

    # ------------------------------------------------------------------ actions
    def _upload(
        self, name: str, sk: dict | None, add: list[str], gids: set[str], extra: dict[str, bytes], real: dict[str, str]
    ) -> dict:
        local = getattr(self.hub, "kind", "hub") == "local"
        self._log("ADD" if local and sk is None else "UPLOAD", name, f"({len(real)} files)")
        if self.dry:
            return sk or {"id": "?", "name": name, "groupIds": add}
        payload = self.local.read_all(name)
        if {path: sha256_bytes(data) for path, data in payload.items()} != real:
            raise ValueError("local files changed before upload; retry when editing is complete")
        payload.update({p: b for p, b in extra.items() if p not in payload})
        try:
            data = (
                self.hub.upload_skill(name, payload)
                if local
                else self.hub.upload_skill(name, payload, expected_version=sk.get("version") if sk else None)
            )
        except VersionConflict:
            # A daemon retry must not silently turn this race into a local-wins conflict.
            self.pause(name)
            raise
        if data.get("name") != name:
            raise ValueError(f"[store] {name}: hub stored it as {data.get('name')!r}")
        groups = list(data.get("groupIds") or [])
        new = [g for g in add if g not in groups]
        if new:
            data = self.hub.set_publication(data, groupIds=groups + new, enabled=True)
            self._log(f"  published to {len(new)} group(s)")
        if self.hub_map(data) != real:
            raise ValueError(f"{name}: hub digests differ from local after upload")
        self._record(name, data, real, gids)
        self.warned.pop(name, None)
        return data

    def _download(self, name: str, sk: dict, gids: set[str], before: dict[str, str] | None) -> None:
        H = self.hub_map(sk)
        self._log("DOWNLOAD", name, f"({len(H)} files)")
        if self.dry:
            return
        files, skipped = self.hub_files(sk)
        files = {p: b for p, b in files.items() if not self.local.excluded(p)}
        skipped = {p: d for p, d in skipped.items() if not self.local.excluded(p)}
        if "SKILL.md" not in files:
            local = self.local.path(name) / "SKILL.md"
            if not local.is_file() or sha256_bytes(local.read_bytes()) != skipped.get("SKILL.md"):
                raise ValueError("cannot fetch matching SKILL.md; check size, encoding and exclude_files")
        current = self.local.scan(name) if self.local.path(name).exists() else None
        if current != before:
            self.pause(name)
            raise ValueError("local files changed during download; review both copies")
        target = {p: H[p] for p in files}
        target.update({p: d for p, d in (before or {}).items() if p in skipped})
        self.downloads[name] = {"id": sk["id"], "before": before or {}, "target": target}
        self.save()
        self.local.write_skill(name, files, keep=set(skipped))
        real = self.local.scan(name)
        if real != target:
            raise ValueError("download verification failed; keeping recovery record")
        missing = {p: d for p, d in skipped.items() if real.get(p) != d}
        if missing:
            warn(
                f"[store] {name}: preview unavailable for binary or oversized files; copy these into "
                f"{self.local.path(name)} from another machine or the MCPHub UI: {sorted(missing)}"
            )
        self._record(name, sk, H, gids, missing)
        del self.downloads[name]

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

    def _hub_backup(self, name: str, sk: dict, reason: str) -> None:
        files, missing = self.hub_files(sk)
        if missing:
            local = self.local.read_all(name)
            for path in missing:
                if path in local:
                    files[path] = local[path]
        expected = file_digests(sk)
        incomplete = [p for p, d in expected.items() if p not in files or sha256_bytes(files[p]) != d]
        if incomplete:
            if reason == "deleted-hub" or name not in self.force_upload:
                raise ValueError(f"incomplete backup for {name}: {incomplete}; recover matching files first")
            warn(f"{name}: forced upload without a backup of {incomplete}")
            for path in incomplete:
                files.pop(path, None)
        self.backup(reason, name, files, where="hub")

    def _membership(self, sk: dict, requests: list[Intent], gids: set[str]) -> list[Action]:
        name = sk["name"]
        current = sk.get("groupIds") or []
        # A pending publication takes precedence over a deletion in a second view.
        adds = {i.group_id: i.group for i in requests if i.kind == "publish"}
        removes = {i.group_id: i.group for i in requests if i.kind == "unpublish" and i.group_id not in adds}
        actions = [Action("publish", name, g) for k, g in adds.items() if k not in current]
        actions += [Action("unpublish", name, g) for k, g in removes.items() if k in current]
        if not actions:
            return []
        remaining = [g for g in current if g not in removes] + [g for g in adds if g not in current]
        if remaining or sk.get("global"):
            for action in actions:
                self._log(action.kind.upper(), name, action.detail)
            if not self.dry:
                changes = {"groupIds": remaining}
                if set(adds) - set(current):
                    changes["enabled"] = True
                self.hub.set_publication(sk, **changes)
        else:
            self._hub_backup(name, sk, "deleted-hub")
            if not self.dry:
                # DELETE has no expectedVersion. Recheck after the potentially slow file reads.
                current_skill = next((s for s in self.hub.list_skills() if s["id"] == sk["id"]), None)
                if current_skill != sk or self.deletion_conflicts(name, sk):
                    raise ValueError("skill changed during backup; skipping permanent deletion")
            self._log("DELETE HUB", name, f"(last groups: {list(removes.values())})")
            if not self.dry:
                self.hub.delete_skill(sk["id"])
        if self.dry:
            if set(remaining) & gids:
                self.catalog[name] = dict(sk, groupIds=remaining)
            else:
                self.catalog.pop(name, None)
        if not set(remaining) & gids:
            self.drop(name, "no subscribed group left")
        return actions

    def deletion_conflicts(self, name: str, sk: dict) -> bool:
        """A deletion must not take precedence over a newer edit in another view or on the Hub."""
        st = self.state["skills"].get(name)
        if not st:
            return False
        return (
            st.get("id") != sk["id"]
            or st.get("base") != self.hub_map(sk)
            or self._effective(name, self.local.scan(name)) != st["base"]
        )

    # ------------------------------------------------------------------ planning
    def plan(self, hub_skills: list[dict], gids: set[str], intents: list[Intent], resume: set[str]) -> list[tuple]:
        by_id = {s["id"]: s for s in hub_skills}
        cat = self.catalog
        publish_to: dict[str, list[str]] = {}
        for it in intents:
            if it.kind == "publish":
                publish_to.setdefault(it.name, []).append(it.group_id)
        local_names = set(self.local.names())
        invalid_dirs = set(self.local.dirs()) - local_names
        for name in self.imports:
            self.blocked.add(name)
            self.warn_once(name, "import", f"{name}: interrupted import; include the original view and review edits")
        for d in invalid_dirs - self.downloads.keys() - self.imports.keys():
            self.warn_once(d, "nodir", f"{self.local.root / d}: not a valid skill (no SKILL.md); left alone")
        names = sorted(
            n
            for n in local_names | set(self.state["skills"]) | set(cat)
            if valid_name(n) and n not in self.bad and n not in invalid_dirs
        )
        plan: list[tuple] = []
        for name, record in sorted(self.downloads.items()):
            sk = cat.get(name)
            if not sk or sk["id"] != record["id"]:
                self.blocked.add(name)
                self.warn_once(name, "recovery-source", f"{name}: interrupted download; original Hub skill unavailable")
                continue
            actual = self.local.scan(name) if self.local.path(name).exists() else None
            edited = interrupted_edit(record, actual or {})
            if edited and name not in resume:
                self.blocked.add(name)
                self.warn_once(
                    name,
                    "recovery-edit",
                    f"{name}: edited after interrupted download; "
                    f"review before --resume {name} (backs up local files and downloads again)",
                )
                continue
            self._log("RECOVER", name, "interrupted download")
            plan.append(("download-backup" if edited else "download", name, sk, actual))
        for name in names:
            if name in self.failed or name in self.downloads or name in self.imports:
                continue
            st = self.state["skills"].get(name)
            sk = cat.get(name)
            actual = self.local.scan(name) if name in local_names else None
            S = self._effective(name, actual) if actual is not None else None
            H = self.hub_map(sk) if sk else None
            B = st.get("base") if st else None
            if name in self.state.get("races", {}):
                if S is not None and S == H:
                    self.state["races"].pop(name)
                elif name not in self.force_upload and name not in resume:
                    self.blocked.add(name)
                    self.warn_once(
                        name,
                        "race",
                        f"{name}: concurrent edit; review both copies before using --resume {name}",
                    )
                    continue
            if S is not None and H is not None:
                if S == H:
                    plan.append(("adopt", name, sk, S))
                elif B is None:
                    plan.append(("download-backup", name, sk, actual))
                elif S == B:
                    plan.append(("download", name, sk, actual))
                elif H == B:
                    plan.append(("upload", name, sk, [], actual))
                else:
                    plan.append(("conflict", name, sk, [], actual))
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
                            self.blocked.add(name)
                            self.warn_once(
                                name,
                                "collision",
                                f"{name}: a different hub skill already uses this name (outside your groups); "
                                "rename the local skill or add the hub one to a group you use",
                            )
                    else:
                        plan.append(("upload-new", name, None, targets, actual))
                elif S == B:
                    gone = by_id.get(st.get("id") or "")
                    why = "removed from your groups on the hub" if gone else "deleted on the hub"
                    plan.append(("delete-store", name, why, actual))
                else:
                    back = [g for g in st.get("groups") or [] if g in gids] or publish_to.get(name) or []
                    if not back:
                        self.warn_once(
                            name, "stranded", f"{name}: left all your groups on the hub but has local edits; kept"
                        )
                        continue
                    hub_obj = by_id.get(st.get("id") or "")
                    changed = hub_obj is not None and self.hub_map(hub_obj) != B
                    plan.append(("conflict" if changed else "republish", name, hub_obj, back, actual))
            elif H is not None:
                plan.append(("download", name, sk, actual))
            elif st is not None:
                plan.append(("forget", name))
        return plan

    # ------------------------------------------------------------------ cycle
    def cycle(self, hub_skills: list[dict], gids: set[str], intents: list[Intent], *, resume: set[str]) -> list[Action]:
        self.blocked.clear()
        self.catalog = self.build_catalog(hub_skills, gids)
        plan = self.plan(hub_skills, gids, intents, resume)
        destructive = [("step", p[1], p[0]) for p in plan if p[0] in DESTRUCTIVE]
        unpubs = [it for it in intents if it.kind == "unpublish"]
        destructive += sorted({("intent", it.name, it.group_id) for it in unpubs})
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
        self.blocked.update(d[1] for d in destructive if d not in allowed)

        done: list[Action] = []
        seen: dict[str, str] = {}
        published: set[tuple[str, str]] = set()
        for step in plan:
            kind, name = step[0], step[1]
            if kind in DESTRUCTIVE and ("step", name, kind) not in allowed:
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
                    actual = step[4]
                    dig = str(digest_map(actual))
                    if self.debounce and self.pending.get(name) != dig:
                        seen[name] = dig
                        continue
                    ok, extra = self._uploadable(name, step[2], actual)
                    if not ok:
                        self.blocked.add(name)
                        continue
                    if kind == "conflict":
                        self._log(
                            "CONFLICT", name, "(the hub copy changed too; keeping local, backing up the hub copy)"
                        )
                        self._hub_backup(name, step[2], "replaced-hub")
                    data = self._upload(name, step[2], step[3], gids, extra, actual)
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
                        self._log(
                            "BACKUP" if name in self.downloads else "FIRST CONTACT",
                            name,
                            "(store and hub differ; hub wins, backing up the store copy)",
                        )
                        self.backup("replaced-store", name, self.local.read_all(name))
                    self._download(name, step[2], gids, step[3])
                    done.append(Action("download", name))
                elif kind == "delete-store":
                    if self.local.scan(name) != step[3]:
                        raise ValueError("local files changed before removal; skipping deletion")
                    self.drop(name, step[2])
                    done.append(Action(kind, name, step[2]))
                elif kind == "forget" and not self.dry:
                    self.state["skills"].pop(name, None)
            except Exception as e:  # keep going with the other skills
                self.failed.add(name)
                warn(f"[store] {kind} {name} failed: {e}")
            self.save()

        # membership changes requested by views
        grouped: dict[str, list[Intent]] = {}
        for it in intents:
            if it.name in self.failed or it.name in self.blocked or (it.name, it.group_id) in published:
                continue
            if it.kind == "unpublish" and ("intent", it.name, it.group_id) not in allowed:
                continue
            grouped.setdefault(it.name, []).append(it)
        if grouped:
            fresh = {s["name"]: s for s in (hub_skills if self.dry else self.hub.list_skills())}
            for name, requests in grouped.items():
                sk = fresh.get(name)
                # Preview does not persist the baseline that adoption/download would have built.
                st = self.catalog.get(name) if self.dry else self.state["skills"].get(name)
                if not sk or skill_problem(sk) or not st or sk["id"] != st.get("id"):
                    continue
                try:
                    if any(it.kind == "unpublish" for it in requests) and sk != self.catalog.get(name):
                        raise ValueError("Hub skill changed since planning; skipping membership update")
                    done += self._membership(sk, requests, gids)
                except Exception as e:
                    self.failed.add(name)
                    warn(f"[store] membership {name} failed: {e}")
                self.save()
        self.pending = seen
        self.save()
        return done
