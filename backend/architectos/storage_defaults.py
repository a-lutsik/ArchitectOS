"""Schema migrations and bundled defaults for SQLiteMemoryRepository.

Split out of ``storage`` so seed catalogs (MCP/LSP/provider commands) and
versioned migrations stay next to each other without bloating the repository
class module. ``storage`` re-imports the public names it needs at runtime.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from typing import Any

from .source_registry import TEMPLATE_SOURCE_TIMEOUTS

_LOG = logging.getLogger("architectos.storage")


def _migration_001_memory_nodes_updated_at_index(repository: Any, conn: sqlite3.Connection) -> None:
    """Index memory_nodes.updated_at for the hot list_nodes ORDER BY path.

    memory_edges gets no matching index: list_edges orders by created_at, so an
    updated_at index would never be used there.
    """
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_nodes_updated_at ON memory_nodes(updated_at)")


def _migration_002_memory_lifecycle_defaults(repository: Any, conn: sqlite3.Connection) -> None:
    """Backfill memory_lifecycle keys added after the initial schema."""
    if repository.get_setting("memory_lifecycle") is None:
        # Fresh database: seed_if_empty writes the full defaults later.
        return
    repository._upgrade_memory_lifecycle_defaults()


def _migration_003_mcp_server_defaults(repository: Any, conn: sqlite3.Connection) -> None:
    """Refresh bundled MCP server entries (remote Granola, Azure DevOps git)."""
    if repository.get_setting("mcp_servers") is None:
        # Fresh database: seed_if_empty writes the full defaults later.
        return
    repository._upgrade_mcp_server_defaults()


def _migration_004_memory_node_source_id(repository: Any, conn: sqlite3.Connection) -> None:
    """Add memory_nodes.source_id (nullable) linking nodes to a sources row."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_nodes)")}
    if "source_id" not in columns:
        conn.execute("ALTER TABLE memory_nodes ADD COLUMN source_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_nodes_source ON memory_nodes(source_id, status)")


def _migration_005_candidate_fingerprint_v2(repository: Any, conn: sqlite3.Connection) -> None:
    """Recompute stored candidate fingerprints in the deterministic format.

    Values written before this step came from ``Counter.most_common`` over a
    token *set*, so their order followed PYTHONHASHSEED and changed on every
    restart. A stored fingerprint therefore never matched a freshly computed
    one, which killed the exact-match fast path and left duplicate detection to
    the slow similarity scan. Rewriting them in place repairs existing rows.
    """
    _refresh_candidate_fingerprints(conn)


def _migration_006_candidate_fingerprint_v3(repository: Any, conn: sqlite3.Connection) -> None:
    """Re-stamp candidates written with the ASCII-only tokenizer.

    v2 fingerprints and token samples ignored every non-ASCII word, so pending
    Russian facts carried an empty or near-empty fingerprint and matched each
    other (or nothing). Databases that already ran step 5 need this second pass;
    on a fresh database step 5 already writes v3 and this is a no-op.
    """
    _refresh_candidate_fingerprints(conn)


def _migration_007_candidate_fingerprint_v4(repository: Any, conn: sqlite3.Connection) -> None:
    """Re-stamp candidates whose tokens still hold scan-template wording.

    v3 token samples of a code file without structure were four template words
    and the path, so every pending stub scored exactly the duplicate threshold
    against every other one and the duplicate refresh compared all pairs.
    """
    _refresh_candidate_fingerprints(conn)


def _migration_008_stale_duplicate_flags(repository: Any, conn: sqlite3.Connection) -> None:
    """Drop pending duplicate badges that rested on similarity of v3 tokens.

    The refresh unions every stored ``duplicate_of``, so a badge v3 tokens put
    between two different files would rebuild their cluster. Re-stamps first: a
    process still running the old module may have written v3 rows after step 7.
    """
    _refresh_candidate_fingerprints(conn)
    _clear_stale_duplicate_flags(conn)


def _migration_009_candidate_fingerprint_v5(repository: Any, conn: sqlite3.Connection) -> None:
    """Re-stamp stubs early v4 builds fingerprinted by their content hash.

    Their rows already say version 4, so no reader recomputes them, and a scan
    node (which carries no hash) never matched them exactly again. Badges those
    fingerprints produced are dropped as in step 8, as are those of v3 rows an
    old process wrote after step 8.
    """
    _refresh_candidate_fingerprints(conn)
    _clear_stale_duplicate_flags(conn)


def _migration_010_drop_template_source_timeouts(repository: Any, conn: sqlite3.Connection) -> None:
    """Remove ``config.timeouts`` that only hold the old seeded template; values a user set stay."""
    dropped = 0
    for source_id, payload in conn.execute("SELECT id, payload FROM sources").fetchall():
        try:
            data = json.loads(payload or "{}")
        except json.JSONDecodeError:
            continue
        config = data.get("config") if isinstance(data, dict) else None
        if not isinstance(config, dict) or config.get("timeouts") not in TEMPLATE_SOURCE_TIMEOUTS:
            continue
        config.pop("timeouts")
        conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json.dumps(data, sort_keys=True), source_id))
        dropped += 1
    if dropped:
        _LOG.info("migration 10: dropped template timeouts from %d source(s)", dropped)


# Candidate payloads held in memory at once by a migration pass; some carry
# 12 KB of source text, so loading the whole table cost hundreds of MB.
_MIGRATION_PAGE_ROWS = 500


def _candidate_payload_pages(conn: sqlite3.Connection, where: str = "1") -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Parsed candidate payloads, a page of rows at a time.

    Rows whose payload is not a JSON object with a metadata object are skipped,
    as the migrations always tolerated them. Pages by rowid, which an UPDATE of
    the payload does not move, so the caller may write between pages.
    """
    last_rowid = 0
    while True:
        rows = conn.execute(
            f"SELECT rowid, id, payload FROM memory_candidates WHERE rowid > ? AND ({where}) ORDER BY rowid LIMIT ?",
            (last_rowid, _MIGRATION_PAGE_ROWS),
        ).fetchall()
        if not rows:
            return
        last_rowid = int(rows[-1]["rowid"])
        page: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and isinstance(payload.get("metadata"), dict):
                page.append((str(row["id"]), payload))
        yield page


def _rewrite_candidate_payloads(conn: sqlite3.Connection, rewrite: Callable[[dict[str, Any]], bool], where: str = "1") -> int:
    """Apply ``rewrite`` (True = changed) to candidate payloads page by page; returns rows written.

    All pages are written in the caller's transaction.
    """
    written = 0
    for page in _candidate_payload_pages(conn, where):
        updates = [(json.dumps(payload, sort_keys=True), candidate_id) for candidate_id, payload in page if rewrite(payload)]
        if updates:
            # updated_at stays untouched: this repairs derived data, it is not an
            # edit to the candidate, and the review queue orders by that column.
            conn.executemany("UPDATE memory_candidates SET payload = ? WHERE id = ?", updates)
            written += len(updates)
    return written


def _refresh_candidate_fingerprints(conn: sqlite3.Connection) -> None:
    """Rewrite fingerprint + token sample of every candidate below the current version."""
    # Imported here, not at module scope: memory_ingestion imports storage,
    # which imports this module.
    from .memory_ingestion import FINGERPRINT_VERSION, candidate_fingerprint, candidate_tokens

    def restamp(payload: dict[str, Any]) -> bool:
        metadata = payload["metadata"]
        if int(metadata.get("fingerprint_version") or 0) >= FINGERPRINT_VERSION:
            return False
        label = str(payload.get("label") or "")
        text = str(payload.get("text") or "")
        metadata["fingerprint"] = candidate_fingerprint(label, text, metadata)
        metadata["tokens"] = candidate_tokens(label, text, metadata)
        metadata["fingerprint_version"] = FINGERPRINT_VERSION
        return True

    written = _rewrite_candidate_payloads(conn, restamp)
    if written:
        _LOG.info("candidate fingerprint migration rewrote %s row(s)", written)


def _clear_stale_duplicate_flags(conn: sqlite3.Connection) -> None:
    """Drop pending duplicate badges that rested on similarity of the old tokens.

    Kept: links to a candidate with the same work item id or a still equal
    fingerprint, and exact memory matches (score 1.0). Cards already decided
    keep what the reviewer saw. The confidence lowered with the badge stays:
    the value before it was never stored. The next refresh re-derives the rest.
    """
    from .memory_ingestion import CANDIDATE_DUPLICATE_KEYS, shares_work_item

    targets: dict[str, tuple[str, str]] = {}
    for page in _candidate_payload_pages(conn):
        for candidate_id, payload in page:
            metadata = payload["metadata"]
            targets[candidate_id] = (str(metadata.get("fingerprint") or ""), str(metadata.get("work_item_id") or ""))

    def clear(payload: dict[str, Any]) -> bool:
        metadata = payload["metadata"]
        if not metadata.get("duplicate"):
            return False
        duplicate_of = str(metadata.get("duplicate_of") or "")
        target = targets.get(duplicate_of)
        if target is not None and shares_work_item(metadata, {"work_item_id": target[1]}):
            return False
        if metadata.get("duplicate_kind") == "memory":
            exact = metadata.get("duplicate_score") == 1.0
        else:
            exact = not duplicate_of or (target is not None and target[0] == str(metadata.get("fingerprint") or ""))
        if exact:
            return False
        for key in CANDIDATE_DUPLICATE_KEYS:
            metadata.pop(key, None)
        metadata["duplicate"] = False
        return True

    cleared = _rewrite_candidate_payloads(conn, clear, "status = 'candidate'")
    _LOG.info("candidate duplicate migration cleared %s stale similarity badge(s)", cleared)


# Ordered (version, fn) steps; _migrate applies every step above the database's
# PRAGMA user_version. Keep ids monotonically increasing and every step idempotent.
# ``repository`` is the composed ``SQLiteMemoryRepository`` (via StorageMigrateMixin).
MIGRATIONS: list[tuple[int, Callable[[Any, sqlite3.Connection], None]]] = [
    (1, _migration_001_memory_nodes_updated_at_index),
    (2, _migration_002_memory_lifecycle_defaults),
    (3, _migration_003_mcp_server_defaults),
    (4, _migration_004_memory_node_source_id),
    (5, _migration_005_candidate_fingerprint_v2),
    (6, _migration_006_candidate_fingerprint_v3),
    (7, _migration_007_candidate_fingerprint_v4),
    (8, _migration_008_stale_duplicate_flags),
    (9, _migration_009_candidate_fingerprint_v5),
    (10, _migration_010_drop_template_source_timeouts),
]


def _default_mcp_servers() -> list[dict[str, Any]]:
    return [
        {"id": "filesystem", "label": "Filesystem", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."], "enabled": True, "approval_required": True, "status": "configured", "transport": "stdio", "env": {}, "notes": "Read/write files within the active project folder via MCP. Agent tools: fs_read / fs_list / fs_search / fs_write (writes need approval)."},
        {"id": "github", "label": "GitHub", "command": ["npx", "-y", "@modelcontextprotocol/server-github"], "enabled": False, "approval_required": True, "status": "planned", "transport": "stdio", "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": ""}, "notes": "Issues, PRs, and repository access. Requires GITHUB_PERSONAL_ACCESS_TOKEN."},
        _gitlab_mcp_server(),
        _azure_devops_mcp_server(),
        _azure_devops_git_mcp_server(),
        {"id": "jira", "label": "Jira", "command": ["npx", "-y", "mcp-jira"], "enabled": False, "approval_required": True, "status": "planned", "transport": "stdio", "env": {}, "notes": "Jira issues and boards."},
        {"id": "slack", "label": "Slack", "command": ["npx", "-y", "@modelcontextprotocol/server-slack"], "enabled": False, "approval_required": True, "status": "planned", "transport": "stdio", "env": {}, "notes": "Slack channels and messages."},
        {"id": "confluence", "label": "Confluence", "command": ["npx", "-y", "mcp-confluence"], "enabled": False, "approval_required": True, "status": "planned", "transport": "stdio", "env": {}, "notes": "Confluence pages and spaces."},
        _granola_remote_mcp_server(),
    ]


def _azure_devops_mcp_server(org: str = "$ADO_ORG", project: str = "") -> dict[str, Any]:
    env: dict[str, str] = {}
    if project:
        env["ado_mcp_project"] = project
    return {
        "id": "azure-devops",
        "label": "Azure DevOps",
        "command": ["npx", "-y", "@azure-devops/mcp", org, "--authentication", "envvar"],
        "enabled": False,
        "approval_required": True,
        "status": "planned",
        "transport": "stdio",
        "url": "",
        "headers": {},
        "env": env,
        "notes": "Work items, wiki, repos, and pipelines via @azure-devops/mcp. Set ADO_ORG and ADO_MCP_AUTH_TOKEN (PAT) in .env. AutoScan: Azure Boards / Wiki / Git.",
    }


def _azure_devops_git_mcp_server(org: str = "$ADO_ORG", project: str = "") -> dict[str, Any]:
    env: dict[str, str] = {}
    if project:
        env["ado_mcp_project"] = project
    return {
        "id": "azure-devops-git",
        "label": "Azure DevOps Git",
        "command": ["npx", "-y", "@azure-devops/mcp", org, "--authentication", "envvar", "-d", "core", "repositories"],
        "enabled": False,
        "approval_required": True,
        "status": "planned",
        "transport": "stdio",
        "url": "",
        "headers": {},
        "env": env,
        "notes": "Repos and pull requests only (domains: core, repositories). Set ADO_ORG and ADO_MCP_AUTH_TOKEN in .env. AutoScan: Azure Git.",
    }


def _gitlab_mcp_server() -> dict[str, Any]:
    return {
        "id": "gitlab",
        "label": "GitLab",
        "command": ["npx", "-y", "@modelcontextprotocol/server-gitlab"],
        "enabled": False,
        "approval_required": True,
        "status": "planned",
        "transport": "stdio",
        "env": {"GITLAB_PERSONAL_ACCESS_TOKEN": "", "GITLAB_API_URL": "https://gitlab.com/api/v4"},
        "notes": "GitLab issues, merge requests, and wiki via MCP. Set GITLAB_PERSONAL_ACCESS_TOKEN.",
    }


def _granola_remote_mcp_server() -> dict[str, Any]:
    return {
        "id": "granola",
        "label": "Granola",
        "command": [],
        "url": "https://mcp.granola.ai/mcp",
        "enabled": False,
        "approval_required": True,
        "status": "planned",
        "transport": "http",
        "headers": {},
        "env": {},
        "notes": "Official remote Granola MCP. Enable after completing Granola authorization.",
    }


def _default_code_intel_servers() -> list[dict[str, Any]]:
    return [
        {"id": "python", "label": "Python", "language_id": "python", "extensions": [".py"], "command": ["pyright-langserver", "--stdio"], "enabled": True, "status": "planned", "notes": "Requires pyright (npm).", "install_command": "npm install -g pyright"},
        {"id": "typescript", "label": "TypeScript", "language_id": "typescript", "extensions": [".ts", ".tsx", ".js", ".jsx"], "command": ["typescript-language-server", "--stdio"], "enabled": True, "status": "planned", "notes": "Requires typescript-language-server (npm).", "install_command": "npm install -g typescript-language-server typescript"},
        {"id": "go", "label": "Go", "language_id": "go", "extensions": [".go"], "command": ["gopls"], "enabled": True, "status": "planned", "notes": "Requires gopls on PATH.", "install_command": "go install golang.org/x/tools/gopls@latest"},
        {"id": "rust", "label": "Rust", "language_id": "rust", "extensions": [".rs"], "command": ["rust-analyzer"], "enabled": True, "status": "planned", "notes": "Requires rust-analyzer via rustup.", "install_command": "rustup component add rust-analyzer"},
        {"id": "java", "label": "Java", "language_id": "java", "extensions": [".java"], "command": ["jdtls"], "enabled": True, "status": "planned", "notes": "Requires Eclipse JDT language server (jdtls).", "install_command": ""},
    ]


def _default_provider_command(provider_id: str) -> list[str]:
    if provider_id == "codex-cli":
        return ["codex", "exec", "--skip-git-repo-check", "-"]
    if provider_id == "claude-code":
        return ["claude", "--print"]
    if provider_id == "gemini-cli":
        return ["agy", "-p"]
    return []
