"""Command line interface."""

from __future__ import annotations

import argparse
import getpass
import os
import re
import socket
import sys
from pathlib import Path

from . import __version__, agents, coordination, hubconnect, importer, recovery, service, tomledit
from . import sources as srcmod
from .cli_agents import (
    _confirm,
    cmd_agents,
    cmd_clients_write,
)
from .cli_mcp import (
    add_server,
    cmd_mcp_list,
    cmd_mcp_remove,
    cmd_mcp_serve,
    cmd_mcp_tools,
    import_servers,
)
from .cli_recovery import cmd_hub_cancel, cmd_status
from .cli_runtime import (
    _auto_key_scope,
    _gateway_probe,
    _resolve_project,
    _syncer,
    _views,
    run_daemon,
)
from .cli_skills import (
    _store_dir,
    cmd_group_off,
    cmd_group_on,
    cmd_skill_check,
    cmd_skill_install,
    cmd_skill_off,
    cmd_skill_on,
    cmd_skill_source,
    cmd_skill_update,
)
from .config import (
    PROJECT_FILE,
    credentials_path,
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
from .localhub import LocalHub
from .util import SmsyncError, atomic_write, config_dir, log, set_verbose, warn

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


def _groups_by_name(hub) -> dict[str, dict]:
    return {g["name"]: g for g in hub.list_groups()}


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


def _login_input(a) -> tuple[str, str]:
    if a.password_stdin and not a.username:
        raise SmsyncError("use --username NAME with --password-stdin")
    try:
        username = a.username or input("MCPHub username: ").strip()
        password = sys.stdin.readline().rstrip("\n") if a.password_stdin else getpass.getpass("MCPHub password: ")
    except EOFError:
        raise SmsyncError("login input ended; retry with --username NAME --password-stdin") from None
    if not username or not password:
        raise SmsyncError("missing username or password; supply --username NAME and a non-empty password")
    return username, password


def cmd_login(a) -> int:
    cfg = load_user_config()
    _need_hub(cfg, "login")
    username, password = _login_input(a)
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


def _create_sync_key(hub: Hub, hub_url: str, insecure: bool, username: str, *, migrating: bool = False) -> str:
    """Create (rotate) this machine's sync key with a logged-in hub; store it. Returns the token."""
    creds = load_credentials_file()
    name = f"smsync-sync@{HOST}"
    for k in hub.list_keys():
        if k.get("name") == name:
            hub.delete_key(k["id"])  # token is only shown once: rotate instead of reusing
            if migrating:
                coordination.remote_change("revoked previous sync key (sign in again if needed)")
    key = hub.create_key(name, "all")
    if migrating:
        coordination.remote_change("created sync key (review or revoke on the Hub)")
    probe = Hub(hub_url, Credentials(api_key=key["token"]), insecure=insecure)
    probe.list_skills()
    creds.pop("password", None)
    creds.update(api_key=key["token"], api_key_id=key["id"], username=username)
    if migrating:
        recovery.save_json(credentials_path(), {k: v for k, v in creds.items() if v})
    else:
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
    failed = False
    for kid in (creds.get("mcp_key_id"), creds.get("api_key_id")):
        if kid:
            try:
                hub.delete_key(kid)
            except HubError as e:
                failed = True
                warn(f"could not delete hub key {kid}: {e}")
    save_credentials_file({})
    (config_dir() / "env").unlink(missing_ok=True)
    if failed:
        warn("removed local credentials; check outstanding keys on the Hub")
        return 2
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
    hub = _backend(cfg)
    s = _syncer(cfg, hub, dry_run=a.dry_run, debounce=False, force_upload=set(a.force_upload or []), only=only)
    acts = s.cycle(resume=set(a.resume or []))
    if not a.dry_run and not cfg.local:
        _auto_key_scope(hub, [vs.v for vs in s.views], {})
    log(("planned" if a.dry_run else "done") + f": {len(acts)} change(s), {len(s.views)} view(s)")
    return _sync_result(s)


def _sync_result(s) -> int:
    if s.store.failed or s.store.blocked:
        warn(f"sync incomplete: {len(s.store.failed)} failed, {len(s.store.blocked)} blocked")
        warn("check smsync status for paused items and smsync sync --dry-run before retrying")
        return 2 if s.store.failed else 3
    return 0


def cmd_daemon(a) -> int:
    return run_daemon(_backend)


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


def cmd_env(a) -> int:
    cfg = load_user_config()
    creds = load_credentials_file()
    tok = creds.get("local_token") if cfg.local else creds.get("mcp_token")
    if not tok:
        raise SmsyncError("no MCP key yet (run `smsync key ensure`)")
    print(f"export {cfg.mcp_env_var}={tok}")
    return 0


def _hub_skill(cfg, name: str) -> tuple[Hub, dict]:
    hub = _hub(cfg)
    matches = [s for s in hub.list_skills() if s["name"] == name]
    if len(matches) != 1:
        raise SmsyncError(f"expected one visible Hub skill named {name!r}, found {len(matches)}")
    return hub, matches[0]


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
        hub, sk = _hub_skill(cfg, a.skill)
        revs = hub.list_revisions(sk["id"])
        if not revs:
            print("no revisions on the hub (needs an MCPHub with Skill revision history)")
        for r in sorted(revs, key=lambda r: -int(r.get("revision") or 0))[: a.n]:
            parts = [f"r{r['revision']}", f"version {r['version'][:12]}"]
            if r.get("createdAt"):
                parts.append(_local_time(r["createdAt"]))
            if r.get("fileCount") is not None:
                parts.append(f"{r['fileCount']} files")
            actor = r.get("actor") or {}
            if who := actor.get("keyName") or actor.get("username"):
                parts.append(f"by {who}")
            if r.get("current"):
                parts.append("(current)")
            if r.get("restoredFrom"):
                parts.append(f"(restored from {r['restoredFrom']})")
            print("\t".join(parts))
        return 0
    out = History(cfg.store_dir, cfg.history).log(a.skill, a.patch, a.n)
    print(out.rstrip() if out else "no history yet (it starts with the next sync)")
    return 0


def cmd_restore(a) -> int:
    cfg = load_user_config()
    if not valid_name(a.skill):
        raise SmsyncError(f"invalid skill name {a.skill!r}")
    if a.hub:
        if not re.fullmatch(r"[1-9][0-9]{0,15}", a.rev):
            raise SmsyncError("--hub takes a revision number from `smsync history NAME --hub`")
        hub, sk = _hub_skill(cfg, a.skill)
        version = sk.get("version")
        if a.expected_version is not None:
            prefix = a.expected_version.lower()
            if not re.fullmatch(r"[0-9a-f]{12,64}", prefix):
                raise SmsyncError("--expected-version needs 12 to 64 hex characters from the current Hub revision")
            if not isinstance(version, str) or not version.startswith(prefix):
                raise SmsyncError(f"Hub version changed; review `smsync history {a.skill} --hub` before restoring")
        hub.restore_revision(sk["id"], int(a.rev), expected_version=version)
        log(f"restored {a.skill} to hub revision {a.rev}; every machine downloads it on its next sync")
        return 0
    if a.expected_version is not None:
        raise SmsyncError("--expected-version requires --hub")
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
    blocked = any(it.skip for it in items.values())
    todo = [it for it in items.values() if it.chosen and not it.skip and not all(c.kind == "store" for c in it.copies)]
    if a.dry_run or not todo:
        log("dry run: nothing changed" if a.dry_run else "nothing to do")
        return 3 if blocked else 0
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
    return _sync_now(cfg) or (3 if blocked else 0)


def _sync_now(cfg) -> int:
    """Caller already holds the writer lock."""
    s = _syncer(cfg, _backend(cfg), debounce=False)
    acts = s.cycle()
    log(f"synced: {len(acts)} change(s)")
    return _sync_result(s)


def cmd_mcp_add(a) -> int:
    return add_server(a, _hub)


def cmd_import_mcp(a) -> int:
    return import_servers(a, _hub)


# ------------------------------------------------------------------ hub connect / disconnect
def cmd_hub_connect(a) -> int:
    cfg = load_user_config()
    if not cfg.local:
        raise SmsyncError(f"already connected to {cfg.hub_url} (smsync hub disconnect first)")
    url = a.url.rstrip("/")
    coordination.check_target("connect", url)
    info = Hub(url, Credentials(), insecure=a.insecure).public_config()
    log(f"hub {url} ({info.get('name', 'mcphub')} {info.get('version', '?')})")
    creds = resolve_credentials()
    if creds.api_key and not a.username and not a.password_stdin:
        hub = Hub(url, creds, insecure=a.insecure)
    else:
        username, password = _login_input(a)
        login = Hub(url, Credentials(username=username, password=password), insecure=a.insecure)
        hub = login
    local = LocalHub(cfg.store_dir, cfg.exclude_files)
    plan = hubconnect.plan_connect(local, hub, set(a.share or []), set(a.keep_local or []), a.share_all)
    plan.prefer_tools = a.prefer_tools
    lines = hubconnect.describe_connect(plan)
    print("\n".join(lines))
    if plan.conflicts:
        log(
            f"skill conflicts: keep {a.prefer}"
            if a.prefer
            else "skills differ: choose --prefer local|hub or decide interactively"
        )
    if a.prefer_tools == "local" and any(b.conflict for s in plan.servers for b in s.groups.values()):
        warn("Local tool selections will replace the Hub lists for all machines sharing these groups.")
    if plan.unresolved_tools:
        warn(
            "No changes applied. Use --prefer-tools hub to keep Hub lists, "
            "or --prefer-tools local to update shared groups for all machines."
        )
        return 3
    if any(s.share and s.on_hub == "different" for s in plan.servers):
        warn("No changes applied. Rename the conflicting server or use --keep-local NAME.")
        return 3
    interactive = sys.stdin.isatty() and not a.password_stdin
    for c in plan.conflicts:
        if a.dry_run and not a.prefer:
            continue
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
    prepared = hubconnect.preflight_connect(plan, hub, _store_dir(cfg))
    hubconnect.check_local_config(local)
    recovery.begin("connect", url, _store_dir(cfg))
    if not creds.api_key or a.username:
        token = _create_sync_key(login, url, a.insecure, username, migrating=True)
        hub = Hub(url, Credentials(api_key=token), insecure=a.insecure)
    hubconnect.apply_connect(plan, local, hub, _store_dir(cfg), History(cfg.store_dir, cfg.history), prepared=prepared)
    coordination.checkpoint("verified")
    tomledit.set_scalars(cfg.path, {"hub_url": url, "backend": "hub", "insecure_tls": a.insecure})
    coordination.finish()
    key_error = False
    cfg = load_user_config()
    try:
        cmd_key_ensure(argparse.Namespace())
    except SmsyncError as e:
        key_error = True
        warn(f"MCP key: {e}")
    result = _sync_now(cfg)
    log(f"connected to {url}; the gateway now serves this machine's servers plus the hub's groups")
    log(f"other machines: smsync init --hub {url} && smsync login && smsync sync")
    return 2 if key_error else result


def cmd_hub_disconnect(a) -> int:
    cfg = load_user_config()
    _need_hub(cfg, "disconnect")
    coordination.check_target("disconnect", cfg.hub_url)
    hub = _hub(cfg)
    views = _views(cfg, strict=True)
    groups = wanted_groups(views)
    if not groups:
        raise SmsyncError("no subscribed groups; check the views before disconnect")
    log(f"copy groups {groups}, their skills' membership and MCP servers from {cfg.hub_url} to this machine")
    local = LocalHub(cfg.store_dir, cfg.exclude_files)

    def summary(counts):
        return f"{counts['groups']} group(s), {counts['skills']} skill(s), {counts['servers']} new server(s)"

    def confirm(counts):
        log(f"disconnect: {summary(counts)}")
        if a.revoke:
            warn("The Hub keys for this machine will also be revoked.")
        if not a.yes:
            if not sys.stdin.isatty():
                raise SmsyncError("pass --yes to disconnect (or --dry-run to preview)")
            if not _confirm("switch this machine to local mode?"):
                raise SmsyncError("disconnect cancelled")

    counts = hubconnect.disconnect(
        hub,
        local,
        groups,
        _store_dir(cfg),
        migration_url=cfg.hub_url,
        dry_run=a.dry_run,
        prefer_tools=a.prefer_tools,
        confirm=confirm,
    )
    if a.dry_run:
        log(f"dry run: {summary(counts)}; nothing changed")
        if a.revoke:
            log("would revoke this machine's Hub keys after disconnect")
        return 0
    coordination.checkpoint("verified")
    tomledit.set_scalar(cfg.path, "backend", "local")
    coordination.finish()
    result = _revoke_hub_keys(hub) if a.revoke else 0
    log(
        f"local mode: {counts['groups']} group(s), {counts['skills']} skill(s), {counts['servers']} server(s) copied; "
        f"hub_url stays in {cfg.path} (`smsync hub connect` again later)"
    )
    log("point the agents at the local gateway: smsync clients write --user (and --project for projects)")
    return result


def _revoke_hub_keys(hub: Hub) -> int:
    creds = load_credentials_file()
    for field in ("mcp_key_id", "api_key_id"):
        if not creds.get(field):
            continue
        try:
            hub.delete_key(creds[field])
        except HubError as e:
            if e.status != 404:
                warn(f"could not revoke {field}: {e}; check the keys on the Hub")
                return 2
    save_credentials_file({k: v for k, v in creds.items() if k == "local_token"})
    env_file().unlink(missing_ok=True)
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
    record = coordination.pending()
    if record:
        print(f"  FAIL  hub {record['direction']} interrupted ({record['step']})")
        print(f"  next  {coordination.guidance(record, switched=recovery.switched(record, cfg.local))}")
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
    p.add_argument(
        "--delivery",
        default="off",
        choices=["both", "tools", "native", "off"],
        help="skill delivery on the Hub, including after connect",
    )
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
    p = hp.add_parser(
        "connect",
        help="move local groups, skills and shared MCP servers to an MCPHub",
        description="Preview with --dry-run. Skill and tool conflicts require separate choices.",
        epilog="Check smsync status after an interruption. Preview recovery with smsync hub cancel --dry-run.",
    )
    p.add_argument("url")
    p.add_argument("--username")
    p.add_argument("--password-stdin", action="store_true", help="read password from stdin (requires --username)")
    p.add_argument("--insecure", action="store_true", help="skip TLS verification (self-signed hubs)")
    p.add_argument("--prefer", choices=["local", "hub"], help="for skills that differ on the hub")
    p.add_argument("--share", action="append", metavar="SERVER", help="put this MCP server on the hub")
    p.add_argument("--keep-local", action="append", metavar="SERVER", help="keep this MCP server on this machine")
    p.add_argument("--share-all", action="store_true", help="put every MCP server on the hub")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p.add_argument(
        "--prefer-tools",
        choices=["local", "hub"],
        help="keep Hub tool lists or apply local lists to all machines sharing the affected groups",
    )
    p.set_defaults(fn=cmd_hub_connect)
    p = hp.add_parser("disconnect", help="copy what this machine uses from the hub and switch to local mode")
    p.add_argument("--revoke", action="store_true", help="also delete this machine's keys on the hub")
    p.add_argument("--yes", "-y", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--prefer-tools",
        choices=["local", "hub"],
        help="choose which tool lists to keep on this machine when both sides differ",
    )
    p.set_defaults(fn=cmd_hub_disconnect)
    p = hp.add_parser(
        "cancel",
        help="restore local files after an interrupted migration, offline",
        description="Restore the pre-migration local files before the backend switch. Hub changes remain in place.",
    )
    p.add_argument("--dry-run", action="store_true", help="list affected files and verify backups without writing")
    p.add_argument("--yes", "-y", action="store_true", help="restore local files without prompting")
    p.set_defaults(fn=cmd_hub_cancel)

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
    p.add_argument("--expected-version", help="require the current version shown by history --hub (12-64 hex digits)")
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
        if a.fn is cmd_daemon:
            with coordination.exclusive("daemon.lock"):
                return a.fn(a)
        reads = (
            cmd_status,
            cmd_doctor,
            cmd_agents,
            cmd_env,
            cmd_skill_list,
            cmd_skill_check,
            cmd_history,
            cmd_group_list,
            cmd_project_list,
            cmd_mcp_list,
            cmd_mcp_tools,
            cmd_mcp_serve,
            cmd_service,
        )
        if a.fn in reads or getattr(a, "dry_run", False):
            return a.fn(a) or 0
        with coordination.exclusive():
            if a.fn in (cmd_hub_connect, cmd_hub_disconnect):
                # A crash between the atomic config replace and removing the journal.
                rec = coordination.pending()
                if rec.get("step") == "verified":
                    cfg = load_user_config()
                    direction = "connect" if a.fn is cmd_hub_connect else "disconnect"
                    coordination.check_target(direction, getattr(a, "url", cfg.hub_url))
                    if (direction == "disconnect") == cfg.local:
                        coordination.check_target(direction, cfg.hub_url)
                        coordination.finish()
                        log("migration already verified; cleared journal")
                        if not cfg.local:
                            cmd_key_ensure(a)
                            return _sync_now(cfg)
                        if a.revoke:
                            return _revoke_hub_keys(Hub(cfg.hub_url, resolve_credentials(), insecure=cfg.insecure_tls))
                        return 0
            elif a.fn is not cmd_hub_cancel:
                coordination.check_ready()
            return a.fn(a) or 0
    except hubconnect.ToolConflict as e:
        warn(str(e))
        return 3
    except SmsyncError as e:
        print(f"smsync: error: {e}", file=sys.stderr)
        code = 1
    except OSError as e:
        warn(f"operation failed: {e}")
        code = 2
    except KeyboardInterrupt:
        code = 130
    if a.fn in (cmd_hub_connect, cmd_hub_disconnect, cmd_hub_cancel) and coordination.journal_path().exists():
        warn("migration pending. Run smsync status for recovery steps.")
    return code
