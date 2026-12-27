# Changelog

## Unreleased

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
- Add read-only `history NAME --hub [-n N]` and handle oversized file previews without creating
  a broken store directory when SKILL.md cannot be downloaded.

- Preview new imports, group removals, last-group deletion and affected project copies. Combine
  membership requests per skill and apply view filters to previously synced skills.
- Verify downloaded bytes before applying them. Require a complete, verified backup before
  permanent Hub deletion. Preserve managed views when a store operation fails.
- `sync` now returns 2 for per-skill failures and 3 for blocked operations. Check automation
  that previously relied on zero after a warning.
- Batch JSON and TOML group edits into one write and one backup per changed existing client file.
- Avoid repeated store directory enumeration for each skill during planning.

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
