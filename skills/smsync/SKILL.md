---
name: smsync
description: Set up and operate smsync, which syncs agent skills and MCP client configs across machines and projects through a self-hosted MCPHub. Use when the user wants to install smsync, connect a new machine or project to MCPHub, share or sync skills between AI agents (Claude Code, Codex, Cursor, Copilot, Gemini CLI, Kimi Code, OpenCode, Qwen Code, Kiro, CodeBuddy, Trae, Qoder and more), give a project its own skills or MCP servers via an MCPHub group, or troubleshoot skill sync. Triggers include "smsync", "MCPHub skills", "sync my skills", "同步 skill", "新电脑接入", "项目接入 MCPHub", "skill 没同步".
---

# SMsync - skill & MCP sync through MCPHub

smsync projects MCPHub **groups** onto local skill directories and keeps everything in two-way
sync. It also writes MCP client configs that point 30+ AI agents (Claude Code, Codex, Cursor, Copilot, ...) at those
groups.

- **Store**: `~/.local/share/smsync/store/<skill>/` holds one copy of every skill in the groups
  this machine uses. Do not edit it directly; edit through a view.
- **Views**: skill directories that show the skills of some groups.
  - Personal view: `~/.agents/skills`, `groups = ["common"]` in `~/.config/smsync/config.toml`,
    entries are symlinks into the store.
  - Project view: `<project>/.agents/skills`, `groups = [...]` in `<project>/smsync.toml`, real
    copies committed to git.
- **Primary group** = the first group of a view. New skills created in the view are published
  there; deleting a skill in the view removes it from that group. Other groups are shared
  libraries (a skill coming only from them is restored if deleted; hide it with `exclude`).
- **Membership lives on the hub**: `smsync skill groups NAME --add G --remove G` or the web UI;
  every view follows on the next sync.
- **MCP servers**: whatever servers the groups contain in MCPHub; clients connect to
  `<hub>/mcp/<group>` with a group-scoped key read from `$SMSYNC_MCP_TOKEN`.

Most agents read `.agents/skills` directly; for the others (Claude Code, Kiro, CodeBuddy, Qoder,
Trae, ...) smsync symlinks each skill into their own skill dir. `smsync agents` lists every
supported agent with its skill dir and MCP files; `smsync agents --detect` shows which are
installed here. New configs use `agents = "auto"` (follow detection: skill links are made
automatically). Show the user the detected list and let them correct it (e.g.
`agents = ["auto", "trae"]`); put project agents under `[clients]` in `smsync.toml`.
`smsync clients write` asks before changing files when run in a terminal; when you run it for
the user, show the `--dry-run` output first and pass `--yes` only after they agree.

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
smsync group create common                        # only if the group does not exist yet (skillsDelivery=off)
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
smsync clients write --user       # user-level entries for the agents in `agents = [...]`
```

Services started by systemd (e.g. a web UI for an agent) do not read `~/.bashrc`; add
`EnvironmentFile=%h/.config/smsync/env` to their unit instead.

## 4. Add a project

Run inside the project repository:

```bash
smsync project init --group <name> [--group <shared>...]
                                       # writes smsync.toml (groups = [...]); creates the first group
                                       # if needed (shared groups must exist); registers the project
smsync key ensure                      # optional: the service widens the MCP key by itself
smsync clients write --project         # project MCP files of the agents under [clients] in smsync.toml
                                       # (no secrets inside; some agents read them only in trusted projects)
smsync sync --project --dry-run && smsync sync --project
git add smsync.toml .agents/skills .claude/skills   # plus the MCP files `clients write` reported
```

On another machine that clones the repo: `smsync project add` then `smsync key ensure`.

`smsync.toml` options: `groups` (first = primary), `skills_dir` (default `.agents/skills`),
`mode` (`sync` | `pull` | `off`), `claude_links`, `instructions` (a file pushed to the primary
group's MCP instructions, which clients add to the system prompt), `include` / `exclude` globs,
`[clients]`.

To give a project MCP servers (or change a group's tool whitelist) from the CLI:

```bash
smsync group bind <group> <server> [--tools tool1,tool2|all]
smsync group unbind <group> <server>
smsync group list                              # servers, tool counts, skillsDelivery
```

Groups smsync creates start with `skillsDelivery = "off"` (skills are synced as files). Groups
are shared: binding a server or narrowing its tools affects every view, machine and agent that
uses that group. If you prefer the MCPHub web UI, add the server to the group there — every
machine picks it up through the `smsync` entry in the project's client configs (shared groups
get `smsync-<group>` entries).

## 5. Daily use

- Edit, add or delete skills in any view; the service syncs within ~40 s and every other view
  and machine showing the skill follows.
- Import a skill from GitHub/skills.sh: `smsync skill add OWNER/REPO[@SKILL] [--group G]`
  (binary files are refused unless `--allow-binary`).
- Share a skill with a project: `smsync skill groups <skill> --add <shared-group>` and make sure
  the project's `groups` include that group.
- Move a skill out of the personal view: `smsync skill groups <skill> --remove common`.
- Change a project's MCP servers: `smsync group bind <group> <server> [--tools ...]`,
  `smsync group unbind <group> <server>`; `smsync group list` shows the result.
- Edits made in the MCPHub web UI come back down automatically.
- `smsync status`, `smsync doctor`, `smsync skill list`, `smsync group list`, `smsync project list`.
- History: `smsync history [skill] [-p]` (who changed what, from which host);
  `smsync restore <skill> <rev>` rolls a skill back everywhere (the next sync uploads it).

## 6. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `SAFETY: N deletions planned` | Something removed many skills at once. If intended: `smsync sync --max-delete N`. If not: restore the files (git or backups) and sync. |
| `a different hub skill already uses this name` | Skill names are unique per hub user. Rename the local skill, or add the hub skill to one of your groups (`smsync skill groups`). |
| `comes from group(s) [...] ... restoring it` | You deleted a skill that comes from a shared group. Add it to `exclude` in that view's config, or remove it from the group. |
| `... is missing but N skills were synced into it` | The view directory disappeared. Restore it; smsync never reads that as "delete everything". |
| `SKILL.md 'name' ... must equal the directory name` | Fix the frontmatter `name:` or rename the directory. |
| `binary files exist only on the hub` | The hub API does not serve binary file content; copy the file into the skill dir, then sync. |
| `group ... does not exist` | `smsync group create <name>` |
| `skill contains binary files ...` | The hub cannot serve binary files to other machines; remove them, or pass `--allow-binary` to publish anyway. |
| `server '...' is not registered` / `has no tools` | `smsync group list` / the MCPHub UI shows the registered servers and their tools. |
| Client cannot connect / 401 on `/mcp/<group>` | `smsync key ensure`, then a new shell (`echo ${SMSYNC_MCP_TOKEN:+set}`), then restart the client. |
| `another smsync sync/daemon is running` | The service holds the lock; use `smsync service status` or stop it before manual runs. |
| Wrong edit / want an old version | `smsync history <skill> -p`, then `smsync restore <skill> <rev>` |
| Lost local files | `~/.local/share/smsync/backups/<time>-<reason>/` holds every overwritten or deleted copy. |
| Start over on a machine | stop the service, delete `~/.local/share/smsync/state/` and `store/`, run `smsync sync` (hub wins, local copies backed up). |

Logs: `journalctl --user -u smsync` (Linux) or `~/.local/share/smsync/logs/smsync.log` (macOS).
