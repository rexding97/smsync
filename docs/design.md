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
and bind them, mark the rest `smsync.localOnly`. The local registry is renamed, not deleted.
`smsync hub disconnect` copies groups, instructions, server configs (owners/admins get them in
full) and membership back.

See [local-first-design.zh-CN.md](local-first-design.zh-CN.md) for the decision log.

## MCP gateway

The service runs `gateway.py` at `http://127.0.0.1:<port>/mcp/<group>` (port 27027 by default,
unassigned by IANA; a busy port is an error, not a silent switch). It speaks Streamable HTTP
(JSON responses) to agents, and to upstreams:

- stdio servers are started on first use, restarted at once if they die after running, backed
  off only when they fail to start, and stopped when idle; server-to-client `ping` and
  `roots/list` are answered;
- HTTP servers get JSON or SSE handling, session ids, and re-initialization on 404.

Tools are `<server>-<tool>` (MCPHub's separator) and routed by the longest matching server
prefix; a group's tool whitelist is honoured. In hub mode the gateway is hybrid: the group's hub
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

- `GET /api/skills` returns every skill with `groupIds` and per-file `sha256:` digests.
- `POST /api/skills` (multipart field `archive`, zip with a top-level `<name>/` dir) replaces a
  same-name skill in place: same id, publication kept, removed files disappear.
- New skills start unpublished; `PUT /api/skills/:id` needs the full publication body.
- `GET /api/skills/:id/file?path=` serves text files only.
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
