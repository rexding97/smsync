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

 Claude Code / Kimi Code / OpenCode ──> /mcp/<group>  (group-scoped key from $SMSYNC_MCP_TOKEN)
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
smsync clients write --project                 # .mcp.json, .kimi-code/mcp.json, opencode.json
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json
```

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
- Every overwritten or deleted copy goes to `~/.local/share/smsync/backups/`.
- History (`history = true`, needs `git`): the store is a git repository. Each cycle commits local
  edits first (`edit NAME`), then what the sync did (`download NAME`, `upload NAME`, ...), with the
  host name. Commits stay local. `smsync history [NAME] [-p]` shows them;
  `smsync restore NAME REV` puts a skill back to an earlier version and the next sync uploads it.
- View modes: `sync` (both ways) and `pull` (hub -> view only; edits in the view are not
  published and are overwritten, with a backup, when the hub changes), or `off`.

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

# store = "~/.local/share/smsync/store"

[global]                            # the personal view
dir = "~/.agents/skills"
groups = ["common"]                 # new skills go to the first group
mode = "sync"                       # sync | pull | off
materialize = "link"                # link (symlinks into the store) | copy
claude_links = "~/.claude/skills"   # "" disables the symlinks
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
| `sync [--dry-run] [--project] [--global-only] [--max-delete N] [--force-upload NAME]` | one sync cycle |
| `daemon`, `service install/uninstall/status` | background sync |
| `project init/add/remove/list` | per-project sync |
| `group list/create` | MCPHub groups |
| `key ensure`, `env` | group-scoped MCP key for AI clients (kept in scope automatically) |
| `clients write [--project] [--user] [--clients ...]` | write MCP client configs |
| `skill list`, `skill groups NAME --add G --remove G` | inspect / change group membership |
| `skill install` | install the bundled smsync skill |
| `history [NAME] [-p] [-n N]`, `restore NAME REV` | version history of the store, roll a skill back |
| `status`, `doctor` | inspect and diagnose |

## Limitations

- smsync uses the management API that MCPHub's own web UI uses. It is not a versioned public
  API; tested against MCPHub as of 2026-12. Please open an issue if a newer MCPHub breaks it.
- The hub does not serve the content of binary files over that API. smsync uploads them, but
  cannot download them; it warns, and refuses uploads that would delete them on the hub.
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
