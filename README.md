# smsync

**S**kill & **M**CP **sync** — keep your AI agent skills and MCP client configs in sync across
machines and projects, using a self-hosted [MCPHub](https://github.com/samanhappy/mcphub) as
the source of truth.

[中文说明](README.zh-CN.md)

```
                 MCPHub groups (membership lives on the hub)
          common        ml          proj-a          proj-b
            │            │            │               │
            └────────────┴─────┬──────┴───────────────┘
                     local store (one copy of every skill)
                  ~/.local/share/smsync/store/<skill>/
            ┌──────────────────┼───────────────────────────┐
   ~/.agents/skills     proj-a/.agents/skills       proj-b/.agents/skills
   view: [common]       view: [proj-a, ml]          view: [proj-b, ml]
   symlinks             real copies (in git)        real copies (in git)

 Claude Code / Codex / Cursor / Copilot / ... ──> /mcp/<group>  (group-scoped key from $SMSYNC_MCP_TOKEN)
```

- **Hub groups become local views.** A local *store* holds one copy of every skill in the groups
  you use; each skills directory is a *view* that shows the skills of some groups. Your personal
  `~/.agents/skills` might show `common`, a project might show its own group plus a shared `ml`
  group. Group membership is managed on the hub (web UI or `smsync skill groups`) and views follow.
- **Edit anywhere.** An edit made in any view reaches the store, the hub and every other view and
  machine that shows the skill, with a real three-way merge (local / hub / last-synced base),
  conflict backups and a mass-deletion guard.
- **Version history.** The store is a local git repository: every edit and every sync step is
  committed, so `smsync history` shows who changed what and `smsync restore` rolls a skill back
  on every machine.
- **Per-project skills and MCP servers**: one `smsync.toml` in the repo lists the project's
  groups. Project skills are real files in `.agents/skills`, committed with the code.
- **30+ agents**: Claude Code, Codex, Cursor, Copilot, Gemini CLI, Kimi Code, OpenCode, Qwen
  Code, Kiro, CodeBuddy, Trae, Qoder and more (see [Supported agents](#supported-agents)).
- **Client configs without secrets**: writes MCP entries for each agent
  that read a group-scoped key
  from an environment variable, so the files are safe to commit.
- **One key per machine, no stored password**: `smsync login` trades your password for a
  per-machine hub key once.
- **Runs as a user service**: systemd on Linux, launchd on macOS.
- **Agent-friendly**: ships a skill (`skills/smsync/SKILL.md`) so an AI agent can install and
  operate smsync for you.
- Zero runtime dependencies, Python >= 3.11.

## Why

Claude Code reads `~/.claude/skills`, Kimi Code, OpenCode and Codex read `~/.agents/skills` (plus their
own directories), and each keeps MCP servers in its own file format. Keeping several machines
and projects consistent by hand does not scale. MCPHub already aggregates MCP servers into
groups and can host skills; smsync connects your local directories and clients to it.

### A stopgap, by design

smsync exists because agents do not yet fully support skills at the MCP level. A hub can serve
skills, but today's agents still expect skills as files in local directories, and the support
they do have for skills delivered through MCP is incomplete and awkward to use. smsync bridges
that gap by mirroring hub skills into local directories.

Once agents support MCP-level skills properly, the project will stop receiving updates. Existing
releases will keep working, but no new features or fixes are planned after that point.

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
- **MCP**: entries point at `<hub>/mcp/<group>` and reference the key through `$SMSYNC_MCP_TOKEN`
  in the syntax each agent understands (`${VAR}`, `${env:VAR}`, `{env:VAR}`, `bearer_token_env_var`,
  ...). JSON and TOML files are edited in place (only smsync's own entries; other content and
  comments are kept). For YAML or TOML-array files smsync prints a snippet to paste ("snippet").
  Agents whose MCP config cannot read the key from an environment variable get no MCP entry:
  smsync never writes the key into a file.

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

## Quick start

```bash
smsync init --hub https://mcphub.example.com   # ~/.config/smsync/config.toml
smsync login                                   # creates a per-machine hub key; password is not stored
smsync group create common                     # if it does not exist yet
smsync sync --dry-run                          # see what would happen
smsync sync
smsync service install                         # keep syncing in the background
smsync skill install                           # optional: add the smsync skill for your agents
```

### MCP access for clients

The MCP key is scoped to exactly the groups your views use (least privilege). After the first
`smsync key ensure`, `smsync sync` and the service keep that scope in line with your
configuration: adding a project widens it, removing one narrows it.

```bash
smsync key ensure                              # group-scoped key -> ~/.config/smsync/env (mode 600)
echo 'eval "$(smsync env)"' >> ~/.bashrc       # exports $SMSYNC_MCP_TOKEN in new shells
smsync clients write --user                    # optional: user-level entries for all three clients
```

### A project

```bash
cd my-project
smsync project init --group my-project --group ml   # smsync.toml (groups = ["my-project", "ml"])
                                                     # creates my-project, registers the project
smsync key ensure                              # optional: the service widens the key on its own
smsync clients write --project                 # .mcp.json, .kimi-code/mcp.json, opencode.json,
                                               # .codex/config.toml
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json .codex/config.toml
```

Codex reads a project's `.codex/config.toml` only once the project is trusted (Codex asks on the
first run in it).

Teammates / other machines: clone, then `smsync project add && smsync key ensure`.

## How it works

### Store and views

Every cycle runs three phases:

1. **Views -> store.** Edits made in a view reach the store (link views edit the store directly;
   copy views are compared with their own base). A new skill directory in a view becomes a store
   skill and is published to the view's **primary group** (its first group). A skill deleted in a
   view is removed from the primary group if it came from there; a skill that comes only from a
   shared group is restored (add it to `exclude` to hide it in that view).
2. **Store <-> hub**, three-way per skill: store files (S), the hub skill if it is in one of your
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

Membership is owned by MCPHub. Change it in the web UI, or:

```bash
smsync skill list                                  # skills, their groups, the views showing them
smsync skill groups data-pipeline --add ml         # now in every view that shows `ml`
smsync skill groups data-pipeline --remove common  # gone from views that only show `common`
```

## Configuration

`~/.config/smsync/config.toml` (created by `smsync init`):

```toml
hub_url = "https://mcphub.example.com"
interval = 20
max_delete = 2
history = true                      # keep the store in git (needs git)
agents = "auto"                     # detected agents, or a list; see Supported agents

# store = "~/.local/share/smsync/store"

[global]                            # the personal view
dir = "~/.agents/skills"
groups = ["common"]                 # new skills go to the first group
mode = "sync"                       # sync | pull | off
materialize = "link"                # link (symlinks into the store) | copy
# claude_links = "~/.claude/skills" # "" disables Claude Code's links
include = ["*"]
exclude = []
# instructions = "~/notes/agent-instructions.md"   # pushed to the first group's MCP instructions

[mcp]
env_var = "SMSYNC_MCP_TOKEN"
server_name = "smsync"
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
| `init`, `login`, `logout` | connect / disconnect this machine |
| `sync [--dry-run] [--project] [--global-only] [--max-delete N] [--resume NAME] [--force-upload NAME]` | one sync cycle |
| `daemon`, `service install/uninstall/status` | background sync |
| `project init/add/remove/list` | per-project sync |
| `group list/create` | MCPHub groups |
| `key ensure`, `env` | group-scoped MCP key for AI clients (kept in scope automatically) |
| `agents [--detect]` | supported agents, their skill dirs and MCP files; which are installed here |
| `clients write [--project] [--user] [--clients ...] [--dry-run] [--yes]` | write MCP client configs (asks first) |
| `skill list`, `skill groups NAME --add G --remove G` | inspect / change group membership |
| `skill install` | install the bundled smsync skill |
| `history NAME --hub [-n N]` | read MCPHub revision metadata (requires skill management permission) |
| `history [NAME] [-p] [-n N]`, `restore NAME REV` | version history of the store, roll a skill back |
| `status [--json]`, `doctor` | local state and pending recovery, connectivity diagnostics |

## Limitations

- smsync uses the management API that MCPHub's own web UI uses. It is not a versioned public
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
