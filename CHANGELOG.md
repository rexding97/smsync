# Changelog

## 0.9.2 - 2026-12-29

- Isolate import tests from agent home directories. Previous tests could move a real skill
  into a temporary directory when an agent-specific home such as `CODEX_HOME` was set.
- Stop a Hub disconnect before switching modes if server settings are hidden, restricted
  or require a Hub-only transport or policy. Recheck server settings before copying.
- Preserve advanced server options, group instructions, delivery mode, plugin names and
  new binding metadata on migration. Honor aliases and original tool names in the gateway.
- Show version prefixes in Hub history. Guard restores with the current content version
  and optionally pin the version reviewed by the operator with `--expected-version`.
- Forward the HTTP caller's `X-MCP-Route` only for Hub tool calls on MCPHub v1.4.3.
  Restart the daemon after upgrading to enable this behavior.

## 0.9.1 - 2026-12-28

- After upgrading, restart the running service and refresh the bundled Skill with
  `smsync skill install`. For a shared Hub, update the Skill on one machine and preview
  sync before distributing it to the others. Back up any customized instructions first.
- CI and publishing now check the CLI and plugin versions, documentation examples, packaged
  sources and installed Skill before upload.

- Preview group tool differences on connect and disconnect. Resolve them separately from
  skills with `--prefer-tools local|hub`. Unresolved tool conflicts return 3 even with `--yes`.
- Add `hub cancel --dry-run` and `hub cancel --yes` for offline local recovery before a
  backend switch. Existing 0.9.0 journals require the original command to resume.
- Show recovery hints in `status`, `status --json` and `doctor`. Pair `--password-stdin`
  with `--username NAME` when logging in or connecting without a saved key.
- Keep known ambiguous tool names blocked when an upstream fails or times out.
- Recheck MCP import sources before removing entries. Preserve concurrent edits and
  report incomplete cleanup with exit code 2.

## 0.9.0 - 2026-12-28

### Upgrade notes

Check scripts that assume a warning always means success. Sync now returns 2 for
operation failures and 3 for blocked actions. Imports and skill updates also report
unresolved conflicts. The gateway health endpoint now returns aggregate counters.
After updating, restart the daemon to load the new writer locks and gateway code.

### Backend migrations and gateway

- Keep previews read-only and defer machine key creation until connection is confirmed.
  Persist skipped conflicts, verify publication and server bindings, and support
  `hub disconnect --dry-run`. Expose interrupted migrations through `status --json`.
- Serialize writers across CLI commands and individual daemon cycles. Recheck imports,
  preserve original directories and back up source updates even with Git history disabled.
  Install target gateway entries before removing original MCP entries.
- Share in-flight tool discovery, limit its wait, reject ambiguous names and protect
  running stdio calls from idle cleanup. Stop the reaper with its HTTP server and report
  aggregate gateway counters at `/healthz`.
- Separate command families, gateway transports, upstreams and verified file transfers.
  Add a shared local and simulated Hub contract test and recovery guides in both languages.

### Sync and recovery

- Record file digests before downloads, view imports and copy updates. Recover interrupted
  transfers without uploading a mixture of old and new files. Pause on unexpected edits.
- Show pending transfers and paused names in `status` and the new offline `status --json`.
- Continue with other skills after a view copy I/O error and retry the affected transfer later.

- Preserve edits detected during file transfers and project updates. Retry paused skills with
  `sync --resume NAME` while retaining binary and oversized file checks.
- Cancel stale view deletions when another copy changed. Recheck Hub metadata after backup
  before permanent deletion. Require a complete Hub conflict backup unless explicitly forced.
- Reuse planned file hashes when checking uploads and verify the payload before sending it.

- Support MCPHub v1.4.2 content versions on upload. Persist a pause after a concurrent edit
  (HTTP 409 SKILL_VERSION_CONFLICT). Reject malformed catalogs before reconciling deletions.
- Handle oversized file previews without creating
  a broken store directory when SKILL.md cannot be downloaded.

- Preview new imports, group removals, last-group deletion and affected project copies. Combine
  membership requests per skill and apply view filters to previously synced skills.
- Verify downloaded bytes before applying them. Require a complete, verified backup before
  permanent Hub deletion. Preserve managed views when a store operation fails.
- Batch JSON and TOML group edits into one write and one backup per changed existing client file.
- Avoid repeated store directory enumeration for each skill during planning.

## 0.8.0 - 2026-12-18

Connect an MCPHub when you need several machines.

- `smsync hub connect URL`: log in (per-machine key, password not stored), create the local groups
  on the hub, upload the skills (where the hub already has a different version: ask, or
  `--prefer local|hub`; the other copy is backed up, a taken hub version is recorded in history),
  and choose which MCP servers to share (`--share`, `--keep-local`, `--share-all`; default: HTTP
  servers shared, stdio servers kept on this machine). `--dry-run` shows the plan.
- Hybrid gateway: in hub mode the local gateway serves each group's hub servers plus the servers
  kept on this machine, behind the same `smsync` entry.
- `smsync hub disconnect [--revoke]`: copy the groups, instructions, MCP servers and skill
  membership this machine uses back to local mode.
- `smsync history NAME --hub`, `smsync restore NAME REV --hub`: the hub's revision history of a
  skill.
- Hub revision times are shown in local time.
- `clients write --user` now updates Claude Code's user-scope entries when they point elsewhere
  (e.g. from the hub to the gateway); if re-adding fails, the old entry is put back. Identical
  entries report `unchanged`.
- The gateway's `/healthz` and start log name the hub in hybrid mode; a client hanging up mid-answer
  no longer prints a traceback.
- Claude Code plugin marketplace: `/plugin install smsync --marketplace rexding97/smsync`
  (`.claude-plugin/`); also `npx skills add rexding97/smsync`.
- README and the bundled skill now describe SMsync as a local manager first, with MCPHub for
  several machines.

## 0.7.0 - 2026-12-18

One MCP gateway for every agent.

- The service serves each group's MCP servers at `http://127.0.0.1:27027/mcp/<group>` (the same
  path as on MCPHub; `[mcp] gateway`, `port`). Tools are named `<server>-<tool>` like MCPHub does.
  stdio servers start on first use, are shared by all agents, restart when they die and stop when
  idle; streamable HTTP servers (JSON or SSE answers) work as well. A group's tool whitelist is
  honoured. Listens on 127.0.0.1 only, refuses foreign `Host`/`Origin` headers (DNS rebinding);
  no key needed by default (`local_token = true` to require one). `${VAR}` works in server configs.
- `smsync mcp list / add / remove / tools / serve`: manage the servers in `~/.config/smsync/mcp.json`
  (MCPHub's format, mode 600, backed up before every change); `mcp serve GROUP` is the same
  gateway over stdio.
- `smsync import mcp`: collect the MCP servers configured in the agents (JSON/TOML configs and
  Claude Code's user scope), dedupe, add them to a group and replace them in the agents with the
  one gateway entry (`--keep` leaves them; `--prefer AGENT` when settings differ).
- `clients write` points agents at the gateway when it is on, without any key in the entry.

## 0.6.0 - 2026-12-18

Local mode: SMsync works without an MCPHub.

- `smsync init` without `--hub` sets up local mode: groups live in `~/.config/smsync/mcp.json`
  (MCPHub's own format), skill membership in `<data>/state/local-registry.json`, and the store is
  the content. The same commands work in both modes (`group create/list/delete`, `skill groups`,
  `skill list`, `history`, `restore`, projects). Hub-only commands (`login`, `logout`) say so.
- `smsync import skills`: collect skills from the agents' own skill dirs (Claude Code, Hermes,
  Kiro, ... and older dirs such as `~/.codex/skills`, `~/.kimi-code/skills`,
  `~/.config/opencode/skills`), dedupe identical copies, and never pick between differing copies
  on its own (asks in a terminal, otherwise skips; `--prefer newest|store|<agent>`). Versions not
  kept are committed to the store history (`smsync restore NAME REV`) and backed up; originals
  become links to the view, or are removed where the agent reads `~/.agents/skills` anyway.
  Sources recorded by the skills.sh CLI lock files are carried over.
- Skill sources: `skill add` records where a skill came from (now fetched by SMsync itself: commit
  via `git ls-remote`, files from the codeload tarball of that commit; no GitHub API rate limit),
  `skill check` looks for newer commits, `skill update` updates and never overwrites local edits
  silently (`--force` keeps them in the history), `skill source NAME SPEC` sets one by hand.
- `skill off/on NAME [--project]`: hide a skill in a view without deleting it (`exclude`).
- `group off/on NAME [--project]`: hide a group's skills in a view; they stay in the store
  (`disabled_groups`). `group delete NAME`.
- Fix: a skill added to `exclude` now leaves the view (its link stayed before).

## 0.5.0 - 2026-12-17

- `group bind <group> <server> [--tools a,b|all]` / `group unbind <group> <server>`: add an MCP
  server to a group, change its tool whitelist, or remove it from the CLI (no web UI needed).
  Server names are checked against the hub; tool names are checked when the hub reports them.
  `group list` shows each server with its tool count.
- `skill add OWNER/REPO[@SKILL] [--group G]` (or a skills.sh / GitHub directory URL): import a
  skill through MCPHub's remote import (pinned commit, frontmatter validated by the hub), verify
  the name and that all files are text, and publish it to one group. Binary files are refused
  unless `--allow-binary` (the hub API cannot serve them to other machines); a failed import or
  check is rolled back by deleting the just-imported skill.
- Groups created by smsync (`group create`, `project init`) now default to
  `skillsDelivery = "off"`: skills travel as files, so MCPHub does not serve them a second time
  over MCP. Pass `--delivery both` if you want MCP-level skill delivery.

## 0.4.1 - 2026-12-15

- `clients write` no longer asks for confirmation when Claude Code already has the entry (the
  dry run did not check `claude mcp get`).

## 0.4.0 - 2026-12-15

- Agent detection: `agents = "auto"` (the default for new configs) uses the agents installed on
  the machine, found by their commands or files only they create (`smsync agents --detect`
  shows what was found and why). The service re-checks every cycle and links skills for a newly
  installed agent by itself; it only logs a hint for MCP. `["auto", "trae"]` adds agents
  detection misses. Existing configs keep their explicit list.
- `smsync clients write` shows the files it would change and asks before writing when run in a
  terminal (`--yes` skips the question).
- The service now gets your shell's `PATH`, so it detects the same agents as your shell. Run
  `smsync service install` again to pick that up.

## 0.3.0 - 2026-12-15

- 30+ agents: agents are now declared in one registry (`smsync agents` lists them). New: Cursor /
  Grok Build, Grok Build terminal UI, GitHub Copilot, Gemini CLI, Devin Desktop / Windsurf,
  Cline, Kilo Code, Augment (Auggie), Kiro, Qwen Code, CodeBuddy Code, MiMo Code, Pi, Factory
  Droid, Amp, Crush, Warp, Hermes, Goose, Mistral Vibe, DeepSeek Harness; skill links for Qoder,
  Qoder CN, TRAE, ZCode and Antigravity. See "Supported agents" in the README.
- New top-level `agents = [...]` in the user config: which agents you use. smsync symlinks skills
  into the own skill dir of those that do not read `~/.agents/skills` (generalizing
  `claude_links`, which keeps working) and `clients write --user` writes their MCP entries.
  Projects choose agents under `[clients]` in `smsync.toml`.
- Agents whose config smsync does not rewrite (YAML, TOML arrays) get a snippet to paste; agents
  whose MCP config cannot read the key from an environment variable get no MCP entry.
- Codex support: `smsync clients write` now also writes `[mcp_servers.<name>]` entries
  (`url` + `bearer_token_env_var`, no secret) into `$CODEX_HOME/config.toml` (`--user`) and the
  project's `.codex/config.toml` (Codex reads it once the project is trusted). Only smsync's own
  tables are rewritten; comments and the rest of the file are kept. Skills need no change: Codex
  reads `~/.agents/skills` and `<project>/.agents/skills` like Kimi Code and OpenCode.
- README: smsync is a stopgap until agents support MCP-level skills properly; it will stop
  receiving updates then.

## 0.2.2 - 2026-12-15

- Version history: the store is now a local git repository (`history = true`, the default; needs
  `git`, skipped otherwise). Each cycle commits edits made on this machine before syncing
  (`edit NAME`), so a download never loses a local version, and then what the sync did
  (`download NAME`, `upload NAME`, ...), tagged with the host name. Nothing is pushed.
- New commands: `smsync history [NAME] [-p] [-n N]` and `smsync restore NAME REV` (the restored
  version is uploaded by the next sync and reaches every view and machine).

## 0.2.1 - 2026-12-15

- The MCP key now follows the configuration automatically: `smsync sync` and the daemon (on start,
  on config changes and about every 10 minutes) scope `smsync-mcp@<host>` to exactly the groups
  of all views, widening it when a project is added and narrowing it when one is removed. Groups
  that do not exist yet are added once they are created. smsync never creates a key on its own
  and leaves a key alone that was switched to another access type in the web UI
  (`smsync key ensure` restores least privilege explicitly).

## 0.2.0 - 2026-12-15

Local store + views: MCPHub groups are projected onto local directories.

- A local store (`~/.local/share/smsync/store`) holds one copy of every skill in the groups you
  use; skill directories are *views* that show the skills of a list of groups.
- `groups = [...]` for the personal view (`[global]`) and for projects (`smsync.toml`); the first
  group is the primary one (new skills, deletions, instructions, MCP servers). The old single
  `group = "..."` key still works.
- Personal view uses symlinks into the store (`materialize = "link"`, or `"copy"`); project views
  always use real copies so they can be committed.
- Deleting a skill that only comes from a shared group restores it (use `exclude` to hide it).
- New commands: `smsync skill list`, `smsync skill groups NAME --add G --remove G`.
- `clients write` writes one MCP entry per group (`smsync`, `smsync-<group>`); `key ensure`
  covers the groups of all views.
- Safety: destructive steps must be seen in two consecutive daemon cycles; hub names and paths
  are validated; hub skills without SKILL.md, directories without SKILL.md and missing view
  roots are never read as deletions; binary files are never dropped or reverted by an upload
  (`sync --force-upload NAME` overrides); conflicts that cannot be uploaded write no backups.
- Removed the `push` mode.
- Migration from 0.1: identical skill directories are moved into the store and replaced by
  links without any upload or download.

## 0.1.0 - 2026-12-14

First release.

- Two-way sync between a local skills directory and an MCPHub group (three-way merge,
  debounce, conflict and deletion backups, `max_delete` guard, binary-file protection).
- Per-project targets via `smsync.toml`; one daemon syncs the personal target and all
  registered projects.
- Multi-group aware deletes: removing a skill from one project only unpublishes it there.
- Group instructions pushed from a file.
- Per-machine hub key via `smsync login` (password not stored); group-scoped MCP key via
  `smsync key ensure`.
- MCP client configs for Claude Code, Kimi Code and OpenCode that reference `$SMSYNC_MCP_TOKEN`.
- systemd (Linux) and launchd (macOS) user services.
- Bundled agent skill (`skills/smsync/SKILL.md`, `smsync skill install`).
