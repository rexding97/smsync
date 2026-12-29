# SMsync

**S**kill & **M**CP **sync**: one place for your AI agents' skills and MCP servers. SMsync
collects the skills and MCP servers scattered across Claude Code, Codex, Cursor, Kimi Code,
OpenCode and 30+ other agents, de-duplicates them, sorts them into groups and keeps every agent in
sync. It works on its own, on one machine. When you want the same setup on several machines, run
`smsync hub connect` and a self-hosted [MCPHub](https://github.com/samanhappy/mcphub) becomes the
shared source of truth. SMsync is MCPHub's local companion.

[中文说明](README.zh-CN.md)

```
            groups: common     ml      proj-a      (local, or on an MCPHub after `hub connect`)
                       │         │         │
                local store (one copy of every skill)   +   ~/.config/smsync/mcp.json
              ┌────────┴──────────┬────────────┐                    │
     ~/.agents/skills   proj-a/.agents/skills  ...          gateway (the service)
     symlinks           real copies (in git)          http://127.0.0.1:27027/mcp/<group>
                                                                     │
 Claude Code / Codex / Cursor / Kimi / OpenCode / ... ── one `smsync` MCP entry each ──┘
```

- **Import what you already have.** `smsync import skills` finds the skills spread over
  `~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills` and the other agents' directories,
  keeps one copy of each, and asks when two copies differ (every variant is kept in git history).
  `smsync import mcp` moves MCP servers out of each agent's own config file into SMsync.
- **Groups with an on/off switch.** Skills and MCP servers live in groups. Your personal
  `~/.agents/skills` shows some groups, a project shows its own; `smsync group off` hides a group
  and `smsync skill off` hides a skill without deleting anything.
- **Edit anywhere.** An edit made in any view reaches the store and every other view (and, with a
  hub, every machine), with a three-way merge, conflict backups and a mass-deletion guard.
- **Know where a skill came from.** `smsync skill add owner/repo@skill` records the source and
  commit; `smsync skill check` / `skill update` bring in upstream changes without silently
  overwriting your edits. Sources recorded by the skills.sh CLI are picked up on import.
- **One MCP entry per agent.** The background service runs a small MCP gateway. Each agent gets a
  single `smsync` entry pointing at `http://127.0.0.1:27027/mcp/<group>`; the gateway starts the
  group's stdio servers on demand and forwards HTTP ones. Add a server once, every agent has it.
- **Version history.** The store is a git repository: `smsync history` and `smsync restore`.
- **Several machines when you need them.** `smsync hub connect URL` moves your groups, skills and
  the MCP servers you choose to share onto an MCPHub; servers that only make sense on this machine
  stay local, and the gateway serves both (hybrid). `smsync hub disconnect` goes back.
- **30+ agents**: Claude Code, Codex, Cursor, Copilot, Gemini CLI, Kimi Code, OpenCode, Qwen
  Code, Kiro, CodeBuddy, Trae, Qoder and more (see [Supported agents](#supported-agents)).
- **Runs as a user service**: systemd on Linux, launchd on macOS.
- **Agent-friendly**: ships a skill (`skills/smsync/SKILL.md`) so an AI agent can install and
  operate SMsync for you.
- Zero runtime dependencies, Python >= 3.11.

## Why

Claude Code reads `~/.claude/skills`, Kimi Code, OpenCode and Codex read `~/.agents/skills` (plus
their own directories), and each agent keeps MCP servers in its own file format. Installing a skill
or an MCP server means doing it once per agent, and copies drift apart. SMsync keeps one copy of
each skill and one list of MCP servers, and points every agent at them.

With an MCPHub, the same groups reach every machine and project: the hub stores skills and MCP
servers, SMsync mirrors the skills into local directories (today's agents still expect skills as
files) and points the agents at the hub's MCP endpoints.

## Supported agents

smsync detects the agents installed on a machine (`smsync agents --detect` shows what it found
and why: their commands on `PATH`, or files only that agent creates). `agents = "auto"` in
`~/.config/smsync/config.toml`, the default for new configs, follows detection:

- **Skill links are automatic**: when an agent appears, the service links skills into its own
  skill dir on the next cycle (only for agents that do not read `~/.agents/skills`).
- **MCP config is not**: `smsync clients write --user` lists the files it would change for the
  detected agents and asks before writing (`--yes` skips the question). The service only logs a
  hint when it detects a new agent.

Detection can miss an agent (an IDE that installs no command) or find one you no longer use. List
them yourself instead, or add to detection: `agents = ["auto", "trae"]`, `agents = ["claude",
"codex"]`. Projects pick their agents under `[clients]` in `smsync.toml` (project MCP files and
project skill links). `smsync agents` prints the table below for your machine.

- **Skills**: almost every agent reads the cross-agent directories `~/.agents/skills` and
  `<project>/.agents/skills`, which are smsync's views already. For the others smsync symlinks
  each skill into the agent's own directory ("linked").
- **MCP**: entries point at the local gateway (`http://127.0.0.1:27027/mcp/<group>`, no key by
  default), or at `<hub>/mcp/<group>` with the key referenced through `$SMSYNC_MCP_TOKEN`
  in the syntax each agent understands (`${VAR}`, `${env:VAR}`, `{env:VAR}`, `bearer_token_env_var`,
  ...). JSON and TOML files are edited in place (only smsync's own entries; other content and
  comments are kept). For YAML or TOML-array files smsync prints a snippet to paste ("snippet").
  When a key is needed, agents whose MCP config cannot read it from an environment variable get no
  MCP entry: smsync never writes the key into a file.

| Agent | Key | Skills | MCP (user) | MCP (project) | Notes |
| --- | --- | --- | --- | --- | --- |
| Claude Code | `claude` | `~/.claude/skills`, `.claude/skills` (linked) | via `claude mcp` | `.mcp.json` | |
| Codex | `codex` | `~/.agents/skills` | `~/.codex/config.toml` | `.codex/config.toml` | project file only in trusted projects |
| Kimi Code | `kimi` | `~/.agents/skills` | `~/.kimi-code/mcp.json` | `.kimi-code/mcp.json` | |
| OpenCode | `opencode` | `~/.agents/skills` | `~/.config/opencode/opencode.json` | `opencode.json` | |
| Cursor / Grok Build IDE | `cursor` | `~/.agents/skills` | `~/.cursor/mcp.json` | `.cursor/mcp.json` | also `cursor-agent` |
| Grok Build terminal UI | `grok` | `~/.agents/skills` | `~/.grok/config.toml` | `.grok/config.toml` | xAI's `grok`; project file only in trusted folders |
| GitHub Copilot | `copilot` | `~/.agents/skills` | `~/.copilot/mcp-config.json` | `.github/mcp.json` | Copilot CLI and VS Code; see below |
| Gemini CLI | `gemini` | `~/.agents/skills` | `~/.gemini/settings.json` | `.gemini/settings.json` | |
| Devin Desktop / Windsurf | `devin` | `~/.agents/skills` | `~/.config/devin/mcp_config.json` | `.devin/mcp_config.json` | Devin Local and `devin` CLI |
| Cline | `cline` | `~/.agents/skills` | `~/.cline/data/settings/cline_mcp_settings.json` | – | `${env:VAR}` works in the VS Code extension, not the `cline` CLI |
| Kilo Code | `kilo` | `~/.agents/skills` | `~/.config/kilo/kilo.jsonc` | – | Kilo ignores env references in project config |
| Augment (Auggie) | `auggie` | `~/.agents/skills` | `~/.augment/settings.json` | `.augment/settings.json` | |
| Kiro | `kiro` | `~/.kiro/skills`, `.kiro/skills` (linked) | `~/.kiro/settings/mcp.json` | `.kiro/settings/mcp.json` | Kiro IDE: add the variable to "Mcp Approved Env Vars" |
| Qwen Code | `qwen` | `~/.agents/skills` | `~/.qwen/settings.json` | `.qwen/settings.json` | |
| CodeBuddy Code (Tencent) | `codebuddy` | `~/.codebuddy/skills`, `.codebuddy/skills` (linked) | `~/.codebuddy/.mcp.json` | `.mcp.json` | CLI; the CodeBuddy IDE does not expand env vars |
| MiMo Code (Xiaomi) | `mimo` | `~/.agents/skills` | `~/.config/mimocode/mimocode.jsonc` | `.mimocode/mimocode.jsonc` | |
| Pi | `pi` | `~/.agents/skills` | `~/.pi/agent/mcp.json` | `.pi/mcp.json` | project files only in trusted projects |
| Factory Droid | `droid` | `~/.agents/skills` | `~/.factory/mcp.json` | `.factory/mcp.json` | |
| Amp | `amp` | `~/.agents/skills` | `~/.config/amp/settings.json` | `.amp/settings.json` | |
| Crush | `crush` | `~/.agents/skills` | `~/.config/crush/crush.json` | `.crush.json` | |
| Warp | `warp` | `~/.agents/skills` | `~/.warp/.mcp.json` | `.warp/.mcp.json` | the GUI app must see the variable |
| Hermes Agent | `hermes` | `~/.hermes/skills` (linked) | `~/.hermes/config.yaml` (snippet) | – | or add `~/.agents/skills` to `skills.external_dirs` |
| Goose | `goose` | `~/.agents/skills` | `~/.config/goose/config.yaml` (snippet) | – | |
| Mistral Vibe | `vibe` | `~/.agents/skills` | `~/.vibe/config.toml` (snippet) | `.vibe/config.toml` (snippet) | |
| DeepSeek Harness | `dsh` | `~/.agents/skills` | `~/.dsh/cordis.patch.yml` (snippet) | – | developer preview |
| Qoder | `qoder` | `~/.qoder/skills`, `.qoder/skills` (linked) | – | – | MCP env syntax undocumented |
| Qoder CN (formerly Lingma) | `qoder-cn` | `~/.qoder-cn/skills`, `.qoder/skills` (linked) | – | – | MCP env syntax undocumented |
| TRAE / TRAE CN | `trae`, `trae-cn` | `~/.trae/skills` or `~/.trae-cn/skills`, `.trae/skills` (linked) | – | – | MCP config cannot read env vars |
| ZCode (Z.ai) | `zcode` | `~/.zcode/skills`, `.zcode/skills` (linked) | – | – | MCP env syntax undocumented |
| Google Antigravity | `antigravity` | `~/.gemini/config/skills` (linked) | – | – | MCP config cannot read env vars |
| JetBrains Junie | `junie` | `~/.agents/skills` | – | – | env vars in headers not on stable yet |
| OpenHands CLI | `openhands` | `~/.agents/skills` | – | – | MCP config cannot read env vars |
| grok-cli (community) | `grok-cli` | `~/.agents/skills` | – | – | MCP config cannot read env vars |

Things to know:

- Several agents also read other agents' files: Grok Build merges `.cursor/mcp.json`, `.mcp.json`
  and `~/.claude.json`; Warp, MiMo Code and Copilot can pick up Claude Code's `.mcp.json`. The same
  server may then show up twice; disabling one agent in `[clients]` avoids it.
- Copilot reads a same-named server from `.mcp.json` before `.github/mcp.json`, and requires a
  `tools` field that Claude Code's entry lacks. In projects used with both, rename one entry or
  let Copilot use its user-level config.
- Desktop apps started from a launcher may not see variables exported in your shell profile;
  export `SMSYNC_MCP_TOKEN` in a place they read (for example `~/.config/environment.d/` on Linux
  or `launchctl setenv` on macOS).
- Not covered because they are discontinued: iFlow CLI (shut down 2026-04, moved to Qoder),
  Roo Code (shut down 2026-05) and Continue. TRAE CLI's remote MCP options are undocumented.

Agent paths and formats were checked against each agent's documentation or source in
December 2026. Agents change fast: if one moved, `smsync clients write --dry-run` shows the
files involved, and an issue or PR is welcome.

## Install

```bash
uv tool install smsync          # or: pipx install smsync
# latest from git:
uv tool install git+https://github.com/rexding97/smsync
```

Or let your agent do it: *"Read https://github.com/rexding97/smsync/blob/main/skills/smsync/SKILL.md
and set smsync up for me."*

Give your agents the smsync skill (it knows how to install and operate SMsync):

```bash
/plugin install smsync --marketplace rexding97/smsync   # Claude Code (2.1.275+)
# or: /plugin marketplace add rexding97/smsync, then /plugin install smsync@smsync
npx skills add rexding97/smsync                         # any agent, via skills.sh
```

## Quick start

```bash
smsync init                                    # local mode: ~/.config/smsync/config.toml
smsync import skills --dry-run                 # what would be collected, and which copies differ
smsync import skills                           # one copy of each skill, in group `common`
smsync import mcp                              # MCP servers out of each agent's config
smsync sync                                    # update every view
smsync service install                         # sync + MCP gateway in the background
smsync clients write --user                    # one `smsync` MCP entry per agent (asks first)
smsync skill install                           # optional: the smsync skill for your agents
```

Use `smsync import mcp --dry-run` to inspect the sources or add `--keep` to retain the original entries.
If an entry changes during import, SMsync keeps that entry and returns 2. Compare the agent's current
settings with the imported copy before retrying.

### Skills

```bash
smsync skill add anthropics/skills@skill-creator   # or a skills.sh / GitHub URL; --group G
smsync skill list                              # groups, views, off=, source=
smsync skill check                             # newer upstream commits?
smsync skill update [NAME] [--force]           # local edits are never overwritten silently
smsync skill off NAME [--project]              # hide in a view, keep it in the store
smsync group create ml && smsync skill groups NAME --add ml
smsync group off ml                            # hide a whole group in the personal view
```

### MCP servers and the gateway

```bash
smsync mcp add fetch -- uvx mcp-server-fetch   # stdio server, in the first group
smsync mcp add docs --url https://example.com/mcp --group ml
smsync mcp list                                # servers and their groups
smsync mcp tools common                        # start a group's servers, list their tools
smsync group bind ml fetch                     # a server can be in several groups
```

Servers live in `~/.config/smsync/mcp.json` (mode 600, same shape as MCPHub's settings, backed up
before every change; `${VAR}` is expanded from the environment). The service serves group `G` at
`http://127.0.0.1:27027/mcp/G`. The gateway only listens on 127.0.0.1, checks `Host`/`Origin`
headers, and needs no token unless you set `local_token = true` under `[mcp]`. Change the port
with `port = ...`; SMsync refuses to start on a busy port rather than picking another one.
Agents that should not depend on the service can use `smsync mcp serve GROUP` (stdio) instead.

Check a group with `smsync mcp tools GROUP`. A duplicate exposed name is omitted and calls to it
fail. A timeout or failed refresh keeps previously known conflicts blocked in the running gateway.
Rename one server or narrow its tool list. `curl http://127.0.0.1:27027/healthz` reports
aggregate call, error and activity counts. Use the configured port if it differs.

### Several machines: connect an MCPHub

```bash
smsync hub connect https://mcphub.example.com --dry-run   # what would move
smsync hub connect https://mcphub.example.com             # asks for the password once
```

`hub connect` logs in (a per-machine key; the password is not stored), creates your groups on the
hub, uploads your skills (where the hub already has a different version it asks, or use
`--prefer local|hub`; the losing copy is backed up), and shows which MCP servers will be shared. By default
HTTP servers are shared and stdio servers stay on this machine (`--share NAME`, `--keep-local
NAME`, `--share-all`). Afterwards the gateway is **hybrid**: each group's hub servers plus the ones
kept local, behind the same `smsync` entry. Skill edits keep a revision history on the hub too
(`smsync history NAME --hub`, `smsync restore NAME REV --hub`).

History shows the first 12 digits of each content hash. To restore revision 6 only if the
current revision still matches the one you reviewed, use
`smsync restore NAME 6 --hub --expected-version CURRENT_HASH_PREFIX`. Even without the
option, the command sends the version it read before writing. A conflict stops the restore.

On the next machine: `smsync init --hub URL && smsync login && smsync sync`.

Previewing a connection may authenticate to read the Hub. It creates no machine key.
When you skip a conflict, the skill stays paused across restarts. Check both copies before
`smsync sync --dry-run --resume NAME`. First contact can replace the local copy with the Hub copy.

Both migration commands show differing tool selections by group and server. An unresolved tool
conflict returns 3, even with `--yes`. Use `--prefer-tools hub` to keep the Hub selection or
`--prefer-tools local` to keep the local selection. On connect, the latter changes shared groups
for other machines too. The separate `--prefer` flag controls skill contents.

Run `smsync hub disconnect --dry-run` to check group membership, server settings and skill files.
If MCPHub withholds headers or environment values, stay connected. A local copy would be
incomplete. Route servers also require Hub mode. With MCPHub v1.4.3, HTTP clients can send
`X-MCP-Route` on each tool call to select a route member through the hybrid gateway.
Use `smsync hub disconnect --yes` to copy them back and switch to local mode. Add `--revoke`
to remove this machine's Hub keys after switching. After an interruption, check
`smsync status --json` and repeat the original command with the same Hub and options.
Before the backend switch, `smsync hub cancel --dry-run` can verify the local recovery snapshot
offline. Review its output before running `smsync hub cancel --yes`. Changes on the Hub remain.
See [operations and recovery](docs/operations.md) for lock, backup and retry details.

### MCP access through the hub (without the local gateway)

If you prefer the agents to talk to the hub directly, turn the local gateway off (`gateway =
false` under `[mcp]`). The MCP key is then scoped to exactly the groups your views use; after the
first `smsync key ensure`, `smsync sync` and the service keep that scope in line with your
configuration.

```bash
smsync key ensure                              # group-scoped key -> ~/.config/smsync/env (mode 600)
echo 'eval "$(smsync env)"' >> ~/.bashrc       # exports $SMSYNC_MCP_TOKEN in new shells
smsync clients write --user                    # user-level entries pointing at the hub
```

### A project

```bash
cd my-project
smsync project init --group my-project --group ml   # smsync.toml (groups = ["my-project", "ml"])
                                                     # creates my-project, registers the project
smsync clients write --project                 # .mcp.json, .kimi-code/mcp.json, opencode.json,
                                               # .codex/config.toml (entries only, no secrets)
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json .codex/config.toml
```

Codex reads a project's `.codex/config.toml` only once the project is trusted (Codex asks on the
first run in it).

Other machines: clone, then `smsync project add` (with a hub, also `smsync key ensure`).

Give a project MCP servers and tool whitelists:

```bash
smsync group list                              # groups with servers and skill counts
smsync group bind my-project siyuan            # bind a server (tools=all)
smsync group bind my-project siyuan --tools search,document,block
smsync group unbind my-project siyuan
```

Groups are shared: binding a server or narrowing its tools affects every view, agent (and, with a
hub, machine) that uses that group. On a hub, groups created by SMsync start with
`skillsDelivery = "off"` (skills sync as files).

## How it works

### Store and views

In local mode the store is the source of truth and group membership lives in
`~/.local/share/smsync/state/local-registry.json` (groups and servers in `mcp.json`). With a hub,
the hub owns membership and the store is synced with it. Every cycle runs three phases:

1. **Views -> store.** Edits made in a view reach the store (link views edit the store directly;
   copy views are compared with their own base). A new skill directory in a view becomes a store
   skill and is published to the view's **primary group** (its first group). A skill deleted in a
   view is removed from the primary group if it came from there; a skill that comes only from a
   shared group is restored (add it to `exclude` to hide it in that view).
2. **Store <-> hub** (hub mode only), three-way per skill: store files (S), the hub skill if it is in one of your
   groups (H), and the base after the last sync (B).
3. **Store -> views.** Each view shows exactly the store skills that are in its groups:
   symlinks for `link` views (default for the personal view), real files for `copy` views
   (always for projects, so they can be committed).

| Situation | Action |
| --- | --- |
| S = H | nothing |
| only the hub changed | download |
| only the store changed | upload (after the content is stable for one cycle) |
| both changed | keep local, upload, back up the hub copy |
| first contact, both exist and differ | hub wins, back up the local copy |
| new skill in a view | upload and publish to the view's primary group |
| new skill in one of your groups | download, show it in every view of that group |
| deleted in a view | remove from the view's primary group; delete on the hub only when no group is left |
| removed from your groups / deleted on the hub | drop from the store and the views (backed up) |

- One skill can be in several groups; there is still exactly one local copy in the store, and
  every view that shows it sees the same content.
- `max_delete` (default 2) stops a cycle from deleting many skills at once, e.g. after an
  accidental `rm -rf`; destructive steps must also be seen in two consecutive daemon cycles.
  `smsync sync --max-delete N` overrides the limit for one run.
- Backups default to `~/.local/share/smsync/backups/`. Permanent Hub deletion requires a verified backup, including matching copies of binaries the Hub cannot serve.
- History (`history = true`, needs `git`): the store is a git repository. Each cycle commits local
  edits first (`edit NAME`), then what the sync did (`download NAME`, `upload NAME`, ...), with the
  host name. Commits stay local. `smsync history [NAME] [-p]` shows them;
  `smsync restore NAME REV` puts a skill back to an earlier version and the next sync uploads it.
- View modes: `sync` (both ways) and `pull` (hub -> view only; edits in the view are not
  published and are overwritten, with a backup, when the hub changes), or `off`.

### Preview and recovery

Run `smsync sync --dry-run` and inspect the individual operations. **DELETE HUB** means that
a non-global skill will lose its last group and its Hub copy will be deleted. To hide it locally,
leave the files in place and set `exclude = ["skill-name"]` in that view. This removes managed
links or unmodified project copies without changing membership. A preview reads live data and
does not lock a revision. Run `smsync sync` with the same scope after checking the plan.

For scripts, `sync` and its preview return 2 for individual operation failures and 3 for blocked
operations such as exceeding the deletion limit. Other skills can still succeed. Check stderr
before retrying. See [sync safety and recovery](docs/design.md#sync-safety-and-recovery).

### After an interrupted sync

Check `smsync status` or `smsync status --json`, then run `smsync sync --dry-run`.
A `RECOVER` line identifies a transfer that stopped midway. Include the original project when
retrying an import. If files changed after the interruption, save a separate copy and review
`smsync sync --dry-run --resume NAME`. Resuming can replace the destination from the current
source after backup. See [recovery directions](docs/design.md#interrupted-file-transfers).

### Changing groups

Membership is owned by SMsync locally, or by MCPHub once connected (then the web UI works too):

```bash
smsync skill list                                  # skills, their groups, the views showing them
smsync skill groups data-pipeline --add ml         # now in every view that shows `ml`
smsync skill groups data-pipeline --remove common  # gone from views that only show `common`
```

## Configuration

`~/.config/smsync/config.toml` (created by `smsync init`):

```toml
# hub_url = "https://mcphub.example.com"   # set by `smsync hub connect`; absent = local mode
interval = 20
max_delete = 2
history = true                      # keep the store in git (needs git)
agents = "auto"                     # detected agents, or a list; see Supported agents

# store = "~/.local/share/smsync/store"

[global]                            # the personal view
dir = "~/.agents/skills"
groups = ["common"]                 # new skills go to the first group
# disabled_groups = []              # in the store but hidden here (`smsync group off`)
mode = "sync"                       # sync | pull | off
materialize = "link"                # link (symlinks into the store) | copy
# claude_links = "~/.claude/skills" # "" disables Claude Code's links
include = ["*"]
exclude = []
# instructions = "~/notes/agent-instructions.md"   # pushed to the first group's MCP instructions

[mcp]
env_var = "SMSYNC_MCP_TOKEN"        # hub key (or local_token) for clients
server_name = "smsync"              # entry name in the agents' MCP configs
gateway = true                      # serve groups at http://127.0.0.1:<port>/mcp/<group>
port = 27027
# local_token = false               # require $SMSYNC_MCP_TOKEN on the local gateway too
```

`~/.config/smsync/mcp.json` holds MCP servers and groups in MCPHub's format:

```json
{"mcpServers": {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]},
                "docs": {"type": "streamable-http", "url": "https://example.com/mcp",
                         "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}},
 "groups": [{"id": "...", "name": "common", "servers": [{"name": "fetch", "tools": "all"}]}]}
```

`<project>/smsync.toml` (commit it):

```toml
groups = ["my-project", "ml"]  # the first owns new skills, MCP servers and instructions
skills_dir = ".agents/skills"  # real copies
mode = "sync"
claude_links = true            # relative symlinks in .claude/skills
# instructions = "docs/agent-instructions.md"
[clients]                      # agents used in this project (see Supported agents)
claude = true
kimi = true
opencode = true
codex = true
# cursor = true
# copilot = true
```

Credentials live in `~/.config/smsync/credentials.json` (mode 600). Environment variables
`SMSYNC_API_KEY`, `SMSYNC_USERNAME`, `SMSYNC_PASSWORD`, `SMSYNC_CONFIG_DIR` and
`SMSYNC_DATA_DIR` override the files (useful for CI and containers).

## Commands

| Command | Purpose |
| --- | --- |
| `init [--hub URL]` | create the config (local mode by default) |
| `import skills [--from DIR] [--prefer P] [--dry-run]` | collect skills from the agents' dirs, de-duplicate |
| `import mcp [--group G] [--clients ...] [--keep] [--dry-run]` | move MCP servers out of the agents' configs |
| `sync [--dry-run] [--project] [--global-only] [--max-delete N] [--resume NAME] [--force-upload NAME]` | one sync cycle |
| `daemon`, `service install/uninstall/status` | background sync and the MCP gateway |
| `project init/add/remove/list` | per-project sync |
| `group list/create/delete/bind/unbind`, `group off/on [--project]` | groups, their servers and tool whitelists; hide a group in a view |
| `skill add SPEC [--group G]`, `skill check/update/source` | add from GitHub/skills.sh, follow upstream |
| `skill list`, `skill groups NAME --add G --remove G`, `skill off/on NAME` | inspect, change groups, hide in a view |
| `skill install` | install the bundled smsync skill |
| `mcp list/add/remove/tools`, `mcp serve GROUP` | MCP servers behind the gateway; stdio gateway |
| `agents [--detect]` | supported agents, their skill dirs and MCP files; which are installed here |
| `clients write [--project] [--user] [--clients ...] [--dry-run] [--yes]` | write MCP client configs (asks first) |
| `hub connect URL`, `hub disconnect [--revoke]` | preview with `--dry-run` and resolve tool conflicts with `--prefer-tools local\|hub` |
| `hub cancel [--dry-run] [--yes]` | restore local files offline after an interrupted migration |
| `login`, `logout`, `key ensure`, `env` | hub key for this machine; group-scoped MCP key for clients |
| `history [NAME] [-p] [-n N] [--hub]`, `restore NAME REV [--hub]` | version history, roll a skill back |
| `status [--json]`, `doctor` | inspect and diagnose |

## Limitations

- With a hub, SMsync uses the management API that MCPHub's own web UI uses. It is not a versioned public
  API; tested against MCPHub as of 2026-12. Please open an issue if a newer MCPHub breaks it.
- MCPHub v1.4.2 previews text and PNG/JPEG up to 512 KiB. Other binaries and larger files need
  matching local copies. See [Hub compatibility](docs/design.md#mcphub-v142-compatibility).
- When an existing upload races with a Hub edit, the Hub can reject the write. smsync pauses
  uploads of that skill across restarts. Compare both copies and preview with
  `smsync sync --dry-run --resume NAME`. Remove `--dry-run` to retry with binary safeguards.
  Other skills in scope are still synced.
- Skill names are unique per hub user, and a skill's directory name must equal the `name` in
  its `SKILL.md`.
- Conflicts are resolved per skill (local wins, hub copy backed up); there is no line-level merge.
- Skills are keyed by name in the store: two different hub skills with the same name in your
  groups are skipped with a warning.
- MCP client entries: one per group (`smsync` for the first group, `smsync-<group>` for the others).
- The local gateway serves tools only (resources and prompts lists are empty), names them
  `<server>-<tool>` like MCPHub, and does not do OAuth for upstream servers: put tokens in
  `headers`/`env` (with `${VAR}`).
- `import mcp` reads JSON and TOML configs; YAML configs (e.g. Goose) are listed, not imported.

## Development

```bash
python -m unittest discover -s tests/unit -t .          # unit tests (fake hub)
SMSYNC_IT_HUB=https://hub SMSYNC_IT_API_KEY=... \
  python -m unittest discover -s tests/integration -t . # live test, creates and removes zz-test-* resources
uvx ruff check src tests && uvx ruff format --check src tests
```

See [docs/design.md](docs/design.md) for the design notes.

## License

MIT
