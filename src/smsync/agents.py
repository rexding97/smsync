"""What smsync knows about each AI agent: where it reads skills and where it keeps MCP servers.

Every entry was checked against the agent's documentation or source in December 2026; the
README ("Supported agents") documents the same table for users.

Skills: most agents read the cross-agent directories `~/.agents/skills` and
`<project>/.agents/skills`, which smsync's views already are. `user_skills` / `project_skills`
name an agent's own directory for agents that do not read those: smsync symlinks every skill of
the view there.

MCP: every entry points at `<hub>/mcp/<group>` and references the key through an environment
variable, never the key itself. `fmt` decides how the entry gets in:
  json / toml   smsync edits the file (only its own entries are touched)
  yaml / toml-array   smsync prints a snippet to paste (it never rewrites those files)
Agents that cannot read a header from the environment have `mcp=None` and a reason.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

Entry = Callable[[str, str, str], dict]  # (server name, url, env var) -> entry


def env_home(var: str, default: str, *rest: str) -> Callable[[], Path]:
    """A path under `$var` (or `default` when unset), resolved when used."""
    return lambda: Path(os.environ.get(var) or default).expanduser().joinpath(*rest)


def first_existing(*candidates: Callable[[], Path]) -> Callable[[], Path]:
    """The first of several files an agent tries that exists (else the first): agents that read only
    one of them would not see an entry smsync put into another."""

    def pick() -> Path:
        paths = [c() for c in candidates]
        return next((p for p in paths if p.exists()), paths[0])

    return pick


def home(*rest: str) -> Callable[[], Path]:
    return lambda: Path.home().joinpath(*rest)


def _bearer(fmt: str) -> Entry:
    """Entry factory for the common {"url", "headers": {"Authorization": "Bearer <ref>"}} shape."""

    def make(name: str, url: str, var: str) -> dict:
        return {"url": url, "headers": {"Authorization": "Bearer " + fmt.format(var=var)}}

    return make


def _with(base: Entry, **extra) -> Entry:
    def make(name: str, url: str, var: str) -> dict:
        return {**extra, **base(name, url, var)}

    return make


@dataclass(frozen=True)
class Mcp:
    fmt: str  # json | toml | yaml | toml-array
    container: tuple[str, ...]  # path of keys to the table of servers
    entry: Entry
    user: Callable[[], Path] | None = None
    project: str | None = None  # relative to the project root
    user_cli: bool = False  # user scope goes through the agent's own CLI (Claude Code)
    new_doc: dict = field(default_factory=dict)  # top-level keys for a file smsync creates
    note: str = ""  # printed after writing (trust prompts, restarts, ...)
    render: Callable[[dict[str, dict]], str] | None = None  # custom snippet for {name: entry}


@dataclass(frozen=True)
class Agent:
    key: str
    name: str
    user_skills: Callable[[], Path] | None = None  # its own dir, if it does not read ~/.agents/skills
    project_skills: str | None = None  # likewise for <project>/.agents/skills
    skills_note: str = ""
    mcp: Mcp | None = None
    no_mcp: str = ""  # why smsync does not write MCP config for it
    default: bool = False  # enabled when a config does not say otherwise (the original clients)


AGENTS: dict[str, Agent] = {
    a.key: a
    for a in [
        Agent(
            "claude",
            "Claude Code",
            user_skills=env_home("CLAUDE_CONFIG_DIR", "~/.claude", "skills"),
            project_skills=".claude/skills",
            mcp=Mcp(
                "json", ("mcpServers",), _with(_bearer("${{{var}}}"), type="http"), project=".mcp.json", user_cli=True
            ),
            default=True,
        ),
        Agent(
            "kimi",
            "Kimi Code",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                lambda n, url, var: {"url": url, "bearerTokenEnvVar": var},
                user=env_home("KIMI_CODE_HOME", "~/.kimi-code", "mcp.json"),
                project=".kimi-code/mcp.json",
            ),
            default=True,
        ),
        Agent(
            "opencode",
            "OpenCode",
            mcp=Mcp(
                "json",
                ("mcp",),
                _with(_bearer("{{env:{var}}}"), type="remote", enabled=True),
                user=env_home("XDG_CONFIG_HOME", "~/.config", "opencode", "opencode.json"),
                project="opencode.json",
                new_doc={"$schema": "https://opencode.ai/config.json"},
            ),
            default=True,
        ),
        Agent(
            "codex",
            "Codex",
            mcp=Mcp(
                "toml",
                ("mcp_servers",),
                lambda n, url, var: {"url": url, "bearer_token_env_var": var},
                user=env_home("CODEX_HOME", "~/.codex", "config.toml"),
                project=".codex/config.toml",
                note="Codex reads .codex/config.toml only in projects you trust (it asks on first run)",
            ),
            default=True,
        ),
        Agent(
            "pi",
            "Pi",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _bearer("${{{var}}}"),
                user=env_home("PI_CODING_AGENT_DIR", "~/.pi/agent", "mcp.json"),
                project=".pi/mcp.json",
                note="Pi reads project skills and .pi/mcp.json only in projects you trust",
            ),
        ),
        Agent(
            "grok",
            "Grok Build terminal UI (grok)",
            mcp=Mcp(
                "toml",
                ("mcp_servers",),
                _bearer("${{{var}}}"),
                user=env_home("GROK_HOME", "~/.grok", "config.toml"),
                project=".grok/config.toml",
                note="Grok Build reads .grok/config.toml only in folders you trust",
            ),
            skills_note="reads ~/.agents/skills but not the project's .agents/skills (it does read .claude/skills); "
            "it also merges .cursor/mcp.json, .mcp.json and ~/.claude.json",
        ),
        Agent(
            "droid",
            "Factory Droid",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _with(_bearer("${{{var}}}"), type="http"),
                user=lambda: Path("~/.factory/mcp.json").expanduser(),
                project=".factory/mcp.json",
            ),
        ),
        Agent(
            "amp",
            "Amp",
            mcp=Mcp(
                "json",
                ("amp.mcpServers",),
                _bearer("${{{var}}}"),
                user=env_home("XDG_CONFIG_HOME", "~/.config", "amp", "settings.json"),
                project=".amp/settings.json",
            ),
        ),
        Agent(
            "crush",
            "Crush",
            mcp=Mcp(
                "json",
                ("mcp",),
                _with(_bearer("${{{var}}}"), type="http"),
                user=env_home("XDG_CONFIG_HOME", "~/.config", "crush", "crush.json"),
                project=".crush.json",
                new_doc={"$schema": "https://charm.land/crush.json"},
                note="Crush also reads crushrc files; keep the server in one of them",
            ),
        ),
        Agent(
            "warp",
            "Warp",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _bearer("${{{var}}}"),
                user=lambda: Path("~/.warp/.mcp.json").expanduser(),
                project=".warp/.mcp.json",
                note="Warp needs the variable in its own environment (a GUI app may not see your shell "
                "exports) and starts project servers only when you enable them in Settings",
            ),
        ),
        Agent(
            "hermes",
            "Hermes Agent",
            user_skills=env_home("HERMES_HOME", "~/.hermes", "skills"),
            skills_note="or add ~/.agents/skills to skills.external_dirs in ~/.hermes/config.yaml; "
            "project skills (.agents/skills) load after `hermes skills trust`",
            mcp=Mcp(
                "yaml",
                ("mcp_servers",),
                _bearer("${{{var}}}"),
                user=env_home("HERMES_HOME", "~/.hermes", "config.yaml"),
            ),
        ),
        Agent(
            "goose",
            "Goose",
            mcp=Mcp(
                "yaml",
                ("extensions",),
                lambda n, url, var: {
                    "type": "streamable_http",
                    "name": n,
                    "enabled": True,
                    "uri": url,
                    "headers": {"Authorization": "Bearer ${" + var + "}"},
                    "env_keys": [var],
                    "timeout": 300,
                },
                user=env_home("XDG_CONFIG_HOME", "~/.config", "goose", "config.yaml"),
            ),
            skills_note="reads project skills from the working directory only (no parent directories)",
        ),
        Agent(
            "vibe",
            "Mistral Vibe",
            mcp=Mcp(
                "toml-array",
                ("mcp_servers",),
                lambda n, url, var: {
                    "name": n,
                    "transport": "streamable-http",
                    "url": url,
                    "auth": {"type": "static", "api_key_env": var},
                },
                user=env_home("VIBE_HOME", "~/.vibe", "config.toml"),
                project=".vibe/config.toml",
                note="Vibe reads project skills and .vibe/config.toml only in trusted folders",
            ),
        ),
        Agent(
            "cursor",
            "Cursor / Grok Build IDE (cursor-agent)",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _bearer("${{env:{var}}}"),
                user=home(".cursor", "mcp.json"),
                project=".cursor/mcp.json",
            ),
        ),
        Agent(
            "gemini",
            "Gemini CLI",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                lambda n, url, var: {"httpUrl": url, "headers": {"Authorization": "Bearer ${" + var + "}"}},
                user=home(".gemini", "settings.json"),
                project=".gemini/settings.json",
            ),
        ),
        Agent(
            "copilot",
            "GitHub Copilot (CLI and VS Code)",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _with(_bearer("${{{var}}}"), type="http", tools=["*"]),
                user=env_home("COPILOT_HOME", "~/.copilot", "mcp-config.json"),
                project=".github/mcp.json",
                note="Copilot reads project servers only in trusted folders; a same-named server in .mcp.json "
                "(Claude Code's file) takes precedence and lacks the `tools` field Copilot requires",
            ),
        ),
        Agent(
            "devin",
            "Devin Desktop / Windsurf (Devin Local, devin CLI)",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                lambda n, url, var: {"serverUrl": url, "headers": {"Authorization": "Bearer ${env:" + var + "}"}},
                user=env_home("XDG_CONFIG_HOME", "~/.config", "devin", "mcp_config.json"),
                project=".devin/mcp_config.json",
            ),
        ),
        Agent(
            "cline",
            "Cline",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _with(_bearer("${{env:{var}}}"), type="streamableHttp"),
                user=home(".cline", "data", "settings", "cline_mcp_settings.json"),
                note="only the Cline VS Code extension expands ${env:VAR}; the cline CLI sends it literally",
            ),
        ),
        Agent(
            "kilo",
            "Kilo Code (extension and kilo CLI)",
            mcp=Mcp(
                "json",
                ("mcp",),
                _with(_bearer("{{env:{var}}}"), type="remote", enabled=True),
                user=first_existing(
                    *(env_home("XDG_CONFIG_HOME", "~/.config", "kilo", f) for f in ("kilo.jsonc", "kilo.json"))
                ),
                note="Kilo drops {env:VAR} servers from project config, so smsync writes the user config only",
            ),
        ),
        Agent(
            "auggie",
            "Augment (Auggie CLI)",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _with(_bearer("${{{var}}}"), type="http"),
                user=home(".augment", "settings.json"),
                project=".augment/settings.json",
            ),
        ),
        Agent(
            "qwen",
            "Qwen Code",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                lambda n, url, var: {"httpUrl": url, "headers": {"Authorization": "Bearer ${" + var + "}"}},
                user=home(".qwen", "settings.json"),
                project=".qwen/settings.json",
            ),
        ),
        Agent(
            "mimo",
            "MiMo Code (Xiaomi)",
            mcp=Mcp(
                "json",
                ("mcp",),
                _with(_bearer("{{env:{var}}}"), type="remote", enabled=True),
                user=first_existing(
                    *(
                        env_home("XDG_CONFIG_HOME", "~/.config", "mimocode", f)
                        for f in ("mimocode.jsonc", "mimocode.json", "config.json")
                    )
                ),
                project=".mimocode/mimocode.jsonc",
                note="MiMo also imports Claude Code's .mcp.json/~/.claude.json without expanding ${VAR}; "
                "its own entry of the same name wins",
            ),
        ),
        Agent(
            "kiro",
            "Kiro (IDE and kiro-cli)",
            user_skills=home(".kiro", "skills"),
            project_skills=".kiro/skills",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _bearer("${{{var}}}"),
                user=home(".kiro", "settings", "mcp.json"),
                project=".kiro/settings/mcp.json",
                note="Kiro IDE: add the variable to the 'Mcp Approved Env Vars' setting",
            ),
        ),
        Agent(
            "codebuddy",
            "CodeBuddy Code (Tencent)",
            user_skills=home(".codebuddy", "skills"),
            project_skills=".codebuddy/skills",
            mcp=Mcp(
                "json",
                ("mcpServers",),
                _with(_bearer("${{{var}}}"), type="http"),
                user=first_existing(
                    home(".codebuddy", ".mcp.json"), home(".codebuddy", "mcp.json"), home(".codebuddy.json")
                ),
                project=".mcp.json",
                note="the CodeBuddy IDE does not expand ${VAR} in headers; this entry is for the CLI",
            ),
        ),
        Agent(
            "dsh",
            "DeepSeek Harness",
            mcp=Mcp(
                "yaml",
                (),
                lambda n, url, var: {"id": n, "url": url, "var": var},
                user=env_home("DSH_HOME", "~/.dsh", "cordis.patch.yml"),
                render=lambda entries: (
                    "- insert:\n"
                    + "".join(
                        f"    - id: {n}\n"
                        "      name: '@deepseek-ai/dsh-mcp-client'\n"
                        "      config:\n"
                        f"        serverName: {n}\n"
                        "        transport: streamable-http\n"
                        f"        url: {e['url']}\n"
                        + (
                            "        headers:\n"
                            f"          Authorization: !!js '`Bearer ${{process.env.{e['var']}}}`'\n"
                            if e.get("var")
                            else ""
                        )
                        for n, e in entries.items()
                    )
                ),
                note="developer preview: the patch format may change",
            ),
        ),
        Agent(
            "qoder",
            "Qoder (CLI and IDE)",
            user_skills=home(".qoder", "skills"),
            project_skills=".qoder/skills",
            no_mcp="its docs do not say how a header references an environment variable",
        ),
        Agent(
            "qoder-cn",
            "Qoder CN (formerly Lingma)",
            user_skills=home(".qoder-cn", "skills"),
            project_skills=".qoder/skills",
            no_mcp="its docs do not say how a header references an environment variable",
        ),
        Agent(
            "trae",
            "TRAE IDE",
            user_skills=home(".trae", "skills"),
            project_skills=".trae/skills",
            no_mcp="its MCP config cannot read the key from an environment variable",
        ),
        Agent(
            "trae-cn",
            "TRAE CN IDE",
            user_skills=home(".trae-cn", "skills"),
            project_skills=".trae/skills",
            no_mcp="its MCP config cannot read the key from an environment variable",
        ),
        Agent(
            "zcode",
            "ZCode (Z.ai)",
            user_skills=home(".zcode", "skills"),
            project_skills=".zcode/skills",
            no_mcp="its docs do not say how a header references an environment variable",
        ),
        Agent(
            "antigravity",
            "Google Antigravity",
            user_skills=home(".gemini", "config", "skills"),
            skills_note="the App and agy CLI also read ~/.agents/skills; the IDE only reads ~/.gemini/config/skills",
            no_mcp="its MCP config cannot read the key from an environment variable",
        ),
        Agent(
            "junie",
            "JetBrains Junie",
            skills_note="project .agents/skills is read only in trusted projects",
            no_mcp="stable Junie does not expand environment variables in headers (JUNIE-2173)",
        ),
        Agent(
            "openhands",
            "OpenHands CLI",
            no_mcp="its MCP config cannot read the key from an environment variable",
        ),
        Agent(
            "grok-cli",
            "grok-cli (community, superagent-ai)",
            no_mcp="its MCP config cannot read the key from an environment variable",
        ),
    ]
}

# How to tell an agent is installed: commands on PATH, or files only that agent creates. Shared
# or generic locations are avoided on purpose (~/.gemini holds Gemini CLI and Antigravity,
# ~/.grok both Grok Build and grok-cli, ~/.copilot may only hold skills other tools put there).
DETECT: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "claude": (("claude",), ("~/.claude.json",)),
    "kimi": (("kimi",), ("~/.kimi-code",)),
    "opencode": (("opencode",), ("~/.config/opencode",)),
    "codex": (("codex",), ("~/.codex/config.toml", "~/.codex/auth.json")),
    "pi": ((), ("~/.pi/agent/settings.json", "~/.pi/agent/auth.json")),  # `pi` alone is too generic
    "grok": ((), ("~/.grok/config.toml",)),  # `grok` is also grok-cli's command
    "droid": (("droid",), ("~/.factory",)),
    "amp": (("amp",), ("~/.config/amp",)),
    "crush": (("crush",), ("~/.config/crush",)),
    "warp": (("warp-terminal", "warp"), ("~/.warp",)),
    "hermes": (("hermes",), ("~/.hermes/config.yaml",)),
    "goose": (("goose",), ("~/.config/goose",)),
    "vibe": (("vibe",), ("~/.vibe",)),
    "cursor": (("cursor", "cursor-agent"), ("~/.cursor",)),
    "gemini": (("gemini",), ("~/.gemini/settings.json",)),
    "copilot": (("copilot",), ("~/.copilot/config.json", "~/.copilot/mcp-config.json")),
    "devin": (("devin", "devin-desktop", "windsurf"), ("~/.config/devin", "~/.codeium/windsurf")),
    "cline": (("cline",), ("~/.cline",)),
    "kilo": (("kilo",), ("~/.config/kilo", "~/.kilo")),
    "auggie": (("auggie",), ("~/.augment",)),
    "qwen": (("qwen",), ("~/.qwen",)),
    "mimo": (("mimo",), ("~/.config/mimocode",)),
    "kiro": (("kiro", "kiro-cli"), ("~/.kiro",)),
    "codebuddy": (("codebuddy", "cbc"), ("~/.codebuddy",)),
    "dsh": (("dsh",), ("~/.dsh",)),
    "qoder": (("qoder", "qodercli"), ("~/.qoder",)),
    "qoder-cn": (("qodercn",), ("~/.qoder-cn",)),
    "trae": (("trae",), ("~/.trae",)),
    "trae-cn": ((), ("~/.trae-cn",)),
    "zcode": (("zcode",), ("~/.zcode",)),
    "antigravity": (("agy", "antigravity"), ("~/.gemini/antigravity", "~/.gemini/config")),
    "junie": (("junie",), ("~/.junie",)),
    "openhands": (("openhands",), ("~/.openhands",)),
    "grok-cli": ((), ("~/.grok/user-settings.json",)),
}


def detect(key: str) -> list[str]:
    """Why `key` looks installed here (empty: it does not)."""
    import shutil

    bins, paths = DETECT.get(key, ((), ()))
    found = [f"command {b}" for b in bins if shutil.which(b)]
    found += [p for p in paths if Path(p).expanduser().exists()]
    return found


def detected() -> list[str]:
    return [k for k in AGENTS if detect(k)]


def resolve(setting) -> list[str]:
    """`agents` from the config: a list of keys, where "auto" stands for the detected agents."""
    items = [setting] if isinstance(setting, str) else list(setting or [])
    out: list[str] = []
    for k in items:
        for x in detected() if k == "auto" else [k]:
            if x not in out:
                out.append(x)
    return out


DEFAULT_AGENTS = [k for k, a in AGENTS.items() if a.default]
MCP_AGENTS = [k for k, a in AGENTS.items() if a.mcp]


def get(key: str) -> Agent:
    try:
        return AGENTS[key]
    except KeyError:
        from .util import SmsyncError

        raise SmsyncError(f"unknown agent {key!r}; known: {', '.join(AGENTS)}") from None


# Skill dirs some agents used to read (or still read besides ~/.agents/skills). `smsync import`
# collects skills from those that exist on this machine. The agents listed here read
# ~/.agents/skills today, so after the import the copies there would only be duplicates.
LEGACY_SKILL_DIRS: list[tuple[str, Callable[[], Path]]] = [
    ("codex", env_home("CODEX_HOME", "~/.codex", "skills")),
    ("kimi", env_home("KIMI_CODE_HOME", "~/.kimi-code", "skills")),
    ("opencode", home(".config", "opencode", "skills")),
    ("cursor", home(".cursor", "skills")),
    ("gemini", home(".gemini", "skills")),
    ("copilot", home(".copilot", "skills")),
]


def skill_sources() -> list[tuple[str, Path, bool]]:
    """(agent key, skill dir, reads ~/.agents/skills too) for every skill dir smsync knows of."""
    out: list[tuple[str, Path, bool]] = []
    seen: set[str] = set()
    for k, a in AGENTS.items():
        if a.user_skills:
            p = a.user_skills()
            if str(p) not in seen:
                seen.add(str(p))
                out.append((k, p, False))
    for k, fn in LEGACY_SKILL_DIRS:
        p = fn()
        if str(p) not in seen:
            seen.add(str(p))
            out.append((k, p, AGENTS[k].user_skills is None))
    return out
