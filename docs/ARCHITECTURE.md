# ArchitectOS Architecture

ArchitectOS is a local-first AI operating system for software engineers. The center of gravity is persistent project memory, not a disposable chat transcript.

## Borrowed Ideas From MF0-1984

The app adopts useful local-first patterns from MF0-1984: single-page workspace, multi-provider catalog, structured workflows, memory graph, analytics, favorites, dialogs, and profile backup/restore bundles. ArchitectOS adapts those patterns to software engineering work: project scans, architecture memory, context packs, task board, provider routing, and release-ready local startup.

## Runtime

```text
Browser UI
  -> Python HTTP API
     -> ArchitectOSService
        -> SQLiteMemoryRepository
        -> HybridSearchStrategy
        -> ProviderRouter + RouterPolicy + ProviderAdapter implementations
        -> CouncilOrchestrator
        -> MCPManager + MCPClient (MCP stdio JSON-RPC)
        -> CodeIntelligenceManager + LSPClient (LSP stdio JSON-RPC)
        -> SecurityPolicy
     -> SQLite + Markdown evidence

External MCP client (Cursor / Copilot / Claude Desktop)
  -> mcp_memory_server.py (MCP stdio server)
     -> ArchitectOSService  (same data/architectos.db)
```

The MCP direction is bidirectional: ArchitectOS is an MCP *client* (connects out to
Filesystem/GitHub/Jira/... servers) and, via `architectos.mcp_server`, an MCP *server*
that exposes the memory engine so IDE agents can read and write ArchitectOS memory.

MCP project binding is per process, not a default write to project `architectos`.
Order: `--project-id` / `ARCHITECTOS_PROJECT_ID` **>** `.architectos.json` walked
up from cwd **>** `project_id_for_path(cwd)` **>** unbound. Unbound memory tools
return a tool error (project `id` + `name`) and tell the agent to call
`memory_list_projects`, then `memory_use_project` or `project_create`.
`.architectos.json` is `{"project_id","name"}` in the git/workspace folder; a new
Cursor / Codex / Claude folder without that file asks again. An explicit tool
`project_id` still overrides the bind. See `docs/MCP_MEMORY_SERVER.md`.

```mermaid
---
config:
 layout: elk
 flowchart:
  curve: linear
  nodeSpacing: 40
  rankSpacing: 50
---
flowchart TB
  subgraph bind ["MCP project bind"]
    pin["`--project-id` / `ARCHITECTOS_PROJECT_ID`"] --> file["`.architectos.json` from cwd"]
    file --> path["`project_id_for_path(cwd)`"]
    path --> unbound["Unbound: error, do not write `architectos`"]
  end
```

The backend is a stdlib-only Python 3.12 package under `backend/architectos`.
`ArchitectOSService` (`service.py`, ~213 lines) is a thin facade composed from 13
`*ServiceMixin` modules, one per concern: `ai_runtime_service`,
`settings_router_service`, `providers_council_service`, `integrations_service`,
`tool_exec_service`, `project_scan_service`, `azure_sync_service`,
`ingestion_service`, `chat_session_service`, `chat_service`, `retrieval_service`,
`graph_service`, and `lifecycle_service` (the newest). The facade `__init__` wires
the shared collaborators the mixins rely on: repository, embedding engine, provider
router, MCP/LSP managers, tool gateway, and the ingestion/lifecycle engines.

Provider adapters are layered so the two adapter families never import each other:
`adapters_base.py` holds `ProviderRequest`, `ProviderAdapter`, and `LocalMemoryAdapter`;
`adapters_cli.py` holds `CliAdapter` plus the subprocess and Gemini/Codex session
plumbing; `adapters.py` holds the HTTP families (OpenAI, Azure, Anthropic, OpenRouter,
Ollama), `ProviderRouter`, and re-exports the whole surface through `__all__` so
existing `from .adapters import X` call sites and `mock.patch` targets still resolve.
`_provider_urlopen` deliberately stays in `adapters.py` next to its callers, because
patching `adapters.urlopen` is how the tests intercept provider HTTP.

Agent tools follow the same pattern: `tool_ado.py` owns Azure DevOps MCP call
planning (`ado_call_plan` / `call_ado_tool`) shared with `azure_sync_service`;
`tool_format.py` owns result summarization and `tool_calls` parsing for the agent
loop; `tool_gateway.py` keeps `ToolSpec` catalogs, `ToolGateway`, and re-exports
the split surface through `__all__`.

Azure / Teams ingestion is composed the same way: `azure_sync_common.py` holds
the shared MCP/project helpers; `azure_boards_parse.py` owns Boards payload
normalization (HTML/ids/relations/comments); `azure_boards_sync.py`,
`azure_git_sync.py`, `azure_wiki_sync.py`, and `teams_sync.py` each own one
source domain; `azure_sync_service.py` is a thin facade mixin so
`ArchitectOSService` still lists a single `AzureSyncServiceMixin` in its MRO.

Project scanning follows the same pattern: `project_granola_ingest.py`,
`project_git_ingest.py`, and `project_files_service.py` own granola candidates,
local-git candidates, and project file I/O; `project_scan_service.py` keeps
scan/file/inbox/chat candidate builders and composes the mixins.
`memory_ingestion.py` owns `MemoryIngestionEngine` and token helpers;
`ingestion_timeouts.py` / `ingestion_rescan.py` / `ingestion_candidates.py`
own timeout budgets, background rescan, and list/promote/reject/batch;
`ingestion_service.py` keeps ingest/add-memory and re-exports the engine.
`candidate_identity.py` owns sticky origin keys (meetings, git, Ask/MCP fact atoms).
`graph_code_service.py` and `graph_suggest_service.py` own code-graph queries
and LLM link/consolidation suggestions; `graph_service.py` keeps the graph
view and edit commands. Schema migrations and bundled MCP/LSP/provider seed
catalogs live in `storage_defaults.py`; FTS/embeddings, candidate queue, and
tasks/chats/settings live in `storage_search.py`, `storage_candidates.py`, and
`storage_sessions.py` — `SQLiteMemoryRepository` composes those mixins.
`mcp_detect.py` / `mcp_config.py` / `mcp_client.py` own Node/ADO detection,
server config, and JSON-RPC clients; `mcp.py` keeps `MCPManager`.
`embedding_providers.py` owns embedding backends; `embeddings.py` keeps
lexical helpers and `MemoryEmbeddingEngine`. Vector KNN uses sqlite-vec when
the extra is installed and the running Python can load SQLite extensions
(`vecsql.py` / `vec_runtime.py`); otherwise the in-RAM numpy / Python cosine
index. Settings can probe the interpreter and, after confirm, install sqlite-vec
or Homebrew Python. Packaged builds probe the frozen binary at install
(`architectos-server vector-runtime`) and collect sqlite-vec when the builder
Python can load SQLite extensions. `lsp_fallback.py` owns regex
fallbacks; `adapters_extract.py` owns HTTP response text helpers.

`server.py` keeps all HTTP routing in one place. A single `_dispatch` pipeline walks
the `ROUTES` table (method + regex + handler, first match wins) and every
verb (`do_GET`/`do_POST`/`do_PATCH`) funnels through it: index shortcut, `/api/*`
authorization, query parsing, JSON body, route match, static-file fallthrough for
unmatched GETs. `_authorize_api` guards every `/api/*` call with the per-start
`X-ArchitectOS-Token` plus loopback `Host`/`Origin` checks; `_error` splits failures
into 400 for `ValueError` (bad input) and 500 for everything else.

User-controlled outbound URLs pass the SSRF guard in `netutil.py`:
`validate_outbound_url` requires http(s), classifies the host (resolving names via
DNS once), and rejects loopback, link-local, unspecified, reserved, and multicast
targets. Trusted endpoints can opt into loopback via `allow_local` (a per-config
flag or the `ARCHITECTOS_ALLOW_LOCAL_URLS` / `ARCHITECTOS_MCP_ALLOW_LOCAL` env
vars); link-local cloud metadata endpoints stay blocked even then. It is enforced
on provider `base_url` values in `adapters.py`, on embedding endpoints in
`embeddings.py` (where `is_loopback_url` derives the policy from the configured
endpoint, so a local inference server keeps working while a remote one stays
strict), and on remote MCP server URLs in
`mcp.py`.

The frontend under `frontend/` is dependency-free vanilla JS shipped as native ES
modules: `index.html` loads exactly one `<script type="module" src="/main.js">`
entry that imports every other module. `scripts/frontend_load_smoke.js` enforces
that contract without a browser: a single module entry with no leftover classic
script tags, a static import graph where every relative import resolves and every
named import matches a named export, no import cycles beyond the known verified
ones, and a Node import of the whole graph with browser globals stubbed. Long lists
(file tree, memory panel) render through `virtual-list.js`, a windowed renderer
that materializes only the rows intersecting the scroll viewport (plus overscan),
using two spacer divs so the scroll height matches the full row model.

## Storage

`data/architectos.db` is the source of truth. Memory evidence is also written under `memory/evidence` as markdown. Release packages exclude `data/`, `memory/`, `dist/`, and cache files.

`SQLiteMemoryRepository` (`storage.py`) owns core CRUD and connection/backup.
Schema migrate/seed/upgrades live in `storage_migrate.py`
(`StorageMigrateMixin`); FTS5 / embedding search lives in `storage_search.py`
(`StorageSearchMixin`); the memory-candidate review queue lives in
`storage_candidates.py` (`StorageCandidatesMixin`); tasks/chats/providers/
settings/analytics/bundle I/O live in `storage_sessions.py`
(`StorageSessionsMixin`). Multi-step writes go
through `transaction()`: the connection is pinned to the creating thread via
thread-local storage (nested calls join the active transaction instead of opening a
second one), the unit of work opens with `BEGIN IMMEDIATE`, commits on clean exit,
and rolls back on exception. Schema versioning uses `PRAGMA user_version`:
`_migrate` applies every idempotent step in `MIGRATIONS` (defined in
`storage_defaults.py`) above the database's
stored version and stamps `SCHEMA_VERSION` (currently 3).

## Core Tables

- `projects`
- `memory_nodes`
- `memory_edges`
- `memory_candidates`
- `memory_embeddings`
- `tasks`
- `chat_sessions`
- `chat_context_summaries`
- `providers`
- `provider_runs`
- `settings`
- `keeper_events`
- `retrieval_feedback`

## Implemented

- Local-first Python HTTP app with static workspace UI.
- SQLite memory, markdown evidence, scoped search, context builder, graph expansion, and bundle import/export.
- Memory graph in two projections: **Map** (2D cluster canvas — drag nodes, empty-space pan, wheel zoom) and **Galaxy** (3D — drag to orbit, Shift/right/middle-drag to pan, wheel zoom), with filters, focus, pinning, merge, edge creation, Fit, and path explanation (`frontend/graph.js`, `frontend/graph-galaxy.js`).
- Provider routing for local memory, OpenAI, Anthropic, OpenRouter, Ollama, Codex CLI, Claude Code, and Gemini CLI.
- Smart AI Router: weighted cost/speed/quality/availability scoring, task-role classification, strategies, and a routing preview.
- Multi-Agent orchestration: role agents (code/architecture/docs/review) with an optional synthesis pass, reusing routing and audit.
- MCP Hub: real MCP stdio JSON-RPC client, server registry (Filesystem, GitHub, Azure DevOps, Jira, Slack, Confluence, Granola), test/list-tools/call with approval gating.
- Agent tools: OpenAI/Azure providers receive the tool catalog as native function schemas (`ProviderRequest.tools`) and their calls are replayed through the same `tool_calls` loop other providers reach via the text protocol. Azure DevOps ops go through `call_ado_tool`, which targets the current `@azure-devops/mcp` action-based tools (`wit_work_item`, `wit_query`, `repo_repository`, `repo_pull_request`, `wiki`) and retries the pre-consolidation names on older servers; empty payloads and `isError` results surface as tool failures instead of silent nulls.
- Azure Repos in chat: `repo_search_commits`, `repo_pull_requests_for_commit`, `repo_get_pull_request`, `repo_list_pull_request_comments`, `repo_read_file_at`, and `repo_list_repositories` let the agent trace a commit hash to its pull request, changed files, linked work items, and the file content at that revision, then diff it against the working copy via `fs_read`. They ship with the Azure DevOps MCP server and are read-only.
- MCP Memory Server: exposes the memory engine over MCP stdio so Cursor, Copilot, and Claude Desktop can search/read and add memory (`mcp_memory_server.py`; see `docs/MCP_MEMORY_SERVER.md`). Folders bind with `--project-id` / `ARCHITECTOS_PROJECT_ID`, then `.architectos.json`, then `project_id_for_path(cwd)`; unbound tools error instead of writing project `architectos`. `memory_list_projects` includes `create_new: true`.
- Agent hooks: client lifecycle hooks that capture a turn even when the agent calls no tool, normalized in `agent_hooks.py`. Capture reuses `capture_memory_turn`, so review, TTL, and redaction rules are the same as MCP's. Registration is the same installer whether you use Setup → Agent hooks, `architectos hook`, `architectos_hook.py`, or the frozen `architectos-server hook` / `architectos-mcp hook` subcommand (see `docs/AGENT_HOOKS.md`). The memory engine is also a pip-installable SDK (`from architectos import ArchitectOS`, `docs/SDK.md`).
- Code Intelligence: real LSP stdio JSON-RPC client for Python, TypeScript, Go, Rust, and Java with document symbols and hover; no custom parsers.
- Persistent code graph: `scan_project` runs `CodeGraphIngestor` (`code_graph.py`) to extract `Symbol` nodes (functions/methods/classes with signature + docstring) and code edges — `DEFINES`/`CONTAINS`/`IMPORTS` (EXTRACTED) and best-effort `CALLS` (INFERRED) — into the same `memory_nodes`/`memory_edges` graph, giving communities/PageRank/retrieval a real code substrate. Offline (Python `ast` + regex for JS/TS), idempotent, and pruned on re-scan. Agents query it via the `code_neighbors` and `code_impact` MCP tools; symbol embeddings are optional (`embed_symbols` policy). See `docs/CODE_GRAPH.md`.
- Streaming responses, CLI approval/cancel/workdir safety, provider audit trail, model discovery, and setup checks.
- Session-based Ask memory: messages stay in `chat_sessions` while active; on End session or idle timeout (`chat_session_idle_minutes`) ArchitectOS writes fact atoms (`chat_session_atom`, source_type `chat`, UI chip **Ask**) as candidates (written or dropped at once in `memory_capture.mode` `auto`, queued for review in `review`) and stores the session summary in `chat_context_summaries`. A `chat_session_summary` review card is used only as a digest fallback when no atoms were extracted; Ask finalize is skipped when the same facts are already queued as MCP (`POST /api/chats/{id}/finalize`). MCP `memory_turn` and agent hooks call `capture_memory_turn` (`source_type=mcp`, template `mcp_turn_atom`, UI chip **MCP**). `candidate_identity.candidate_origin_key` maps the same durable fact to one origin (`fact:…`); near-duplicate fact atoms are skipped instead of stacked in review; `storage_candidates` keeps the first of Ask vs MCP and does not recast the channel.
- Workflow engine, memory ingestion/promotion, project workspace file browsing, selected-file context, and git diff.
- Desktop-style launcher with browser open, port conflict handling, startup scripts, runtime state, and release package builder.
- Security policy for prompt/result/audit/persistence redaction.
- LLM-assisted memory linking (`suggest_memory_links`, `POST /api/graph/suggest-links`): picks the least-linked active content nodes, finds unlinked pairs by token similarity (`min_similarity`, default 0.22), asks the configured LLM for a JSON verdict (`related`, `edge_type`, `reason`, `confidence`), and — only with `apply=true` or after UI confirmation — writes edges. Dry-run by default; edge types limited to RELATED_TO/DEPENDS_ON/PART_OF/SUPPORTS/CONTRADICTS/SUPERSEDES/EXAMPLE_OF. The graph UI exposes this as the "Suggest" tool with per-pair checkboxes (applied via `/api/graph/edges`).
- Memory capture policy (`memory_capture.py`, `fact_signals.py`, design: `MEMORY_CAPTURE_RU.md`): facts extracted from Ask, MCP `memory_turn` and IDE hooks get a kind (`user` → global `Preference`, `feedback`, `project`, `reference`) and a signal-based confidence; `memory_capture.mode` `auto` writes them at once or drops them with a reason recorded in the candidate's `metadata.auto_capture` (repeats, contradictions, facts below `min_confidence`; a changed value replaces the caller's own fact; nothing is queued; undoable via `POST /api/memory/capture/undo`; technical failures retried by the app's idle loop; `capture-reprocess` decides an old queue once), `review` queues them, `off` keeps only explicit saves. With a non-local provider enabled, `capture_extractor_service.py` asks the model once per turn or Ask session (four kinds, negative criteria, an ALREADY KNOWN block from the retrieval pack), re-scores its JSON with `fact_signals` and falls back to the rules on any failure. Legacy `chat_memory_mode` / `chat_auto_accept` mirror the policy. The stable start layer has a budget (`budget_index_lines`, `memory_index_status`, `GET /api/memory/index-status`): the briefing and MCP startup instructions report when it is over and the Memory page offers compaction.
- Memory dedup gate (`memory_dedup.py`, design: `MEMORY_DEDUP_RU.md`): every direct write (`add_memory`, MCP `memory_add`, bulk, chat auto-accept, candidate promote) is classified as `duplicate` (fold into the existing node), `update` (new node + SUPERSEDES), `conflict` (new node + CONTRADICTS, `needs_review`) or `new`. Auto capture applies the verdict itself: a repeat or a contradiction drops the atom and writes nothing (`MEMORY_CAPTURE_RU.md` §4.5). Numbers, negation, identifiers and the label subject are protected; a live node under the same label-derived id is never overwritten (salted id). Decisions are `dedup` memory events, reversible via `POST /api/memory/dedup/undo`; `POST /api/memory/dedup/preview` is a dry run. Same-subject nested facts fold as `enrich` (fuller text replaces the stored one) or as an already-covered `duplicate`. Still-new facts get an optional gray zone: neighbours from a real embedding provider set `possible_duplicate_of` (`possible_duplicate_kind: semantic`), and with `memory_dedup.llm_judge` on, compatible neighbours are judged duplicate/enrich/new by the routed LLM; `memory_dedup.mode` = `suggest` records verdicts without applying them. Candidates come from `storage_dedup.py` (subject-key index + inverted stem index, synced inside `upsert_node` like FTS, built on startup only when empty; rows of an older feature version are brought up to date and missing rows added by the app's background pass in time-bounded batches, at start, hourly and via `POST /api/memory/dedup/reindex`), not from a scan of every node. Stored memory is compacted by `dedup_review_service.py`: within a subject group, nodes fully covered by the fullest node are merged into it with `merge_graph_nodes(strategy="keep_best")` (no text concatenation), never pinned nodes or pairs a person marked distinct (`dedup_rejected_pairs`); dry-run by default via `POST /api/memory/compact`, applied daily from the decay loop in `memory_dedup.mode: auto`, each merge undoable. The Memory › Duplicates tab (`GET /api/memory/duplicates`, `POST /api/memory/duplicates/resolve`) reviews flags, suggestions and conflicts and lists recent decisions with undo.
- Project isolation (design and status: `PROJECT_ISOLATION_RU.md`): reads use one visibility rule (`MemoryEmbeddingEngine._passes_scope_filter` / `node_visible`, SQL copy `storage_search.scope_visibility_sql`) — a project sees its own nodes, project-less nodes and `shared`/`global` ones; a hidden id answers exactly like a missing one and is stripped from metadata, history, hits, graph and briefing output. Writes follow ownership (`owned_by(node, caller)`, owner = `project_id` or, for shared/global, `author_project_id`): when the caller has a project, nothing outside its ownership is changed — the dedup gate creates a new node with `possible_duplicate_of`, or holds an exact restatement. AI runs always carry the run's project into `memory_*`/`fs_*` tools.
- LLM-assisted consolidation (`suggest_consolidations`, `POST /api/graph/suggest-consolidations`): high-similarity pairs (default 0.45) are judged by the LLM as `merge` (duplicates — LLM picks the keeper, applied via `merge_graph_nodes`), `contradicts` (conflicting statements — CONTRADICTS edge), or `keep`. Dry-run by default; merges run before contradiction edges, and pairs touching a node merged away in the same pass are skipped.
- Temporal point-in-time search: `search_memory(..., as_of="2026-01-01")` (also `GET /api/memory/search?as_of=` and the MCP `memory_search` tool) returns only memory created on/before that moment — "what was true back then".
- Retrieval quality benchmark: `scripts/bench_memory.py` reports corpus stats (incl. an edge-quality audit: degree spread, isolated nodes, hub concentration), search latency, and relevance metrics (hit@1, hit@8, MRR, zero-result rate) against a copy of the live store plus synthetic scale tests. Default runs force offline hash embeddings; `--real-vectors` loads `./.env` and measures the production hybrid path against the persisted vectors (only bench queries hit the embedding API). `scripts/bench_gold_queries.json` holds a gold set of real user-style queries (cross-lingual, paraphrased) with expected label matches — a harder, more honest relevance signal than label self-retrieval.
- Graph-expanded context: `service.context()` (chat, council, MCP `memory_context`) calls `search_memory(..., expand_graph=True)`, which loads 1-hop neighbors of the matched nodes (`list_edges_touching`) so linked decisions/lessons join the packed context even without a lexical match; such hits are tagged with the `graph-neighbor` reason and counted in `retrieval.graph_neighbors`. Interactive search keeps expansion off for latency.
- API protection: per-start `X-ArchitectOS-Token` header plus loopback `Host`/`Origin` checks on every `/api/*` endpoint (see `docs/PRODUCTION.md`); bundle export strips OAuth tokens and `.env*` files never ship in release archives.
- E2E, fake adapter, release package, and startup/configuration tests.

## Future Options

- Native Electron/Tauri shell or signed platform installers.
- React/TypeScript migration if the static SPA outgrows dependency-free maintenance.
- Specialized ingestion templates for ADRs, issue trackers, commits, and meeting notes.
- Team sync/cloud backup after local-first behavior is stable.


See `docs/PRODUCTION.md` for production operations, readiness, backups, and security headers.
