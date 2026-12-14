---
name: smsync
description: Set up and operate smsync, which syncs agent skills and MCP client configs across machines and projects through a self-hosted MCPHub. Use when the user wants to install smsync, connect a new machine or project to MCPHub, share or sync skills between Claude Code / Kimi Code / OpenCode, give a project its own skills or MCP servers via an MCPHub group, or troubleshoot skill sync. Triggers include "smsync", "MCPHub skills", "sync my skills", "同步 skill", "新电脑接入", "项目接入 MCPHub", "skill 没同步".
---

# smsync - skill & MCP sync through MCPHub

smsync keeps a local skills directory and an MCPHub **group** in two-way sync, and writes MCP
client configs that point Claude Code, Kimi Code and OpenCode at that group.

- **Personal skills**: `~/.agents/skills` <-> group `common` (name configurable).
- **Project skills**: `<project>/.agents/skills` (committed to git) <-> one group per project,
  declared in `<project>/smsync.toml`.
- **MCP servers**: whatever servers the group contains in MCPHub; clients connect to
  `<hub>/mcp/<group>` with a group-scoped key read from `$SMSYNC_MCP_TOKEN`.

Kimi Code and OpenCode read `.agents/skills` directly; smsync adds symlinks in
`.claude/skills` for Claude Code.

## Rules for the agent

- Never print, log, commit or paste tokens or passwords. `smsync env` prints a secret: only
  run it inside `eval "$(smsync env)"`, never on its own in a transcript.
- Ask the user for the hub URL and their MCPHub username; let them type the password into the
  `smsync login` prompt themselves (or pipe it with `--password-stdin` only if they insist).
- Always run `smsync sync --dry-run` and show the plan before the first real sync on a machine
  or project, and before anything that deletes.
- Do not raise `max_delete` or pass `--max-delete` unless the user confirms the deletions.
- `credentials.json` and `~/.config/smsync/env` must stay mode 600 and out of git.

## 1. Install (once per machine)

Requires Python >= 3.11 and a reachable MCPHub instance.

```bash
uv tool install smsync            # or: pipx install smsync
# from source: uv tool install git+https://github.com/rexding97/smsync
smsync --version
```

## 2. Connect the machine

```bash
smsync init --hub https://mcphub.example.com      # writes ~/.config/smsync/config.toml
smsync login                                      # asks username/password, creates a per-machine
                                                  # hub key (access: all); the password is NOT stored
smsync group create common                        # only if the group does not exist yet
smsync sync --dry-run                             # review
smsync sync                                       # first sync
smsync skill install                              # put this skill into ~/.agents/skills (it then syncs too)
smsync service install                            # systemd --user (Linux) or launchd (macOS)
```

On a new machine where the hub already has skills, the first sync downloads them. If a
local skill with the same name differs, the hub version wins and the local copy is backed up
to `~/.local/share/smsync/backups/`.

## 3. MCP access for the AI clients

```bash
smsync key ensure                 # group-scoped key for every configured group -> ~/.config/smsync/env
echo 'eval "$(smsync env)"' >> ~/.bashrc     # or ~/.zshrc; then open a new shell
smsync clients write --user       # user-level entries for Kimi Code, OpenCode, Claude Code (via `claude mcp`)
```

Services started by systemd (e.g. a web UI for an agent) do not read `~/.bashrc`; add
`EnvironmentFile=%h/.config/smsync/env` to their unit instead.

## 4. Add a project

Run inside the project repository:

```bash
smsync project init --group <name>     # writes smsync.toml, creates the group if needed, registers the project
smsync key ensure                      # widen this machine's MCP key to the new group
smsync clients write --project         # .mcp.json, .kimi-code/mcp.json, opencode.json (no secrets inside)
smsync sync --project --dry-run && smsync sync --project
git add smsync.toml .agents/skills .claude/skills .mcp.json .kimi-code/mcp.json opencode.json
```

On another machine that clones the repo: `smsync project add` then `smsync key ensure`.

`smsync.toml` options: `group`, `skills_dir` (default `.agents/skills`), `mode`
(`sync` | `pull` | `push` | `off`), `claude_links`, `instructions` (a file pushed to the group's
MCP instructions, which clients add to the system prompt), `include` / `exclude` globs, `[clients]`.

To give a project MCP servers, add them to its group in the MCPHub web UI; every machine
picks them up through the `smsync` entry in the project's client configs.

## 5. Daily use

- Edit, add or delete skills in the skills directory; the service syncs within ~40 s.
- Edits made in the MCPHub web UI come back down automatically.
- The same skill can be in several groups (e.g. `common` and a project). Deleting it inside a
  project only removes it from that project's group; it is deleted on the hub only when no
  group is left.
- `smsync status`, `smsync doctor`, `smsync group list`, `smsync project list`.

## 6. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `SAFETY: N deletions planned` | Something removed many skills at once. If intended: `smsync sync --max-delete N`. If not: restore the files (git or backups) and sync. |
| `a different hub skill already uses this name` | Skill names are unique per hub user. Rename the local skill, or add the hub skill to this group in the web UI. |
| `SKILL.md 'name' ... must equal the directory name` | Fix the frontmatter `name:` or rename the directory. |
| `binary files exist only on the hub` | The hub API does not serve binary file content; copy the file into the skill dir, then sync. |
| `group ... does not exist` | `smsync group create <name>` |
| Client cannot connect / 401 on `/mcp/<group>` | `smsync key ensure`, then a new shell (`echo ${SMSYNC_MCP_TOKEN:+set}`), then restart the client. |
| `another smsync sync/daemon is running` | The service holds the lock; use `smsync service status` or stop it before manual runs. |
| Lost local files | `~/.local/share/smsync/backups/<time>-<reason>/` holds every overwritten or deleted copy. |
| Start over on a machine | stop the service, delete `~/.local/share/smsync/state/`, run `smsync sync` (hub wins, local copies backed up). |

Logs: `journalctl --user -u smsync` (Linux) or `~/.local/share/smsync/logs/smsync.log` (macOS).
