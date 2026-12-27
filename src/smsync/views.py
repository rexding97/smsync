"""Views: local skill directories that show a subset of the store.

A view shows every store skill that is in one of its groups (hub membership decides). Two kinds:

* ``link`` (personal view, default): each skill is a symlink into the store, so an edit made
  through the view *is* an edit of the store.
* ``copy`` (projects, always): real files that can be committed to git. Edits are copied into the
  store, store changes are copied out, three-way against the view's own base.

Each cycle a view first *ingests* local changes (edits, new skills, deletions) into the store and
turns membership changes into intents for the store; after the store synced with the hub the view
is *materialized* (links/copies created, updated or removed).

Ownership rules:
* a new skill created in a view is published to the view's primary group (its first group);
* a skill deleted in a view is removed from the primary group if it came from there; a skill that
  comes only from a shared group is restored (exclude it in the config to hide it);
* removing a skill from a group on the hub removes it from every view that no longer shows it.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import transfer
from .config import View
from .localfs import SkillDir, interrupted_edit, valid_name
from .store import Action, Intent, Store
from .util import log, match_any, read_json, sha256_bytes, warn, write_json


class ViewSync:
    def __init__(self, view: View, store: Store, state_root: Path, max_delete: int = 2, debounce: bool = True):
        self.v = view
        self.store = store
        self.dry = store.dry
        self.debounce = debounce
        self.max_delete = max_delete
        self.local = SkillDir(view.dir, store.local.exclude_files)
        self.state_path = state_root / "state" / f"view-{view.key}.json"
        self.state = read_json(self.state_path, None) or {}
        self.state.setdefault("skills", {})
        self.state.setdefault("new", [])
        self.copies: dict[str, dict] = self.state.setdefault("copies", {})
        self.deleting: set[str] = set()  # deletions waiting for the store/hub this cycle
        self.pending_removals: set[str] = set()
        self.warned: dict[str, str] = {}
        self.gids: dict[str, str] = {}  # group name -> id (resolved each cycle)

    # ------------------------------------------------------------------ helpers
    @property
    def label(self) -> str:
        return "global" if self.v.project_root is None else self.v.project_root.name

    def _log(self, *msg) -> None:
        log(("DRY-RUN " if self.dry else "") + f"[{self.label}]", *msg)

    def _warn_once(self, name: str, key: str, *msg) -> None:
        if self.warned.get(name) != key:
            warn(f"[{self.label}]", *msg)
            self.warned[name] = key

    def save(self) -> None:
        if not self.dry:
            write_json(self.state_path, self.state)

    def wanted(self, name: str) -> bool:
        return valid_name(name) and match_any(name, self.v.include) and not match_any(name, self.v.exclude)

    def resolve(self, groups_by_name: dict[str, dict]) -> bool:
        """Map group names to ids. False if the primary group is missing (view skipped)."""
        self.gids = {}
        for g in self.v.groups:
            if g in groups_by_name:
                self.gids[g] = groups_by_name[g]["id"]
            else:
                self._warn_once(
                    "*group*" + g,
                    "missing",
                    f"group {g!r} does not exist; create it with `smsync group create {g}`"
                    + (" (view skipped)" if g == self.v.primary else " (ignored)"),
                )
        return self.v.primary in self.gids

    def usable(self) -> bool:
        """A missing view directory with synced skills is never read as 'delete everything'."""
        if self.v.dir.is_dir() or not self.state["skills"]:
            return True
        self._warn_once(
            "*root*",
            "missing",
            f"{self.v.dir} is missing but {len(self.state['skills'])} skills were synced into it; view skipped "
            "(restore the directory, or remove the view's state to start over)",
        )
        return False

    @property
    def primary_id(self) -> str:
        return self.gids[self.v.primary]

    @property
    def active_gids(self) -> set[str]:
        """Ids of the groups shown here (disabled groups stay in the store but are hidden)."""
        return {gid for name, gid in self.gids.items() if name not in self.v.disabled_groups}

    def shows(self, sk: dict | None) -> bool:
        return sk is not None and bool(set(sk.get("groupIds") or []) & self.active_gids)

    def desired(self, catalog: dict[str, dict]) -> set[str]:
        names = set(self.store.local.names())
        if self.dry:
            names |= set(catalog)
        out = {n for n in names if self.wanted(n) and (self.shows(catalog.get(n)) or n in self.state["new"])}
        for n in self.state["skills"]:  # temporarily broken skills keep their place
            if not self.wanted(n):  # excluded since (`smsync skill off`): leaves the view
                continue
            if n in self.store.bad or (self.shows(catalog.get(n)) and self.store.local.path(n).is_dir()):
                out.add(n)
        return out

    def _path(self, name: str) -> Path:
        return self.v.dir / name

    def _is_store_link(self, name: str) -> bool:
        p = self._path(name)
        if not p.is_symlink():
            return False
        return os.path.realpath(p) == os.path.realpath(self.store.local.path(name))

    def _is_real_dir(self, name: str) -> bool:
        p = self._path(name)
        return p.is_dir() and not p.is_symlink()

    def _link(self, name: str) -> None:
        self._log("LINK", name, "-> store")
        if self.dry:
            return
        self.v.dir.mkdir(parents=True, exist_ok=True)
        os.symlink(self.store.local.path(name), self._path(name))

    def _replace_with_link(self, name: str) -> None:
        if self.dry:
            self._log("LINK", name, "-> store (replacing the directory)")
            return
        transfer.archive(
            self._path(name), transfer.backup_dir("replaced-view", self.store.backup_root) / self.v.key / name
        )
        self._link(name)

    def _copy(self, name: str, *, into_store: bool) -> bool:
        """Record the old and intended digests before the first file replacement."""
        if into_store:
            source, dest = self.local, self.store.local
            pending, save = self.store.imports, self.store.save
            self._log("INGEST", name, "-> store")
        else:
            source, dest = self.store.local, self.local
            pending, save = self.copies, self.save
            self._log("COPY", name, "<- store")
        if self.dry:
            if into_store:
                self.store.preview_import(name, self._path(name))
            return True
        try:
            files = source.read_all(name)
            if "SKILL.md" not in files:
                raise ValueError("source has no SKILL.md")
            target = {p: sha256_bytes(data) for p, data in files.items()}
            pending[name] = {"view": self.v.key, "before": dest.scan(name), "target": target}
            save()
            dest.write_skill(name, files)
            if dest.scan(name) != target:
                raise ValueError("copy verification failed")
        except (OSError, ValueError) as e:
            self.store.failed.add(name)
            warn(f"[{self.label}] copy {name} to {dest.root} failed: {e}")
            return False
        del pending[name]
        if not into_store:
            self.state["skills"][name] = {"base": target}
        return True

    def _pending(self, name: str) -> bool:
        return name in self.copies or self._store_unavailable(name)

    def _store_unavailable(self, name: str) -> bool:
        return (
            name in self.store.skipped
            or name in self.store.failed
            or name in self.store.downloads
            or name in self.store.imports
        )

    def recover_imports(self, resume: set[str]) -> None:
        if self.v.mode != "sync":
            return
        for name, record in list(self.store.imports.items()):
            if record["view"] != self.v.key or not self.wanted(name) or not self._is_real_dir(name):
                continue
            if not (self._path(name) / "SKILL.md").is_file():
                continue
            source = self.local.scan(name)
            if source != record["target"] or interrupted_edit(record, self.store.local.scan(name)):
                if name not in resume:
                    self._warn_once(
                        name,
                        "import-edit",
                        f"{name}: interrupted import with edits; "
                        f"review before --resume {name} (backs up store and imports the view)",
                    )
                    continue
                self.store.backup("interrupted-store", name, self.store.local.read_all(name))
            self._log("RECOVER", name, "interrupted import")
            if not self._copy(name, into_store=True):
                continue
            self.store.imports.pop(name, None)
            if name not in self.state["skills"] and name not in self.state["new"]:
                self.state["new"].append(name)
            self.state["skills"][name] = {"base": source}
            self.save()

    def _intent(self, kind: str, name: str) -> Intent:
        return Intent(kind, name, self.primary_id, self.v.primary, self.v.label)

    # ------------------------------------------------------------------ ingest
    def ingest(self, catalog: dict[str, dict]) -> list[Intent]:
        intents: list[Intent] = []
        self.deleting = set()
        sync = self.v.mode == "sync"
        store_names = set(self.store.local.names())
        skills = self.state["skills"]
        new = self.state["new"]

        for name in self.local.dirs():
            if self._pending(name) or not self.wanted(name) or not self._is_real_dir(name):
                continue
            if not (self._path(name) / "SKILL.md").is_file():
                self._warn_once(name, "nodir", f"{self._path(name)}: not a valid skill (no SKILL.md); left alone")
                continue
            st = skills.get(name)
            in_store = name in store_names
            if self.v.materialize == "link":
                if in_store:
                    V, S = self.local.scan(name), self.store.local.scan(name)
                    if V == S:
                        self._replace_with_link(name)
                    elif st is None or not sync:
                        self._log(
                            "FIRST CONTACT", name, "(differs from the store; store wins, backing up the view copy)"
                        )
                        self._replace_with_link(name)
                    else:
                        self._log("EDIT", name, "(a real directory replaced the link; it wins)")
                        self.store.backup("replaced-store", name, self.store.local.read_all(name))
                        if not self._copy(name, into_store=True):
                            continue
                        self._replace_with_link(name)
                    skills[name] = {}
                elif name in catalog:
                    if self.local.scan(name) == self.store.hub_map(catalog[name]):
                        self._log("ADOPT", name, "(identical to the hub; moving it into the store)")
                        if self.dry:
                            self.store.preview_import(name, self._path(name))
                        else:
                            shutil.move(str(self._path(name)), str(self.store.local.path(name)))
                            self._link(name)
                        skills[name] = {}
                    # else: wait until the store downloaded it, then first contact
                elif sync:
                    self._log("NEW", name, f"(moving into the store, publishing to {self.v.primary})")
                    if self.dry:
                        self.store.preview_import(name, self._path(name))
                    else:
                        self.store.local.root.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(self._path(name)), str(self.store.local.path(name)))
                        self._link(name)
                    skills[name] = {}
                    if name not in new:
                        new.append(name)
            else:  # copy view
                if not sync:
                    continue
                V = self.local.scan(name)
                if st is None:
                    if in_store or name in catalog:
                        continue  # first contact is resolved by materialize (store wins)
                    self._log("NEW", name, f"(publishing to {self.v.primary})")
                    if not self._copy(name, into_store=True):
                        continue
                    skills[name] = {"base": V}
                    if name not in new:
                        new.append(name)
                    continue
                Bv = st.get("base")
                if Bv == V:
                    continue
                S = self.store.local.scan(name) if in_store else None
                if S is None:
                    self._log("EDIT", name, f"(edited after it left the store; publishing to {self.v.primary})")
                    if not self._copy(name, into_store=True):
                        continue
                    if name not in new:
                        new.append(name)
                elif S == V:
                    pass
                elif Bv == S:
                    if not self._copy(name, into_store=True):
                        continue
                else:
                    self._log("CONFLICT", name, "(view and store both changed; view wins, backing up the store copy)")
                    self.store.backup("replaced-store", name, self.store.local.read_all(name))
                    if not self._copy(name, into_store=True):
                        continue
                st["base"] = V

        # deletions: in our state but gone from the view
        for name in sorted(skills):
            if self._pending(name) or not self.wanted(name):
                continue
            if os.path.lexists(self._path(name)):
                continue
            if name in new:
                self._log("DELETE", name, "(deleted before it was published)")
                new.remove(name)
                skills.pop(name)
                if name in store_names and not catalog.get(name):
                    self.store.drop(name, "deleted in a view before it was published")
                continue
            sk = catalog.get(name)
            if sk is None:
                skills.pop(name)  # gone everywhere already
                continue
            if sync and self.primary_id in (sk.get("groupIds") or []):
                self.deleting.add(name)
                intents.append(self._intent("unpublish", name))
            else:
                via = sorted(
                    n for n, g in self.gids.items() if g in (sk.get("groupIds") or []) and g in self.active_gids
                )
                if not via:  # only in disabled groups: nothing to restore
                    skills.pop(name)
                    continue
                self._warn_once(
                    name,
                    "restore",
                    f"{name} comes from group(s) {via}, not from {self.v.primary!r}; restoring it. To hide it "
                    f"here add it to `exclude` in the config, or remove it from those groups on the hub.",
                )
        for name in new:
            if (
                not self._pending(name)
                and sync
                and self.wanted(name)
                and (name in skills or os.path.lexists(self._path(name)))
            ):
                intents.append(self._intent("publish", name))
        self.save()
        return intents

    # ------------------------------------------------------------------ materialize
    def materialize(self, catalog: dict[str, dict], resume: set[str]) -> list[Action]:
        done: list[Action] = []
        skills = self.state["skills"]
        new = self.state["new"]
        # published new skills are ordinary skills now
        for name in list(new):
            if self.primary_id in ((catalog.get(name) or {}).get("groupIds") or []):
                new.remove(name)
        D = self.desired(catalog)
        store_names = set(self.store.local.names())
        for name in sorted(D):
            if name in self.deleting or self._store_unavailable(name):
                continue
            p = self._path(name)
            if self.v.materialize == "link":
                if self._is_store_link(name):
                    skills.setdefault(name, {})
                    continue
                if p.is_symlink() or (p.exists() and not p.is_dir()):
                    self._warn_once(name, "foreign", f"{p} exists and is not managed by smsync; left alone")
                    continue
                if not os.path.lexists(p):
                    if name not in store_names and not self.dry:
                        continue
                    self._link(name)
                    skills[name] = {}
                elif self._is_real_dir(name) and name in store_names:
                    if self.local.scan(name) != self.store.local.scan(name):
                        self._log(
                            "FIRST CONTACT", name, "(differs from the store; store wins, backing up the view copy)"
                        )
                    self._replace_with_link(name)
                    skills[name] = {}
                continue
            # copy view
            if p.is_symlink():
                self._warn_once(name, "foreign", f"{p} is a symlink; copy views need real directories; left alone")
                continue
            if name not in store_names:
                if self.dry and not os.path.lexists(p):
                    self._log("COPY", name, "<- store")
                continue
            if name in self.copies:
                if interrupted_edit(self.copies[name], self.local.scan(name)):
                    if name not in resume:
                        self.store.blocked.add(name)
                        self._warn_once(
                            name,
                            "copy-edit",
                            f"{name}: edited after interrupted copy; "
                            f"review before --resume {name} (backs up and replaces project copy)",
                        )
                        continue
                    self.store.backup("interrupted-view", name, self.local.read_all(name), where=self.v.key)
                self._log("RECOVER", name, "interrupted view copy")
                self._copy(name, into_store=False)
                continue
            S = self.store.local.scan(name)
            st = skills.get(name)
            if not os.path.lexists(p):
                self._copy(name, into_store=False)
                continue
            if not (p / "SKILL.md").is_file():
                continue
            V = self.local.scan(name)
            if V == S:
                if st is None or st.get("base") != V:
                    skills[name] = {"base": V}
                continue
            if st is None:
                self._log("FIRST CONTACT", name, "(differs from the store; store wins, backing up the view copy)")
                self.store.backup("replaced-view", name, self.local.read_all(name), where=self.v.key)
                self._copy(name, into_store=False)
            elif st.get("base") == V:
                self._copy(name, into_store=False)
            elif self.v.mode == "sync":
                # Ingest already recorded every observed edit. A new digest here arrived during I/O.
                self.store.pause(name)
                warn(f"[{self.label}] {name}: view changed during sync; kept local edits, review before --resume")
            elif st.get("base") != S:  # pull mode: the store wins
                self._log("OVERWRITE", name, "(changed in the view, but the view is pull-only; backing it up)")
                self.store.backup("replaced-view", name, self.local.read_all(name), where=self.v.key)
                self._copy(name, into_store=False)
            else:
                self._warn_once(
                    name, "pull-edit:" + str(sorted(V.items())), f"{name}: edited, but the view is pull-only"
                )

        for name in self.copies.keys() - (D & store_names):
            self.store.blocked.add(name)
            self._warn_once(name, "copy-source", f"{name}: interrupted copy; source no longer available to this view")

        # skills this view no longer shows
        removals = []
        for name in sorted(set(skills) - D):
            if name in self.copies or name in new or name in self.deleting or self._store_unavailable(name):
                continue
            p = self._path(name)
            if not os.path.lexists(p):
                skills.pop(name)
            elif p.is_symlink():
                if self._is_store_link(name) or not p.exists():
                    self._log("UNLINK", name)
                    if not self.dry:
                        p.unlink()
                        skills.pop(name)
                    done.append(Action("unlink", name, self.label))
            elif self.v.materialize == "copy" and (p / "SKILL.md").is_file():
                if self.local.scan(name) == (skills[name] or {}).get("base"):
                    removals.append(name)
                elif self.v.mode != "sync":
                    self._warn_once(name, "orphan-edit", f"{name}: left the view's groups but has local edits; kept")
            else:
                skills.pop(name)
        if self.debounce:
            now = set(removals)
            removals = [n for n in removals if n in self.pending_removals]
            self.pending_removals = now
        if len(removals) > self.max_delete:
            self._warn_once(
                "*safety*",
                str(removals),
                f"SAFETY: {len(removals)} skills left this view's groups (> max_delete={self.max_delete}); not "
                f"deleting them: {removals}. If intended, run `smsync sync --max-delete {len(removals)}`",
            )
            self.store.blocked.update(removals)
            removals = []
        for name in removals:
            self._log("REMOVE", name, "(no longer in this view's groups)")
            if not self.dry:
                transfer.archive(
                    self._path(name), transfer.backup_dir("removed-view", self.store.backup_root) / self.v.key / name
                )
                skills.pop(name)
            done.append(Action("remove", name, self.label))
        self.save()
        self.link_agents()
        return done

    # ------------------------------------------------------------------ extras
    def push_instructions(self, groups_by_name: dict[str, dict]) -> None:
        f = self.v.instructions_file
        if not f or self.v.mode != "sync":
            return
        group = groups_by_name.get(self.v.primary)
        if group is None:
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
        self._log("INSTRUCTIONS", f"-> group {self.v.primary} ({len(text)} chars from {f.name})")
        if not self.dry:
            self.store.hub.update_group(group["id"], instructions=text)
            self.state["instructions_sha"] = sha
            self.save()

    def link_agents(self) -> None:
        """Symlink every skill of the view into the skill dirs of agents that do not read it directly."""
        if self.dry:
            return
        names = [n for n in self.local.names() if self.wanted(n)]
        roots = {str(self.local.root) + os.sep}
        if self.local.root.exists():
            roots.add(str(self.local.root.resolve()) + os.sep)
        for cdir in self.v.links:
            if names:
                cdir.mkdir(parents=True, exist_ok=True)
            elif not cdir.is_dir():
                continue
            for name in names:
                link, src = cdir / name, self.local.path(name)
                if link.is_symlink() and not link.exists():
                    link.unlink()
                if not os.path.lexists(link):
                    target = os.path.relpath(src, cdir) if self.v.links_relative else str(src)
                    os.symlink(target, link)
                    self._log("LINK", f"{cdir}/{link.name}")
            for entry in os.listdir(cdir):
                p = cdir / entry
                if p.is_symlink() and not p.exists():
                    dest = os.path.normpath(os.path.join(cdir, os.readlink(p)))
                    if any(dest.startswith(r) for r in roots):
                        p.unlink()
                        self._log("UNLINK dangling", f"{cdir}/{p.name}")
