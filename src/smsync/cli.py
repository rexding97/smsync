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

from . import __version__, agents, clients, hubconnect, importer, mcpimport, service, tomledit
from . import sources as srcmod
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
from .localfs import SkillDir, valid_name
from .localhub import LocalHub
from .mcpconfig import McpConfig, group_server_names, server_kind
from .sync import Syncer
from .util import SmsyncError, atomic_write, config_dir, data_dir, log, read_json, set_verbose, warn

HOST = socket.gethostname().split(".")[0]


# ------------------------------------------------------------------ plumbing
def _hub(cfg, creds: Credentials | None = None) -> Hub:
    _need_hub(cfg)
    return Hub(cfg.hub_url, creds or resolve_credentials(), insecure=cfg.insecure_tls)


def _need_hub(cfg, what: str = "this command") -> None:
    if cfg.local:
        raise SmsyncError(
            f"{what} needs an MCPHub; this machine runs in local mode (connect one: smsync hub connect URL)"
        )


def _backend(cfg):
    """Where groups and skills live: the hub, or this machine (local mode)."""
    if cfg.local:
        return LocalHub(cfg.store_dir, cfg.exclude_files)
    return _hub(cfg)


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


def _groups_by_name(hub) -> dict[str, dict]:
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
    found = agents.detected()
    if a.hub:
        info = Hub(a.hub, Credentials()).public_config()
        write_user_config(a.hub, a.group, p)
        log(f"wrote {p} (hub {info.get('name', 'mcphub')} version {info.get('version', '?')})")
        log(f'agents detected here: {", ".join(found) or "none"} (agents = "auto"; see `smsync agents --detect`)')
        log("next: smsync login")
        return 0
    write_user_config(None, a.group, p)
    cfg = load_user_config(p)
    LocalHub(cfg.store_dir, cfg.exclude_files).create_group(a.group, description="created by smsync init")
    log(f"wrote {p} (local mode: no hub needed; group {a.group!r} in {config_dir() / 'mcp.json'})")
    log(f'agents detected here: {", ".join(found) or "none"} (agents = "auto"; see `smsync agents --detect`)')
    log("next steps:")
    log("  smsync import skills          # collect the skills already in your agents' dirs")
    log("  smsync import mcp             # collect their MCP servers into one gateway")
    log("  smsync sync && smsync service install")
    log(f"  smsync clients write --user   # point every agent at http://127.0.0.1:{cfg.gateway_port}/mcp/{a.group}")
    log("later, for several machines: smsync hub connect https://your-mcphub")
    return 0


def cmd_login(a) -> int:
    cfg = load_user_config()
    _need_hub(cfg, "login")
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
    _create_sync_key(hub, cfg.hub_url, cfg.insecure_tls, username)
    return 0


def _create_sync_key(hub: Hub, hub_url: str, insecure: bool, username: str) -> str:
    """Create (rotate) this machine's sync key with a logged-in hub; store it. Returns the token."""
    creds = load_credentials_file()
    name = f"smsync-sync@{HOST}"
    for k in hub.list_keys():
        if k.get("name") == name:
            hub.delete_key(k["id"])  # token is only shown once: rotate instead of reusing
    key = hub.create_key(name, "all")
    probe = Hub(hub_url, Credentials(api_key=key["token"]), insecure=insecure)
    probe.list_skills()
    creds.pop("password", None)
    creds.update(api_key=key["token"], api_key_id=key["id"], username=username)
    save_credentials_file(creds)
    log(
        f"created hub key {name!r} (access: all) and stored it in {config_dir() / 'credentials.json'}; "
        "your password was not saved"
    )
    return key["token"]


def cmd_logout(a) -> int:
    cfg = load_user_config()
    _need_hub(cfg, "logout")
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
    hub = _backend(cfg)
    s = _syncer(cfg, hub, dry_run=a.dry_run, debounce=False, force_upload=set(a.force_upload or []), only=only)
    acts = s.cycle(resume=set(a.resume or []))
    if not a.dry_run and not cfg.local:
        _auto_key_scope(hub, [vs.v for vs in s.views], {})
    log(("planned" if a.dry_run else "done") + f": {len(acts)} change(s), {len(s.views)} view(s)")
    del lock
    if s.store.failed or s.store.blocked:
        warn(f"sync incomplete: {len(s.store.failed)} failed, {len(s.store.blocked)} blocked")
        return 2 if s.store.failed else 3
    return 0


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


def cmd_daemon(a) -> int:
    lock = _lock()
    gw = _GatewayRunner()
    syncer: Syncer | None = None
    stamp = None
    key_memo: dict = {}
    cycles = 0
    cfg = load_user_config()
    where = "local mode" if cfg.local else f"hub {cfg.hub_url}"
    log(f"smsync {__version__} daemon started ({where}, every {cfg.interval}s)")
    while True:
        try:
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
                fresh = _syncer(cfg, _backend(cfg))
                if syncer:
                    fresh.adopt_runtime(syncer)
                syncer, stamp = fresh, new_stamp
                log("views:", "; ".join(f"{vs.v.dir} <- {','.join(vs.v.groups)} ({vs.v.mode})" for vs in syncer.views))
                cycles = 0
            syncer.cycle()
            if isinstance(syncer.hub, LocalHub):
                syncer.hub.reload()  # mcp.json / registry may have been edited by a command
            elif cycles % max(1, 600 // max(5, cfg.interval)) == 0:  # on (re)load, then about every 10 minutes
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
    creds = None if cfg.local else resolve_credentials()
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
    auth = None if creds is None else "api key" if creds.api_key else "password" if creds.password else "NOT LOGGED IN"
    gateway = f"{cfg.gateway_url}/mcp/<group>" if cfg.gateway else None
    daemon = service.status()
    count = len(st.get("skills", {}))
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
                    "recovery": recovery,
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
def _ensure_group(hub, name: str, create: bool, delivery: str = "off") -> dict:
    groups = _groups_by_name(hub)
    if name in groups:
        return groups[name]
    if not create:
        raise SmsyncError(f"group {name!r} does not exist (create it: smsync group create {name})")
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
    hub = _backend(cfg)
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


def _server_entry_name(entry) -> str:
    return entry if isinstance(entry, str) else str((entry or {}).get("name") or "")


def _tools_label(tools) -> str:
    return "all" if tools in (None, "all") else str(len(tools))


def _parse_tools(spec: str) -> str | list[str]:
    spec = spec.strip()
    if spec == "all":
        return "all"
    tools = [t.strip() for t in spec.split(",") if t.strip()]
    if not tools:
        raise SmsyncError("--tools needs a comma-separated list of tool names, or 'all'")
    return tools


def _server_summary(servers) -> str:
    out = []
    for s in servers or []:
        if isinstance(s, str):
            out.append(s)
        else:
            out.append(f"{_server_entry_name(s)}(tools={_tools_label(s.get('tools'))})")
    return ",".join(out) or "-"


def cmd_group_list(a) -> int:
    cfg = load_user_config()
    hub = _backend(cfg)
    skills = hub.list_skills()
    for g in hub.list_groups():
        n = sum(1 for s in skills if g["id"] in (s.get("groupIds") or []))
        print(
            f"{g['name']}\tskills={n}\tservers={_server_summary(g.get('servers'))}\tdelivery={g.get('skillsDelivery')}"
        )
    return 0


def cmd_group_create(a) -> int:
    cfg = load_user_config()
    _ensure_group(_backend(cfg), a.name, create=True, delivery=a.delivery)
    return 0


def _server_tool_names(meta: list[dict], server: str) -> set[str]:
    info = next((s for s in meta if s.get("name") == server), None)
    names: set[str] = set()
    for t in (info or {}).get("tools") or []:
        if isinstance(t, str):
            names.add(t)
        elif isinstance(t, dict) and t.get("name"):
            names.add(str(t["name"]))
    return names


def cmd_group_bind(a) -> int:
    """Add an MCP server to a group, or change the group's tool whitelist for it."""
    cfg = load_user_config()
    hub = _backend(cfg)
    g = _groups_by_name(hub).get(a.group)
    if g is None:
        raise SmsyncError(f"group {a.group!r} does not exist")
    servers = list(g.get("servers") or [])
    idx = next((i for i, s in enumerate(servers) if _server_entry_name(s) == a.server), None)
    meta = [s for s in hub.list_servers() if isinstance(s, dict)]
    if idx is None:
        known = {str(s.get("name") or "") for s in meta}
        if a.server not in known:
            raise SmsyncError(
                f"server {a.server!r} is not registered (known: {', '.join(sorted(known)) or 'none'})"
                + (f"; add it: smsync mcp add {a.server} -- COMMAND ARGS" if cfg.local else "")
            )
        tools = _parse_tools(a.tools) if a.tools is not None else "all"
        servers.append({"name": a.server, "tools": tools, "prompts": "all", "resources": "all"})
        idx = len(servers) - 1
        verb = "bound"
    else:
        if a.tools is None:
            label = _tools_label(servers[idx].get("tools") if isinstance(servers[idx], dict) else None)
            log(f"{a.group}: {a.server} is already bound (tools={label}); pass --tools to change the whitelist")
            return 0
        if isinstance(servers[idx], str):
            servers[idx] = {"name": a.server, "tools": "all", "prompts": "all", "resources": "all"}
        tools = _parse_tools(a.tools)
        servers[idx]["tools"] = tools
        verb = "updated"
    known_tools = _server_tool_names(meta, a.server)
    if isinstance(tools, list) and known_tools:
        unknown = [t for t in tools if t not in known_tools]
        if unknown:
            raise SmsyncError(
                f"server {a.server!r} has no tools {', '.join(unknown)} (known: {', '.join(sorted(known_tools))})"
            )
    hub.update_group(g["id"], servers=servers)
    label = _tools_label(servers[idx].get("tools") if isinstance(servers[idx], dict) else None)
    log(f"{a.group}: {verb} {a.server} (tools={label}); affects every view, machine and agent using this group")
    return 0


def cmd_group_unbind(a) -> int:
    cfg = load_user_config()
    hub = _backend(cfg)
    g = _groups_by_name(hub).get(a.group)
    if g is None:
        raise SmsyncError(f"group {a.group!r} does not exist")
    servers = list(g.get("servers") or [])
    kept = [s for s in servers if _server_entry_name(s) != a.server]
    if len(kept) == len(servers):
        raise SmsyncError(f"server {a.server!r} is not bound to group {a.group!r}")
    hub.update_group(g["id"], servers=kept)
    log(f"{a.group}: unbound {a.server}; affects every view, machine and agent using this group")
    return 0


# ------------------------------------------------------------------ keys & env
def env_file() -> Path:
    return config_dir() / "env"


def cmd_key_ensure(a) -> int:
    cfg = load_user_config()
    if cfg.local:
        return _local_token_ensure(cfg)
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


def _local_token_ensure(cfg) -> int:
    """Local mode: a key for the local gateway, only when `[mcp] local_token = true`."""
    if not cfg.local_token:
        log("local mode: the gateway on 127.0.0.1 needs no key (set `local_token = true` under [mcp] to require one)")
        return 0
    import secrets

    creds = load_credentials_file()
    if not creds.get("local_token"):
        creds["local_token"] = "smsync_" + secrets.token_urlsafe(32)
        save_credentials_file(creds)
        log("created a key for the local gateway")
    atomic_write(env_file(), f"{cfg.mcp_env_var}={creds['local_token']}\n".encode(), 0o600)
    log(f'wrote {env_file()} (load it with: eval "$(smsync env)")')
    return 0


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


def cmd_env(a) -> int:
    cfg = load_user_config()
    creds = load_credentials_file()
    tok = creds.get("local_token") if cfg.local else creds.get("mcp_token")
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


def _client_target(cfg) -> tuple[str, str | None]:
    """(base URL, env var with the key or None) that agents' MCP entries point at."""
    if cfg.gateway:
        return cfg.gateway_url, (cfg.mcp_env_var if cfg.local_token else None)
    if cfg.local:
        raise SmsyncError("local mode with `gateway = false`: there is no MCP endpoint to point agents at")
    return cfg.hub_url, cfg.mcp_env_var


def cmd_clients_write(a) -> int:
    cfg = load_user_config()
    base, env_var = _client_target(cfg)
    creds = load_credentials_file()
    if env_var and not creds.get("local_token" if cfg.gateway else "mcp_token"):
        warn(f"no key yet; configs will reference ${env_var}, create it with `smsync key ensure`")
    chosen = _chosen_clients(a)
    if a.user:
        gv = cfg.global_view()
        if not gv:
            raise SmsyncError("[global] groups are not configured")
        keys = [
            k for k in _skip_no_mcp(chosen or cfg.agents) if agents.AGENTS[k].mcp.user or agents.AGENTS[k].mcp.user_cli
        ]

        def run(only: list[str], dry: bool) -> list[tuple[str, str, str]]:
            return clients.write_user(only, base, gv.active_groups, env_var, cfg.mcp_server_name, dry)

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
                root,
                {c: True for c in only},
                base,
                [g for g in pc.groups if g not in pc.disabled_groups],
                env_var,
                cfg.mcp_server_name,
                dry,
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
    if env_var:
        log(f"clients read the key from ${env_var}; make sure it is exported (smsync env)")
    else:
        log(f"clients connect to the local gateway {base}/mcp/<group> (no key needed; the service must run)")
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


def _hub_skill(cfg, name: str) -> tuple[Hub, dict]:
    hub = _hub(cfg)
    sk = next((s for s in hub.list_skills() if s["name"] == name), None)
    if sk is None:
        raise SmsyncError(f"no skill named {name!r} on the hub")
    return hub, sk


def _local_time(iso: str | None) -> str:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso or "?")[:16]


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
        revs = hub.list_revisions(matches[0]["id"])
        if not revs:
            print("no revisions on the hub (needs an MCPHub with Skill revision history)")
        for r in sorted(revs, key=lambda r: -int(r.get("revision") or 0))[: a.n]:
            who = (r.get("actor") or {}).get("keyName") or (r.get("actor") or {}).get("username") or "?"
            extra = " (current)" if r.get("current") else ""
            extra += f" (restored from {r['restoredFrom']})" if r.get("restoredFrom") else ""
            print(
                f"r{r.get('revision')}\t{_local_time(r.get('createdAt'))}\t{r.get('fileCount')} files\tby {who}{extra}"
            )
        return 0
    out = History(cfg.store_dir, cfg.history).log(a.skill, a.patch, a.n)
    print(out.rstrip() if out else "no history yet (it starts with the next sync)")
    return 0


def cmd_restore(a) -> int:
    cfg = load_user_config()
    if not valid_name(a.skill):
        raise SmsyncError(f"invalid skill name {a.skill!r}")
    if a.hub:
        if not str(a.rev).isdigit():
            raise SmsyncError("--hub takes a revision number from `smsync history NAME --hub`")
        hub, sk = _hub_skill(cfg, a.skill)
        hub.restore_revision(sk["id"], int(a.rev))
        log(f"restored {a.skill} to hub revision {a.rev}; every machine downloads it on its next sync")
        return 0
    History(cfg.store_dir, cfg.history).restore(a.skill, a.rev)
    log(f"restored {a.skill} to {a.rev}; the next sync uploads it to the hub and every view")
    return 0


def cmd_skill_list(a) -> int:
    cfg = load_user_config()
    hub = _backend(cfg)
    names = {g["id"]: g["name"] for g in hub.list_groups()}
    views = _views(cfg)
    from .util import match_any

    src = srcmod.Sources()
    for s in sorted(hub.list_skills(), key=lambda s: s["name"]):
        gs = [names.get(g, g) for g in s.get("groupIds") or []]
        shown, off = [], []
        for v in views:
            if set(gs) & set(v.groups):
                hidden = match_any(s["name"], v.exclude) or not (set(gs) & set(v.active_groups))
                (off if hidden else shown).append(v.label)
        if a.all or shown or off:
            rec = src.get(s["name"])
            extra = f"\toff={','.join(off)}" if off else ""
            extra += f"\tsource={rec['repo']}" if rec else ""
            print(f"{s['name']}\tgroups={','.join(gs) or '-'}\tviews={','.join(shown) or '-'}{extra}")
    return 0


def cmd_skill_groups(a) -> int:
    """Change a skill's group membership on the hub (the hub owns membership)."""
    cfg = load_user_config()
    hub = _backend(cfg)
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


def cmd_skill_add(a) -> int:
    """Import a skill from GitHub / skills.sh into one group, and remember where it came from."""
    cfg = load_user_config()
    spec = srcmod.parse_spec(a.spec)
    gv = cfg.global_view()
    group_name = a.group or (gv.groups[0] if gv else None)
    if not group_name:
        raise SmsyncError("no --group given and no [global] groups configured")
    hub = _backend(cfg)
    group = _groups_by_name(hub).get(group_name)
    if group is None:
        raise SmsyncError(f"group {group_name!r} does not exist (create it with `smsync group create {group_name}`)")
    log(f"fetching {spec.label()} from GitHub ...")
    name, commit, path, files = srcmod.fetch(spec)
    if spec.skill and name != spec.skill and spec.path is None:
        raise SmsyncError(f"{spec.label()} is a skill named {name!r}, expected {spec.skill!r}")
    if any(s.get("name") == name for s in hub.list_skills()):
        raise SmsyncError(f"skill {name!r} already exists; `smsync skill update {name}` or `smsync skill groups`")
    if (cfg.store_dir / name).exists():
        raise SmsyncError(f"skill {name!r} already exists in the store; edit or remove it first")
    if not cfg.local:
        binary = [p for p, b in files.items() if b"\x00" in b or not _is_utf8(b)]
        if binary and not a.allow_binary:
            raise SmsyncError(
                "skill contains binary files the hub API cannot serve to other machines: "
                f"{', '.join(sorted(binary))} (pass --allow-binary to publish anyway)"
            )
    sk = hub.upload_skill(name, files)
    try:
        sk = hub.set_publication(sk, groupIds=[group["id"]], enabled=True)
    except BaseException:
        try:
            hub.delete_skill(sk["id"])
        except Exception:
            pass
        raise
    src = srcmod.Sources()
    src.set(name, spec.repo, spec.ref, path, commit, srcmod.digests(files))
    src.save()
    log(f"added {name} ({len(files)} files, {spec.repo}@{commit[:7]}) to group {group['name']}")
    views = [v for v in _views(cfg) if group["name"] in v.active_groups]
    if not views:
        log(f"no local view shows group {group['name']}; add it to a project or [global] groups to get the skill here")
    else:
        log("views follow on the next sync (or run `smsync sync`); `smsync skill check` looks for updates")
    return 0


def _is_utf8(b: bytes) -> bool:
    try:
        b.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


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
        local = "edited here" if n in store.names() and rec.get("base") and store.scan(n) != rec["base"] else ""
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
    changed = 0
    for n in names:
        rec = src.get(n)
        if rec is None:
            warn(f"{n}: no recorded source (smsync skill source {n} OWNER/REPO[@SKILL])")
            continue
        if n not in store.names():
            warn(f"{n}: not in the store (is it in one of your groups?)")
            continue
        spec = srcmod.Spec(rec["repo"], n, rec.get("ref"), rec.get("path"))
        latest = srcmod.resolve_commit(spec.repo, spec.ref)
        if rec.get("commit") == latest and not a.force:
            log(f"{n}: up to date ({latest[:7]})")
            continue
        _name, commit, path, files = srcmod.fetch(spec, latest)
        U, S, B = srcmod.digests(files), store.scan(n), rec.get("base")
        if U == S:
            log(f"{n}: content already matches {spec.repo}@{commit[:7]}")
        elif B is not None and S != B and not a.force:
            warn(
                f"{n}: edited here since it was fetched, and {spec.repo} changed too; not overwriting. "
                f"Merge by hand, or `smsync skill update {n} --force` (your version stays in `smsync history {n}`)"
            )
            continue
        else:
            hist.commit("edit " + n)  # the current version is in the history before it is replaced
            store.write_skill(n, files)
            log(f"{n}: updated to {spec.repo}@{commit[:7]} ({len(files)} files); the next sync publishes it")
            changed += 1
        src.set(n, spec.repo, spec.ref, path, commit, U)
        src.save()
    if changed:
        hist.commit("update " + ", ".join(a.names or []) if a.names else "skill update")
    return 0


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


def cmd_group_delete(a) -> int:
    cfg = load_user_config()
    hub = _backend(cfg)
    g = _groups_by_name(hub).get(a.name)
    if g is None:
        raise SmsyncError(f"group {a.name!r} does not exist")
    users = [v.label for v in _views(cfg) if a.name in v.groups]
    if users and not a.yes:
        raise SmsyncError(f"group {a.name!r} is used by {users}; remove it there first (or pass --yes)")
    hub.delete_group(g["id"])
    log(f"deleted group {a.name} (skills in no other group leave the store on the next sync, with backups)")
    return 0


def cmd_import_skills(a) -> int:
    cfg = load_user_config()
    gv = cfg.global_view()
    if gv is None:
        raise SmsyncError("[global] has no groups (or mode = off): there is no personal view to import into")
    items = importer.scan(gv, cfg.store_dir, cfg.exclude_files, [Path(p) for p in a.from_dir or []])
    if not items:
        log(
            "nothing to import: no skills outside SMsync in "
            + ", ".join(str(p) for _k, p, _r in agents.skill_sources() if p.is_dir())
        )
        return 0
    interactive = sys.stdin.isatty() and not a.dry_run
    for it in items.values():
        importer.choose(it, a.prefer, interactive)
    lines = importer.describe(items)
    if not lines:
        log("nothing to import: every skill found is already managed by SMsync")
        return 0
    print("\n".join(lines))
    todo = [it for it in items.values() if it.chosen and not it.skip and not all(c.kind == "store" for c in it.copies)]
    if a.dry_run or not todo:
        log("dry run: nothing changed" if a.dry_run else "nothing to do")
        return 0
    if not a.yes:
        if not sys.stdin.isatty():
            log("not a terminal: pass --yes to import (or --dry-run to only look)")
            return 1
        if not _confirm(f"import {len(todo)} skill(s) into {gv.dir} (originals are backed up)?"):
            return 1
    n = importer.apply(
        items, gv, cfg.store_dir, cfg.exclude_files, History(cfg.store_dir, cfg.history), srcmod.Sources()
    )
    log(f"imported {n} skill(s)")
    _sync_now(cfg)
    return 0


def _sync_now(cfg) -> None:
    """Run one cycle now if no daemon holds the lock; otherwise the service picks the change up."""
    try:
        lock = _lock()
    except SmsyncError:
        log("the service is running and picks this up within a cycle")
        return
    try:
        s = _syncer(cfg, _backend(cfg), debounce=False)
        acts = s.cycle()
        log(f"synced: {len(acts)} change(s)")
    finally:
        del lock


# ------------------------------------------------------------------ MCP servers
def _default_group(cfg, given: str | None) -> str:
    gv = cfg.global_view()
    g = given or (gv.groups[0] if gv else None)
    if not g:
        raise SmsyncError("no --group given and no [global] groups configured")
    return g


def _mcp_group(cfg, mc: McpConfig, name: str) -> None:
    """Make sure `name` can hold this machine's servers (local: must exist; hub: mirrored locally)."""
    if mc.group(name) is not None:
        return
    if cfg.local:
        raise SmsyncError(f"group {name!r} does not exist (smsync group create {name})")
    if name not in _groups_by_name(_hub(cfg)):
        raise SmsyncError(f"group {name!r} does not exist on the hub (smsync group create {name})")
    mc.ensure_group(name)


def _kv(items: list[str] | None, sep: str, what: str) -> dict[str, str]:
    out = {}
    for it in items or []:
        if sep not in it:
            raise SmsyncError(f"--{what} expects KEY{sep}VALUE, got {it!r}")
        k, v = it.split(sep, 1)
        out[k.strip()] = v.strip()
    return out


def cmd_mcp_list(a) -> int:
    cfg = load_user_config()
    mc = McpConfig()
    local_only = set(mc.local_only())
    if not mc.servers:
        print(f"no MCP servers in {mc.path} (smsync mcp add, smsync import mcp)")
    for n, c in sorted(mc.servers.items()):
        groups = [g["name"] for g in mc.groups if n in group_server_names(g)]
        what = c.get("command", "") + " " + " ".join(c.get("args") or []) if c.get("command") else c.get("url", "")
        flags = ("" if c.get("enabled", True) is not False else " [disabled]") + (
            " [this machine only]" if n in local_only and not cfg.local else ""
        )
        print(f"{n}\t{server_kind(c)}\tgroups={','.join(groups) or '-'}\t{what.strip()[:70]}{flags}")
    if cfg.gateway:
        print(f"\ngateway: {cfg.gateway_url}/mcp/<group>" + ("" if cfg.local else "  (+ the hub's groups)"))
    return 0


def cmd_mcp_add(a) -> int:
    cfg = load_user_config()
    mc = McpConfig()
    cmd = list(a.command or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if bool(cmd) == bool(a.url):
        raise SmsyncError("give either a command (smsync mcp add NAME -- npx -y pkg) or --url URL")
    if cmd:
        server: dict = {"command": cmd[0], "args": cmd[1:]}
        env = _kv(a.env, "=", "env")
        if env:
            server["env"] = env
    else:
        server = {"type": "streamable-http", "url": a.url}
        headers = _kv(a.header, ":", "header")
        if headers:
            server["headers"] = headers
    group = _default_group(cfg, a.group)
    _mcp_group(cfg, mc, group)
    st = mc.add_server(a.name, server, replace=a.replace)
    mc.bind(group, a.name)
    if not cfg.local:
        mc.set_local_only(a.name, True)
    mc.save()
    log(f"{a.name}: {st}, in group {group} ({mc.path})")
    if not cfg.gateway:
        log("note: the gateway is off (`gateway = false` under [mcp]); agents reach this server only through it")
    else:
        log(f"agents connected to {cfg.gateway_url}/mcp/{group} see its tools as {a.name}-<tool>")
    return 0


def cmd_mcp_remove(a) -> int:
    mc = McpConfig()
    mc.remove_server(a.name)
    mc.save()
    log(f"removed {a.name} from {mc.path}")
    return 0


def _gateway_for_cli(cfg):
    from .gateway import Gateway

    return Gateway(hub=_gateway_hub(cfg) if not cfg.local else None)


def cmd_mcp_tools(a) -> int:
    """Start a group's servers and list their tools: a quick end-to-end check."""
    cfg = load_user_config()
    gw = _gateway_for_cli(cfg)
    try:
        groups = [a.group] if a.group else (gw.group_names() or [_default_group(cfg, None)])
        for g in groups:
            if not gw.has_group(g):
                raise SmsyncError(f"no group {g!r} (groups: {', '.join(gw.group_names()) or '-'})")
            tools, failed = gw.list_tools(g)
            print(f"{g}: {len(tools)} tool(s)")
            for t in tools:
                print(f"  {t['name']}")
            for f in failed:
                print(f"  ! {f}")
    finally:
        gw.close()
    return 0


def cmd_mcp_serve(a) -> int:
    """stdio MCP server for one group (for agents launched without the service)."""
    from .gateway import serve_stdio

    real_out = sys.stdout.buffer
    sys.stdout = sys.stderr  # logs must never reach the protocol stream
    cfg = load_user_config()
    gw = _gateway_for_cli(cfg)
    if not gw.has_group(a.group):
        raise SmsyncError(f"no group {a.group!r} (groups: {', '.join(gw.group_names()) or '-'})")
    serve_stdio(gw, a.group, sys.stdin.buffer, real_out)
    return 0


def cmd_import_mcp(a) -> int:
    cfg = load_user_config()
    mc = McpConfig()
    group = _default_group(cfg, a.group)
    _mcp_group(cfg, mc, group)
    ours = {cfg.mcp_server_name} | {
        f"{cfg.mcp_server_name}-{g}" for g in (cfg.global_view().groups if cfg.global_view() else [])
    }
    urls = [cfg.gateway_url] + ([cfg.hub_url.rstrip("/") + "/mcp/"] if cfg.hub_url else [])
    only = _chosen_clients(a)
    found, notes = mcpimport.scan(ours, urls, only)
    for n in notes:
        log(f"note: {n}")
    if not found:
        log("no MCP servers to import in the agents' user configs")
        return 0
    items = mcpimport.plan(found, mc, a.prefer)
    print("\n".join(mcpimport.describe(items)))
    todo = [it for it in items.values() if it.status in ("add", "same")]
    if a.dry_run or not todo:
        log("dry run: nothing changed" if a.dry_run else "nothing to import")
        return 0
    keep = a.keep or not cfg.gateway
    if not cfg.gateway and not a.keep:
        warn("the gateway is off (`gateway = false`): the servers are imported, but left in the agents too")
    if not a.yes:
        if not sys.stdin.isatty():
            log("not a terminal: pass --yes to import (or --dry-run to only look)")
            return 1
        what = "" if keep else " and replace them in the agents by the gateway entry"
        if not _confirm(f"import {len(todo)} server(s) into group {group}{what}?"):
            return 1
    remove = mcpimport.apply(items, mc, group, local_only=not cfg.local)
    log(f"imported {len(todo)} server(s) into {mc.path} (group {group})")
    if keep:
        return 0
    mcpimport.remove_from_agents(remove)
    touched = sorted({f.agent for f in remove if f.removable})
    if touched:
        base, env_var = _client_target(cfg)
        gv = cfg.global_view()
        for client, where, st in clients.write_user(touched, base, gv.active_groups, env_var, cfg.mcp_server_name):
            log(f"{client:9} {st:10} {where}")
    log(f"agents now reach these servers through {cfg.gateway_url}/mcp/{group} (the service must run)")
    return 0


# ------------------------------------------------------------------ hub connect / disconnect
def cmd_hub_connect(a) -> int:
    cfg = load_user_config()
    if not cfg.local:
        raise SmsyncError(f"already connected to {cfg.hub_url} (smsync hub disconnect first)")
    url = a.url.rstrip("/")
    info = Hub(url, Credentials(), insecure=a.insecure).public_config()
    log(f"hub {url} ({info.get('name', 'mcphub')} {info.get('version', '?')})")
    creds = resolve_credentials()
    if creds.api_key and not a.username:
        hub = Hub(url, creds, insecure=a.insecure)
    else:
        username = a.username or input("MCPHub username: ").strip()
        password = sys.stdin.readline().rstrip("\n") if a.password_stdin else getpass.getpass("MCPHub password: ")
        login = Hub(url, Credentials(username=username, password=password), insecure=a.insecure)
        login.login(username, password)
        token = _create_sync_key(login, url, a.insecure, username)
        hub = Hub(url, Credentials(api_key=token), insecure=a.insecure)
    local = LocalHub(cfg.store_dir, cfg.exclude_files)
    plan = hubconnect.plan_connect(local, hub, set(a.share or []), set(a.keep_local or []), a.share_all)
    lines = hubconnect.describe_connect(plan)
    print("\n".join(lines) if lines else "  nothing local to move (empty groups)")
    interactive = sys.stdin.isatty() and not a.password_stdin
    for c in plan.conflicts:
        if a.prefer:
            c.choice = a.prefer
        elif interactive:
            ans = ""
            while ans not in ("l", "h", "s"):
                try:
                    ans = input(f"{c.name} differs on the hub: keep [l]ocal, take [h]ub, [s]kip? ").strip().lower()[:1]
                except EOFError:
                    ans = "s"
            c.choice = {"l": "local", "h": "hub", "s": "skip"}[ans]
        else:
            raise SmsyncError(
                f"skills differ from the hub's: {', '.join(c.name for c in plan.conflicts)}; "
                "decide with --prefer local|hub (the other side is backed up), nothing was changed"
            )
    if a.dry_run:
        log("dry run: nothing changed")
        return 0
    if not a.yes:
        if not interactive:
            log("pass --yes to connect (or --dry-run to only look)")
            return 1
        if not _confirm(f"connect to {url} and move the items above?"):
            return 1
    apply_lock = None
    try:
        apply_lock = _lock()
    except SmsyncError:
        apply_lock = None  # the service runs: it waits for the config switch below
    hubconnect.apply_connect(plan, local, hub, _store_dir(cfg), History(cfg.store_dir, cfg.history))
    reg = local.registry_path
    if reg.exists():
        reg.rename(reg.with_name(f"local-registry.connected-{time.strftime('%Y%m%d-%H%M%S')}.json"))
    tomledit.set_scalar(cfg.path, "hub_url", url)
    tomledit.set_scalar(cfg.path, "backend", "hub")
    if a.insecure:
        tomledit.set_scalar(cfg.path, "insecure_tls", True)
    cfg = load_user_config()
    try:
        cmd_key_ensure(argparse.Namespace())
    except SmsyncError as e:
        warn(f"MCP key: {e}")
    if apply_lock is not None:
        del apply_lock
        _sync_now(cfg)
    log(f"connected to {url}; the gateway now serves this machine's servers plus the hub's groups")
    log(f"other machines: smsync init --hub {url} && smsync login && smsync sync")
    return 0


def cmd_hub_disconnect(a) -> int:
    cfg = load_user_config()
    _need_hub(cfg, "disconnect")
    hub = _hub(cfg)
    views = _views(cfg)
    groups = wanted_groups(views)
    log(f"copy groups {groups}, their skills' membership and MCP servers from {cfg.hub_url} to this machine")
    if not a.yes:
        if not sys.stdin.isatty():
            log("pass --yes to disconnect")
            return 1
        if not _confirm("switch this machine to local mode? (the hub itself is not changed)"):
            return 1
    local = LocalHub(cfg.store_dir, cfg.exclude_files)
    counts = hubconnect.disconnect(hub, local, groups, _store_dir(cfg))
    if a.revoke:
        creds = load_credentials_file()
        for kid in (creds.get("mcp_key_id"), creds.get("api_key_id")):
            if kid:
                try:
                    hub.delete_key(kid)
                except HubError as e:
                    warn(f"could not delete hub key {kid}: {e}")
        save_credentials_file({})
        env_file().unlink(missing_ok=True)
    tomledit.set_scalar(cfg.path, "backend", "local")
    log(
        f"local mode: {counts['groups']} group(s), {counts['skills']} skill(s), {counts['servers']} server(s) copied; "
        f"hub_url stays in {cfg.path} (`smsync hub connect` again later)"
    )
    log("point the agents at the local gateway: smsync clients write --user (and --project for projects)")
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
    hub = _backend(cfg)
    if cfg.local:
        check("mode", lambda: f"local ({config_dir() / 'mcp.json'})")
        check("skills", lambda: f"{len(hub.list_skills())} in local groups")
    else:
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
                raise SmsyncError(f"groups missing: {missing} (smsync group create NAME)")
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

    if not cfg.local:
        check("MCP key for clients", _key)
    if cfg.gateway:
        check("gateway", lambda: _gateway_probe(cfg))
    check("service", service.status)
    return 0 if ok else 1


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="smsync",
        description=(
            "SMsync: one place for your AI agents' skills and MCP servers - local groups, two-way sync, "
            "one MCP gateway; connect an MCPHub to share them across machines."
        ),
    )
    ap.add_argument("-V", "--version", action="version", version=f"smsync {__version__}")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("init", help="create the user config (local mode, or --hub URL)")
    p.add_argument("--hub", help="MCPHub base URL (default: local mode, no hub)")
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

    gp = sub.add_parser("group", help="groups: list, create, bind MCP servers, turn off in a view").add_subparsers(
        dest="sub", required=True
    )
    p = gp.add_parser("list")
    p.set_defaults(fn=cmd_group_list)
    p = gp.add_parser("create")
    p.add_argument("name")
    p.add_argument("--delivery", default="off", choices=["both", "tools", "native", "off"], help="hub only")
    p.set_defaults(fn=cmd_group_create)
    p = gp.add_parser("delete", help="delete a group (its skills stay in their other groups)")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", help="even if a view uses it")
    p.set_defaults(fn=cmd_group_delete)
    for verb, fn, txt in (
        ("off", cmd_group_off, "hide a group's skills in a view (they stay in the store)"),
        ("on", cmd_group_on, "show a group's skills again"),
    ):
        p = gp.add_parser(verb, help=txt)
        p.add_argument("name")
        p.add_argument("--project", nargs="?", const=".", help="in this project's view instead of [global]")
        p.set_defaults(fn=fn)
    p = gp.add_parser("bind", help="add an MCP server to a group or change its tool whitelist")
    p.add_argument("group")
    p.add_argument("server")
    p.add_argument("--tools", help="comma-separated allowed tool names, or 'all' (default when first bound)")
    p.set_defaults(fn=cmd_group_bind)
    p = gp.add_parser("unbind", help="remove an MCP server from a group")
    p.add_argument("group")
    p.add_argument("server")
    p.set_defaults(fn=cmd_group_unbind)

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

    sp = sub.add_parser("skill", help="skills: add, install, list, change groups").add_subparsers(
        dest="sub", required=True
    )
    p = sp.add_parser("add", help="add a skill from GitHub/skills.sh to a group (its source is recorded)")
    p.add_argument("spec", help="OWNER/REPO[@SKILL], a skills.sh URL or a GitHub URL")
    p.add_argument("--group", help="target group (default: the first group of [global])")
    p.add_argument(
        "--allow-binary",
        action="store_true",
        help="publish even if the skill contains binary files (the hub cannot serve them to other machines)",
    )
    p.set_defaults(fn=cmd_skill_add)
    p = sp.add_parser("install", help="copy the smsync skill into your skills dir")
    p.add_argument("--dir", help="skills dir (default: [global] dir or ~/.agents/skills)")
    p.set_defaults(fn=cmd_skill_install)
    p = sp.add_parser("list", help="skills with their groups, the views showing them and their source")
    p.add_argument("--all", action="store_true", help="also skills no local view shows")
    p.set_defaults(fn=cmd_skill_list)
    p = sp.add_parser("check", help="look for newer versions of skills with a recorded source")
    p.add_argument("name", nargs="?")
    p.set_defaults(fn=cmd_skill_check)
    p = sp.add_parser("update", help="update skills from their source (local edits are never overwritten silently)")
    p.add_argument("names", nargs="*")
    p.add_argument("--force", action="store_true", help="replace local edits too (they stay in the history)")
    p.set_defaults(fn=cmd_skill_update)
    p = sp.add_parser("source", help="show, set or --clear where a skill comes from")
    p.add_argument("name")
    p.add_argument("spec", nargs="?", help="OWNER/REPO[@SKILL], a skills.sh URL or a GitHub URL")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(fn=cmd_skill_source)
    for verb, fn, txt in (
        ("off", cmd_skill_off, "hide a skill in a view without deleting it (adds it to `exclude`)"),
        ("on", cmd_skill_on, "show a skill again"),
    ):
        p = sp.add_parser(verb, help=txt)
        p.add_argument("name")
        p.add_argument("--project", nargs="?", const=".", help="in this project's view instead of [global]")
        p.set_defaults(fn=fn)
    p = sp.add_parser("groups", help="add/remove a skill to/from groups")
    p.add_argument("name")
    p.add_argument("--add", action="append", metavar="GROUP")
    p.add_argument("--remove", action="append", metavar="GROUP")
    p.add_argument("--yes", action="store_true", help="allow leaving the skill in no group")
    p.set_defaults(fn=cmd_skill_groups)

    ip = sub.add_parser("import", help="collect skills / MCP servers already set up in your agents").add_subparsers(
        dest="sub", required=True
    )
    p = ip.add_parser("skills", help="move skills from agent skill dirs into SMsync (dedupe, choose on conflict)")
    p.add_argument("--from", dest="from_dir", action="append", metavar="DIR", help="also scan this skills dir")
    p.add_argument("--prefer", help="resolve differing copies: newest, store, or an agent name (e.g. claude)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p.set_defaults(fn=cmd_import_skills)

    p = ip.add_parser("mcp", help="move MCP servers from the agents' configs into SMsync's gateway")
    p.add_argument("--group", help="group for the servers (default: the first group of [global])")
    p.add_argument("--clients", help="only these agents (comma list)")
    p.add_argument("--prefer", metavar="AGENT", help="take this agent's settings when they differ")
    p.add_argument("--keep", action="store_true", help="leave the entries in the agents too")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p.set_defaults(fn=cmd_import_mcp)

    mp = sub.add_parser("mcp", help="MCP servers behind the local gateway: list, add, remove, tools, serve")
    mp = mp.add_subparsers(dest="sub", required=True)
    p = mp.add_parser("list", help="servers and the groups they are in")
    p.set_defaults(fn=cmd_mcp_list)
    p = mp.add_parser("add", help="add a server: NAME -- COMMAND ARGS (stdio) or NAME --url URL (HTTP)")
    p.add_argument("name")
    p.add_argument("--url", help="streamable HTTP endpoint")
    p.add_argument("--header", action="append", metavar="NAME:VALUE", help="HTTP header (repeatable)")
    p.add_argument("--env", action="append", metavar="KEY=VALUE", help="environment variable (repeatable)")
    p.add_argument("--group", help="group (default: the first group of [global])")
    p.add_argument("--replace", action="store_true", help="replace a server with the same name")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND ARGS for a stdio server")
    p.set_defaults(fn=cmd_mcp_add)
    p = mp.add_parser("remove", help="remove a server")
    p.add_argument("name")
    p.set_defaults(fn=cmd_mcp_remove)
    p = mp.add_parser("tools", help="start a group's servers and list their tools")
    p.add_argument("group", nargs="?")
    p.set_defaults(fn=cmd_mcp_tools)
    p = mp.add_parser("serve", help="serve one group over stdio (for agents without the service)")
    p.add_argument("group")
    p.set_defaults(fn=cmd_mcp_serve)

    hp = sub.add_parser("hub", help="connect an MCPHub (several machines) or go back to local mode")
    hp = hp.add_subparsers(dest="sub", required=True)
    p = hp.add_parser("connect", help="move local groups, skills and shared MCP servers to an MCPHub")
    p.add_argument("url")
    p.add_argument("--username")
    p.add_argument("--password-stdin", action="store_true")
    p.add_argument("--insecure", action="store_true", help="skip TLS verification (self-signed hubs)")
    p.add_argument("--prefer", choices=["local", "hub"], help="for skills that differ on the hub")
    p.add_argument("--share", action="append", metavar="SERVER", help="put this MCP server on the hub")
    p.add_argument("--keep-local", action="append", metavar="SERVER", help="keep this MCP server on this machine")
    p.add_argument("--share-all", action="store_true", help="put every MCP server on the hub")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p.set_defaults(fn=cmd_hub_connect)
    p = hp.add_parser("disconnect", help="copy what this machine uses from the hub and switch to local mode")
    p.add_argument("--revoke", action="store_true", help="also delete this machine's keys on the hub")
    p.add_argument("--yes", "-y", action="store_true")
    p.set_defaults(fn=cmd_hub_disconnect)

    p = sub.add_parser("history", help="version history of the skills in the store")
    p.add_argument("skill", nargs="?", help="only this skill")
    p.add_argument("--hub", action="store_true", help="list MCPHub revisions for NAME (read-only)")
    p.add_argument("-p", "--patch", action="store_true", help="show the changes")
    p.add_argument("-n", type=int, default=30, help="number of entries (default 30)")
    p.set_defaults(fn=cmd_history)
    p = sub.add_parser("restore", help="put a skill back to an earlier version (see `smsync history`)")
    p.add_argument("skill")
    p.add_argument("rev", help="commit from `smsync history` (or a revision number with --hub)")
    p.add_argument("--hub", action="store_true", help="restore a hub revision (every machine follows)")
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
