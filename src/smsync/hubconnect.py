"""`smsync hub connect URL` / `smsync hub disconnect`: move between local mode and an MCPHub.

connect (local -> hub)
  1. every local group is created on the hub (``skillsDelivery = off``) unless it exists;
  2. skills: a skill the hub does not have is uploaded and published to the same groups; an
     identical one is adopted (groups merged); a *different* one with the same name is a conflict:
     never resolved silently (the existing "first contact: hub wins" rule would throw local work
     away). ``--prefer local|hub`` decides, or a terminal asks; the losing side is backed up and
     a local loser is also kept in the store history;
  3. MCP servers: shared ones are created on the hub and bound to their groups, then leave
     ``mcp.json`` (the hub serves them now); servers that only make sense here (stdio by default:
     files, local apps, commands the hub machine lacks) stay local and are marked ``localOnly``.
     Secrets in shared servers' ``env``/``headers`` go to the hub: they are listed first;
  4. the config switches to the hub; the gateway keeps running in *hybrid* mode: agents keep
     their one entry and see this machine's servers plus the hub group's.

disconnect (hub -> local)
  the groups this machine uses, their skills' membership and the servers bound to them on the hub
  (configs as the hub returns them to their owner/admin) are copied into local files, and the
  config switches back to local mode. The hub itself is left as it is.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field

from . import coordination, recovery, transfer
from .history import History
from .hub import Hub, file_digests
from .localfs import SkillDir, valid_name
from .localhub import LocalHub
from .mcpconfig import McpConfig, group_bindings, group_tools, server_kind, set_group_tools
from .util import SmsyncError, data_dir, log, read_json

SERVER_KEYS = {
    "type",
    "command",
    "args",
    "env",
    "cwd",
    "url",
    "headers",
    "enabled",
    "timeout",
    "description",
    "protocolNegotiation",
    "proxySkills",
    "perSessionClient",
    "enableKeepAlive",
    "keepAliveInterval",
    "passthroughHeaders",
    "startOnDemand",
    "idleTimeoutMs",
    "options",
    "tags",
    "repositoryUrl",
    "documentationUrl",
}
GROUP_KEYS = ("description", "instructions", "pluginName", "skillsDelivery")
BINDING_KEYS = ("alias", "preserveToolNames", "pinnedTools", "resources", "prompts")


def _server_config(name: str, config: dict) -> dict:
    # MCPHub can withhold env and header values even in an owner's response.
    if config.get("configRestricted") or config.get("hiddenValues"):
        raise SmsyncError(f"server {name}: MCPHub withheld configuration values; cannot verify a complete copy")
    if config.get("type") == "route" or config.get("route"):
        raise SmsyncError(f"server {name}: route servers require MCPHub; keep Hub mode and use X-MCP-Route")
    if config.get("type") in ("openapi", "graphql") or any(
        config.get(k) for k in ("oauth", "credentialTemplate", "staging", "tools", "prompts", "resources", "proxy")
    ):
        raise SmsyncError(f"server {name}: unsupported Hub server policy or transport; cannot migrate safely")
    return {k: deepcopy(v) for k, v in config.items() if k in SERVER_KEYS}


def _binding_fields(group: dict, name: str) -> dict:
    for server, entry in group_bindings(group):
        if server == name and isinstance(entry, dict):
            return {k: deepcopy(entry[k]) for k in BINDING_KEYS if k in entry}
    return {}


@dataclass
class SkillStep:
    name: str
    action: str  # upload | same | conflict
    groups: list[str]  # local group names
    hub: dict | None = None
    original: dict = field(default_factory=dict)
    choice: str = ""  # for conflicts: local | hub | skip


class ToolConflict(SmsyncError):
    """Two bindings disagree and require an explicit policy."""


@dataclass
class Binding:
    local: list[str] | str
    remote: list[str] | str | None

    @property
    def conflict(self) -> bool:
        return self.remote is not None and self.local != self.remote

    def target(self, prefer: str | None) -> list[str] | str:
        if self.conflict and prefer == "hub":
            return self.remote
        return self.local

    def describe(self, group: str, server: str, prefer: str | None) -> str:
        action = f"keep {prefer}" if prefer else "choose --prefer-tools local|hub"
        diff = ""
        if isinstance(self.local, list) and isinstance(self.remote, list):
            added = sorted(set(self.remote) - set(self.local))
            removed = sorted(set(self.local) - set(self.remote))
            diff = f" (local -> Hub: +{added} -{removed})"
        return f"  TOOLS CONFLICT  {group}/{server}  local={self.local}  hub={self.remote}{diff}  {action}"


@dataclass
class ServerStep:
    name: str
    cfg: dict
    groups: dict[str, Binding]
    share: bool
    on_hub: str = ""  # "" | same | different
    secrets: list[str] = field(default_factory=list)


@dataclass
class ConnectPlan:
    create_groups: list[str]
    skills: list[SkillStep]
    servers: list[ServerStep]
    prefer_tools: str | None = None

    @property
    def unresolved_tools(self) -> bool:
        return not self.prefer_tools and any(b.conflict for s in self.servers if s.share for b in s.groups.values())

    @property
    def conflicts(self) -> list[SkillStep]:
        return [s for s in self.skills if s.action == "conflict"]


def _secrets(cfg: dict) -> list[str]:
    return [f"env.{k}" for k in (cfg.get("env") or {})] + [f"headers.{k}" for k in (cfg.get("headers") or {})]


def _index(items: list[dict]) -> dict[str, dict]:
    result = {}
    for item in items:
        name = item["name"]
        if name in result:
            raise SmsyncError(f"{name}: multiple visible copies on Hub")
        result[name] = item
    return result


def _included(skill: dict, store: SkillDir) -> dict:
    """Use the same file selection for migrations and regular sync."""
    return dict(skill, files=[f for f in skill.get("files") or [] if not store.excluded(f["path"])])


def _subscriptions(hub: Hub, ids: dict[str, str]) -> dict:
    skills = _index([s for s in hub.list_skills() if ids.keys() & set(s.get("groupIds") or [])])
    return {name: (s["id"], sorted(s.get("groupIds") or []), file_digests(s)) for name, s in skills.items()}


def plan_connect(local: LocalHub, hub: Hub, share: set[str], keep: set[str], share_all: bool = False) -> ConnectPlan:
    mc = local.mcp
    hub_groups = _index(hub.list_groups())
    local_groups = {g["id"]: g["name"] for g in local.list_groups()}
    create = [n for n in local_groups.values() if n not in hub_groups]
    hub_skills = _index(hub.list_skills())
    steps = []
    for sk in local.list_skills():
        names = [local_groups[g] for g in sk.get("groupIds") or [] if g in local_groups]
        h = hub_skills.get(sk["name"])
        if h is None:
            steps.append(SkillStep(sk["name"], "upload", names))
        elif file_digests(_included(h, local.store)) == file_digests(sk):
            steps.append(SkillStep(sk["name"], "same", names, h))
        else:
            steps.append(SkillStep(sk["name"], "conflict", names, h))
        steps[-1].original = file_digests(sk)
    hub_servers = {str(s.get("name")): s for s in hub.list_servers() if isinstance(s, dict)}
    servers = []
    for n, c in sorted(mc.servers.items()):
        if n in keep:
            shared = False
        elif n in share or share_all:
            shared = True
        else:
            shared = server_kind(c) == "http"  # stdio servers run commands of this machine
        if shared:
            mine = _server_config(n, c)
        groups = {}
        for group in mc.groups:
            tools = group_tools(group, n)
            if tools is not None:
                name = group["name"]
                groups[name] = Binding(tools, group_tools(hub_groups.get(name, {}), n) if shared else None)
        st = ServerStep(n, c, groups, shared, secrets=_secrets(c))
        if shared and n in hub_servers:
            try:
                remote = _server_config(n, hub.get_server(n).get("config") or {})
            except SmsyncError as exc:
                raise SmsyncError(f"{exc}; use --keep-local {n} to skip sharing this server") from exc
            st.on_hub = "same" if remote == mine else "different"
        servers.append(st)
    return ConnectPlan(create, steps, servers)


def describe_connect(p: ConnectPlan) -> list[str]:
    shared = sum(s.share for s in p.servers)
    out = [
        f"Connect: {len(p.create_groups)} new group(s), {len(p.skills)} skill(s) ({len(p.conflicts)} conflict(s)), "
        f"{shared} shared server(s), {len(p.servers) - shared} local server(s)"
    ]
    for g in p.create_groups:
        out.append(f"  group    {g:28} create on the hub (copy local group settings)")
    for s in p.skills:
        what = {
            "upload": "upload",
            "same": "adopt (identical on the hub)",
            "conflict": "CONFLICT: differs from the hub's",
        }[s.action]
        out.append(f"  skill    {s.name:28} {what}  groups={','.join(s.groups) or '-'}")
    for s in p.servers:
        if not s.share:
            out.append(
                f"  server   {s.name:28} stays on this machine ({server_kind(s.cfg)}; served by the local gateway)"
            )
        elif s.on_hub == "same":
            out.append(f"  server   {s.name:28} already on the hub (same settings); bind to {','.join(s.groups)}")
        elif s.on_hub == "different":
            out.append(f"  server   {s.name:28} different settings on Hub; rename or --keep-local")
        else:
            sec = f"; uploads {', '.join(s.secrets)}" if s.secrets else ""
            out.append(f"  server   {s.name:28} create on the hub, bind to {','.join(s.groups) or '-'}{sec}")
        if s.share:
            if s.secrets:
                out.append(
                    "  warning  Hub may hide these values and prevent verification. Use --keep-local to avoid this."
                )
            for group, binding in s.groups.items():
                if binding.conflict:
                    out.append(binding.describe(group, s.name, p.prefer_tools))
    return out


def preflight_connect(p: ConnectPlan, hub: Hub, store: SkillDir) -> dict:
    if p.unresolved_tools:
        raise ToolConflict("different group tool lists; choose --prefer-tools local|hub")
    prepared = {}
    groups = _index(hub.list_groups())
    for server in p.servers:
        if server.share and server.on_hub == "different":
            raise SmsyncError(f"{server.name}: different server on Hub; rename or use --keep-local")
        if server.share:
            for name, binding in server.groups.items():
                if group_tools(groups.get(name, {}), server.name) != binding.remote:
                    raise SmsyncError(f"{name}/{server.name}: Hub tools changed since preview; retry connect")
    for s in p.skills:
        if store.scan(s.name) != s.original:
            raise SmsyncError(f"{s.name}: changed since preview")
        if s.action == "conflict" and s.choice in ("local", "hub"):
            remote = _included(s.hub, store) if s.choice == "hub" else s.hub
            prepared[s.name] = transfer.complete_files(hub, remote, store.read_all(s.name))
    # Reading remote files and waiting for the user can take time. In particular,
    # a new same-name upload would otherwise replace a skill created since preview.
    current = _index(hub.list_skills())
    for step in p.skills:
        before = step.hub or {}
        after = current.get(step.name, {})
        if any(
            before.get(key) != after.get(key) for key in ("id", "version", "enabled", "global", "groupIds")
        ) or file_digests(before) != file_digests(after):
            raise SmsyncError(f"{step.name}: Hub copy changed since preview; retry connect")
    return prepared


def check_local_config(local: LocalHub) -> None:
    if McpConfig(local.mcp.path).doc != local.mcp.doc:
        raise SmsyncError("local MCP configuration changed since preview; review it before retrying")


def _save_mcp(local: LocalHub, mc: McpConfig) -> None:
    check_local_config(local)
    recovery.save_json(mc.path, mc.doc)


def apply_connect(
    p: ConnectPlan, local: LocalHub, hub: Hub, store: SkillDir, history: History, *, prepared: dict | None = None
) -> None:
    if prepared is None:
        prepared = preflight_connect(p, hub, store)
    check_local_config(local)
    backups = transfer.backup_dir("connect")
    state_path = data_dir() / "state/store.json"
    state = read_json(state_path, {}) or {}
    skipped = state.setdefault("skipped", {})
    for g in p.create_groups:
        source = local.mcp.group(g)
        created = hub.create_group(
            g,
            description=source.get("description") or "",
            instructions=source.get("instructions"),
            skills_delivery=source.get("skillsDelivery") or "off",
        )
        coordination.remote_change(f"created group {g}")
        if source.get("pluginName"):
            hub.update_group(created["id"], pluginName=source["pluginName"])
        log(f"created group {g} on the hub")
    gid = {g["name"]: g["id"] for g in hub.list_groups()}
    if any(g["name"] not in gid for g in local.list_groups()):
        raise SmsyncError("missing group after creation; retry connect")
    coordination.checkpoint("groups")
    expected = {}
    for s in p.skills:
        want = [gid[g] for g in s.groups]
        if s.action == "conflict" and s.choice in ("", "skip"):
            skipped[s.name] = s.hub["id"]
            state.setdefault("skills", {}).pop(s.name, None)
            recovery.save_json(state_path, state)
            log(f"{s.name}: skipped; review both versions before sync --resume {s.name}")
            continue
        if skipped.pop(s.name, None) is not None:
            recovery.save_json(state_path, state)
        local_files = store.read_all(s.name)
        if transfer.digests(local_files) != s.original:
            raise SmsyncError(f"{s.name}: changed since preview")
        if s.action == "conflict" and s.choice == "hub":
            files = prepared[s.name]
            history.commit("edit " + s.name)
            backup = recovery.write_skill(store, s.name, local_files, files, backups / "local")
            history.commit(f"connect: took the hub's version of {s.name}")
            sk = s.hub
            log(f"{s.name}: took the hub's version (backup in {backup})")
        else:
            if s.action == "conflict":
                transfer.backup(backups / "hub" / s.name, prepared[s.name])
                local_files.update({p: b for p, b in prepared[s.name].items() if store.excluded(p)})
            sk = (
                s.hub
                if s.action == "same"
                else hub.upload_skill(s.name, local_files, expected_version=(s.hub or {}).get("version"))
            )
            if s.action != "same":
                coordination.remote_change(f"uploaded skill {s.name}")
            log(
                f"{s.name}: "
                + {"same": "adopted", "upload": "uploaded", "conflict": "uploaded (hub version backed up)"}[s.action]
            )
        cur = list(sk.get("groupIds") or [])
        merged = cur + [g for g in want if g not in cur]
        expected[s.name] = (sk["id"], set(merged), store.scan(s.name))
        if merged != cur or not sk.get("enabled"):
            hub.set_publication(sk, groupIds=merged, enabled=True)
            coordination.remote_change(f"published skill {s.name}")
    coordination.checkpoint("skills")
    mc = deepcopy(local.mcp)
    for s in p.servers:
        if not s.share:
            mc.set_local_only(s.name, True)
            continue
        if not s.on_hub:
            hub.create_server(s.name, _server_config(s.name, s.cfg))
            coordination.remote_change(f"created server {s.name}")
            log(f"server {s.name}: created on the hub")
        for g, binding in s.groups.items():
            grp = _index(hub.list_groups()).get(g)
            if grp is None or grp["id"] != gid[g] or group_tools(grp, s.name) != binding.remote:
                raise SmsyncError(f"{g}/{s.name}: binding changed since preview; retry connect")
            target = binding.target(p.prefer_tools)
            if target != binding.remote:
                grp = deepcopy(grp)
                set_group_tools(grp, s.name, target)
                if binding.remote is None:
                    grp["servers"][-1].update(_binding_fields(local.mcp.group(g), s.name))
                hub.update_group(grp["id"], servers=grp["servers"])
                coordination.remote_change(f"updated tools for {g}/{s.name}")
                log(f"server {s.name}: bound to group {g} on the hub (tools={target})")
    coordination.checkpoint("servers")
    remote = _index(hub.list_skills())
    for name, (sid, groups, digests) in expected.items():
        item = remote.get(name, {})
        if (
            item.get("id") != sid
            or not item.get("enabled")
            or not groups.issubset(item.get("groupIds", []))
            or file_digests(_included(item, store)) != digests
            or store.scan(name) != digests
        ):
            raise SmsyncError(f"{name}: Hub verification failed; retry connect")
    bindings = _index(hub.list_groups())
    if any(
        g["name"] not in gid or bindings.get(g["name"], {}).get("id") != gid[g["name"]] for g in local.list_groups()
    ):
        raise SmsyncError("group verification failed; retry connect")
    for name in p.create_groups:
        source = local.mcp.group(name)
        if any(bindings[name].get(k) != source[k] for k in GROUP_KEYS if source.get(k)):
            raise SmsyncError(f"{name}: Hub group settings differ after creation")
    for s in p.servers:
        if not s.share:
            continue
        remote_cfg = _server_config(s.name, hub.get_server(s.name).get("config") or {})
        if any(remote_cfg.get(k) != v for k, v in s.cfg.items() if k in SERVER_KEYS):
            raise SmsyncError(f"{s.name}: server verification failed; retry connect")
        for g, binding in s.groups.items():
            expected_fields = _binding_fields(local.mcp.group(g), s.name) if binding.remote is None else {}
            actual_fields = _binding_fields(bindings[g], s.name)
            if group_tools(bindings[g], s.name) != binding.target(p.prefer_tools) or any(
                actual_fields.get(k) != v for k, v in expected_fields.items()
            ):
                raise SmsyncError(f"{g}/{s.name}: binding verification failed; retry connect")
        mc.remove_server(s.name)
    _save_mcp(local, mc)
    local.reload()
    if local.mcp.doc != mc.doc:
        raise SmsyncError("local MCP configuration verification failed")


# ====================================================================== disconnect
def disconnect(
    hub: Hub,
    local: LocalHub,
    groups: list[str],
    store: SkillDir,
    *,
    dry_run: bool = False,
    migration_url: str | None = None,
    prefer_tools: str | None = None,
    confirm: Callable[[dict], None] | None = None,
) -> dict:
    """Copy the hub state this machine uses into local files. Returns counts for the report."""
    mc = deepcopy(local.mcp)
    hub_groups = deepcopy(_index(hub.list_groups()))
    missing = [g for g in groups if g not in hub_groups]
    if missing:
        raise SmsyncError(f"groups not on the hub: {missing}")
    id_map: dict[str, str] = {}
    servers_added = 0
    server_snapshot = {}
    conflicts = []
    for name in groups:
        lg, _ = mc.ensure_group(name, (hub_groups.get(name) or {}).get("description") or "")
        hg = hub_groups[name]
        id_map[hg["id"]] = lg["id"]
        for key in GROUP_KEYS:
            if key in hg:
                lg[key] = hg[key]
            else:
                lg.pop(key, None)
        for sname, _ in group_bindings(hg):
            if sname not in server_snapshot:
                server_snapshot[sname] = _server_config(sname, hub.get_server(sname).get("config") or {})
            cfg = server_snapshot[sname]
            if server_kind(cfg) == "unknown":
                raise SmsyncError(f"server {sname}: missing command or url on Hub")
            if sname in mc.servers and mc.servers[sname] != cfg:
                raise SmsyncError(f"{sname}: conflicting server settings; rename before disconnect")
            if sname not in mc.servers:
                mc.add_server(sname, cfg)
                servers_added += 1
            local_tools = group_tools(lg, sname)
            remote_tools = group_tools(hg, sname)
            if local_tools is not None and local_tools != remote_tools:
                conflicts.append(Binding(local_tools, remote_tools).describe(name, sname, prefer_tools))
                if prefer_tools != "hub":
                    continue
            if local_tools != remote_tools:
                set_group_tools(lg, sname, remote_tools)
            if local_tools is None:
                lg["servers"][-1].update(_binding_fields(hg, sname))
    if conflicts:
        log("\n".join(conflicts))
        if not prefer_tools:
            raise ToolConflict("No changes applied. Choose --prefer-tools local|hub for the local copy.")
    doc = mc.doc.get("smsync") or {}
    doc.pop("localOnly", None)
    reg = {"skills": {}}
    backups = transfer.backup_dir("disconnect")
    st = read_json(data_dir() / "state/store.json", {}) or {}
    pending = {}
    expected = {}
    snapshot = {}
    for sk in hub.list_skills():
        gids = [id_map[g] for g in sk.get("groupIds") or [] if g in id_map]
        if not gids:
            continue
        name = sk["name"]
        if name in reg["skills"]:
            raise SmsyncError(f"{name}: multiple visible copies on Hub")
        if not valid_name(name):
            raise SmsyncError(f"invalid skill name {name!r}")
        snapshot[name] = (sk["id"], sorted(sk.get("groupIds") or []), file_digests(sk))
        sk = _included(sk, store)
        actual = store.scan(name)
        expected[name] = file_digests(sk)
        if "SKILL.md" not in expected[name]:
            raise SmsyncError(f"{name}: missing SKILL.md")
        if actual != expected[name]:
            base = st.get("skills", {}).get(name, {}).get("base")
            if name in st.get("skipped", {}) or (
                base and actual and actual != base and not coordination.partial(name, actual, expected[name])
            ):
                raise SmsyncError(f"{name}: unsynced local edits; resolve before disconnect")
            old = store.read_all(name)
            files = transfer.complete_files(hub, sk, old)
            pending[name] = (old, files)
        reg["skills"][name] = {"id": sk["id"], "groupIds": gids}
    counts = {"groups": len(groups), "skills": len(reg["skills"]), "servers": servers_added}
    if confirm and not dry_run:
        confirm(counts)
    if snapshot != _subscriptions(hub, id_map):
        raise SmsyncError("Hub skills or membership changed during disconnect; retry")
    refreshed = _index(hub.list_groups())
    for group in groups:
        for key in ("id", "servers", *GROUP_KEYS):
            if hub_groups[group].get(key) != refreshed.get(group, {}).get(key):
                raise SmsyncError(f"{group}: Hub group changed during disconnect; retry")
    for name, config in server_snapshot.items():
        if _server_config(name, hub.get_server(name).get("config") or {}) != config:
            raise SmsyncError(f"{name}: Hub server changed during disconnect; retry")
    if dry_run:
        return counts
    check_local_config(local)
    if migration_url:
        recovery.begin("disconnect", migration_url, store)
    for name, (old, files) in pending.items():
        if store.scan(name) != transfer.digests(old):
            raise SmsyncError(f"{name}: changed during disconnect")
        recovery.write_skill(store, name, old, files, backups)
    for name, digests in expected.items():
        if store.scan(name) != digests:
            raise SmsyncError(f"{name}: disconnect verification failed")
    coordination.checkpoint("files")
    _save_mcp(local, mc)
    recovery.save_json(local.registry_path, reg)
    local.reload()
    if local.reg != reg or local.mcp.doc != mc.doc:
        raise SmsyncError("group membership or MCP configuration verification failed")
    return counts
