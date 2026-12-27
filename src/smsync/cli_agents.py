"""Agent detection, client selection and MCP entry installation."""

from __future__ import annotations

import sys
from pathlib import Path

from . import agents, clients
from .cli_runtime import _resolve_project
from .config import (
    load_credentials_file,
    load_project,
    load_user_config,
)
from .util import SmsyncError, log, warn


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
