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

import time
from dataclasses import dataclass, field

from .history import History
from .hub import BinaryFile, Hub, file_digests
from .localfs import SkillDir
from .localhub import LocalHub
from .mcpconfig import group_server_names, server_kind
from .util import data_dir, log, warn

SERVER_KEYS = ("type", "command", "args", "env", "cwd", "url", "headers", "enabled", "timeout")


@dataclass
class SkillStep:
    name: str
    action: str  # upload | same | conflict
    groups: list[str]  # local group names
    hub: dict | None = None
    choice: str = ""  # for conflicts: local | hub | skip


@dataclass
class ServerStep:
    name: str
    cfg: dict
    groups: list[str]
    share: bool
    on_hub: str = ""  # "" | same | different
    secrets: list[str] = field(default_factory=list)


@dataclass
class ConnectPlan:
    create_groups: list[str]
    skills: list[SkillStep]
    servers: list[ServerStep]

    @property
    def conflicts(self) -> list[SkillStep]:
        return [s for s in self.skills if s.action == "conflict"]


def _secrets(cfg: dict) -> list[str]:
    return [f"env.{k}" for k in (cfg.get("env") or {})] + [f"headers.{k}" for k in (cfg.get("headers") or {})]


def plan_connect(local: LocalHub, hub: Hub, share: set[str], keep: set[str], share_all: bool = False) -> ConnectPlan:
    mc = local.mcp
    hub_groups = {g["name"]: g for g in hub.list_groups()}
    local_groups = {g["id"]: g["name"] for g in local.list_groups()}
    create = [n for n in local_groups.values() if n not in hub_groups]
    hub_skills = {s["name"]: s for s in hub.list_skills()}
    steps = []
    for sk in local.list_skills():
        names = [local_groups[g] for g in sk.get("groupIds") or [] if g in local_groups]
        h = hub_skills.get(sk["name"])
        if h is None:
            steps.append(SkillStep(sk["name"], "upload", names))
        elif file_digests(h) == file_digests(sk):
            steps.append(SkillStep(sk["name"], "same", names, h))
        else:
            steps.append(SkillStep(sk["name"], "conflict", names, h))
    hub_servers = {str(s.get("name")): s for s in hub.list_servers() if isinstance(s, dict)}
    servers = []
    for n, c in sorted(mc.servers.items()):
        groups = [g["name"] for g in mc.groups if n in group_server_names(g)]
        if n in keep:
            shared = False
        elif n in share or share_all:
            shared = True
        else:
            shared = server_kind(c) == "http"  # stdio servers run commands of this machine
        st = ServerStep(n, c, groups, shared, secrets=_secrets(c))
        if n in hub_servers:
            try:
                remote = {k: v for k, v in (hub.get_server(n).get("config") or {}).items() if k in SERVER_KEYS}
            except Exception:
                remote = {}
            mine = {k: v for k, v in c.items() if k in SERVER_KEYS}
            st.on_hub = "same" if remote == mine else "different"
        servers.append(st)
    return ConnectPlan(create, steps, servers)


def describe_connect(p: ConnectPlan) -> list[str]:
    out = []
    for g in p.create_groups:
        out.append(f"  group    {g:28} create on the hub (skillsDelivery=off)")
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
            out.append(f"  server   {s.name:28} a different server with this name is on the hub: the hub's is used")
        else:
            sec = f"; uploads {', '.join(s.secrets)}" if s.secrets else ""
            out.append(f"  server   {s.name:28} create on the hub, bind to {','.join(s.groups) or '-'}{sec}")
    return out


def apply_connect(p: ConnectPlan, local: LocalHub, hub: Hub, store: SkillDir, history: History) -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backups = data_dir() / "backups" / f"{stamp}-connect"
    for g in p.create_groups:
        hub.create_group(g, description="created by smsync hub connect", skills_delivery="off")
        log(f"created group {g} on the hub")
    gid = {g["name"]: g["id"] for g in hub.list_groups()}
    for s in p.skills:
        want = [gid[g] for g in s.groups if g in gid]
        if s.action == "conflict" and s.choice in ("", "skip"):
            log(f"{s.name}: skipped (conflict); it stays local-only until resolved")
            continue
        if s.action == "conflict" and s.choice == "hub":
            files, unserved = {}, set()
            for f in s.hub.get("files") or []:
                try:
                    files[f["path"]] = hub.get_file(s.hub["id"], f["path"])
                except BinaryFile:
                    unserved.add(f["path"])
                    warn(f"{s.name}: {f['path']} is binary; the hub cannot serve it, keeping the local copy")
            history.commit("edit " + s.name)  # the local version is in the history first
            _backup(backups / "local" / s.name, store.read_all(s.name))
            store.write_skill(s.name, files, keep=unserved & set(store.files(s.name)))
            history.commit(f"connect: took the hub's version of {s.name}")
            sk = s.hub
            log(f"{s.name}: took the hub's version (yours is in history and {backups / 'local'})")
        else:
            if s.action == "conflict":  # local wins: keep the hub's version in the backups
                hub_files = {}
                for f in s.hub.get("files") or []:
                    try:
                        hub_files[f["path"]] = hub.get_file(s.hub["id"], f["path"])
                    except BinaryFile:
                        pass
                _backup(backups / "hub" / s.name, hub_files)
            sk = s.hub if s.action == "same" else hub.upload_skill(s.name, store.read_all(s.name))
            log(
                f"{s.name}: "
                + {"same": "adopted", "upload": "uploaded", "conflict": "uploaded (hub version backed up)"}[s.action]
            )
        cur = list(sk.get("groupIds") or [])
        merged = cur + [g for g in want if g not in cur]
        if merged != cur or not sk.get("enabled"):
            hub.set_publication(sk, groupIds=merged, enabled=True)
    mc = local.mcp
    for s in p.servers:
        if not s.share:
            mc.set_local_only(s.name, True)
            continue
        if not s.on_hub:
            hub.create_server(s.name, {k: v for k, v in s.cfg.items() if k in SERVER_KEYS})
            log(f"server {s.name}: created on the hub")
        for g in s.groups:
            grp = next((x for x in hub.list_groups() if x["name"] == g), None)
            if grp is None:
                continue
            servers = list(grp.get("servers") or [])
            if s.name not in group_server_names(grp):
                tools = next(
                    (
                        e.get("tools", "all")
                        for e in mc.group(g).get("servers") or []
                        if isinstance(e, dict) and e.get("name") == s.name
                    ),
                    "all",
                )
                servers.append({"name": s.name, "tools": tools, "prompts": "all", "resources": "all"})
                hub.update_group(grp["id"], servers=servers)
                log(f"server {s.name}: bound to group {g} on the hub")
        # the hub serves it now: a local copy would show the same tools twice through the gateway
        mc.remove_server(s.name)
    mc.save()


def _backup(d, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        f = d / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)


# ====================================================================== disconnect
def disconnect(hub: Hub, local: LocalHub, groups: list[str], store: SkillDir) -> dict:
    """Copy the hub state this machine uses into local files. Returns counts for the report."""
    mc = local.mcp
    hub_groups = {g["name"]: g for g in hub.list_groups()}
    missing = [g for g in groups if g not in hub_groups]
    if missing:
        warn(f"groups not on the hub, created empty locally: {missing}")
    id_map: dict[str, str] = {}
    servers_added = 0
    for name in groups:
        lg, _ = mc.ensure_group(name, (hub_groups.get(name) or {}).get("description") or "")
        hg = hub_groups.get(name)
        if hg is None:
            id_map[name] = lg["id"]
            continue
        id_map[hg["id"]] = lg["id"]
        if hg.get("instructions"):
            lg["instructions"] = hg["instructions"]
        for entry in hg.get("servers") or []:
            sname = entry if isinstance(entry, str) else entry.get("name")
            if not sname:
                continue
            if sname not in mc.servers:
                try:
                    cfg = {k: v for k, v in (hub.get_server(sname).get("config") or {}).items() if k in SERVER_KEYS}
                except Exception as e:
                    warn(f"server {sname}: cannot read its config from the hub ({e}); add it by hand")
                    continue
                if server_kind(cfg) == "unknown":
                    warn(f"server {sname}: the hub returned no command or url (not its owner?); add it by hand")
                    continue
                mc.servers[sname] = cfg
                servers_added += 1
            if sname not in group_server_names(lg):
                tools = "all" if isinstance(entry, str) else entry.get("tools", "all")
                lg.setdefault("servers", []).append({"name": sname, "tools": tools})
    doc = mc.doc.get("smsync") or {}
    doc.pop("localOnly", None)
    mc.save()
    reg = {"skills": {}}
    names = set(store.names())
    for sk in hub.list_skills():
        if sk["name"] not in names:
            continue
        gids = [id_map[g] for g in sk.get("groupIds") or [] if g in id_map]
        if gids:
            reg["skills"][sk["name"]] = {"id": sk["id"], "groupIds": gids}
    from .util import write_json

    write_json(local.registry_path, reg)
    local.reload()
    return {"groups": len(groups), "skills": len(reg["skills"]), "servers": servers_added}
