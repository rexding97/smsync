"""Command line interface."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import os
import socket
import sys
import time
from importlib import resources
from pathlib import Path

from . import __version__, agents, clients, service
from .config import (
    PROJECT_FILE,
    View,
    find_project_root,
    load_credentials_file,
    load_project,
    load_user_config,
    registered_projects,
    resolve_credentials,
    save_credentials_file,
    save_projects,
    user_config_path,
    write_project_file,
    write_user_config,
)
from .history import History
from .hub import Credentials, Hub, HubError
from .keys import sync_mcp_key_scope, wanted_groups
from .localfs import valid_name
from .sync import Syncer
from .util import SmsyncError, atomic_write, config_dir, data_dir, log, read_json, set_verbose, warn

HOST = socket.gethostname().split(".")[0]


# ------------------------------------------------------------------ plumbing
def _hub(cfg, creds: Credentials | None = None) -> Hub:
    return Hub(cfg.hub_url, creds or resolve_credentials(), insecure=cfg.insecure_tls)


def _views(cfg) -> list[View]:
    """Every configured view: the personal one plus all registered projects."""
    out: list[View] = []
    g = cfg.global_view()
    if g:
        out.append(g)
    for root in registered_projects():
        try:
            v = load_project(root).view()
        except SmsyncError as e:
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


def _groups_by_name(hub: Hub) -> dict[str, dict]:
    return {g["name"]: g for g in hub.list_groups()}


def _lock():
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    fh = open(d / "lock", "w")  # noqa: SIM115 - held for the process lifetime
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SmsyncError("another smsync sync/daemon is running (stop it first: smsync service stop)") from None
    return fh


def _resolve_project(path: str | None) -> Path:
    start = Path(path or ".").resolve()
    root = find_project_root(start)
    if not root:
        raise SmsyncError(f"no {PROJECT_FILE} found in {start} or its parents (run `smsync project init`)")
    return root


# ------------------------------------------------------------------ init / login
def cmd_init(a) -> int:
    p = user_config_path()
    if p.exists() and not a.force:
        raise SmsyncError(f"{p} already exists (use --force to overwrite)")
    hub_url = a.hub or input("MCPHub URL (e.g. https://mcphub.example.com): ").strip()
    info = Hub(hub_url, Credentials()).public_config()
    write_user_config(hub_url, a.group, p)
    log(f"wrote {p} (hub {info.get('name', 'mcphub')} version {info.get('version', '?')})")
    found = agents.detected()
    log(f'agents detected here: {", ".join(found) or "none"} (agents = "auto"; see `smsync agents --detect`)')
    log("next: smsync login")
    return 0


def cmd_login(a) -> int:
    cfg = load_user_config()
    username = a.username or input("MCPHub username: ").strip()
    password = sys.stdin.readline().rstrip("\n") if a.password_stdin else getpass.getpass("MCPHub password: ")
    hub = Hub(cfg.hub_url, Credentials(username=username, password=password), insecure=cfg.insecure_tls)
    hub.login(username, password)
    creds = load_credentials_file()
    if a.store_password:
        creds.update(username=username, password=password)
        save_credentials_file(creds)
        log("stored username/password in", config_dir() / "credentials.json", "(mode 600)")
        return 0
    name = f"smsync-sync@{HOST}"
    for k in hub.list_keys():
        if k.get("name") == name:
            hub.delete_key(k["id"])  # token is only shown once: rotate instead of reusing
    key = hub.create_key(name, "all")
    probe = Hub(cfg.hub_url, Credentials(api_key=key["token"]), insecure=cfg.insecure_tls)
    probe.list_skills()
    creds.pop("password", None)
    creds.update(api_key=key["token"], api_key_id=key["id"], username=username)
    save_credentials_file(creds)
    log(
        f"created hub key {name!r} (access: all) and stored it in {config_dir() / 'credentials.json'}; "
        "your password was not saved"
    )
    return 0


def cmd_logout(a) -> int:
    cfg = load_user_config()
    creds = load_credentials_file()
    hub = _hub(cfg)
    for kid in (creds.get("mcp_key_id"), creds.get("api_key_id")):
        if kid:
            try:
                hub.delete_key(kid)
            except HubError as e:
                warn(f"could not delete hub key {kid}: {e}")
    save_credentials_file({})
    (config_dir() / "env").unlink(missing_ok=True)
    log("removed local credentials and revoked smsync keys on the hub")
    return 0


# ------------------------------------------------------------------ sync
def cmd_sync(a) -> int:
    cfg = load_user_config()
    if a.max_delete is not None:
        cfg.max_delete = a.max_delete
    only = None
    if a.project:
        root = _resolve_project(a.project)
        v = load_project(root).view()
        only = {v.key} if v else set()
        if root not in registered_projects():
            raise SmsyncError(f"{root} is not registered (smsync project add {root})")
    elif a.global_only:
        only = {"global"}
    lock = None if a.dry_run else _lock()
    hub = _hub(cfg)
    s = _syncer(cfg, hub, dry_run=a.dry_run, debounce=False, force_upload=set(a.force_upload or []), only=only)
    acts = s.cycle(resume=set(a.resume or []))
    if not a.dry_run:
        _auto_key_scope(hub, [vs.v for vs in s.views], {})
    log(("planned" if a.dry_run else "done") + f": {len(acts)} change(s), {len(s.views)} view(s)")
    del lock
    if s.store.failed or s.store.blocked:
        warn(f"sync incomplete: {len(s.store.failed)} failed, {len(s.store.blocked)} blocked")
        return 2 if s.store.failed else 3
    return 0


def cmd_daemon(a) -> int:
    lock = _lock()
    syncer: Syncer | None = None
    stamp = None
    key_memo: dict = {}
    cycles = 0
    cfg = load_user_config()
    log(f"smsync {__version__} daemon started (hub {cfg.hub_url}, every {cfg.interval}s)")
    while True:
        try:
            files = [user_config_path()] + [p / PROJECT_FILE for p in registered_projects()]
            files.append(data_dir() / "projects.json")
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
                fresh = _syncer(cfg, _hub(cfg))
                if syncer:
                    fresh.adopt_runtime(syncer)
                syncer, stamp = fresh, new_stamp
                log("views:", "; ".join(f"{vs.v.dir} <- {','.join(vs.v.groups)} ({vs.v.mode})" for vs in syncer.views))
                cycles = 0
            syncer.cycle()
            if cycles % max(1, 600 // max(5, cfg.interval)) == 0:  # on (re)load, then about every 10 minutes
                _auto_key_scope(syncer.hub, [vs.v for vs in syncer.views], key_memo)
            cycles += 1
        except SmsyncError as e:
            warn(f"cycle failed: {e}")
        except Exception as e:  # never let the daemon die on an unexpected error
            warn(f"cycle crashed: {e!r}")
        time.sleep(max(5, cfg.interval))
    del lock


def cmd_status(a) -> int:
    cfg = load_user_config()
    creds = resolve_credentials()
    state = data_dir() / "state"
    st = read_json(state / "store.json", {}) or {}
    recovery = {
        "downloads": sorted(st.get("downloads", {})),
        "imports": {name: entry["view"] for name, entry in st.get("imports", {}).items()},
        "paused": sorted(st.get("races", {})),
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
    auth = "api key" if creds.api_key else "password" if creds.password else "NOT LOGGED IN"
    daemon = service.status()
    count = len(st.get("skills", {}))
    if a.json:
        print(
            json.dumps(
                {
                    "hub": cfg.hub_url,
                    "auth": auth,
                    "service": daemon,
                    "store": {"dir": str(cfg.store_dir), "skills": count},
                    "recovery": recovery,
                    "views": views,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"hub:      {cfg.hub_url}")
    print(f"auth:     {auth}")
    print(f"service:  {daemon}")
    print(f"store:    {cfg.store_dir} ({count} skills synced)")
    for kind, entries in recovery.items():
        if entries:
            print(f"          {kind}: {', '.join(sorted(entries))}")
    for view in views:
        print(f"view:     {view['label']}")
        print(
            f"          dir={view['dir']} groups={','.join(view['groups'])} mode={view['mode']} "
            f"{view['materialize']} skills={view['skills']}"
        )
        if view["copies"]:
            print(f"          interrupted copies: {', '.join(view['copies'])}")
    return 0


# ------------------------------------------------------------------ projects & groups
def _ensure_group(hub: Hub, name: str, create: bool, delivery: str = "both") -> dict:
    groups = _groups_by_name(hub)
    if name in groups:
        return groups[name]
    if not create:
        raise SmsyncError(f"group {name!r} does not exist on the hub (pass --create-group)")
    g = hub.create_group(name, description=f"created by smsync on {HOST}", skills_delivery=delivery)
    log(f"created group {name!r} (skillsDelivery={delivery})")
    return g


def cmd_project_init(a) -> int:
    root = Path(a.path or ".").resolve()
    groups = a.group or [root.name]
    pf = root / PROJECT_FILE
    if pf.exists() and not a.force:
        log(f"{pf} exists; registering it")
        groups = load_project(root).groups
    else:
        write_project_file(root, groups)
        log(f"wrote {pf}")
    cfg = load_user_config()
    hub = _hub(cfg)
    _ensure_group(hub, groups[0], create=not a.no_create_group)
    for g in groups[1:]:
        _ensure_group(hub, g, create=False)
    save_projects(registered_projects() + [root])
    log(
        f"registered {root} (groups {groups}). Next: smsync clients write --project {root} "
        "(the service widens this machine's MCP key to these groups by itself)"
    )
    return 0


def cmd_project_add(a) -> int:
    root = _resolve_project(a.path)
    load_project(root)
    save_projects(registered_projects() + [root])
    log(f"registered {root}")
    return 0


def cmd_project_remove(a) -> int:
    target = Path(a.path or ".").resolve()
    left = [p for p in registered_projects() if p != target]
    save_projects(left)
    log(f"unregistered {target} (files and hub skills are left as they are)")
    return 0


def cmd_project_list(a) -> int:
    for p in registered_projects():
        try:
            pc = load_project(p)
            print(f"{p}\tgroups={','.join(pc.groups)}\tmode={pc.mode}")
        except SmsyncError as e:
            print(f"{p}\tERROR: {e}")
    return 0


def cmd_group_list(a) -> int:
    cfg = load_user_config()
    hub = _hub(cfg)
    skills = hub.list_skills()
    for g in hub.list_groups():
        n = sum(1 for s in skills if g["id"] in (s.get("groupIds") or []))
        print(f"{g['name']}\tskills={n}\tservers={len(g.get('servers') or [])}\tdelivery={g.get('skillsDelivery')}")
    return 0


def cmd_group_create(a) -> int:
    cfg = load_user_config()
    _ensure_group(_hub(cfg), a.name, create=True, delivery=a.delivery)
    return 0


# ------------------------------------------------------------------ keys & env
def env_file() -> Path:
    return config_dir() / "env"


def cmd_key_ensure(a) -> int:
    cfg = load_user_config()
    hub = _hub(cfg)
    views = _views(cfg)
    wanted = wanted_groups(views)
    groups = _groups_by_name(hub)
    missing = [g for g in wanted if g not in groups]
    if missing:
        raise SmsyncError(f"groups missing on the hub: {missing} (smsync group create <name>)")
    creds = load_credentials_file()
    existing = {k["id"]: k for k in hub.list_keys()}
    key = existing.get(creds.get("mcp_key_id") or "")
    if key and creds.get("mcp_token"):
        if key.get("accessType") != "groups":  # explicit command: restore least privilege
            hub.update_key(key, accessType="groups", allowedGroups=sorted(groups[g]["id"] for g in wanted))
            log(f"MCP key was {key.get('accessType')!r}; scoped back to groups {wanted}")
        else:
            st, _ = sync_mcp_key_scope(hub, views, creds)
            log(f"updated MCP key scope -> groups {wanted}" if st == "updated" else f"MCP key already covers {wanted}")
    else:
        name = f"smsync-mcp@{HOST}"
        for k in existing.values():
            if k.get("name") == name:
                hub.delete_key(k["id"])
        key = hub.create_key(name, "groups", sorted(groups[g]["id"] for g in wanted))
        creds.update(mcp_token=key["token"], mcp_key_id=key["id"])
        save_credentials_file(creds)
        log(f"created MCP key {name!r} scoped to groups {wanted}")
    atomic_write(env_file(), f"{cfg.mcp_env_var}={creds['mcp_token']}\n".encode(), 0o600)
    log(f'wrote {env_file()} (load it with: eval "$(smsync env)")')
    return 0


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


def cmd_env(a) -> int:
    cfg = load_user_config()
    tok = load_credentials_file().get("mcp_token")
    if not tok:
        raise SmsyncError("no MCP key yet (run `smsync key ensure`)")
    print(f"export {cfg.mcp_env_var}={tok}")
    return 0


# ------------------------------------------------------------------ clients
def _chosen_clients(a) -> list[str] | None:
    if not a.clients:
        return None
    out = [c.strip() for c in a.clients.split(",") if c.strip()]
    for c in out:
        agents.get(c)  # unknown names fail here
    return out


def _skip_no_mcp(keys: list[str]) -> list[str]:
    out = []
    for k in keys:
        ag = agents.get(k)
        if ag.mcp:
            out.append(k)
        else:
            log(f"{k:9} skipped    {ag.name}: {ag.no_mcp}")
    return out


_NO_CHANGE = ("unchanged", "present", "exists")


def _edits_files(client: str) -> bool:
    m = agents.AGENTS[client].mcp
    return m.user_cli or m.fmt in ("json", "toml")


def _confirm(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_clients_write(a) -> int:
    cfg = load_user_config()
    if not load_credentials_file().get("mcp_token"):
        warn(f"no MCP key yet; configs will reference ${cfg.mcp_env_var}, create it with `smsync key ensure`")
    chosen = _chosen_clients(a)
    if a.user:
        gv = cfg.global_view()
        if not gv:
            raise SmsyncError("[global] groups are not configured")
        keys = [
            k for k in _skip_no_mcp(chosen or cfg.agents) if agents.AGENTS[k].mcp.user or agents.AGENTS[k].mcp.user_cli
        ]

        def run(only: list[str], dry: bool) -> list[tuple[str, str, str]]:
            return clients.write_user(only, cfg.hub_url, gv.groups, cfg.mcp_env_var, cfg.mcp_server_name, dry)

    else:
        root = _resolve_project(a.project)
        pc = load_project(root)
        enabled = {c: True for c in _skip_no_mcp(chosen)} if chosen else dict(pc.clients)
        for c, on in enabled.items():
            ag = agents.get(c)
            if on and ag.mcp and not ag.mcp.project:
                log(f"{c:9} skipped    {ag.name} has no project MCP file; use `smsync clients write --user`")
        keys = [c for c, on in enabled.items() if on and agents.get(c).mcp]

        def run(only: list[str], dry: bool) -> list[tuple[str, str, str]]:
            res = clients.write_project(
                root, {c: True for c in only}, cfg.hub_url, pc.groups, cfg.mcp_env_var, cfg.mcp_server_name, dry
            )
            return [(c, str(p), st) for c, p, st in res]

    if not a.dry_run and not a.yes and sys.stdin.isatty():
        # show what would change in files smsync edits, and ask first
        plan = [r for r in run([k for k in keys if _edits_files(k)], True) if r[2] not in _NO_CHANGE]
        if plan:
            for client, where, st in plan:
                print(f"  {client:9} {st:10} {where}")
            if not _confirm(f"write these {len(plan)} MCP config change(s)?"):
                log("nothing written (pass --yes to skip this question)")
                return 1
    for client, where, st in run(keys, a.dry_run):
        log(f"{client:9} {st:10} {where}")
        note = agents.AGENTS[client].mcp.note
        if note and st not in _NO_CHANGE:
            log(f"{'':9} {'':10} note: {note}")
    log(f"clients read the key from ${cfg.mcp_env_var}; make sure it is exported (smsync env)")
    return 0


def cmd_agents(a) -> int:
    """Table of known agents: where they read skills, where smsync puts their MCP entries."""
    if a.detect:
        return _agents_detect()
    try:
        mine = set(load_user_config().agents)
    except SmsyncError:
        mine = set(agents.DEFAULT_AGENTS)
    home = str(Path.home())

    def short(p) -> str:
        s = str(p)
        return "~" + s[len(home) :] if s.startswith(home) else s

    for k, ag in agents.AGENTS.items():
        mark = "*" if k in mine else " "
        skills = f"links -> {short(ag.user_skills())}" if ag.user_skills else "reads ~/.agents/skills"
        if ag.mcp:
            m = ag.mcp
            user = "claude mcp (CLI)" if m.user_cli else (short(m.user()) if m.user else "-")
            how = "" if m.fmt in ("json", "toml") else "  [snippet to paste]"
            mcp = f"{user} | {m.project or '-'}{how}"
        else:
            mcp = f"not written: {ag.no_mcp}"
        print(f"{mark} {k:10} {ag.name}")
        print(f"  {'':10} skills: {skills}")
        print(f"  {'':10} mcp:    {mcp}")
        for note in (ag.skills_note, ag.mcp.note if ag.mcp else ""):
            if note:
                print(f"  {'':10} note:   {note}")
    print("\n* = in `agents` of your config. Project files: list them under [clients] in smsync.toml.")
    return 0


def _agents_detect() -> int:
    try:
        cfg = load_user_config()
    except SmsyncError:
        cfg = None
    mine = set(cfg.agents) if cfg else set()
    found = agents.detected()
    if not found:
        print("no supported agent detected on this machine")
    for k in found:
        mark = "*" if k in mine else " "
        print(f"{mark} {k:11} {agents.AGENTS[k].name:40} ({', '.join(agents.detect(k))})")
    print("\n* = in use by your config.")
    if cfg and not cfg.agents_auto:
        missing = [k for k in found if k not in mine]
        if missing:
            print(f"detected but not in `agents`: {', '.join(missing)}")
        print('set `agents = "auto"` in your config to follow detection (an agent missed by detection,')
        print('e.g. an IDE without a command, can be added: agents = ["auto", "trae"])')
    print("MCP entries for these: `smsync clients write --user` (shows the changes and asks first)")
    return 0


# ------------------------------------------------------------------ skill & service & doctor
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


def cmd_history(a) -> int:
    cfg = load_user_config()
    if a.skill and not valid_name(a.skill):
        raise SmsyncError(f"invalid skill name {a.skill!r}")
    if a.hub:
        if not a.skill or a.patch or a.n < 1:
            raise SmsyncError("use history NAME --hub [-n N] with N > 0; -p is for local Git history")
        hub = _hub(cfg)
        matches = [s for s in hub.list_skills() if s["name"] == a.skill]
        if len(matches) != 1:
            raise SmsyncError(f"expected one visible Hub skill named {a.skill!r}, found {len(matches)}")
        revisions = hub.list_revisions(matches[0]["id"])
        for rev in revisions[: a.n]:
            actor = (rev.get("actor") or {}).get("username") or "-"
            current = " (current)" if rev.get("current") else ""
            print(f"r{rev['revision']}{current}  {rev.get('createdAt') or '-'}  {actor}  {rev['version'][:12]}")
        if not revisions:
            print("no Hub revisions")
        return 0
    out = History(cfg.store_dir, cfg.history).log(a.skill, a.patch, a.n)
    print(out.rstrip() if out else "no history yet (it starts with the next sync)")
    return 0


def cmd_restore(a) -> int:
    cfg = load_user_config()
    if not valid_name(a.skill):
        raise SmsyncError(f"invalid skill name {a.skill!r}")
    History(cfg.store_dir, cfg.history).restore(a.skill, a.rev)
    log(f"restored {a.skill} to {a.rev}; the next sync uploads it to the hub and every view")
    return 0


def cmd_skill_list(a) -> int:
    cfg = load_user_config()
    hub = _hub(cfg)
    names = {g["id"]: g["name"] for g in hub.list_groups()}
    views = _views(cfg)
    for s in sorted(hub.list_skills(), key=lambda s: s["name"]):
        gs = [names.get(g, g) for g in s.get("groupIds") or []]
        shown = [v.label for v in views if set(gs) & set(v.groups)]
        if a.all or shown:
            print(f"{s['name']}\tgroups={','.join(gs) or '-'}\tviews={','.join(shown) or '-'}")
    return 0


def cmd_skill_groups(a) -> int:
    """Change a skill's group membership on the hub (the hub owns membership)."""
    cfg = load_user_config()
    hub = _hub(cfg)
    groups = _groups_by_name(hub)
    for g in (a.add or []) + (a.remove or []):
        if g not in groups:
            raise SmsyncError(f"group {g!r} does not exist")
    sk = next((s for s in hub.list_skills() if s["name"] == a.name), None)
    if sk is None:
        raise SmsyncError(f"no skill named {a.name!r} on the hub")
    ids = list(sk.get("groupIds") or [])
    ids += [groups[g]["id"] for g in a.add or [] if groups[g]["id"] not in ids]
    ids = [i for i in ids if i not in {groups[g]["id"] for g in a.remove or []}]
    if not ids and not sk.get("global") and not a.yes:
        raise SmsyncError("that would leave the skill in no group (pass --yes if intended)")
    hub.set_publication(sk, groupIds=ids, enabled=True if ids else sk.get("enabled", False))
    by_id = {g["id"]: n for n, g in groups.items()}
    log(f"{a.name}: groups = {[by_id.get(i, i) for i in ids]} (views follow on the next sync)")
    return 0


def cmd_service(a) -> int:
    if a.action == "install":
        log(service.install(a.dry_run))
    elif a.action == "uninstall":
        log(service.uninstall())
    else:
        print(service.status())
    return 0


def cmd_doctor(a) -> int:
    ok = True

    def check(label: str, fn):
        nonlocal ok
        try:
            msg = fn()
            print(f"  ok    {label}" + (f": {msg}" if msg else ""))
        except Exception as e:
            ok = False
            print(f"  FAIL  {label}: {e}")

    print("smsync doctor")
    cfg = None

    def _cfg():
        nonlocal cfg
        cfg = load_user_config()
        return str(cfg.path)

    check("config", _cfg)
    if cfg is None:
        return 1
    hub = _hub(cfg)
    check("hub reachable", lambda: f"{cfg.hub_url} ({hub.public_config().get('version', '?')})")
    check("credentials", lambda: f"{len(hub.list_skills())} skills visible")
    groups: dict = {}

    def _groups():
        groups.update(_groups_by_name(hub))
        return ", ".join(sorted(groups))

    check("groups", _groups)
    for v in _views(cfg):

        def _v(v=v):
            missing = [g for g in v.groups if g not in groups]
            if missing:
                raise SmsyncError(f"groups missing on hub: {missing}")
            if not v.dir.is_dir():
                raise SmsyncError(f"{v.dir} does not exist (it will be created on first sync)")
            return f"{v.dir} <- {','.join(v.groups)} ({v.mode}, {v.materialize})"

        check(f"view {v.label}", _v)

    def _key():
        if not load_credentials_file().get("mcp_token"):
            raise SmsyncError("no MCP key; run `smsync key ensure`")
        if not os.environ.get(cfg.mcp_env_var):
            raise SmsyncError(
                f'${cfg.mcp_env_var} is not set in this shell; add `eval "$(smsync env)"` to your shell profile'
            )
        return f"${cfg.mcp_env_var} set"

    check("MCP key for clients", _key)
    check("service", service.status)
    return 0 if ok else 1


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="smsync",
        description="Sync agent skills and MCP client configs across machines and projects through MCPHub.",
    )
    ap.add_argument("-V", "--version", action="version", version=f"smsync {__version__}")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("init", help="create the user config")
    p.add_argument("--hub", help="MCPHub base URL")
    p.add_argument("--group", default="common", help="group for personal skills (default: common)")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("login", help="log in once and store a per-machine hub key (password is not stored)")
    p.add_argument("--username")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    p.add_argument(
        "--store-password",
        action="store_true",
        help="store username/password instead of creating a key (not recommended)",
    )
    p.set_defaults(fn=cmd_login)

    p = sub.add_parser("logout", help="revoke this machine's smsync keys and delete local credentials")
    p.set_defaults(fn=cmd_logout)

    p = sub.add_parser("sync", help="run one sync cycle now")
    p.add_argument("--dry-run", action="store_true", help="show what would change")
    p.add_argument("--max-delete", type=int, help="allow more deletions than max_delete for this run")
    p.add_argument("--project", nargs="?", const=".", help="only this project (default: current dir)")
    p.add_argument("--global-only", action="store_true", help="only the personal [global] target")
    p.add_argument(
        "--resume",
        action="append",
        metavar="NAME",
        help="retry normal sync for a paused skill after reviewing edits (keeps binary safeguards)",
    )
    p.add_argument(
        "--force-upload",
        action="append",
        metavar="NAME",
        help="upload this skill even if that drops or reverts binary files only the hub has (repeatable)",
    )
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("daemon", help="sync continuously (used by the service)")
    p.set_defaults(fn=cmd_daemon)

    p = sub.add_parser("status", help="show configuration, targets and service state")
    p.add_argument("--json", action="store_true", help="print machine-readable local status and pending recovery")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("doctor", help="check configuration, connectivity and keys")
    p.set_defaults(fn=cmd_doctor)

    pj = sub.add_parser("project", help="manage per-project sync").add_subparsers(dest="sub", required=True)
    p = pj.add_parser("init", help=f"create {PROJECT_FILE}, create the group, register the project")
    p.add_argument("path", nargs="?")
    p.add_argument(
        "--group",
        action="append",
        help="group (repeatable; the first owns new skills; default: directory name; extra groups must exist)",
    )
    p.add_argument("--no-create-group", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_project_init)
    p = pj.add_parser("add", help=f"register an existing project that has a {PROJECT_FILE}")
    p.add_argument("path", nargs="?")
    p.set_defaults(fn=cmd_project_add)
    p = pj.add_parser("remove", help="stop syncing a project")
    p.add_argument("path", nargs="?")
    p.set_defaults(fn=cmd_project_remove)
    p = pj.add_parser("list", help="list registered projects")
    p.set_defaults(fn=cmd_project_list)

    gp = sub.add_parser("group", help="MCPHub groups").add_subparsers(dest="sub", required=True)
    p = gp.add_parser("list")
    p.set_defaults(fn=cmd_group_list)
    p = gp.add_parser("create")
    p.add_argument("name")
    p.add_argument("--delivery", default="both", choices=["both", "tools", "native", "off"])
    p.set_defaults(fn=cmd_group_create)

    kp = sub.add_parser("key", help="group-scoped MCP key for AI clients").add_subparsers(dest="sub", required=True)
    p = kp.add_parser("ensure", help="create/update this machine's MCP key for all configured groups")
    p.set_defaults(fn=cmd_key_ensure)

    p = sub.add_parser("env", help="print `export VAR=token` for the MCP key (eval it in your shell)")
    p.set_defaults(fn=cmd_env)

    p = sub.add_parser("agents", help="supported AI agents: skill dirs and MCP config files")
    p.add_argument("--detect", action="store_true", help="which agents are installed here, and why")
    p.set_defaults(fn=cmd_agents)

    cp = sub.add_parser("clients", help="AI client MCP configs").add_subparsers(dest="sub", required=True)
    p = cp.add_parser("write", help="write/merge the hub entries into the AI agents' MCP configs")
    p.add_argument("--project", nargs="?", const=".", help="project root (default: current dir)")
    p.add_argument("--user", action="store_true", help="write user-level configs for the [global] groups")
    p.add_argument("--clients", help="comma list of agents (default: `agents` / [clients]; see `smsync agents`)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask before changing files")
    p.set_defaults(fn=cmd_clients_write)

    sp = sub.add_parser("skill", help="skills: install the smsync skill, list, change groups").add_subparsers(
        dest="sub", required=True
    )
    p = sp.add_parser("install", help="copy the smsync skill into your skills dir")
    p.add_argument("--dir", help="skills dir (default: [global] dir or ~/.agents/skills)")
    p.set_defaults(fn=cmd_skill_install)
    p = sp.add_parser("list", help="hub skills with their groups and the local views showing them")
    p.add_argument("--all", action="store_true", help="also skills no local view shows")
    p.set_defaults(fn=cmd_skill_list)
    p = sp.add_parser("groups", help="add/remove a skill to/from hub groups")
    p.add_argument("name")
    p.add_argument("--add", action="append", metavar="GROUP")
    p.add_argument("--remove", action="append", metavar="GROUP")
    p.add_argument("--yes", action="store_true", help="allow leaving the skill in no group")
    p.set_defaults(fn=cmd_skill_groups)

    p = sub.add_parser("history", help="version history of the skills in the store")
    p.add_argument("skill", nargs="?", help="only this skill")
    p.add_argument("--hub", action="store_true", help="list MCPHub revisions for NAME (read-only)")
    p.add_argument("-p", "--patch", action="store_true", help="show the changes")
    p.add_argument("-n", type=int, default=30, help="number of entries (default 30)")
    p.set_defaults(fn=cmd_history)
    p = sub.add_parser("restore", help="put a skill back to an earlier version (see `smsync history`)")
    p.add_argument("skill")
    p.add_argument("rev", help="commit from `smsync history`")
    p.set_defaults(fn=cmd_restore)

    p = sub.add_parser("service", help="manage the background service (systemd / launchd)")
    p.add_argument("action", choices=["install", "uninstall", "status"])
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_service)
    return ap


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    set_verbose(a.verbose)
    try:
        return a.fn(a) or 0
    except SmsyncError as e:
        print(f"smsync: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
