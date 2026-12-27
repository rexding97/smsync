"""View selection, sync configuration and daemon lifecycle."""

from __future__ import annotations

import os
import time
from pathlib import Path

from . import __version__, agents, coordination
from .config import (
    PROJECT_FILE,
    View,
    find_project_root,
    load_credentials_file,
    load_project,
    load_user_config,
    registered_projects,
    user_config_path,
)
from .hub import Hub
from .keys import sync_mcp_key_scope, wanted_groups
from .localhub import LocalHub
from .sync import Syncer
from .util import SmsyncError, config_dir, data_dir, log, warn


def _views(cfg, *, strict: bool = False) -> list[View]:
    """Every configured view: the personal one plus all registered projects."""
    out: list[View] = []
    g = cfg.global_view()
    if g:
        out.append(g)
    for root in registered_projects():
        try:
            v = load_project(root).view()
        except SmsyncError as e:
            if strict:
                raise
            warn(f"skipping project {root}: {e}")
            continue
        if v:
            out.append(v)
    return out


def _syncer(cfg, hub: Hub, **kw) -> Syncer:
    views = _views(cfg)
    if not views:
        raise SmsyncError("nothing to sync (no [global] groups and no registered projects)")
    return Syncer(hub, views, cfg.store_dir, cfg.exclude_files, max_delete=cfg.max_delete, history=cfg.history, **kw)


def _resolve_project(path: str | None) -> Path:
    start = Path(path or ".").resolve()
    root = find_project_root(start)
    if not root:
        raise SmsyncError(f"no {PROJECT_FILE} found in {start} or its parents (run `smsync project init`)")
    return root


def _gateway_hub(cfg) -> tuple[str, str] | None:
    """Hybrid mode: (hub URL, MCP key) when a hub is configured; the gateway adds its groups."""
    if cfg.local:
        return None
    tok = load_credentials_file().get("mcp_token")
    if not tok:
        warn("gateway: no MCP key for the hub yet (smsync key ensure); serving this machine's servers only")
        return None
    return cfg.hub_url, tok


def _gateway_token(cfg) -> str | None:
    if not cfg.local_token:
        return None
    tok = load_credentials_file().get("local_token")
    if not tok:
        warn("gateway: local_token = true but no key yet (smsync key ensure); refusing all requests")
        return "smsync-no-key-yet-" + os.urandom(8).hex()
    return tok


class _GatewayRunner:
    """Keeps the daemon's HTTP gateway in line with the config (started, re-keyed, moved, stopped)."""

    def __init__(self):
        self.http = None
        self.port = None

    def apply(self, cfg) -> None:
        from .gateway import Gateway, HttpGateway

        if not cfg.gateway:
            if self.http:
                self.http.stop()
                self.http = None
                log("[gateway] stopped (gateway = false)")
            return
        if self.http and self.port != cfg.gateway_port:
            self.http.stop()
            self.http = None
        if self.http is None:
            try:
                self.http = HttpGateway(Gateway(hub=_gateway_hub(cfg)), cfg.gateway_port, _gateway_token(cfg))
            except SmsyncError as e:
                warn(str(e))
                return
            self.port = cfg.gateway_port
            self.http.start()
        else:
            self.http.gateway.set_hub(_gateway_hub(cfg))
            self.http.set_token(_gateway_token(cfg))
            self.http.gateway.reload()


def run_daemon(backend) -> int:
    gw = _GatewayRunner()
    try:
        return _run_daemon(gw, backend)
    finally:
        if gw.http:
            gw.http.stop()


def _run_daemon(gw: _GatewayRunner, backend) -> int:
    syncer: Syncer | None = None
    stamp = None
    key_memo: dict = {}
    cycles = 0
    cfg = load_user_config()
    where = "local mode" if cfg.local else f"hub {cfg.hub_url}"
    log(f"smsync {__version__} daemon started ({where}, every {cfg.interval}s)")
    while True:
        try:
            with coordination.exclusive():
                coordination.check_ready()
                files = [user_config_path()] + [p / PROJECT_FILE for p in registered_projects()]
                files.append(data_dir() / "projects.json")
                files.append(config_dir() / "credentials.json")
                new_stamp = tuple((str(f), f.stat().st_mtime if f.exists() else 0) for f in files)
                found = tuple(agents.detected()) if cfg.agents_auto else ()
                new_stamp += (found,)
                if new_stamp != stamp or syncer is None:
                    if stamp is not None and stamp[-1] and found != stamp[-1]:
                        for k in sorted(set(found) - set(stamp[-1])):
                            log(
                                f"detected {agents.AGENTS[k].name}: its skills are linked if needed; "
                                "add its MCP entry with `smsync clients write --user`"
                            )
                    cfg = load_user_config()
                    gw.apply(cfg)
                    fresh = _syncer(cfg, backend(cfg))
                    if syncer:
                        fresh.adopt_runtime(syncer)
                    syncer, stamp = fresh, new_stamp
                    log(
                        "views:",
                        "; ".join(f"{vs.v.dir} <- {','.join(vs.v.groups)} ({vs.v.mode})" for vs in syncer.views),
                    )
                    cycles = 0
                else:
                    # A foreground command may have changed any state file between cycles.
                    if isinstance(syncer.hub, LocalHub):
                        syncer.hub.reload()
                    fresh = _syncer(cfg, syncer.hub)
                    fresh.adopt_runtime(syncer)
                    syncer = fresh
                syncer.cycle()
                if (
                    not cfg.local and cycles % max(1, 600 // max(5, cfg.interval)) == 0
                ):  # on (re)load, then about every 10 minutes
                    _auto_key_scope(syncer.hub, [vs.v for vs in syncer.views], key_memo)
                cycles += 1
        except SmsyncError as e:
            warn(f"cycle failed: {e}")
        except Exception as e:  # never let the daemon die on an unexpected error
            warn(f"cycle crashed: {e!r}")
        time.sleep(max(5, cfg.interval))


def _auto_key_scope(hub: Hub, views, memo: dict) -> None:
    """Daemon/sync helper: keep the MCP key scoped to the views' groups; warn once per state."""
    try:
        st, missing = sync_mcp_key_scope(hub, views)
    except Exception as e:
        warn(f"MCP key scope check failed: {e}")
        return
    if st == "updated":
        log(f"MCP key scope updated -> groups {wanted_groups(views)}")
    note = None
    if st == "gone":
        note = "the MCP key was deleted on the hub; run `smsync key ensure` to create a new one"
    elif missing:
        note = f"MCP key does not cover groups missing on the hub yet: {missing}"
    if note and memo.get("note") != note:
        warn(note)
    memo["note"] = note


def _gateway_probe(cfg) -> str:
    import urllib.request

    try:
        with urllib.request.urlopen(f"{cfg.gateway_url}/healthz", timeout=3) as r:
            body = r.read().decode(errors="replace")
    except Exception as e:
        raise SmsyncError(
            f"{cfg.gateway_url} not answering ({e}); is the service running? (smsync service install)"
        ) from None
    return f"{cfg.gateway_url} ({body.strip()})"
