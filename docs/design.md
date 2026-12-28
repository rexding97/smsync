# Design notes

## Goals

1. One source of truth for skills and MCP servers: the local store and `mcp.json` on one
   machine (local mode, the default), an MCPHub instance across machines (hub mode).
2. Projects get their own skills and MCP servers without leaking secrets into git.
3. Never lose user work: every destructive step is backed up and rate-limited.
4. Work with the clients people already use (30+ agents, declared in `agents.py`) through their
   native directories and config files.
5. Zero runtime dependencies; easy for an AI agent to install and operate.

## Backends: local and hub

Sync code talks to a backend with the Hub API's shape (`hub.py`). `LocalHub` (`localhub.py`)
implements it on this machine: skill content *is* the store (so store and "hub" never differ),
membership lives in `state/local-registry.json`, groups and MCP servers in
`~/.config/smsync/mcp.json` (MCPHub's settings format, mode 600, backed up before each change).
The backend is `hub` when `hub_url` is set, else `local` (`backend = ...` overrides).

`smsync hub connect` plans and applies the move (`hubconnect.py`): create the groups, upload or
adopt skills (a differing hub copy needs a choice; the loser is backed up and, for the hub's
version, recorded in history), merge publication groups, create the shared MCP servers on the hub
and bind them, mark the rest `smsync.localOnly`. The local registry stays in place until disconnect rebuilds it.
`smsync hub disconnect` copies groups, instructions, server configs (owners/admins get them in
full), membership and missing or stale skill files back. It backs up the old registry before replacement.
For each shared group binding, both directions distinguish missing membership, all tools,
an empty list and a set of tool names. Reordering or repeating names has no effect.
Connect reads the resulting Hub selections back before removing the local server.

### Commands and recovery

`cli.py` owns argument parsing, backend selection and command dispatch. `cli_agents.py` installs
client entries. `cli_mcp.py` manages local servers and imports. `cli_skills.py` handles sources
and view visibility. `cli_runtime.py` builds views and runs the daemon. `coordination.py` owns
the process locks and the migration journal. `cli_recovery.py` presents offline status and
cancellation. `recovery.py` tracks the first backup and expected digests for each local
migration write. `transfer.py` verifies downloaded bytes, writes
exclusive backups and archives full directories, including files excluded from sync.

The daemon keeps a singleton lock and takes the shared writer lock for each cycle. It reloads
durable state between cycles and retains in-memory debounce information. Reads and previews
can see a changing system. Migration retries compute a fresh plan for the same Hub and
direction. The journal records confirmed remote operations, progress and local file hashes.
Cancellation checks the full batch, marks the journal as cancelling, restores local data and
clears the journal after verification. Other operations cannot resume a half-finished undo.
Backend
settings change in one atomic TOML replacement after verification. Hub writes already made
may survive a failure. See [operations](operations.md) for recovery steps.

See [local-first-design.zh-CN.md](local-first-design.zh-CN.md) for the decision log.

## MCP gateway

The service runs `gateway_transport.py` at `http://127.0.0.1:<port>/mcp/<group>` (port 27027 by default,
unassigned by IANA; a busy port is an error, not a silent switch). It speaks Streamable HTTP
(JSON responses) to agents, and to upstreams:

- stdio servers are started on first use, restarted at once if they die after running, backed
  off only when they fail to start, and stopped when idle; server-to-client `ping` and
  `roots/list` are answered;
- HTTP servers get JSON or SSE handling, session ids, and re-initialization on 404.

`upstreams.py` owns the processes, request lifetimes and HTTP sessions. `gateway.py` applies
each group's tool list and builds routes using complete exposed names such as `<server>-<tool>`.
Duplicate names are omitted and calls to those names return errors. Up to eight discovery
workers share in-flight requests. After ten seconds the gateway returns available results and
reports unfinished upstreams. A subsequent request can reuse their results. In hub mode the gateway is hybrid: the group's hub
route is one more upstream (names unprefixed), plus local-only servers. Security: loopback bind,
`Host` and `Origin` checks against DNS rebinding, optional bearer token (`local_token`). Each
agent gets one entry without a key; `smsync mcp serve GROUP` is the stdio fallback.

## Import

`import skills` scans the agents' skill dirs (`agents.skill_sources()`), groups copies by name and
digest, records every differing variant in the store's git history (a temporary index, so the
work tree is untouched), and never picks a variant by itself: it asks in a terminal, skips
otherwise, or follows `--prefer`. Originals are backed up and replaced by links (or removed where
the agent already reads `~/.agents/skills`). Sources from skills.sh lock files are recorded.

`import mcp` converts each agent's entry to MCPHub's format (command arrays, `env`/`environment`,
`url`/`httpUrl`/`serverUrl`, bearer env vars to headers, `{env:X}` to `${X}`), and asks when the
same name has different settings.

Skill sources (`sources.py`) avoid the GitHub REST API: `git ls-remote` gives the commit,
codeload's tarball gives the files.

## Model: store + views

The backend owns two things: skill contents and **group membership** (`groupIds`). Skill
directories have no notion of groups, so smsync projects them:

- The **store** (`~/.local/share/smsync/store/<name>/`) holds one copy of every hub skill that
  is in at least one *subscribed* group (the union of the groups of all views). It is synced with
  the hub by a three-way merge (`store.py`).
- A **view** is a local skills directory that shows the store skills of some groups (`views.py`):
  the personal view (`[global]` in `config.toml`, usually `~/.agents/skills`) and one view per
  registered project (`smsync.toml`). Views are `link` (symlinks into the store; the default for
  the personal view) or `copy` (real files; always for projects, which commit them to git).
- The **primary group** of a view (its first group) owns everything the view creates: new skills
  are published there, deletions in the view remove the skill from it, and the view's
  `instructions` and MCP servers belong to it. Other groups are shared libraries.

Why not "one directory = one group": a project usually needs its own skills *and* some shared
ones, and a directory cannot tell which group a local skill belongs to. With a store the answer
always comes from the hub, and there is exactly one local copy of each skill, so an edit made in
any view is seen by every other view at once.

A cycle (`sync.py`):

1. views ingest local changes into the store and emit *intents* (publish / unpublish) for
   membership changes;
2. the store syncs with the hub and applies the intents (deletions are capped by `max_delete`
   and must be seen in two consecutive daemon cycles);
3. views are materialized from the store (links/copies created, updated, removed).

Clients verified (2026-12): Claude Code reads `~/.claude/skills` (smsync links each view's skills
there; project views use relative links in `.claude/skills`); OpenCode, Kimi Code and Codex read
`~/.agents/skills` and `<project>/.agents/skills` and follow symlinked skill directories.
Codex keeps MCP servers in TOML (`$CODEX_HOME/config.toml`, project `.codex/config.toml` read only
for trusted projects); smsync rewrites only its own `[mcp_servers.<name>]` tables, keeps the rest
of the file verbatim, and re-parses the result before writing (no TOML writer dependency).

Agents are data (`src/smsync/agents.py`): per agent, its own skill dir if it does not read
`.agents/skills` (smsync symlinks skills there), and an MCP spec (format, container key path,
user/project file, entry factory taking the env var name). Rules:

- An entry may reference the key only through an environment variable, in the agent's own
  syntax. Agents that cannot do that get no MCP spec; smsync never writes a key.
- smsync edits JSON and TOML (table) files and leaves everything except its own entries alone;
  JSONC with comments is refused with a snippet. YAML and TOML arrays of tables are never
  rewritten: smsync prints a snippet, and reports "present" once the URLs show up in the file.
- Agents that read only the first existing of several files (CodeBuddy, MiMo, Kilo) are written
  to that file, so an existing config is never shadowed by a new one.

## Three-way merge

The store state (`~/.local/share/smsync/state/store.json`) records, per skill, the hub id, the
groups it was in and the file-digest map at the last successful sync (the *base*). MCPHub reports
a sha256 digest for every file, which equals the sha256 of the raw bytes, so local and hub
content are compared without downloading anything. Copy views keep their own base
(`state/view-<key>.json`) to tell edits made in the view from updates coming from the store.

Uploads are debounced: a changed skill is uploaded only after its digest is unchanged across two
daemon cycles, so half-written edits are not published.

## Hub API facts this relies on (verified 2026-12)

- `GET /api/skills` returns visible skills with `groupIds` and per-file `sha256:` digests.
- `POST /api/skills` (multipart field `archive`, zip with a top-level `<name>/` dir) replaces a
  same-name skill in place: same id, publication kept, removed files disappear.
- New skills start unpublished; `PUT /api/skills/:id` needs the full publication body.
- `GET /api/skills/:id/file?path=` serves text or PNG/JPEG previews up to 512 KiB on v1.4.2.
- Skills are exposed to MCP clients only on group routes `/mcp/<group>` (not on `/mcp`), as
  `mcphub_list_skills` / `mcphub_get_skill` / `mcphub_get_skill_file` tools, depending on the
  group's `skillsDelivery`.
- Bearer keys with `accessType: all` work on the management API; group-scoped keys
  (`accessType: groups`) do not, but are accepted on their groups' MCP routes only.
- `PUT /api/groups/:id {instructions}` sets the text MCPHub sends to clients on connect.

## Keys

- **Sync key** (`smsync-sync@<host>`, access `all`): used by smsync itself. Created by
  `smsync login`; the password is used once and not stored.
- **MCP key** (`smsync-mcp@<host>`, access `groups`): scoped to exactly the groups of all views on
  this machine; `smsync key ensure` keeps the scope up to date. Clients read it from
  `$SMSYNC_MCP_TOKEN`; generated config files contain only the variable name.

## Non-goals (for now)

- OAuth for upstream MCP servers in the local gateway; resources and prompts passthrough.
- Line-level merges of skill files.
- Windows service integration.

## Sync safety and recovery

During a preview, the store reads pending imports from the view directories. It evaluates
membership against the initial Hub listing and projects the result into the catalog used by
other views. A real run refreshes Hub metadata before applying membership changes. Requests
for the same skill are combined. A pending publication wins over a simultaneous removal of
the same group. A single Hub update can represent several group actions.

Read the operation log as well as the final count. Link creation, copies and instruction
updates can appear only in the log. A preview cannot predict concurrent changes, write errors
or subsequent daemon cycles. File writes are individually atomic. A cycle can partially succeed.

| Sync exit | Meaning | Response |
| --- | --- | --- |
| 0 | No tracked failure or block | Review warnings, including skipped views. |
| 1 | Command error, such as invalid configuration | Fix the reported cause before retrying. |
| 2 | An individual operation failed, including backup verification | Inspect stderr. Other skills may have changed. |
| 3 | Actions blocked by deletion limits, upload checks or a name collision | Resolve the cause and preview again. |

Failures take precedence over blocks. A digest mismatch aborts the affected download before
writing its files. Retry when other editors have finished. For an incomplete deletion backup,
pause the daemon before repair. Restore the original link or project directory to cancel the
deletion. Find the matching binary on another machine or through the Hub UI. Keep an independent
copy. A real deletion verifies the saved bytes under `backups/<stamp>-deleted-hub/hub/<skill>/`.
Neither a higher deletion limit nor forced upload substitutes for a complete backup.

For JSON and editable TOML client files, all group edits for a client are validated in memory.
A changed existing file is copied once to `backups/<stamp>-client-config/` before replacement.
Compare that copy with the current file before restoring it to avoid losing later manual edits.

## MCPHub v1.4.2 compatibility

Reviewed against the [v1.4.2 release](https://github.com/samanhappy/mcphub/releases/tag/v1.4.2)
on 2026-12-27 using the upstream [controller](https://github.com/samanhappy/mcphub/blob/v1.4.2/src/controllers/hostedSkillController.ts),
[catalog](https://github.com/samanhappy/mcphub/blob/v1.4.2/src/services/hostedSkillCatalog.ts)
and [types](https://github.com/samanhappy/mcphub/blob/v1.4.2/src/types/hostedSkill.ts).
The hosted skill controller matched upstream commit d33ed8c6. This is a source and offline
contract check. Run `smsync doctor` to identify the deployed version.

- Existing uploads send the listed 64-character content hash as multipart `expectedVersion`
  when present. A 409 with code `SKILL_VERSION_CONFLICT` persists a per-name pause in store
  state. The next run blocks automatic upload until contents match or the operator explicitly
  overrides it. A new upload without a listed version, publication changes and deletion have
  no such condition. Older servers may ignore or reject the field. No unguarded retry is made.
- `smsync history NAME --hub -n 5` reads `GET /api/skills/:id/revisions` (skill.manage).
  The current revision comes first, followed by up to ten retained revisions. Local Git
  restoration requires a Git commit. Revision previews have the same limits as live previews.
- A file larger than 512 KiB yields `too-large`. Smaller unsupported binaries yield `binary`.
  Both follow the missing-file safeguards. A missing or mismatched SKILL.md aborts the download.
- Null or malformed lists stop reconciliation. Valid empty arrays are meaningful. Non-admin
  users may see only some group IDs. Check full membership before deleting shared skills.

## Edits during sync

Planning keeps the actual local hashes separate from the comparison map that substitutes
unavailable Hub file digests. Uploads verify the final payload against those original hashes.
Downloads recheck local files after fetching the remote bytes. A concurrent edit during a
download or a tracked project copy update follows the same pause mechanism as a Hub 409.
After comparing both copies, preview with `smsync sync --dry-run --resume NAME`. An actual
retry runs the normal merge rules and keeps binary checks. The flag does not narrow the
scope to NAME. Use it only after reviewing the full plan.

Deletion requests are checked after all views have ingested edits. An edit since the store
baseline cancels a stale removal and allows the view to be restored. Permanent deletion
requires an additional Hub listing after backup. This reduces the race window. A change
between the last read and DELETE remains possible without a conditional Hub endpoint.

## Interrupted file transfers

Before replacing files, persist the destination's previous and intended file hashes in the
existing atomic state file. Store downloads include the Hub ID, imports include the source
view key, and copies live in the destination view's state. Old state files default to empty
recovery maps. File contents stay out of these maps. After the write, compare the destination
with the target and clear the entry alongside the updated baseline. A restart between writing
the last file and saving the baseline can safely repeat the transfer.

For each path, a digest equal to either side (including absence) is consistent with a partial
write. An unexpected digest pauses recovery. A retry reads the current source. Review before
using `--resume NAME`, which backs up unexpected destination edits and can replace them.

- `recovery.downloads` lists Hub → store transfers. The original Hub ID must remain visible.
- `recovery.imports` maps each skill to its source view key. A run without that view cannot
  publish the partial store directory.
- `views[].copies` lists store → view transfers excluded from normal change ingestion.
- `recovery.paused` lists concurrent edits recorded separately from incomplete transfers.

These fields come from `smsync status --json`, which also reports local paths and group names.
The report reads local state and service status. It does not probe the Hub or prove remote
consistency. Recovery covers in-place file transfers. Directory moves, removals, service
configuration and remote operations do not participate in a single transaction.
