---
name: smsync
description: Set up and operate SMsync (command `smsync`), the local manager for AI agents' skills and MCP servers - it collects and de-duplicates skills from every agent, groups them, keeps them in sync, runs one MCP gateway for all agents, and connects to a self-hosted MCPHub for several machines. Use when the user wants to install smsync, import or clean up skills scattered across agents, share or sync skills between AI agents (Claude Code, Codex, Cursor, Copilot, Gemini CLI, Kimi Code, OpenCode, Qwen Code, Kiro, CodeBuddy, Trae, Qoder and more), add an MCP server once for all agents, turn skills or groups on/off, update skills from GitHub/skills.sh, connect a new machine or project to MCPHub, or troubleshoot skill sync. Triggers include "smsync", "SMsync", "MCPHub skills", "sync my skills", "同步 skill", "整理 skill", "MCP 网关", "新电脑接入", "项目接入 MCPHub", "skill 没同步".
---

# SMsync - local skill & MCP manager, MCPHub for many machines

SMsync keeps one copy of every skill and one list of MCP servers, sorted into **groups**, and
points 30+ AI agents (Claude Code, Codex, Cursor, Copilot, ...) at them. It works on one machine
(local mode, the default); `smsync hub connect URL` moves the groups to a self-hosted MCPHub so
several machines share them.

- **Store**: `~/.local/share/smsync/store/<skill>/` holds one copy of every skill. Do not edit
  it directly; edit through a view.
- **Views**: skill directories that show the skills of some groups.
  - Personal view: `~/.agents/skills`, `groups = ["common"]` in `~/.config/smsync/config.toml`,
    entries are symlinks into the store.
  - Project view: `<project>/.agents/skills`, `groups = [...]` in `<project>/smsync.toml`, real
    copies committed to git.
- **Primary group** = the first group of a view. New skills created in the view go there;
  deleting a skill in the view removes it from that group. Other groups are shared libraries (a
  skill coming only from them is restored if deleted; hide it with `smsync skill off`).
- **Membership**: `smsync skill groups NAME --add G --remove G`. Local mode keeps it on this
  machine; in hub mode it lives on the hub (the web UI works too). Every view follows on the next
  sync.
- **MCP servers**: local mode keeps them in `~/.config/smsync/mcp.json` (mode 600, MCPHub's
  format). The service runs a gateway at `http://127.0.0.1:27027/mcp/<group>` (no key by
  default); each agent gets one `smsync` entry. In hub mode the gateway is hybrid: the group's hub
  servers plus servers kept on this machine.

Most agents read `.agents/skills` directly; for the others (Claude Code, Kiro, CodeBuddy, Qoder,
Trae, ...) smsync symlinks each skill into their own skill dir. `smsync agents` lists every
supported agent with its skill dir and MCP files; `smsync agents --detect` shows which are
installed here. New configs use `agents = "auto"` (follow detection). Show the user the detected
list and let them correct it (e.g. `agents = ["auto", "trae"]`); put project agents under
`[clients]` in `smsync.toml`. `smsync clients write` asks before changing files when run in a
terminal; when you run it for the user, show the `--dry-run` output first and pass `--yes` only
after they agree.

## Rules for the agent

- Never print, log, commit or paste tokens or passwords. `smsync env` prints a secret: only
  run it inside `eval "$(smsync env)"`, never on its own in a transcript. `mcp.json` may hold
  API keys: do not print it; use `smsync mcp list`.
- Hub mode: ask the user for the hub URL and their MCPHub username; let them type the password
  into the prompt themselves (or pipe it with `--username NAME --password-stdin` only if they insist).
- Run `--dry-run` first and show the plan for `import skills`, `import mcp`, `hub connect`, `hub disconnect`, `hub cancel`, the
  first real `sync` on a machine or project, and anything that deletes.
- When `import skills` reports differing copies, show them to the user and let them choose
  (`--prefer AGENT|store|newest`); never pick for them.
- Treat `DELETE HUB` as permanent deletion. Check stderr on sync exit 2 (failed) or 3 (blocked). Other skills may already have changed.
- Do not raise `max_delete` or pass `--max-delete` unless the user confirms the deletions.
- `credentials.json`, `mcp.json` and `~/.config/smsync/env` must stay mode 600 and out of git.

## 1. Install (once per machine)

Requires Python >= 3.11. No hub needed to start.

```bash
uv tool install smsync            # or: pipx install smsync
# from source: uv tool install git+https://github.com/rexding97/smsync
smsync --version
```

## 2. Set up this machine (local mode)

```bash
smsync init                                  # ~/.config/smsync/config.toml, local mode
smsync import skills --dry-run               # what would be collected; differing copies are listed
smsync import skills [--prefer claude]       # one copy of each skill in group `common`;
                                             # originals backed up, variants kept in git history
smsync import mcp --dry-run && smsync import mcp   # MCP servers out of the agents' configs
smsync sync --dry-run && smsync sync
smsync service install                       # sync + MCP gateway (systemd --user / launchd)
smsync clients write --user --dry-run        # then without --dry-run once the user agrees
smsync skill install                         # put this skill into ~/.agents/skills
smsync doctor                                # gateway, agents, store
```

If port 27027 is taken, set `port = N` under `[mcp]` (the gateway refuses a busy port), then
`smsync clients write --user` again.

## 3. MCP servers

```bash
smsync mcp add NAME -- COMMAND ARGS...       # stdio; --env K=V, --group G
smsync mcp add NAME --url URL [--header 'Authorization: Bearer ${TOKEN}'] [--group G]
smsync mcp list / smsync mcp remove NAME
smsync mcp tools GROUP                       # start the group's servers and list their tools
smsync group bind GROUP SERVER [--tools a,b|all] / smsync group unbind GROUP SERVER
smsync mcp serve GROUP                       # stdio gateway for agents that should not need the service
```

The gateway names tools `<server>-<tool>`. Stdio servers start on first use and stop when idle;
their stderr goes to `~/.local/share/smsync/logs/mcp-<name>.log`.

## Several machines: MCPHub

```bash
smsync hub connect https://mcphub.example.com --dry-run
smsync hub connect https://mcphub.example.com [--prefer local|hub] [--share S] [--keep-local S]
```

It logs in (per-machine key, password not stored), creates the groups on the hub, uploads the
skills (asks when the hub has a different version), shares HTTP servers and keeps stdio servers
local unless told otherwise. On the other machines: `smsync init --hub URL && smsync login &&
smsync sync --dry-run && smsync sync`. If the hub already has skills, the first sync downloads
them; a differing local copy is backed up and the hub version wins.

Preview with `smsync hub disconnect --dry-run`. Confirm the plan before switching with
`smsync hub disconnect`. Use `--revoke` only when the user also wants the machine's Hub keys removed.
Stay in Hub mode if settings are withheld or a route server is bound. Keep hidden values private.
HTTP clients can send `X-MCP-Route` per Hub tool call through the hybrid gateway on MCPHub v1.4.3.
Treat `TOOLS CONFLICT` as a separate decision from skill contents. Review both sides for
each group and server before using `--prefer-tools local|hub`. On connect, choosing local
updates the Hub group for all its users. `--yes` alone leaves these conflicts blocked.
A connect preview may log in to read metadata. Machine keys are created only after confirmation.
For a skipped conflict, compare both copies before `smsync sync --dry-run --resume NAME`.
The Hub copy can replace local files on first contact.

Agents can also talk to the hub directly: `gateway = false` under `[mcp]`, then
`smsync key ensure`, `echo 'eval "$(smsync env)"' >> ~/.bashrc` (or `~/.zshrc`), and
`smsync clients write --user`. Services started by systemd do not read `~/.bashrc`; add
`EnvironmentFile=%h/.config/smsync/env` to their unit instead.

## 4. Add a project

Run inside the project repository:

```bash
smsync project init --group <name> [--group <shared>...]
                                       # writes smsync.toml (groups = [...]); creates the first group
                                       # if needed (shared groups must exist); registers the project
smsync clients write --project         # project MCP files of the agents under [clients] in smsync.toml
                                       # (no secrets inside; some agents read them only in trusted projects)
smsync sync --project --dry-run && smsync sync --project
git add smsync.toml .agents/skills .claude/skills   # plus the MCP files `clients write` reported
```

On another machine that clones the repo: `smsync project add` (hub mode: also `smsync key ensure`).

`smsync.toml` options: `groups` (first = primary), `skills_dir` (default `.agents/skills`),
`mode` (`sync` | `pull` | `off`), `claude_links`, `instructions` (a file pushed to the primary
group's MCP instructions, which clients add to the system prompt), `include` / `exclude` globs,
`[clients]`.

To give a project MCP servers (or change a group's tool whitelist) from the CLI:

```bash
smsync group bind <group> <server> [--tools tool1,tool2|all]
smsync group unbind <group> <server>
smsync group list                              # servers and skill counts
```

Groups are shared: binding a server or narrowing its tools affects every view, agent (and, with a
hub, machine) that uses that group. On a hub, groups smsync creates start with
`skillsDelivery = "off"` (skills are synced as files), and servers can also be added in the web
UI; every machine picks them up through the `smsync` entry (shared groups get `smsync-<group>`).

## 5. Daily use

- Edit, add or delete skills in any view; the service syncs within ~40 s and every other view
  (and machine) showing the skill follows.
- Add a skill from GitHub/skills.sh: `smsync skill add OWNER/REPO[@SKILL] [--group G]`; the
  source is recorded. `smsync skill check` lists newer upstream commits, `smsync skill update
  [NAME]` applies them (skills edited locally need `--force`; the old version stays in history).
  `smsync skill source NAME [SPEC|--clear]` shows or sets the source.
- Hide without deleting: `smsync skill off NAME [--project]`, `smsync group off G [--project]`;
  `on` brings them back.
- Share a skill with a project: `smsync skill groups <skill> --add <shared-group>` and make sure
  the project's `groups` include that group.
- Move a skill out of the personal view: `smsync skill groups <skill> --remove common`.
- Change a project's MCP servers: `smsync group bind <group> <server> [--tools ...]`,
  `smsync group unbind <group> <server>`; `smsync group list` shows the result.
- Hub mode: edits made in the MCPHub web UI come back down automatically.
- `smsync status`, `smsync doctor`, `smsync skill list`, `smsync group list`, `smsync project list`.
- `smsync history NAME --hub -n 5` lists Hub revisions, newest first. Requires skill management
  permission. Never pass a Hub revision number to the local Git restore command.
- History: `smsync history [skill] [-p]` (who changed what, from which host);
  `smsync restore <skill> <rev>` rolls a skill back everywhere (the next sync uploads it).
  Hub mode also has the hub's revisions: `smsync history <skill> --hub`,
  `smsync restore <skill> <rev> --hub --expected-version <current-version-prefix>`. Use
  the 12 digits on the current row. If the version changed, stop and review the new history.

## 6. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `SAFETY: N deletions planned` | Something removed many skills at once. If intended: `smsync sync --max-delete N`. If not: restore the files (git or backups) and sync. |
| `a different hub skill already uses this name` | Skill names are unique per hub user. Rename the local skill, or add the hub skill to one of your groups (`smsync skill groups`). |
| `comes from group(s) [...] ... restoring it` | You deleted a skill that comes from a shared group. Add it to `exclude` in that view's config, or remove it from the group. |
| `... is missing but N skills were synced into it` | The view directory disappeared. Restore it; smsync never reads that as "delete everything". |
| `SKILL.md 'name' ... must equal the directory name` | Fix the frontmatter `name:` or rename the directory. |
| `preview unavailable` | v1.4.2 previews text and PNG/JPEG up to 512 KiB. Recover matching files from another copy. |
| `RECOVER` or interrupted transfer | Check `smsync status --json` and preview with the original view in scope. Preserve later edits separately. Resuming can replace destination files from the current source. |
| `concurrent edit` | Compare local and Hub copies. Preview with `smsync sync --dry-run --resume NAME`. Keep binary safeguards enabled. |
| `deletion cancelled` | An edit conflicted with a deletion. Review the restored view before deleting again. |
| `group ... does not exist` | `smsync group create <name>` |
| `gateway: cannot listen on 127.0.0.1:27027` | Another program holds the port: set `port = N` under `[mcp]`, restart the service, `smsync clients write --user`. |
| Agent sees no tools from `smsync` | `smsync doctor` (gateway ok?), `smsync mcp tools <group>`, then `~/.local/share/smsync/logs/mcp-<server>.log`. |
| `... needs an MCPHub; this machine runs in local mode` / `this is a hub feature` | The command needs hub mode (`smsync hub connect URL`); `smsync status` shows the active backend. |
| `skill contains binary files ...` | The hub cannot serve binary files to other machines; remove them, or pass `--allow-binary` to publish anyway. |
| `server '...' is not registered` / `has no tools` | `smsync group list` / the MCPHub UI shows the registered servers and their tools. |
| Client cannot connect / 401 on `<hub>/mcp/<group>` | `smsync key ensure`, then a new shell (`echo ${SMSYNC_MCP_TOKEN:+set}`), then restart the client. |
| `another smsync writer` | Retry after the active command or daemon cycle finishes. Leave the lock file alone. |
| Interrupted migration | Read `migration` and `next_steps` in `smsync status --json`. Resume with the same options or preview `smsync hub cancel --dry-run` before the backend switch. Cancellation restores only local data and leaves Hub changes in place. Keep older journals without snapshots for retry. |
| MCP entry changed during import | Preserve the client entry. Compare it with the imported settings before another `smsync import mcp --dry-run`. |
| Ambiguous tool | A timeout keeps known conflicts blocked in the running gateway. Run `smsync mcp tools GROUP`. Rename one server or narrow its tool list. |
| Wrong edit / want an old version | `smsync history <skill> -p`, then `smsync restore <skill> <rev>` |
| `incomplete backup` | Permanent deletion stopped. Restore the deleted view entry to cancel. Check other machines for matching binaries before retrying. |
| `digest mismatch` | The downloaded bytes differ from the listing. Wait for edits to finish, then preview again. |
| Lost local files | Check `~/.local/share/smsync/backups/<time>-<reason>/` and `smsync history`. |
| Incomplete recovery | Preserve state, store and backups. Check `smsync status --json`, compare both copies and preview before retrying. |

Logs: `journalctl --user -u smsync` (Linux) or `~/.local/share/smsync/logs/smsync.log` (macOS).
