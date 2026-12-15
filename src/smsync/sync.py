"""One sync cycle: views -> store -> hub -> store -> views."""

from __future__ import annotations

from pathlib import Path

from .config import View
from .history import History
from .hub import Hub
from .store import Action, Store
from .util import data_dir
from .views import ViewSync


class Syncer:
    def __init__(
        self,
        hub: Hub,
        views: list[View],
        store_dir: Path,
        exclude_files: list[str],
        max_delete: int = 2,
        dry_run: bool = False,
        debounce: bool = True,
        force_upload: set[str] | None = None,
        state_root: Path | None = None,
        only: set[str] | None = None,
        history: bool = False,
    ):
        root = state_root or data_dir()
        self.hub = hub
        self.store = Store(hub, store_dir, exclude_files, root, max_delete, dry_run, debounce, force_upload)
        self.views = [ViewSync(v, self.store, root, max_delete, debounce) for v in views]
        self.history = History(store_dir, history, dry_run)
        self.only = only  # view keys to ingest/materialize (None = all); the store always sees every group

    def adopt_runtime(self, old: Syncer) -> None:
        """Keep debounce/warning memory when the daemon reloads its configuration."""
        s, o = self.store, old.store
        s.pending, s.pending_destructive, s.warned = o.pending, o.pending_destructive, o.warned
        prev = {vs.v.key: vs for vs in old.views}
        for vs in self.views:
            if vs.v.key in prev:
                p = prev[vs.v.key]
                vs.warned, vs.pending_removals = p.warned, p.pending_removals

    def cycle(self) -> list[Action]:
        self.history.snapshot_local()
        hub_skills = self.hub.list_skills()
        groups = {g["name"]: g for g in self.hub.list_groups()}
        active = [vs for vs in self.views if vs.resolve(groups)]
        gids = {g for vs in active for g in vs.gids.values()}
        catalog = self.store.build_catalog(hub_skills, gids)
        self.store.catalog = catalog
        work = [vs for vs in active if (self.only is None or vs.v.key in self.only) and vs.usable()]
        intents = []
        for vs in work:
            intents += vs.ingest(catalog)
        done = self.store.cycle(hub_skills, gids, intents)
        if done and not self.store.dry:
            hub_skills = self.hub.list_skills()
            catalog = self.store.build_catalog(hub_skills, gids)
        for vs in work:
            done += vs.materialize(catalog)
            vs.push_instructions(groups)
        self.history.record(done)
        return done
