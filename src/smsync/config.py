"""Configuration: user config, project files, registered projects, credentials."""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .hub import Credentials
from .util import SmsyncError, check_private, config_dir, data_dir, expand, read_json, write_json

PROJECT_FILE = "smsync.toml"
MODES = ("sync", "pull", "off")
MATERIALIZE = ("link", "copy")
DEFAULT_EXCLUDE_FILES = [".git", "__pycache__", "*.pyc", ".DS_Store", "*.swp", "*~", ".smsync-*"]

USER_CONFIG_TEMPLATE = """\
# smsync user configuration. Docs: https://github.com/rexding97/smsync
hub_url = "{hub_url}"
# insecure_tls = false     # skip TLS verification (self-signed hubs only)
interval = 20              # seconds between daemon cycles
max_delete = 2             # max deletions per cycle (safety net)
# store = "~/.local/share/smsync/store"   # the local skill store (one copy of every skill)
history = true             # keep the store in git: `smsync history`, `smsync restore`

[global]                            # your personal view of the store
dir = "~/.agents/skills"            # Kimi Code / OpenCode read this directly
groups = ["{group}"]                # MCPHub groups shown here; new skills go to the first one
mode = "sync"                       # sync | pull | off
materialize = "link"                # link: symlinks into the store | copy: real files
claude_links = "~/.claude/skills"   # symlink each skill here for Claude Code; "" to disable
include = ["*"]
exclude = []

[mcp]
env_var = "SMSYNC_MCP_TOKEN"        # env var holding the group-scoped MCP key for clients
server_name = "smsync"              # entry name written into client MCP configs
"""

PROJECT_TEMPLATE = """\
# smsync project file - commit this to git. Docs: https://github.com/rexding97/smsync
groups = ["{group}"]         # MCPHub groups for this project; the first one owns new skills,
                             # MCP servers and instructions; add shared groups after it
skills_dir = ".agents/skills"  # real copies, committed; Kimi Code & OpenCode read it directly
mode = "sync"                # sync | pull | off
claude_links = true          # relative symlinks in .claude/skills for Claude Code
# instructions = "docs/agent-instructions.md"   # pushed to the first group's MCP instructions
# include = ["*"]
# exclude = []

[clients]                    # project-level MCP configs written by `smsync clients write`
claude = true                # .mcp.json
kimi = true                  # .kimi-code/mcp.json
opencode = true              # opencode.json
"""


@dataclass
class View:
    """One local skills directory that shows the store's skills of some MCPHub groups."""

    label: str  # "global" or the project path
    dir: Path
    groups: list[str]  # first = primary: new skills are published there
    mode: str = "sync"
    materialize: str = "link"
    claude_links: Path | None = None
    claude_links_relative: bool = False
    include: list[str] = field(default_factory=lambda: ["*"])
    exclude: list[str] = field(default_factory=list)
    instructions_file: Path | None = None
    project_root: Path | None = None

    @property
    def primary(self) -> str:
        return self.groups[0]

    @property
    def key(self) -> str:
        if self.project_root is None:
            return "global"
        h = hashlib.sha256(str(self.project_root).encode()).hexdigest()[:12]
        return f"project-{self.project_root.name}-{h}"


def _mode(v: Any, where: str) -> str:
    v = str(v or "sync")
    if v not in MODES:
        raise SmsyncError(f"{where}: mode must be one of {MODES}, got {v!r}")
    return v


def _groups(d: dict, where: str) -> list[str]:
    g = d.get("groups")
    if g is None:
        g = [d["group"]] if d.get("group") else []
    if isinstance(g, str):
        g = [g]
    out = [str(x) for x in g if str(x).strip()]
    if len(set(out)) != len(out):
        raise SmsyncError(f"{where}: duplicate entries in groups")
    return out


def _load_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        raise SmsyncError(f"{path} not found") from None
    except tomllib.TOMLDecodeError as e:
        raise SmsyncError(f"{path}: invalid TOML: {e}") from None


@dataclass
class UserConfig:
    path: Path
    hub_url: str
    insecure_tls: bool = False
    interval: int = 20
    max_delete: int = 2
    store: Path | None = None
    history: bool = True
    exclude_files: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_FILES))
    global_: dict = field(default_factory=dict)
    mcp: dict = field(default_factory=dict)

    @property
    def mcp_env_var(self) -> str:
        return self.mcp.get("env_var") or "SMSYNC_MCP_TOKEN"

    @property
    def mcp_server_name(self) -> str:
        return self.mcp.get("server_name") or "smsync"

    @property
    def store_dir(self) -> Path:
        return self.store or data_dir() / "store"

    def global_view(self) -> View | None:
        g = self.global_
        where = f"{self.path} [global]"
        mode = _mode(g.get("mode"), where)
        groups = _groups(g, where)
        if mode == "off" or not groups:
            return None
        mat = str(g.get("materialize") or "link")
        if mat not in MATERIALIZE:
            raise SmsyncError(f"{where}: materialize must be one of {MATERIALIZE}")
        links = g.get("claude_links", "~/.claude/skills")
        return View(
            label="global",
            dir=expand(g.get("dir") or "~/.agents/skills"),
            groups=groups,
            mode=mode,
            materialize="copy" if mode == "pull" else mat,
            claude_links=expand(links) if links else None,
            include=list(g.get("include") or ["*"]),
            exclude=list(g.get("exclude") or []),
            instructions_file=expand(g["instructions"]) if g.get("instructions") else None,
        )


def user_config_path() -> Path:
    return config_dir() / "config.toml"


def load_user_config(path: Path | None = None) -> UserConfig:
    path = path or user_config_path()
    d = _load_toml(path)
    return UserConfig(
        path=path,
        hub_url=str(d.get("hub_url") or "").rstrip("/"),
        insecure_tls=bool(d.get("insecure_tls", False)),
        interval=int(d.get("interval", 20)),
        max_delete=int(d.get("max_delete", 2)),
        store=expand(d["store"]) if d.get("store") else None,
        history=bool(d.get("history", True)),
        exclude_files=list(d.get("exclude_files") or DEFAULT_EXCLUDE_FILES),
        global_=dict(d.get("global") or {}),
        mcp=dict(d.get("mcp") or {}),
    )


def write_user_config(hub_url: str, group: str, path: Path | None = None) -> Path:
    path = path or user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(USER_CONFIG_TEMPLATE.format(hub_url=hub_url.rstrip("/"), group=group), encoding="utf-8")
    return path


# ------------------------------------------------------------------ projects
@dataclass
class ProjectConfig:
    root: Path
    groups: list[str]
    skills_dir: str = ".agents/skills"
    mode: str = "sync"
    claude_links: bool = True
    instructions: str | None = None
    include: list[str] = field(default_factory=lambda: ["*"])
    exclude: list[str] = field(default_factory=list)
    clients: dict = field(default_factory=lambda: {"claude": True, "kimi": True, "opencode": True})

    @property
    def group(self) -> str:
        return self.groups[0]

    def view(self) -> View | None:
        if self.mode == "off":
            return None
        return View(
            label=str(self.root),
            dir=self.root / self.skills_dir,
            groups=list(self.groups),
            mode=self.mode,
            materialize="copy",  # project skills are committed to git: real files, never symlinks
            claude_links=(self.root / ".claude" / "skills") if self.claude_links else None,
            claude_links_relative=True,
            include=self.include,
            exclude=self.exclude,
            instructions_file=(self.root / self.instructions) if self.instructions else None,
            project_root=self.root,
        )


def find_project_root(start: Path) -> Path | None:
    p = start.resolve()
    for d in (p, *p.parents):
        if (d / PROJECT_FILE).is_file():
            return d
    return None


def load_project(root: Path) -> ProjectConfig:
    root = root.resolve()
    where = str(root / PROJECT_FILE)
    d = _load_toml(root / PROJECT_FILE)
    groups = _groups(d, where)
    if not groups:
        raise SmsyncError(f"{where}: 'groups' is required")
    sd = str(d.get("skills_dir") or ".agents/skills")
    if os.path.isabs(sd) or ".." in Path(sd).parts:
        raise SmsyncError(f"{where}: skills_dir must be a relative path inside the project")
    clients = {"claude": True, "kimi": True, "opencode": True}
    clients.update({k: bool(v) for k, v in (d.get("clients") or {}).items()})
    return ProjectConfig(
        root=root,
        groups=groups,
        skills_dir=sd,
        mode=_mode(d.get("mode"), where),
        claude_links=bool(d.get("claude_links", True)),
        instructions=d.get("instructions"),
        include=list(d.get("include") or ["*"]),
        exclude=list(d.get("exclude") or []),
        clients=clients,
    )


def write_project_file(root: Path, groups: list[str] | str) -> Path:
    groups = [groups] if isinstance(groups, str) else groups
    p = root / PROJECT_FILE
    text = PROJECT_TEMPLATE.replace('groups = ["{group}"]', "groups = " + json.dumps(groups, ensure_ascii=False))
    p.write_text(text, encoding="utf-8")
    return p


def projects_path() -> Path:
    return data_dir() / "projects.json"


def registered_projects() -> list[Path]:
    return [Path(p) for p in read_json(projects_path(), {"projects": []}).get("projects", [])]


def save_projects(paths: list[Path]) -> None:
    uniq = sorted({str(p.resolve()) for p in paths})
    write_json(projects_path(), {"projects": uniq})


# ------------------------------------------------------------------ credentials
def credentials_path() -> Path:
    return config_dir() / "credentials.json"


def load_credentials_file() -> dict:
    p = credentials_path()
    check_private(p)
    return read_json(p, {}) or {}


def save_credentials_file(d: dict) -> None:
    write_json(credentials_path(), {k: v for k, v in d.items() if v}, mode=0o600)


def resolve_credentials() -> Credentials:
    """Env vars win over the credentials file. Prefer an API key over a password."""
    f = load_credentials_file()
    return Credentials(
        api_key=os.environ.get("SMSYNC_API_KEY") or f.get("api_key"),
        username=os.environ.get("SMSYNC_USERNAME") or f.get("username"),
        password=os.environ.get("SMSYNC_PASSWORD") or f.get("password"),
    )
