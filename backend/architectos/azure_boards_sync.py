"""Azure Boards work-item import and memory upserts.

Payload parsing helpers live in ``azure_boards_parse``; this module keeps
ingest/upsert/chunk sync and inherits ``AzureBoardsParseMixin``.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any

from .azure_boards_parse import AzureBoardsParseMixin
from .chunking import (
    work_item_comment_chunks,
    work_item_description_chunks,
    work_item_main_parts,
)
from .constants import (
    ADO_BOARD_MEMORY_TYPES,
    ADO_BOARD_WORK_ITEM_TYPES,
    ADO_FETCH_WORKERS,
    ADO_ITEM_TIMEOUT,
)
from .mcp import MCPError
from .models import stable_id, utc_now
from .tool_gateway import call_ado_tool

_LOG = logging.getLogger("architectos.service")

# Azure DevOps rejects WIQL matching more than 20,000 items (VS402337), even with ``top``.
_WIQL_SIZE_LIMIT_RE = re.compile(r"VS402337|exceeds the size limit", re.I)
_WIQL_SIZE_LIMIT_VALUE_RE = re.compile(r"size limit of (\d+)", re.I)
_WIQL_SIZE_LIMIT_REASON_RE = re.compile(r"VS402337[^\n<]*")
_ADO_WIQL_SIZE_LIMIT = 20_000
_ADO_MAX_WORK_ITEM_ID = 2**31 - 1
# get_batch serves up to 200 ids per call and, unlike ``get``, returns only the requested fields.
_ADO_BATCH_SIZE = 200
# Errors that mean the server has no ``get_batch`` (an older @azure-devops/mcp), not a transient failure.
_ADO_BATCH_UNSUPPORTED_RE = re.compile(
    r"invalid enum value[^\n]*'get_batch'|(?:unknown|unsupported) action\W+get_batch"
    r"|wit_get_work_items_batch_by_ids\W+(?:is\s+)?(?:not found|unknown|does not exist)",
    re.I,
)
# list_comments is one call per item (~1.5-4 s on the live server): cap it per incremental run.
_ADO_COMMENT_ITEMS_PER_RUN = 100
_ADO_BATCH_FIELDS = (
    "System.Id",
    "System.WorkItemType",
    "System.Title",
    "System.State",
    "System.AssignedTo",
    "System.IterationPath",
    "System.AreaPath",
    "System.Tags",
    "System.Description",
    "Microsoft.VSTS.TCM.ReproSteps",
    "System.History",
    "Microsoft.VSTS.Common.AcceptanceCriteria",
    "System.Parent",
    "System.CommentCount",
)
# Link queries carry no ``attributes.name``; these are the names ``expand=relations`` reports.
_ADO_LINK_NAMES = {
    "System.LinkTypes.Hierarchy-Reverse": "Parent",
    "System.LinkTypes.Hierarchy-Forward": "Child",
    "System.LinkTypes.Related": "Related",
    "System.LinkTypes.Dependency-Forward": "Successor",
    "System.LinkTypes.Dependency-Reverse": "Predecessor",
    "System.LinkTypes.Duplicate-Forward": "Duplicate",
    "System.LinkTypes.Duplicate-Reverse": "Duplicate Of",
    "Microsoft.VSTS.Common.TestedBy-Forward": "Tested By",
    "Microsoft.VSTS.Common.TestedBy-Reverse": "Tests",
    "Microsoft.VSTS.Common.Affects-Forward": "Affects",
    "Microsoft.VSTS.Common.Affects-Reverse": "Affected By",
}


class AzureBoardsSyncMixin(AzureBoardsParseMixin):
    """Azure Boards work-item ingest, chunking, and memory upserts."""

    def _import_azure_boards_to_memory(self, project_id: str, limit: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        imported: list[dict[str, Any]] = []
        updated = 0
        skipped_unchanged = 0
        nodes: list[Any] = []
        chunk_nodes = 0

        def publish() -> dict[str, Any]:
            # The memory path always publishes the dict contract, so a source-timeout salvage stays a dict.
            result = {
                "imported": list(imported),
                "updated": updated,
                "count": len(imported),
                "chunk_nodes": chunk_nodes,
                "skipped_unchanged": skipped_unchanged,
            }
            self._set_ingest_partial(payload, result)
            return result

        publish()
        # Per-item linking and lookups re-read every node and edge (O(n²) on large boards); share one snapshot per run.
        snapshot = list(self.repository.list_nodes())
        link_context: dict[str, Any] = {
            "nodes_snapshot": snapshot,
            "hub_cache": {},
            "existing_edge_ids": self.repository.list_edge_ids(),
            "project_root_cache": {},
        }
        write_index = self._azure_boards_write_index(project_id, snapshot)
        known_revs = {
            work_item_id: str(dict(node.metadata or {}).get("work_item_rev") or "")
            for work_item_id, node in write_index["main"].items()
            if dict(node.metadata or {}).get("work_item_rev")
        }
        stopped = False
        for batch, skipped in self._azure_boards_candidate_batches(project_id, limit, payload, known_revs=known_revs):
            skipped_unchanged += skipped
            for item in batch:
                if self._ingest_deadline_remaining(payload) == 0.0:
                    # Unwritten items carry no stored revision, so the next run picks them up again.
                    self._log_ingest(
                        f"Azure Boards source deadline reached while writing; {len(imported)} item(s) written this run.",
                        level="warn",
                        source="azure-boards",
                        current="azure-boards",
                    )
                    stopped = True
                    break
                node, was_update = self._upsert_azure_boards_memory_node(project_id, item, link_context, write_index)
                if was_update:
                    updated += 1
                chunk_nodes += self._sync_azure_boards_work_item_chunks(node, item, project_id, write_index)
                nodes.append((node, item))
                imported.append(node.to_dict())
            publish()
            if stopped:
                break

        # Main work-item nodes (chunk_role "main" or legacy empty) of this project, incl. those written now.
        by_work_item: dict[str, Any] = write_index["main"]
        written = {str(dict(item.get("metadata") or {}).get("work_item_id") or "") for _node, item in nodes}
        for node, item in nodes:
            self._link_azure_boards_relations(node, item, by_work_item)
        # Items skipped as unchanged were linked when written; links to targets written only now are new.
        late_links = 0
        for work_item_id, node in by_work_item.items() if written else ():
            relations = list(dict(node.metadata or {}).get("relations") or [])
            if work_item_id in written or not any(str(rel.get("work_item_id") or "") in written for rel in relations if isinstance(rel, dict)):
                continue
            self._link_azure_boards_relations(node, {"project_id": project_id, "metadata": {"relations": relations}}, by_work_item)
            late_links += 1
        if late_links:
            _LOG.info("Azure Boards linked %d earlier work item(s) to items written in this run (project=%s)", late_links, project_id)
        _LOG.info(
            "Azure Boards memory import done: project=%s written=%d updated=%d skipped_unchanged=%d chunk_nodes=%d",
            project_id, len(imported), updated, skipped_unchanged, chunk_nodes,
        )
        return publish()

    def _azure_boards_write_index(self, project_id: str, nodes: list[Any]) -> dict[str, Any]:
        """Index a node snapshot once so per-item upserts skip their full-table scans.

        Mirrors ``_find_memory_node_by_work_item_id``, ``_find_memory_node_by_chunk_key`` (first match
        wins) and the stale-chunk scan of ``_sync_azure_boards_work_item_chunks``.
        """
        main: dict[str, Any] = {}
        chunk_keys: dict[tuple[str, str], Any] = {}
        chunks_by_parent: dict[str, dict[str, Any]] = {}
        for node in nodes:
            if node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            role = str(meta.get("chunk_role") or "")
            work_item_id = str(meta.get("work_item_id") or "").strip()
            if node.status == "active" and work_item_id and role not in {"comment", "description"}:
                main.setdefault(work_item_id, node)
            chunk_key = str(meta.get("chunk_key") or "")
            if chunk_key:
                chunk_keys.setdefault((str(meta.get("parent_work_item_id") or meta.get("work_item_id") or ""), chunk_key), node)
            parent = str(meta.get("parent_work_item_id") or "")
            if node.status == "active" and parent and role in {"comment", "description"}:
                chunks_by_parent.setdefault(parent, {})[node.id] = node
        return {"main": main, "chunk_keys": chunk_keys, "chunks_by_parent": chunks_by_parent}

    def _upsert_azure_boards_memory_node(
        self,
        project_id: str,
        item: dict[str, Any],
        link_context: dict[str, Any] | None = None,
        write_index: dict[str, Any] | None = None,
    ) -> tuple[Any, bool]:
        metadata = self._azure_boards_memory_metadata(item)
        work_item_id = str(metadata.get("work_item_id") or "").strip()
        if write_index is None:
            existing = self._find_memory_node_by_work_item_id(project_id, work_item_id) if work_item_id else None
        else:
            existing = write_index["main"].get(work_item_id) if work_item_id else None
        if existing:
            existing.type = str(item.get("type") or existing.type)
            existing.label = str(item.get("label") or existing.label)
            existing.text = str(item.get("text") or existing.text)
            existing.confidence = float(item.get("confidence") or existing.confidence or 0.8)
            merged = dict(existing.metadata or {})
            merged.update(metadata)
            existing.metadata = merged
            existing.updated_at = utc_now()
            node = self.repository.upsert_node(existing)
            node = self.memory_lifecycle.initialize_node(node, "azure_boards_refresh")
            self.graph_auto_linker.link_node(node, project_id, **(link_context or {}))
            return node, True
        node = self.repository.add_node(
            str(item.get("type") or "Artifact"),
            str(item.get("label") or f"ADO work item {work_item_id}"),
            str(item.get("scope") or "project"),
            str(item.get("text") or ""),
            self._memory_project_id_for_scope(str(item.get("scope") or "project"), project_id),
            None,
            float(item.get("confidence") or 0.8),
            metadata,
        )
        node = self.memory_lifecycle.initialize_node(node, "azure_boards")
        if link_context:
            link_context["nodes_snapshot"].append(node)
        if write_index is not None and work_item_id:
            write_index["main"].setdefault(work_item_id, node)
        self.graph_auto_linker.link_node(node, project_id, **(link_context or {}))
        return node, False

    def _azure_boards_memory_metadata(self, item: dict[str, Any]) -> dict[str, Any]:
        meta = dict(item.get("metadata") or {})
        payload = {
            "source": "azure_boards",
            "source_type": "azure-boards",
            "source_ref": item.get("source_ref") or meta.get("work_item_id"),
        }
        for key in (
            "work_item_id",
            "work_item_type",
            "work_item_state",
            "work_item_url",
            "assigned_to",
            "iteration_path",
            "area_path",
            "tags",
            "relations",
            "comments",
            "parent_id",
            "ado_project",
            "template",
            "chunk_role",
            "description_full",
            "comment_chunk_count",
            "description_chunk_count",
            "work_item_rev",
        ):
            if meta.get(key) not in (None, "", [], {}):
                payload[key] = meta[key]
        return payload

    def _find_memory_node_by_work_item_id(self, project_id: str, work_item_id: str):
        for node in self.repository.list_nodes():
            if node.status != "active":
                continue
            if node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            if str(meta.get("chunk_role") or "") in {"comment", "description"}:
                continue
            if str(meta.get("work_item_id") or "").strip() == work_item_id:
                return node
        return None

    def _ingest_azure_boards_candidates(self, project_id: str, limit: int, payload: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        payload = payload or {}
        candidates: list[dict[str, Any]] = []

        def publish(in_flight: list[dict[str, Any]]) -> None:
            # Publish mid-flight so a source timeout can salvage downloads.
            self._set_ingest_partial(payload, candidates + in_flight)

        for batch, _skipped in self._azure_boards_candidate_batches(project_id, limit, payload, progress=publish):
            candidates.extend(batch)
            publish([])
        if candidates and self._ingest_deadline_remaining(payload) == 0.0:
            self._log_ingest(
                f"Azure Boards returning {len(candidates)} candidate(s) collected before source timeout.",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
        return candidates

    def _azure_boards_candidate_batches(
        self,
        project_id: str,
        limit: int,
        payload: dict[str, Any] | None = None,
        *,
        known_revs: dict[str, str] | None = None,
        progress: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> Iterator[tuple[list[dict[str, Any]], int]]:
        """Yield ``(candidates, skipped_unchanged)`` per batch of up to ``_ADO_BATCH_SIZE`` ids, newest first.

        Details come from one ``get_batch`` call and one WIQL link query per batch; comments are
        fetched only for changed items that have any. A batch the server cannot serve falls back to
        the per-item path. Items whose stored revision matches (``known_revs``) are skipped without
        counting toward ``limit``, so repeated runs move on to older work items. In that incremental
        mode at most ``comment_items`` commented items are fetched per run; the rest wait for the next run.
        """
        payload = payload or {}
        if "_ingest_source_deadline" not in payload:
            payload = self._with_ingest_timeouts("azure-boards", payload)
        server = self.mcp_manager.get_server("azure-devops")
        if not server or not server.enabled:
            raise ValueError("Enable Azure DevOps MCP server before ingesting Boards work items.")
        ado_project = self._azure_boards_project(payload)
        item_timeout = self._ingest_item_timeout(payload, ADO_ITEM_TIMEOUT)
        self._log_ingest("Collecting work item IDs from Azure Boards...", source="azure-boards", current="azure-boards")
        ids = self._azure_boards_collect_ids(ado_project, limit, payload)
        if self._ingest_deadline_expired(payload, "azure-boards"):
            return
        if not ids:
            self._log_ingest("No work items found in Azure Boards.", source="azure-boards", current="azure-boards")
            return
        # Stop fetching early enough that the caller can still write what was fetched.
        reserve = min(30.0, float(payload.get("_ingest_source_timeout") or 0.0) * 0.1)
        self._log_ingest(
            f"Found {len(ids)} work item(s). Fetching details in batches of {_ADO_BATCH_SIZE} for up to {limit} changed items "
            f"(item_timeout={item_timeout:g}s)...",
            source="azure-boards",
            current="azure-boards",
        )
        emitted = 0
        skipped_total = 0
        comment_budget = int(payload.get("comment_items") or _ADO_COMMENT_ITEMS_PER_RUN) if known_revs is not None else None
        deferred_total = 0
        batch_served = False
        started = time.monotonic()
        for start in range(0, len(ids), _ADO_BATCH_SIZE):
            remaining = self._ingest_deadline_remaining(payload)
            if emitted >= limit or (remaining is not None and remaining <= reserve):
                break
            chunk = ids[start:start + _ADO_BATCH_SIZE]
            batch_started = time.monotonic()
            batch: list[dict[str, Any]] = []
            skipped = 0
            deferred = 0
            try:
                work_items = self._azure_boards_fetch_batch(ado_project, chunk, payload, item_timeout)
                batch_served = batch_served or work_items is not None
                changed = [
                    work_item for work_item in work_items or []
                    if not known_revs or known_revs.get(str(work_item.get("id") or "")) != str(work_item.get("rev") or "")
                ]
                # Links are only needed for items that will be rebuilt; an unchanged batch needs no query.
                changed_ids = [int(work_item["id"]) for work_item in changed]
                relations = self._azure_boards_batch_relations(ado_project, changed_ids, payload, item_timeout) if changed_ids else {}
            except MCPError as exc:
                if batch_served:
                    # The server does serve batches, so this is transient. These items have no stored
                    # revision, so the next run fetches them again instead of 200 slow per-item calls now.
                    message = f"Azure Boards: batch of {len(chunk)} work item(s) failed twice ({exc}); left for the next run."
                    self._log_ingest(message, level="warn", source="azure-boards", current="azure-boards")
                    _LOG.warning("%s (project=%s ids=%d..%d)", message, ado_project, chunk[0], chunk[-1])
                    yield batch, 0
                    continue
                self._log_ingest(
                    f"Batch fetch failed before any batch succeeded ({exc}); fetching work items one by one.",
                    level="warn",
                    source="azure-boards",
                    current="azure-boards",
                )
                work_items = None
            if work_items is None:
                fetched = self._azure_boards_fetch_items_one_by_one(
                    project_id, ado_project, chunk[: limit - emitted], payload, item_timeout, progress,
                )
                for candidate in fetched:
                    work_item_id = str(dict(candidate.get("metadata") or {}).get("work_item_id") or "")
                    if known_revs and known_revs.get(work_item_id) == str(dict(candidate.get("metadata") or {}).get("work_item_rev") or ""):
                        skipped += 1
                    elif emitted + len(batch) < limit:
                        batch.append(candidate)
            else:
                skipped = len(work_items) - len(changed)
                for work_item in changed:
                    work_item_id = str(work_item.get("id") or "")
                    remaining = self._ingest_deadline_remaining(payload)
                    if emitted + len(batch) >= limit or (remaining is not None and remaining <= reserve):
                        break
                    fields = dict(work_item.get("fields") or {})
                    comment_count = fields.get("System.CommentCount")
                    if comment_budget is not None and (comment_count is None or int(comment_count) > 0):
                        if comment_budget <= 0:
                            # No stored revision yet, so the next run picks it up with a fresh comment budget.
                            deferred += 1
                            continue
                        comment_budget -= 1
                    work_item["relations"] = relations.get(int(work_item_id or 0), [])
                    comments = self._azure_boards_work_item_comments(ado_project, int(work_item_id), comment_count, item_timeout, payload)
                    candidate = self._build_azure_boards_candidate(project_id, ado_project, work_item, comments)
                    if candidate:
                        batch.append(candidate)
                        if progress:
                            progress(batch)
            emitted += len(batch)
            skipped_total += skipped
            deferred_total += deferred
            message = (
                f"Azure Boards: batch {start // _ADO_BATCH_SIZE + 1} ids {chunk[0]}..{chunk[-1]}: {len(batch)} item(s), "
                f"{skipped} unchanged skipped, {deferred} deferred (comment budget), total {emitted} "
                f"in {time.monotonic() - batch_started:.1f}s"
            )
            self._log_ingest(message, source="azure-boards", current="azure-boards")
            _LOG.info("%s (project=%s)", message, ado_project)
            yield batch, skipped
        if emitted < limit and self._ingest_deadline_remaining(payload) is not None and (self._ingest_deadline_remaining(payload) or 0.0) <= reserve:
            message = f"Azure Boards: source budget reached after {emitted} item(s); remaining work items continue on the next run."
            self._log_ingest(message, level="warn", source="azure-boards", current="azure-boards")
            extra = payload.get("_ingest_warnings")
            if isinstance(extra, list):
                extra.append(message)
        if deferred_total:
            self._log_ingest(
                f"Azure Boards: {deferred_total} commented item(s) deferred to the next run (comment budget per run reached).",
                source="azure-boards",
                current="azure-boards",
            )
        _LOG.info(
            "Azure Boards details done: project=%s ids=%d emitted=%d skipped_unchanged=%d deferred=%d in %.1fs",
            ado_project, len(ids), emitted, skipped_total, deferred_total, time.monotonic() - started,
        )

    def _azure_boards_batch_call(self, op: str, args: dict[str, Any], payload: dict[str, Any], item_timeout: float) -> dict[str, Any]:
        """One batch-level Azure DevOps call; a transient failure is retried once before it is raised."""
        for attempt in (1, 2):
            try:
                return call_ado_tool(
                    self.mcp_manager,
                    op,
                    args,
                    timeout=self._ingest_call_timeout(payload, max(item_timeout, 60.0)),
                    deadline=payload.get("_ingest_source_deadline"),
                )
            except MCPError as exc:
                if attempt == 2 or _ADO_BATCH_UNSUPPORTED_RE.search(str(exc)) or self._ingest_deadline_remaining(payload) == 0.0:
                    raise
                _LOG.warning("Azure Boards %s failed, retrying once: %s", op, exc)
                if "timed out" in str(exc).lower():
                    # A timed-out stdio MCP stays wedged; start a fresh session for the retry.
                    self.mcp_manager.close_session("azure-devops")
        raise MCPError(f"Azure DevOps {op} failed.")

    def _azure_boards_fetch_batch(
        self, ado_project: str, ids: list[int], payload: dict[str, Any], item_timeout: float,
    ) -> list[dict[str, Any]] | None:
        """Work items for ``ids`` in request order via ``get_batch``.

        Returns None when the server has no ``get_batch`` (per-item fallback); raises MCPError when the
        call keeps failing, so the caller leaves the batch for the next run.
        """
        try:
            result = self._azure_boards_batch_call(
                "get_batch", {"ids": ids, "project": ado_project, "fields": list(_ADO_BATCH_FIELDS)}, payload, item_timeout,
            )
        except MCPError as exc:
            if not _ADO_BATCH_UNSUPPORTED_RE.search(str(exc)):
                raise
            self._log_ingest(
                f"This Azure DevOps MCP server has no get_batch ({exc}); fetching work items one by one.",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
            return None
        entries = self._azure_boards_payloads(result.get("result") or result)
        if not any(entry is None or isinstance(entry, list) for entry in entries):
            self._log_ingest(
                f"Unexpected get_batch response for {len(ids)} work item(s); fetching them one by one.",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
            return None
        by_id: dict[int, dict[str, Any]] = {}
        for entry in entries:
            for work_item in entry if isinstance(entry, list) else []:
                if isinstance(work_item, dict) and int(work_item.get("id") or 0) > 0:
                    by_id[int(work_item["id"])] = work_item
        if len(by_id) == len(set(ids)):
            return [by_id[value] for value in ids]
        # The server answers null for the whole batch when any id is unavailable (deleted, moved,
        # no access): bisect to isolate it instead of fetching the whole batch one item at a time.
        if len(ids) == 1:
            self._log_ingest(
                f"Work item #{ids[0]} is unavailable to get_batch (deleted, moved or no access); skipped.",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
            return []
        _LOG.debug("Azure Boards get_batch returned %d of %d ids; bisecting %d..%d", len(by_id), len(ids), ids[0], ids[-1])
        middle = len(ids) // 2
        head = self._azure_boards_fetch_batch(ado_project, ids[:middle], payload, item_timeout)
        tail = self._azure_boards_fetch_batch(ado_project, ids[middle:], payload, item_timeout) if head is not None else None
        return None if head is None or tail is None else head + tail

    def _azure_boards_batch_relations(
        self, ado_project: str, ids: list[int], payload: dict[str, Any], item_timeout: float,
    ) -> dict[int, list[dict[str, Any]]]:
        """Work-item links of ``ids`` from one WIQL link query, shaped like ``expand=relations``."""
        id_list = ", ".join(str(value) for value in ids)
        result = self._azure_boards_batch_call(
            "wiql",
            {
                "wiql": f"SELECT [System.Id] FROM WorkItemLinks WHERE ([Source].[System.Id] IN ({id_list})) MODE (MustContain)",
                "project": ado_project,
                # The MCP default top=50 silently truncates links.
                "top": _ADO_WIQL_SIZE_LIMIT,
            },
            payload,
            item_timeout,
        )
        relations: dict[int, list[dict[str, Any]]] = {}
        for entry in self._azure_boards_payloads(result.get("result") or result):
            links = entry.get("workItemRelations") if isinstance(entry, dict) else None
            for link in links if isinstance(links, list) else []:
                rel = str(link.get("rel") or "") if isinstance(link, dict) else ""
                source = dict(link.get("source") or {}) if rel else {}
                target = dict(link.get("target") or {}) if rel else {}
                if not source.get("id") or not target.get("url"):
                    continue
                relations.setdefault(int(source["id"]), []).append({
                    "rel": rel,
                    "url": str(target["url"]),
                    "attributes": {"name": _ADO_LINK_NAMES.get(rel, "")},
                })
            if isinstance(links, list):
                break
        return relations

    def _azure_boards_fetch_items_one_by_one(
        self,
        project_id: str,
        ado_project: str,
        items_to_fetch: list[int],
        payload: dict[str, Any],
        item_timeout: float,
        progress: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> list[dict[str, Any]]:
        total_items = len(items_to_fetch)
        # stdio MCP cannot usefully multiplex; keep workers at 1 unless explicitly raised.
        workers = min(ADO_FETCH_WORKERS, total_items) or 1
        self._log_ingest(
            f"Fetching details for {total_items} item(s) one by one ({workers} at a time, item_timeout={item_timeout:g}s)...",
            source="azure-boards",
            current="azure-boards",
        )

        results: list[dict[str, Any] | None] = [None] * total_items
        mcp_lock = threading.Lock()

        def fetch_one(idx: int, work_item_id: int) -> str:
            # Serialize MCP calls: parallel requests into one stdio process stall each other.
            with mcp_lock:
                if self._ingest_deadline_expired(payload, "azure-boards"):
                    return f"timeout:{work_item_id}"
                self._log_ingest(
                    f"[{idx + 1}/{total_items}] Fetching work item #{work_item_id}...",
                    source="azure-boards",
                    current="azure-boards",
                )
                try:
                    candidate = self._azure_boards_work_item_candidate(
                        project_id,
                        ado_project,
                        work_item_id,
                        item_timeout=item_timeout,
                        payload=payload,
                    )
                    results[idx] = candidate
                    if candidate:
                        rels = len(list((candidate.get("metadata") or {}).get("relations") or []))
                        if progress:
                            progress([c for c in results if c is not None])
                        return f"ok:{work_item_id}:{rels}"
                    return f"skip:{work_item_id}"
                except Exception as exc:  # noqa: BLE001 - one bad item must not stop the run
                    self._log_ingest(
                        f"Failed to fetch work item #{work_item_id}: {exc}",
                        level="warn",
                        source="azure-boards",
                        current="azure-boards",
                    )
                    return f"error:{work_item_id}"

        completed = 0
        # Avoid ``with ThreadPoolExecutor``: on timeout/abandon its ``__exit__`` would
        # ``shutdown(wait=True)`` and block on wedged MCP workers past the source budget.
        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {
                executor.submit(fetch_one, idx, work_item_id): work_item_id
                for idx, work_item_id in enumerate(items_to_fetch)
            }
            pending = set(futures)
            while pending:
                remaining = self._ingest_deadline_remaining(payload)
                if remaining is not None and remaining <= 0:
                    message = f"Azure Boards source timeout — cancelling {len(pending)} remaining item(s)."
                    self._log_ingest(message, level="warn", source="azure-boards", current="azure-boards")
                    extra = payload.get("_ingest_warnings")
                    if isinstance(extra, list):
                        extra.append(message)
                    for future in pending:
                        future.cancel()
                    self._abort_ingest_source("azure-boards")
                    break
                wait_for = item_timeout + 5.0
                if remaining is not None:
                    wait_for = max(0.1, min(wait_for, remaining))
                try:
                    for future in as_completed(pending, timeout=wait_for):
                        pending.discard(future)
                        completed += 1
                        work_item_id: int | None = futures[future]
                        status = "done"
                        try:
                            status = future.result(timeout=0) or "done"
                        except Exception:
                            status = "error"
                        if status.startswith("ok:"):
                            parts = status.split(":")
                            rels = parts[2] if len(parts) > 2 else "?"
                            self._log_ingest(
                                f"[{completed}/{total_items}] Fetched work item #{work_item_id} ({rels} relations).",
                                source="azure-boards",
                                current="azure-boards",
                            )
                        elif status.startswith("skip:"):
                            self._log_ingest(
                                f"[{completed}/{total_items}] Skipped work item #{work_item_id}.",
                                source="azure-boards",
                                current="azure-boards",
                            )
                        elif status.startswith("timeout:"):
                            self._log_ingest(
                                f"[{completed}/{total_items}] Timed out work item #{work_item_id}.",
                                level="warn",
                                source="azure-boards",
                                current="azure-boards",
                            )
                        else:
                            self._log_ingest(
                                f"[{completed}/{total_items}] Failed work item #{work_item_id}.",
                                level="warn",
                                source="azure-boards",
                                current="azure-boards",
                            )
                        break
                except FuturesTimeoutError:
                    # No future finished within the wait window — likely a wedged MCP item.
                    self._log_ingest(
                        f"Azure Boards item wait exceeded {wait_for:g}s — restarting MCP and continuing.",
                        level="warn",
                        source="azure-boards",
                        current="azure-boards",
                    )
                    extra = payload.get("_ingest_warnings")
                    if isinstance(extra, list):
                        extra.append(f"azure-boards item wait exceeded {wait_for:g}s")
                    self._abort_ingest_source("azure-boards")
                    # Drop one stuck future if possible so the loop can progress.
                    stuck = next(iter(pending), None)
                    if stuck is not None:
                        pending.discard(stuck)
                        stuck.cancel()
                        completed += 1
                        work_item_id = futures.get(stuck)
                        if work_item_id:
                            self._log_ingest(
                                f"[{completed}/{total_items}] Abandoned work item #{work_item_id} after timeout.",
                                level="warn",
                                source="azure-boards",
                                current="azure-boards",
                            )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        return [c for c in results if c is not None]

    def _azure_boards_collect_ids(self, ado_project: str, limit: int, payload: dict[str, Any]) -> list[int]:
        requested = payload.get("work_item_ids") or payload.get("ids")
        if isinstance(requested, list) and requested:
            ids: list[int] = []
            for item in requested:
                try:
                    value = int(item)
                except (TypeError, ValueError):
                    continue
                if value > 0 and value not in ids:
                    ids.append(value)
            return ids[: max(limit * 2, limit)]

        collected: list[int] = []
        seen: set[int] = set()
        item_timeout = self._ingest_item_timeout(payload, ADO_ITEM_TIMEOUT)

        def add_ids(values: list[int]) -> None:
            for value in values:
                if value > 0 and value not in seen:
                    seen.add(value)
                    collected.append(value)

        # Boards ingest covers the whole project by default; "assigned to me" is an explicit opt-in.
        mine_only = bool(payload.get("mine_only") or payload.get("assigned_to_me"))
        raw_all_items = payload.get("all_items")
        all_items = (True if raw_all_items is None else bool(raw_all_items)) and not mine_only
        types = self._normalize_azure_boards_work_item_types(payload.get("work_item_types"))
        if not types:
            self._log_ingest("No Azure Boards work item types selected.", level="warn", source="azure-boards", current="azure-boards")
            return []
        if self._ingest_deadline_expired(payload, "azure-boards"):
            return []
        deadline = payload.get("_ingest_source_deadline")
        call_timeout = self._ingest_call_timeout(payload, item_timeout)
        if all_items:
            add_ids(self._azure_boards_ids_from_wiql(
                ado_project, max(limit * 2, 50), types, timeout=call_timeout, deadline=deadline,
            ))
        else:
            add_ids(self._azure_boards_ids_from_my_work(
                ado_project, max(limit * 2, 20), timeout=call_timeout, deadline=deadline,
            ))

        if len(collected) < limit and not self._ingest_deadline_expired(payload, "azure-boards"):
            search_text = str(payload.get("search_text") or payload.get("query") or "a OR e OR i OR o OR u").strip() or "a OR e"
            add_ids(self._azure_boards_ids_from_search(
                ado_project,
                search_text,
                types,
                max(limit * 2, 20),
                timeout=self._ingest_call_timeout(payload, item_timeout),
                deadline=deadline,
            ))
        return collected

    def _normalize_azure_boards_work_item_types(self, raw: Any) -> list[str]:
        if raw in (None, "", "all", "*"):
            return list(ADO_BOARD_WORK_ITEM_TYPES)
        values = raw if isinstance(raw, list) else [raw]
        known = {item.lower(): item for item in ADO_BOARD_WORK_ITEM_TYPES}
        selected: list[str] = []
        for value in values:
            key = str(value or "").strip().lower()
            if not key:
                continue
            canonical = known.get(key)
            if canonical and canonical not in selected:
                selected.append(canonical)
        return selected

    def _azure_boards_ids_from_wiql(
        self,
        ado_project: str,
        top: int,
        work_item_types: list[str],
        *,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> list[int]:
        self._log_ingest("Running WIQL query to fetch latest project work items...", source="azure-boards", current="azure-boards")
        escaped_types = ", ".join(f"'{item.replace("'", "''")}'" for item in work_item_types)
        type_clause = f" AND [System.WorkItemType] IN ({escaped_types})" if escaped_types else ""
        escaped_project = ado_project.replace("'", "''")
        base_wiql = f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = '{escaped_project}'{type_clause}"
        try:
            result = call_ado_tool(
                self.mcp_manager,
                "wiql",
                {
                    "wiql": f"{base_wiql} ORDER BY [System.ChangedDate] DESC",
                    "project": ado_project,
                    "top": max(1, int(top)),
                },
                timeout=timeout or ADO_ITEM_TIMEOUT,
                deadline=deadline,
            )
        except MCPError as exc:
            if not _WIQL_SIZE_LIMIT_RE.search(str(exc)):
                self._log_ingest(f"WIQL query failed: {exc}", level="warn", source="azure-boards", current="azure-boards")
                return []
            # The server rejects the whole-project query even with ``top``; page newest-first by Id instead.
            reason_match = _WIQL_SIZE_LIMIT_REASON_RE.search(str(exc))
            reason = reason_match.group(0).strip() if reason_match else str(exc)
            _LOG.warning("Azure Boards WIQL over the server size limit for project=%s: %s", ado_project, reason)
            self._log_ingest(
                f"WIQL query exceeds the Azure DevOps result size limit ({reason}). Collecting newest work items by Id windows...",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
            ids = self._azure_boards_ids_from_wiql_windows(ado_project, base_wiql, max(1, int(top)), timeout=timeout, deadline=deadline)
            if not ids:
                # The server said there are over-limit matches, so an empty scan means windows or parsing went wrong.
                message = f"WIQL size-limit error ({reason}) but no work item IDs in Id windows — suspicious; check WIQL window responses."
                self._log_ingest(message, level="warn", source="azure-boards", current="azure-boards")
                _LOG.warning("Azure Boards WIQL windows found no ids after size-limit error: project=%s reason=%s", ado_project, reason)
            return ids
        ids = self._azure_boards_ids_from_payload(result.get("result") or result)[:top]
        self._log_ingest(f"WIQL query returned {len(ids)} item ID(s).", source="azure-boards", current="azure-boards")
        return ids

    def _azure_boards_ids_from_wiql_windows(
        self,
        ado_project: str,
        base_wiql: str,
        top: int,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> list[int]:
        """Collect up to ``top`` ids, highest (newest) Id first, over inclusive Id windows.

        A window the server rejects with the size limit is bisected; higher halves are queried
        first, so the scan stops cleanly at the cap or the source deadline with the newest items.
        Only a window wider than the limit can exceed it, so every split strictly narrows a window
        that may hold more than ``size_limit`` items and the scan is bounded by the 31-bit Id depth.
        """
        ids: list[int] = []
        # (low, high, is_upper_half); the stack top is always the highest unscanned window.
        windows: list[tuple[int, int, bool]] = [(1, _ADO_MAX_WORK_ITEM_ID, False)]
        visited: set[tuple[int, int]] = set()
        size_limit = _ADO_WIQL_SIZE_LIMIT
        queries = 0
        started = time.monotonic()

        def split(low: int, high: int) -> None:
            visited.add((low, high))
            middle = (low + high) // 2
            windows.extend(((low, middle, False), (middle + 1, high, True)))
            message = f"Azure Boards: window {low}..{high} over size limit, split at {middle}"
            self._log_ingest(message, source="azure-boards", current="azure-boards")
            _LOG.info("%s (project=%s)", message, ado_project)

        while windows and len(ids) < top:
            if deadline is not None and float(deadline) - time.monotonic() <= 0:
                message = f"Azure Boards: source deadline reached after {queries} WIQL window(s); continuing with {len(ids)} work item ID(s)."
                self._log_ingest(message, level="warn", source="azure-boards", current="azure-boards")
                _LOG.warning("Azure Boards WIQL windows stopped at deadline: project=%s windows=%d ids=%d", ado_project, queries, len(ids))
                break
            low, high, upper_half = windows.pop()
            if (low, high) in visited:
                self._log_ingest(
                    f"WIQL window {low}..{high} repeated; stopping with {len(ids)} work item ID(s).",
                    level="warn",
                    source="azure-boards",
                    current="azure-boards",
                )
                break
            visited.add((low, high))
            queries += 1
            try:
                result = call_ado_tool(
                    self.mcp_manager,
                    "wiql",
                    {
                        "wiql": f"{base_wiql} AND [System.Id] >= {low} AND [System.Id] <= {high} ORDER BY [System.Id] DESC",
                        "project": ado_project,
                        "top": top - len(ids),
                    },
                    timeout=timeout or ADO_ITEM_TIMEOUT,
                    deadline=deadline,
                )
            except MCPError as exc:
                limit_match = _WIQL_SIZE_LIMIT_VALUE_RE.search(str(exc))
                size_limit = int(limit_match.group(1)) if limit_match else size_limit
                # A window of at most ``size_limit`` Ids cannot exceed it: the answer is inconsistent, so stop rather than loop.
                if high - low + 1 > size_limit and _WIQL_SIZE_LIMIT_RE.search(str(exc)):
                    split(low, high)
                    continue
                self._log_ingest(
                    f"WIQL window {low}..{high} failed: {exc}. Continuing with {len(ids)} work item ID(s).",
                    level="warn",
                    source="azure-boards",
                    current="azure-boards",
                )
                break
            window_ids = self._azure_boards_ids_from_payload(result.get("result") or result)[: top - len(ids)]
            ids.extend(window_ids)
            message = f"Azure Boards: window {low}..{high} returned {len(window_ids)} ids, total {len(ids)}"
            self._log_ingest(message, source="azure-boards", current="azure-boards")
            _LOG.info("%s (project=%s)", message, ado_project)
            if not window_ids:
                if upper_half and windows and windows[-1][1] - windows[-1][0] + 1 > size_limit:
                    # The lower sibling now holds all of its parent's over-limit items: split it unasked.
                    sibling_low, sibling_high, _ = windows.pop()
                    split(sibling_low, sibling_high)
        _LOG.info(
            "Azure Boards WIQL windows done: project=%s ids=%d cap=%d windows=%d in %.1fs",
            ado_project, len(ids), top, queries, time.monotonic() - started,
        )
        self._log_ingest(f"WIQL windows returned {len(ids)} item ID(s) in {queries} query(ies).", source="azure-boards", current="azure-boards")
        return ids

    def _azure_boards_ids_from_my_work(
        self,
        ado_project: str,
        top: int,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> list[int]:
        self._log_ingest("Fetching work items assigned to me...", source="azure-boards", current="azure-boards")
        try:
            result = call_ado_tool(
                self.mcp_manager,
                "my_work",
                {"project": ado_project, "type": "assignedtome", "top": top, "includeCompleted": True},
                timeout=timeout or ADO_ITEM_TIMEOUT,
                deadline=deadline,
            )
        except MCPError as exc:
            self._log_ingest(f"my work items query failed: {exc}", level="warn", source="azure-boards", current="azure-boards")
            return []
        ids = self._azure_boards_ids_from_payload(result.get("result") or result)
        self._log_ingest(f"Found {len(ids)} item(s) assigned to me.", source="azure-boards", current="azure-boards")
        return ids

    def _azure_boards_ids_from_search(
        self,
        ado_project: str,
        search_text: str,
        work_item_types: list[str],
        top: int,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> list[int]:
        self._log_ingest(f"Searching work items matching '{search_text}'...", source="azure-boards", current="azure-boards")
        ids: list[int] = []
        call_timeout = timeout or ADO_ITEM_TIMEOUT
        for work_item_type in work_item_types:
            if deadline is not None and float(deadline) - time.monotonic() <= 0:
                break
            self._log_ingest(f"Searching type {work_item_type}...", source="azure-boards", current="azure-boards")
            try:
                result = call_ado_tool(
                    self.mcp_manager,
                    "search",
                    {
                        "searchText": search_text,
                        "project": ado_project,
                        "workItemType": [work_item_type],
                        "top": min(top, 25),
                        "skip": 0,
                    },
                    timeout=call_timeout,
                    deadline=deadline,
                )
            except MCPError:
                continue
            ids.extend(self._azure_boards_ids_from_payload(result.get("result") or result))
            if len(ids) >= top:
                break
        deduped: list[int] = []
        seen: set[int] = set()
        for value in ids:
            if value not in seen:
                seen.add(value)
                deduped.append(value)
        self._log_ingest(f"Search returned {len(deduped[:top])} item ID(s).", source="azure-boards", current="azure-boards")
        return deduped[:top]

    def _azure_boards_work_item_candidate(
        self,
        project_id: str,
        ado_project: str,
        work_item_id: int,
        *,
        item_timeout: float | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        # Prefer relations over expand=all: "all" pulls revisions/attachments and can
        # hang the Azure DevOps MCP stdio process on hub items.
        timeout = self._ingest_call_timeout(payload, item_timeout if item_timeout is not None else ADO_ITEM_TIMEOUT)
        deadline = (payload or {}).get("_ingest_source_deadline")
        try:
            detailed = call_ado_tool(
                self.mcp_manager,
                "get_item",
                {"id": work_item_id, "project": ado_project, "expand": "relations"},
                timeout=timeout,
                deadline=deadline,
            )
        except MCPError as exc:
            self._log_ingest(
                f"Skipped work item #{work_item_id} (details unavailable: {exc}).",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
            # Timed-out/hung MCP calls leave the stdio process wedged; restart so the
            # next item is not blocked behind the dead request.
            if "timed out" in str(exc).lower() or "source timeout" in str(exc).lower():
                try:
                    self.mcp_manager.close_session("azure-devops")
                    self._log_ingest(
                        "Restarted Azure DevOps MCP session after timeout.",
                        level="warn",
                        source="azure-boards",
                        current="azure-boards",
                    )
                except Exception:
                    pass
            return None
        work_item = self._azure_boards_first_work_item(detailed.get("result") or detailed)
        if not work_item:
            return None
        fields = dict(work_item.get("fields") or {})
        comments = self._azure_boards_work_item_comments(ado_project, work_item_id, fields.get("System.CommentCount"), timeout, payload)
        return self._build_azure_boards_candidate(project_id, ado_project, work_item, comments)

    def _azure_boards_work_item_comments(
        self,
        ado_project: str,
        work_item_id: int,
        comment_count: Any,
        timeout: float,
        payload: dict[str, Any] | None,
    ) -> list[dict[str, Any]] | None:
        """Comments of one work item, or None when they could not be fetched (callers then keep the old ones)."""
        if comment_count is not None and int(comment_count) <= 0:
            return []
        try:
            comments_result = call_ado_tool(
                self.mcp_manager,
                "list_comments",
                {"project": ado_project, "workItemId": work_item_id, "top": 20},
                timeout=min(self._ingest_call_timeout(payload, timeout), 15.0),
                deadline=(payload or {}).get("_ingest_source_deadline"),
            )
        except MCPError as exc:
            # Not "no comments": the caller must keep existing comment chunks and retry next run.
            self._log_ingest(
                f"Comments of work item #{work_item_id} unavailable ({exc}); keeping stored comments, retrying next run.",
                level="warn",
                source="azure-boards",
                current="azure-boards",
            )
            if "timed out" in str(exc).lower() or "source timeout" in str(exc).lower():
                try:
                    self.mcp_manager.close_session("azure-devops")
                except Exception:
                    pass
            return None
        return self._azure_boards_comments_from_payload(comments_result.get("result") or comments_result)

    def _build_azure_boards_candidate(
        self,
        project_id: str,
        ado_project: str,
        work_item: dict[str, Any],
        comments_or_none: list[dict[str, Any]] | None,
    ) -> dict[str, Any] | None:
        comments_unavailable = comments_or_none is None
        comments = comments_or_none or []
        fields = dict(work_item.get("fields") or {})
        work_item_id = int(work_item.get("id") or fields.get("System.Id") or 0)
        if work_item_id <= 0:
            return None
        wi_type = str(fields.get("System.WorkItemType") or "Work Item").strip()
        title = str(fields.get("System.Title") or f"Work Item {work_item_id}").strip()
        state = str(fields.get("System.State") or "").strip()
        assigned = self._azure_boards_identity(fields.get("System.AssignedTo"))
        iteration = str(fields.get("System.IterationPath") or "").strip()
        area = str(fields.get("System.AreaPath") or "").strip()
        tags = str(fields.get("System.Tags") or "").strip()
        description = self._azure_boards_html_to_text(
            fields.get("System.Description")
            or fields.get("Microsoft.VSTS.TCM.ReproSteps")
            or fields.get("System.History")
            or ""
        )
        acceptance = self._azure_boards_html_to_text(fields.get("Microsoft.VSTS.Common.AcceptanceCriteria") or "")
        parent_id = fields.get("System.Parent")
        relations = self._azure_boards_relations(work_item)
        url = str(work_item.get("url") or fields.get("System.Href") or f"https://dev.azure.com/{ado_project}/_workitems/edit/{work_item_id}")
        desc_chunks = work_item_description_chunks(description)
        comment_chunks = work_item_comment_chunks(comments)
        text = work_item_main_parts(
            wi_type=wi_type,
            work_item_id=work_item_id,
            title=title,
            state=state,
            assigned=assigned,
            iteration=iteration,
            area=area,
            tags=tags,
            parent_id=parent_id,
            description=description,
            acceptance=acceptance,
            relations=relations,
            comment_count=len(comment_chunks),
            description_chunk_count=len(desc_chunks),
        )
        memory_type = ADO_BOARD_MEMORY_TYPES.get(wi_type.lower(), "Requirement" if "req" in wi_type.lower() else "Artifact")
        return {
            "id": stable_id("candidate", project_id, "azure-boards", str(work_item_id)),
            "project_id": project_id,
            "source_type": "azure-boards",
            "source_ref": str(work_item_id),
            "label": f"ADO {wi_type} #{work_item_id}: {title}"[:180],
            "type": memory_type,
            "scope": "project",
            "text": text[:4500],
            "confidence": 0.8,
            "metadata": {
                "template": "azure_boards_work_item",
                "source": "azure_devops_mcp",
                "chunk_role": "main",
                "work_item_id": str(work_item_id),
                "work_item_type": wi_type,
                "work_item_state": state,
                "work_item_url": url,
                "assigned_to": assigned,
                "iteration_path": iteration,
                "area_path": area,
                "tags": tags,
                "parent_id": str(parent_id or ""),
                "ado_project": ado_project,
                "relations": relations,
                "comments": comments[:12],
                "description_full": description[:12000],
                # A failed comment fetch keeps the stored count and revision, so the next run retries the item.
                "comment_chunk_count": None if comments_unavailable else len(comment_chunks),
                "description_chunk_count": len(desc_chunks),
                "work_item_rev": "" if comments_unavailable else str(work_item.get("rev") or ""),
                **({"comments_unavailable": True} if comments_unavailable else {}),
            },
        }

    def _sync_azure_boards_work_item_chunks(
        self, parent_node, item: dict[str, Any], project_id: str, write_index: dict[str, Any] | None = None,
    ) -> int:
        """Create/update linked comment + overflow-description nodes for a work item."""
        metadata = dict(item.get("metadata") or {})
        work_item_id = str(metadata.get("work_item_id") or "").strip()
        if not work_item_id:
            return 0
        comments = list(metadata.get("comments") or [])
        description = str(metadata.get("description_full") or "")
        created = 0
        keep_ids: set[str] = set()

        for chunk in work_item_comment_chunks(comments):
            node = self._upsert_azure_boards_chunk_node(
                project_id=project_id,
                parent_node=parent_node,
                work_item_id=work_item_id,
                chunk_role="comment",
                chunk_key=f"comment:{chunk['comment_id']}:{chunk['part_index']}",
                label=str(chunk["label"]),
                text=str(chunk["text"]),
                extra={
                    "comment_id": chunk["comment_id"],
                    "comment_author": chunk["author"],
                    "comment_created_date": chunk["created_date"],
                    "part_index": chunk["part_index"],
                    "part_count": chunk["part_count"],
                },
                edge_type="HAS_COMMENT",
                write_index=write_index,
            )
            keep_ids.add(node.id)
            created += 1

        for index, piece in enumerate(work_item_description_chunks(description)):
            node = self._upsert_azure_boards_chunk_node(
                project_id=project_id,
                parent_node=parent_node,
                work_item_id=work_item_id,
                chunk_role="description",
                chunk_key=f"description:{index}",
                label=f"ADO #{work_item_id} description part {index + 1}"[:180],
                text=piece,
                extra={"part_index": index},
                edge_type="HAS_CHUNK",
                write_index=write_index,
            )
            keep_ids.add(node.id)
            created += 1

        # Soft-archive stale chunk nodes from prior ingest of this work item; comment chunks only when
        # the comments were actually fetched (a failed fetch is not "all comments deleted").
        stale_roles = {"description"} if metadata.get("comments_unavailable") else {"comment", "description"}
        if write_index is None:
            candidates = self.repository.list_nodes()
        else:
            candidates = list(write_index["chunks_by_parent"].get(work_item_id, {}).values())
        for existing in candidates:
            if existing.status != "active":
                continue
            if existing.project_id not in {project_id, None}:
                continue
            meta = dict(existing.metadata or {})
            if str(meta.get("parent_work_item_id") or "") != work_item_id:
                continue
            if str(meta.get("chunk_role") or "") not in stale_roles:
                continue
            if existing.id in keep_ids:
                continue
            existing.status = "archived"
            existing.metadata["archived_reason"] = "stale_work_item_chunk"
            self.repository.upsert_node(existing)
        return created

    def _upsert_azure_boards_chunk_node(
        self,
        *,
        project_id: str,
        parent_node,
        work_item_id: str,
        chunk_role: str,
        chunk_key: str,
        label: str,
        text: str,
        extra: dict[str, Any],
        edge_type: str,
        write_index: dict[str, Any] | None = None,
    ):
        if write_index is None:
            existing = self._find_memory_node_by_chunk_key(project_id, work_item_id, chunk_key)
        else:
            existing = write_index["chunk_keys"].get((work_item_id, chunk_key))
        metadata = {
            "source": "azure_boards",
            "source_type": "azure-boards-chunk",
            "chunk_role": chunk_role,
            "chunk_key": chunk_key,
            "work_item_id": work_item_id,
            "parent_work_item_id": work_item_id,
            "parent_node_id": parent_node.id,
            **extra,
        }
        if existing:
            existing.label = label
            existing.text = text
            existing.type = "Doc"
            existing.status = "active"
            merged = dict(existing.metadata or {})
            merged.update(metadata)
            existing.metadata = merged
            node = self.repository.upsert_node(existing)
        else:
            node = self.repository.add_node(
                "Doc",
                label,
                "project",
                text,
                self._memory_project_id_for_scope("project", project_id),
                None,
                0.72,
                metadata,
            )
            node = self.memory_lifecycle.initialize_node(node, "azure_boards_chunk")
        if write_index is not None:
            write_index["chunk_keys"].setdefault((work_item_id, chunk_key), node)
            write_index["chunks_by_parent"].setdefault(work_item_id, {})[node.id] = node
        try:
            self.repository.add_edge(parent_node.id, node.id, edge_type, "project", 0.9)
        except Exception:  # noqa: BLE001
            pass
        return node

    def _find_memory_node_by_chunk_key(self, project_id: str, work_item_id: str, chunk_key: str):
        for node in self.repository.list_nodes():
            if node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            if str(meta.get("parent_work_item_id") or meta.get("work_item_id") or "") != work_item_id:
                continue
            if str(meta.get("chunk_key") or "") == chunk_key:
                return node
        return None

