"""Command line interface."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import os
import socket
import sys
import time
from importlib import resources
from pathlib import Path

from . import __version__, clients, service
from .config import (
    PROJECT_FILE,
    Target,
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
from .engine import Engine
from .hub import Credentials, Hub, HubError
from .util import SmsyncError, atomic_write, config_dir, data_dir, log, set_verbose, warn

HOST = socket.gethostname().split(".")[0]


# ------------------------------------------------------------------ plumbing
def _hub(cfg, creds: Credentials | None = None) -> Hub:
    return Hub(cfg.hub_url, creds or resolve_credentials(), insecure=cfg.insecure_tls)


def _targets(cfg, only_project: Path | None = None, global_only: bool = False) -> list[Target]:
    out: list[Target] = []
    if only_project is None:
        g = cfg.global_target()
        if g:
            out.append(g)
    if global_only:
        return out
    roots = [only_project] if only_project else registered_projects()
    for root in roots:
        try:
            t = load_project(root).target(cfg.max_delete)
        except SmsyncError as e:
            warn(f"skipping project {root}: {e}")
            continue
        if t:
            out.append(t)
    return out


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
        cfg.global_["max_delete"] = a.max_delete
    proj = _resolve_project(a.project) if a.project else None
    targets = _targets(cfg, proj, a.global_only)
    if a.max_delete is not None:
        for t in targets:
            t.max_delete = a.max_delete
    if not targets:
        raise SmsyncError("nothing to sync (no [global] group and no registered projects)")
    lock = None if a.dry_run else _lock()
    hub = _hub(cfg)
    skills, groups = hub.list_skills(), _groups_by_name(hub)
    total = 0
    for t in targets:
        force = set(a.force_upload or [])
        acts = Engine(hub, t, dry_run=a.dry_run, debounce=False, force_upload=force).cycle(skills, groups)
        total += len(acts)
        if acts:
            skills = hub.list_skills()  # later targets must see this target's changes
    log(("planned" if a.dry_run else "done") + f": {total} change(s) across {len(targets)} target(s)")
    del lock
    return 0


def cmd_daemon(a) -> int:
    lock = _lock()
    engines: dict[str, Engine] = {}
    stamp = None
    cfg = load_user_config()
    log(f"smsync {__version__} daemon started (hub {cfg.hub_url}, every {cfg.interval}s)")
    while True:
        try:
            files = [user_config_path()] + [p / PROJECT_FILE for p in registered_projects()]
            files.append(data_dir() / "projects.json")
            new_stamp = tuple((str(f), f.stat().st_mtime if f.exists() else 0) for f in files)
            if new_stamp != stamp:
                cfg = load_user_config()
                hub = _hub(cfg)
                fresh = {}
                for t in _targets(cfg):
                    old = engines.get(t.state_key)
                    e = Engine(hub, t)
                    if old:
                        e.pending, e.warned = old.pending, old.warned
                    fresh[t.state_key] = e
                engines, stamp = fresh, new_stamp
                log("targets:", ", ".join(f"{e.t.label} <-> {e.t.group} ({e.t.mode})" for e in engines.values()))
            skills, groups = hub.list_skills(), _groups_by_name(hub)
            for e in engines.values():
                if e.cycle(skills, groups):
                    skills = hub.list_skills()
        except SmsyncError as e:
            warn(f"cycle failed: {e}")
        except Exception as e:  # never let the daemon die on an unexpected error
            warn(f"cycle crashed: {e!r}")
        time.sleep(max(5, cfg.interval))
    del lock


def cmd_status(a) -> int:
    cfg = load_user_config()
    creds = resolve_credentials()
    print(f"hub:      {cfg.hub_url}")
    print(f"auth:     {'api key' if creds.api_key else 'password' if creds.password else 'NOT LOGGED IN'}")
    print(f"service:  {service.status()}")
    for t in _targets(cfg):
        e = Engine(Hub(cfg.hub_url, creds), t, dry_run=True)
        n = len(e.state.get("skills", {}))
        print(f"target:   {t.label}\n          dir={t.dir} group={t.group} mode={t.mode} synced_skills={n}")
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
    group = a.group or root.name
    pf = root / PROJECT_FILE
    if pf.exists() and not a.force:
        log(f"{pf} exists; registering it")
        group = load_project(root).group
    else:
        write_project_file(root, group)
        log(f"wrote {pf}")
    cfg = load_user_config()
    _ensure_group(_hub(cfg), group, create=not a.no_create_group)
    save_projects(registered_projects() + [root])
    log(f"registered {root} (group {group!r}). Next: smsync key ensure && smsync clients write --project {root}")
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
            print(f"{p}\tgroup={pc.group}\tmode={pc.mode}")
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
def _all_group_names(cfg) -> list[str]:
    return sorted({t.group for t in _targets(cfg)})


def env_file() -> Path:
    return config_dir() / "env"


def cmd_key_ensure(a) -> int:
    cfg = load_user_config()
    hub = _hub(cfg)
    groups = _groups_by_name(hub)
    wanted = _all_group_names(cfg)
    missing = [g for g in wanted if g not in groups]
    if missing:
        raise SmsyncError(f"groups missing on the hub: {missing} (smsync group create <name>)")
    gids = sorted(groups[g]["id"] for g in wanted)
    creds = load_credentials_file()
    existing = {k["id"]: k for k in hub.list_keys()}
    key = existing.get(creds.get("mcp_key_id") or "")
    if key and creds.get("mcp_token"):
        if sorted(key.get("allowedGroups") or []) != gids or key.get("accessType") != "groups":
            hub.update_key(key, accessType="groups", allowedGroups=gids)
            log(f"updated MCP key scope -> groups {wanted}")
        else:
            log(f"MCP key already covers {wanted}")
    else:
        name = f"smsync-mcp@{HOST}"
        for k in existing.values():
            if k.get("name") == name:
                hub.delete_key(k["id"])
        key = hub.create_key(name, "groups", gids)
        creds.update(mcp_token=key["token"], mcp_key_id=key["id"])
        save_credentials_file(creds)
        log(f"created MCP key {name!r} scoped to groups {wanted}")
    atomic_write(env_file(), f"{cfg.mcp_env_var}={creds['mcp_token']}\n".encode(), 0o600)
    log(f'wrote {env_file()} (load it with: eval "$(smsync env)")')
    return 0


def cmd_env(a) -> int:
    cfg = load_user_config()
    tok = load_credentials_file().get("mcp_token")
    if not tok:
        raise SmsyncError("no MCP key yet (run `smsync key ensure`)")
    print(f"export {cfg.mcp_env_var}={tok}")
    return 0


# ------------------------------------------------------------------ clients
def cmd_clients_write(a) -> int:
    cfg = load_user_config()
    if not load_credentials_file().get("mcp_token"):
        warn(f"no MCP key yet; configs will reference ${cfg.mcp_env_var}, create it with `smsync key ensure`")
    if a.user:
        g = cfg.global_.get("group")
        if not g:
            raise SmsyncError("[global] group is not configured")
        chosen = a.clients.split(",") if a.clients else list(clients.CLIENTS)
        for client, where, st in clients.write_user(
            chosen, cfg.hub_url, g, cfg.mcp_env_var, cfg.mcp_server_name, a.dry_run
        ):
            log(f"{client:9} {st:10} {where}")
    else:
        root = _resolve_project(a.project)
        pc = load_project(root)
        enabled = dict(pc.clients)
        if a.clients:
            enabled = {c: c in a.clients.split(",") for c in clients.CLIENTS}
        for client, path, st in clients.write_project(
            root, enabled, cfg.hub_url, pc.group, cfg.mcp_env_var, cfg.mcp_server_name, a.dry_run
        ):
            log(f"{client:9} {st:10} {path}")
    log(f"clients read the key from ${cfg.mcp_env_var}; make sure it is exported (smsync env)")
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
        else (cfg.global_target().dir if cfg and cfg.global_target() else Path("~/.agents/skills").expanduser())
    )
    p = d / "smsync" / "SKILL.md"
    atomic_write(p, bundled_skill().encode(), 0o644)
    log(f"installed the smsync skill to {p}")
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
    for t in _targets(cfg):

        def _t(t=t):
            if t.group not in groups:
                raise SmsyncError(f"group {t.group!r} missing on hub")
            if not t.dir.is_dir():
                raise SmsyncError(f"{t.dir} does not exist (it will be created on first download)")
            return f"{t.dir} <-> {t.group} ({t.mode})"

        check(f"target {t.label}", _t)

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
        "--force-upload",
        action="append",
        metavar="NAME",
        help="upload this skill even if that drops or reverts binary files only the hub has (repeatable)",
    )
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("daemon", help="sync continuously (used by the service)")
    p.set_defaults(fn=cmd_daemon)

    p = sub.add_parser("status", help="show configuration, targets and service state")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("doctor", help="check configuration, connectivity and keys")
    p.set_defaults(fn=cmd_doctor)

    pj = sub.add_parser("project", help="manage per-project sync").add_subparsers(dest="sub", required=True)
    p = pj.add_parser("init", help=f"create {PROJECT_FILE}, create the group, register the project")
    p.add_argument("path", nargs="?")
    p.add_argument("--group", help="group name (default: directory name)")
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

    cp = sub.add_parser("clients", help="AI client MCP configs").add_subparsers(dest="sub", required=True)
    p = cp.add_parser("write", help="write/merge the hub entry into Claude Code, Kimi Code and OpenCode configs")
    p.add_argument("--project", nargs="?", const=".", help="project root (default: current dir)")
    p.add_argument("--user", action="store_true", help="write user-level configs for the [global] group")
    p.add_argument("--clients", help="comma list: claude,kimi,opencode")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_clients_write)

    sp = sub.add_parser("skill", help="the bundled smsync skill").add_subparsers(dest="sub", required=True)
    p = sp.add_parser("install", help="copy the smsync skill into your skills dir")
    p.add_argument("--dir", help="skills dir (default: [global] dir or ~/.agents/skills)")
    p.set_defaults(fn=cmd_skill_install)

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
