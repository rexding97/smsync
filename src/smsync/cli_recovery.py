"""Offline diagnostics and cancellation of unfinished backend switches."""

from __future__ import annotations

import json
import sys

from . import coordination, recovery, service
from .cli_agents import _confirm
from .cli_runtime import _views
from .cli_skills import _store_dir
from .config import load_user_config, resolve_credentials
from .localfs import valid_name
from .util import SmsyncError, data_dir, log, read_json


def cmd_status(a) -> int:
    cfg = load_user_config()
    creds = None if cfg.local else resolve_credentials()
    state = data_dir() / "state"
    st = read_json(state / "store.json", {}) or {}
    record = coordination.pending()
    next_steps = [coordination.guidance(record, switched=recovery.switched(record, cfg.local))] if record else []
    migration = {k: record[k] for k in ("direction", "step")} if record else None
    pending_items = {
        "downloads": sorted(st.get("downloads", {})),
        "imports": {name: entry["view"] for name, entry in st.get("imports", {}).items()},
        "paused": sorted(set(st.get("races", {})) | set(st.get("skipped", {}))),
    }
    views = []
    for v in _views(cfg):
        vst = read_json(state / f"view-{v.key}.json", {}) or {}
        views.append(
            {
                "key": v.key,
                "label": v.label,
                "dir": str(v.dir),
                "groups": v.groups,
                "mode": v.mode,
                "materialize": v.materialize,
                "skills": len(vst.get("skills", {})),
                "copies": sorted(vst.get("copies", {})),
            }
        )
    auth = None if creds is None else "api key" if creds.api_key else "password" if creds.password else "NOT LOGGED IN"
    gateway = f"{cfg.gateway_url}/mcp/<group>" if cfg.gateway else None
    daemon = service.status()
    count = len(st.get("skills", {}))
    if not migration:
        if pending_items["downloads"] or pending_items["imports"] or any(v["copies"] for v in views):
            next_steps.append("save any new edits, then preview recovery with smsync sync --dry-run")
        for name in pending_items["paused"]:
            if valid_name(name):
                next_steps.append(f"compare both copies, then preview with smsync sync --dry-run --resume {name}")
    if a.json:
        print(
            json.dumps(
                {
                    "mode": "local" if cfg.local else "hub",
                    "gateway": gateway,
                    "hub": cfg.hub_url,
                    "auth": auth,
                    "service": daemon,
                    "store": {"dir": str(cfg.store_dir), "skills": count},
                    "recovery": pending_items,
                    "migration": migration,
                    "next_steps": next_steps,
                    "views": views,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if cfg.local:
        print("mode:     local (groups, skills and MCP servers on this machine; `smsync hub connect` for more)")
    else:
        print(f"hub:      {cfg.hub_url}")
        print(f"auth:     {auth}")
    if gateway:
        print(f"gateway:  {gateway}")
    print(f"service:  {daemon}")
    print(f"store:    {cfg.store_dir} ({count} skills synced)")
    if migration:
        print(f"migration: hub {migration['direction']} ({migration['step']})")

    for kind, entries in pending_items.items():
        if entries:
            print(f"          {kind}: {', '.join(sorted(entries))}")
    for step in next_steps:
        print(f"next:      {step}")
    for view in views:
        print(f"view:     {view['label']}")
        print(
            f"          dir={view['dir']} groups={','.join(view['groups'])} mode={view['mode']} "
            f"{view['materialize']} skills={view['skills']}"
        )
        if view["copies"]:
            print(f"          interrupted copies: {', '.join(view['copies'])}")
    return 0


def cmd_hub_cancel(a) -> int:
    record = coordination.pending()
    if not record:
        log("no interrupted Hub migration")
        return 0
    cfg = load_user_config()
    if recovery.switched(record, cfg.local):
        raise SmsyncError(coordination.guidance(record, switched=True))
    if cfg.local != (record["direction"] == "connect"):
        raise SmsyncError("unexpected backend; restore the original configuration before cancelling")
    if not cfg.local and not coordination.same_hub(record, cfg.hub_url):
        raise SmsyncError("Hub address changed; restore the original configuration before cancelling")
    log(f"Cancel hub {record['direction']} ({record['step']}). Only local files will be restored.")
    if record.get("files") or record.get("skills"):
        print(f"  backups: {data_dir() / 'backups' / record['snapshot']}")
    for name, item in record.get("skills", {}).items():
        print(f"  {'restore' if item['existed'] else 'remove downloaded files for'} skill {name}")
    for name, item in record.get("files", {}).items():
        print(f"  {'restore' if item['before'] else 'remove newly created'} {name}")
    if record["direction"] == "connect":
        log("Changes already made on the Hub will remain. Confirmed operations may exclude the last request.")
        for action in record.get("remote", []):
            print(f"  Hub: {action}")
    store = _store_dir(cfg)
    if a.dry_run or not a.yes:
        recovery.cancel(record, store, apply=False)
    if a.dry_run:
        log("dry run: checks passed, nothing changed. Run smsync hub cancel --yes to apply.")
        return 0
    if not a.yes:
        if not sys.stdin.isatty():
            log("pass --yes to cancel (or --dry-run to preview)")
            return 1
        if not _confirm("restore these local files and cancel the interrupted migration?"):
            return 1
    recovery.cancel(record, store, apply=True)
    log("migration cancelled locally. Review the next sync with smsync sync --dry-run")
    return 0
