# smsync

**S**kill & **M**CP **sync** — keep your AI agent skills and MCP client configs in sync across
machines and projects, using a self-hosted [MCPHub](https://github.com/samanhappy/mcphub) as
the source of truth.

[中文说明](README.zh-CN.md)

```
 laptop                         MCPHub                          workstation
 ~/.agents/skills  <──sync──>  group "common"  <──sync──>  ~/.agents/skills
 repo/.agents/skills <─sync─>  group "annoforge" <─sync─>  repo/.agents/skills
                                  │  + MCP servers
 Claude Code / Kimi Code /  ──>  /mcp/<group>  (group-scoped key from $SMSYNC_MCP_TOKEN)
 OpenCode
```

- **Two-way skill sync** between a local directory and an MCPHub group, with a real three-way
  merge (local / hub / last-synced base), conflict backups and a mass-deletion guard.
- **Per-project skills and MCP servers**: one `smsync.toml` in the repo maps the project to its
  own MCPHub group. Project skills live in `.agents/skills` and are committed with the code.
- **Client configs without secrets**: writes MCP entries for Claude Code (`.mcp.json`),
  Kimi Code (`.kimi-code/mcp.json`) and OpenCode (`opencode.json`) that read a group-scoped key
  from an environment variable, so the files are safe to commit.
- **One key per machine, no stored password**: `smsync login` trades your password for a
  per-machine hub key once.
- **Runs as a user service**: systemd on Linux, launchd on macOS.
- **Agent-friendly**: ships a skill (`skills/smsync/SKILL.md`) so an AI agent can install and
  operate smsync for you.
- Zero runtime dependencies, Python >= 3.11.

## Why

Claude Code reads `~/.claude/skills`, Kimi Code and OpenCode read `~/.agents/skills` (plus their
own directories), and each keeps MCP servers in its own file format. Keeping several machines
and projects consistent by hand does not scale. MCPHub already aggregates MCP servers into
groups and can host skills; smsync connects your local directories and clients to it.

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

```bash
smsync key ensure                              # group-scoped key -> ~/.config/smsync/env (mode 600)
echo 'eval "$(smsync env)"' >> ~/.bashrc       # exports $SMSYNC_MCP_TOKEN in new shells
smsync clients write --user                    # optional: user-level entries for all three clients
```

### A project

```bash
cd my-project
smsync project init --group my-project         # smsync.toml + group + registration
smsync key ensure                              # extend this machine's key to the new group
smsync clients write --project                 # .mcp.json, .kimi-code/mcp.json, opencode.json
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json
```

Teammates / other machines: clone, then `smsync project add && smsync key ensure`.

## How sync works

For each skill smsync compares the local files (L), the hub skill as a member of the target
group (H), and the base recorded after the last sync (B):

| Situation | Action |
| --- | --- |
| L = H | nothing |
| only the hub changed | download |
| only local changed | upload (after the content is stable for one cycle) |
| both changed | keep local, upload, back up the hub copy |
| first contact, both exist and differ | hub wins, back up the local copy |
| new local skill | upload and publish to the group |
| new skill in the group | download |
| deleted locally | remove from the group; delete on the hub only when no group is left |
| removed from the group / deleted on the hub | delete locally (backed up) |

- A skill can belong to several groups (e.g. `common` and a project); edits made through any of
  them reach all of them.
- `max_delete` (default 2) stops a cycle from deleting many skills at once, e.g. after an
  accidental `rm -rf`. `smsync sync --max-delete N` overrides it for one run.
- Every overwritten or deleted copy goes to `~/.local/share/smsync/backups/`.
- Modes per target: `sync`, `pull` (hub -> local only), `push` (local -> hub only), `off`.

## Configuration

`~/.config/smsync/config.toml` (created by `smsync init`):

```toml
hub_url = "https://mcphub.example.com"
interval = 20
max_delete = 2

[global]
dir = "~/.agents/skills"
group = "common"
mode = "sync"
claude_links = "~/.claude/skills"   # "" disables the symlinks
include = ["*"]
exclude = []
# instructions = "~/notes/agent-instructions.md"   # pushed to the group's MCP instructions

[mcp]
env_var = "SMSYNC_MCP_TOKEN"
server_name = "smsync"
```

`<project>/smsync.toml` (commit it):

```toml
group = "my-project"
skills_dir = ".agents/skills"
mode = "sync"
claude_links = true            # relative symlinks in .claude/skills
# instructions = "docs/agent-instructions.md"
[clients]
claude = true
kimi = true
opencode = true
```

Credentials live in `~/.config/smsync/credentials.json` (mode 600). Environment variables
`SMSYNC_API_KEY`, `SMSYNC_USERNAME`, `SMSYNC_PASSWORD`, `SMSYNC_CONFIG_DIR` and
`SMSYNC_DATA_DIR` override the files (useful for CI and containers).

## Commands

| Command | Purpose |
| --- | --- |
| `init`, `login`, `logout` | connect / disconnect this machine |
| `sync [--dry-run] [--project] [--global-only] [--max-delete N]` | one sync cycle |
| `daemon`, `service install/uninstall/status` | background sync |
| `project init/add/remove/list` | per-project sync |
| `group list/create` | MCPHub groups |
| `key ensure`, `env` | group-scoped MCP key for AI clients |
| `clients write [--project] [--user] [--clients ...]` | write MCP client configs |
| `skill install` | install the bundled smsync skill |
| `status`, `doctor` | inspect and diagnose |

## Limitations

- smsync uses the management API that MCPHub's own web UI uses. It is not a versioned public
  API; tested against MCPHub as of 2026-12. Please open an issue if a newer MCPHub breaks it.
- The hub does not serve the content of binary files over that API. smsync uploads them, but
  cannot download them; it warns, and refuses uploads that would delete them on the hub.
- Skill names are unique per hub user, and a skill's directory name must equal the `name` in
  its `SKILL.md`.
- Conflicts are resolved per skill (local wins, hub copy backed up); there is no line-level merge.
- Publication settings (visibility, extra groups) are set by smsync only when it first publishes
  a skill; later changes in the web UI are preserved.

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
