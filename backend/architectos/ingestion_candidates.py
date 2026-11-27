"""Memory candidate review queue for the ingestion service.

Split out of ``ingestion_service`` so list/promote/reject/batch stays together
without bloating ingest scheduling and rescan. ``IngestionServiceMixin``
inherits ``IngestionCandidatesMixin``.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from .candidate_identity import candidate_origin_key
from .memory_dedup import DedupDecision, source_hash
from .memory_ingestion import current_fingerprint_metadata, shares_work_item
from .models import MemoryNode, owned_by, utc_now
from .storage import sanitize_payload

_LOG = logging.getLogger(__name__)


class DedupTargetChanged(RuntimeError):
    """What the gate judged for an auto capture changed before the write: its target, or a twin was written."""


class IngestionCandidatesMixin:
    def list_memory_candidates(
        self,
        project_id: str | None = None,
        status: str | None = "candidate",
        limit: int = 50,
        *,
        offset: int = 0,
        source_type: str | None = None,
    ) -> dict[str, Any]:
        normalized = str(status or "").strip().lower()
        duplicate_filter: bool | None = None
        revision_filter: bool | None = None
        if normalized in {"", "all", "*"}:
            status = None
        elif normalized in {"pending"}:
            status = "candidate"
        elif normalized in {"duplicate", "duplicates"}:
            status = "candidate"
            duplicate_filter = True
        elif normalized in {"revision", "revisions", "updated", "update"}:
            status = "candidate"
            revision_filter = True
        source = str(source_type or "").strip() or None
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 50), 500))
        counts = self.repository.count_memory_candidates_by_status(project_id)
        filtered_total = self.repository.count_memory_candidates_filtered(
            project_id,
            status,
            source_type=source,
            duplicate=duplicate_filter,
            revision=revision_filter,
            hide_retry=True,
        )
        candidates = self.repository.list_memory_candidates(
            project_id,
            status,
            limit,
            offset=offset,
            source_type=source,
            duplicate=duplicate_filter,
            revision=revision_filter,
            hide_retry=True,
        )
        # Source options follow the current Show filter (not the selected Source),
        # so the dropdown lists every source that can appear under Needs review / etc.
        sources = self.repository.list_memory_candidate_sources(
            project_id, status, duplicate=duplicate_filter, hide_retry=True
        )
        if not sources and candidates:
            # Defensive fallback if the column/json aggregate returned nothing.
            tallies: dict[str, int] = {}
            for item in candidates:
                key = str(item.get("source_type") or (item.get("metadata") or {}).get("source_type") or "manual").strip() or "manual"
                tallies[key] = tallies.get(key, 0) + 1
            sources = [{"id": key, "count": n} for key, n in sorted(tallies.items(), key=lambda pair: (-pair[1], pair[0]))]
        return {
            "candidates": candidates,
            "counts": counts,
            "pending": counts.get("pending", 0),
            "accepted": counts.get("accepted", 0),
            "rejected": counts.get("rejected", 0),
            "filtered_total": filtered_total,
            "offset": offset,
            "limit": limit,
            "sources": sources,
        }

    def promote_memory_candidate(
        self,
        candidate_id: str,
        payload: dict[str, Any] | None = None,
        *,
        by_work_item: dict[str, Any] | None = None,
        hub_cache: dict[tuple[str, str | None, str], Any] | None = None,
        existing_edge_ids: set[str] | None = None,
        nodes_snapshot: list[Any] | None = None,
        project_root_cache: dict[str, Any] | None = None,
        refresh_duplicates: bool = True,
        caller_project_id: str | None = None,
        gate_decision: tuple[DedupDecision, MemoryNode | None] | None = None,
        auto_capture: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write a reviewed candidate as a memory node.

        ``caller_project_id`` is the project the accept runs under (Review accept,
        batch and auto-accept pass the candidate's project; internal ingestion
        passes none): the node records it as its author. ``gate_decision`` is a
        ``_gate_decision`` result already taken for this candidate (auto-accept).

        ``auto_capture`` is the outcome record of an ``auto`` capture write (see
        ``_maybe_auto_accept_chat_candidate``): the candidate must still be
        ``candidate``, and the gate decision is applied as taken, an ``update``
        retiring its target. The node, its SUPERSEDES edge or fold, and the
        candidate's status change commit in one transaction; a target that is no
        longer the head the gate judged raises ``DedupTargetChanged``, a candidate
        decided by another path ``CandidateStatusChanged``, and nothing is written.
        """
        candidate = self.repository.get_memory_candidate(candidate_id)
        if not candidate:
            raise ValueError("memory candidate not found")
        payload = payload or {}
        if candidate.get("status") == "promoted" and candidate.get("promoted_node_id"):
            node = self.repository.get_node(str(candidate["promoted_node_id"]))
            return {"candidate": candidate, "memory": node.to_dict() if node else None}
        expected = "candidate" if auto_capture is not None else str(candidate.get("status") or "candidate")
        if auto_capture is not None:
            candidate["metadata"] = {
                **dict(candidate.get("metadata") or {}),
                "auto_accepted": True, "auto_accepted_by": caller_project_id, "auto_capture": auto_capture,
            }
        # The project whose nodes an auto capture may retire or fold into: an unbound capture owns its candidate's.
        owner = caller_project_id or str(candidate.get("project_id") or "architectos")
        # An auto-captured node is authored by that owner, so the same project may replace it later.
        author = owner if auto_capture is not None else caller_project_id
        node_type = str(payload.get("type") or candidate.get("type") or "Lesson")
        created_at = utc_now()
        cand_meta = dict(candidate.get("metadata") or {})
        # Auto capture judges a value change in the gate; a revision mark is only a hint there.
        is_revision = bool(cand_meta.get("revision")) and auto_capture is None
        revision_of = str(cand_meta.get("revision_of") or "").strip()
        content_hash = str(cand_meta.get("content_hash") or "").strip()
        # Revisions must not collide with the predecessor's stable label-based id.
        interface_id = payload.get("interface_id")
        if interface_id is None and is_revision and content_hash:
            interface_id = f"rev:{content_hash}"
        elif interface_id is None and is_revision:
            interface_id = f"rev:{created_at}"
        node_label = str(payload.get("label") or candidate.get("label") or "Memory candidate")
        node_scope = str(payload.get("scope") or candidate.get("scope") or "project")
        node_text = str(payload.get("text") or candidate.get("text") or "")
        node_project = self._memory_project_id_for_scope(node_scope, str(candidate.get("project_id") or "architectos"))
        confidence = float(payload.get("confidence") or candidate.get("confidence") or 0.72)
        decision = DedupDecision()
        if interface_id is None:
            # The same fact already stored (and owned by the caller project) takes
            # the accept as a repeat; anything else is stored beside, never over it.
            # Auto-accept passes the decision it already took (``gate_decision``).
            decision, held = gate_decision or self._gate_decision(
                node_label, node_text, node_type, node_scope, node_project, caller_project_id, allow_llm=False,
            )
            if held is not None:
                return self._hold_memory_candidate(candidate, held, refresh_duplicates=refresh_duplicates)
            holder = self.repository.get_node(decision.target_id) if decision.action in {"duplicate", "enrich"} else None
            # An auto-capture fold never falls back to a new node: a changed target re-runs the gate.
            if (holder is not None and holder.status == "active") or (auto_capture is not None and decision.action == "enrich"):
                with self.repository.transaction():
                    if auto_capture is not None:
                        holder = self._locked_dedup_target(decision, owner)
                    folded = self._fold_into_existing(
                        holder,
                        {
                            "label": node_label, "text": node_text, "type": node_type, "scope": node_scope,
                            "project_id": node_project, "confidence": confidence,
                            "source": "memory_candidate", "source_type": candidate.get("source_type") or "",
                        },
                        decision,
                        caller_project_id,
                        candidate_id=candidate_id if auto_capture is not None else "",
                    )
                    candidate["status"] = "promoted"
                    candidate["promoted_node_id"] = holder.id
                    candidate["promoted_at"] = utc_now()
                    candidate["metadata"] = {
                        **dict(candidate.get("metadata") or {}),
                        "dedup_merged": True,
                        **({"auto_fold_event_id": folded["dedup"]["event_id"]} if auto_capture is not None else {}),
                    }
                    candidate = self.repository.transition_memory_candidate(candidate, expected=expected)
                if refresh_duplicates:
                    self._schedule_candidate_duplicate_refresh(candidate)
                return {"candidate": candidate, "memory": folded}
            if auto_capture is None and not decision.details.get("suggested_action"):
                # Value updates and contradictions are linked by revisions, not by an accept.
                decision = DedupDecision()
        metadata = self.memory_lifecycle.seed_metadata(
            node_type=node_type,
            created_at=created_at,
            metadata=self._promoted_candidate_metadata(candidate),
            source="promoted_candidate",
            label=str(payload.get("label") or candidate.get("label") or ""),
        )
        # The id check, the INSERT OR REPLACE, the dedup relation and the candidate's status
        # hold one write lock (see add_memory): they commit together or not at all.
        # With an interface id (revisions, explicit payload) the gate is skipped: the caller's
        # own node at that id is rewritten in place, a node it does not own never is.
        with self.repository.transaction():
            replaced = self._locked_dedup_target(decision, owner) if auto_capture is not None and decision.action == "update" else None
            if auto_capture is not None and self.memory_dedup_settings()["mode"] != "off":
                self._refuse_written_twin(node_label, node_text, node_type, node_scope, node_project, owner)
            if author is not None:
                id_salt = self._caller_id_salt(
                    node_type, node_label, node_scope, node_project, interface_id, node_text, author,
                    replace_own=interface_id is not None,
                )
            elif interface_id is not None:
                id_salt = ""
            else:
                id_salt = self._label_collision_salt(node_type, node_label, node_scope, node_project, None, node_text)
            node = self.repository.add_node(
                node_type,
                node_label,
                node_scope,
                node_text,
                node_project,
                interface_id,
                confidence,
                metadata,
                id_salt=id_salt,
                author_project_id=author,
            )
            if replaced is not None:
                node, edge_id = self._supersede_in_transaction(node, replaced, decision, candidate_id)
                candidate["metadata"] = {
                    **dict(candidate.get("metadata") or {}),
                    "auto_replaced": {"old_id": replaced.id, "edge_id": edge_id},
                    # The new node as written: its undo is refused once anything changed it.
                    "auto_replaced_hash": source_hash(node.label, node.text),
                }
            elif decision.near_id:
                # Stored beside a close node, one the caller does not own or mode=suggest: flag it for review.
                node, _ = self._apply_dedup_relation(node, decision, {"source": "memory_candidate"}, author)
            superseded = None
            if is_revision and revision_of and revision_of != node.id:
                node, superseded = self._apply_revision_supersede(node, revision_of, candidate, caller_project_id)
            candidate["status"] = "promoted"
            candidate["promoted_node_id"] = node.id
            candidate["promoted_at"] = utc_now()
            candidate = self.repository.transition_memory_candidate(candidate, expected=expected)
        # Lifecycle already seeded — initialize_node is a no-op write skip.
        node = self.memory_lifecycle.initialize_node(node, "promoted_candidate")
        if nodes_snapshot is not None:
            nodes_snapshot.append(node)
        try:
            self.graph_auto_linker.link_node(
                node,
                str(candidate.get("project_id") or "architectos"),
                hub_cache=hub_cache,
                existing_edge_ids=existing_edge_ids,
                nodes_snapshot=nodes_snapshot,
                project_root_cache=project_root_cache,
            )
            self._link_azure_boards_relations(node, candidate, by_work_item=by_work_item)
            self._link_chat_session_relations(node, candidate)
            if superseded is not None:
                self._mark_related_facts_source_stale(superseded, node, caller_project_id)
        except Exception as exc:  # noqa: BLE001 - derived links; the node, its supersede and the status are committed
            _LOG.warning("links of node %s (candidate %s) skipped after the accept: %s", node.id, candidate_id, exc)
        if refresh_duplicates:
            self._schedule_candidate_duplicate_refresh(candidate)
        return {"candidate": candidate, "memory": node.to_dict()}

    def _locked_dedup_target(self, decision: DedupDecision, owner: str) -> MemoryNode:
        """Re-read, inside the write transaction, the node an auto capture replaces or folds into.

        It must still be the active head ``owner`` owns, with the text the gate judged
        (``decision.target_hash``); otherwise ``DedupTargetChanged`` rolls the write back.
        """
        target = self.repository.get_node(decision.target_id)
        meta = dict(target.metadata or {}) if target is not None else {}
        if (
            target is None
            or target.status != "active"
            or not owned_by(target, owner)
            or meta.get("invalid_at")
            or meta.get("superseded_by")
            or source_hash(str(target.label or ""), str(target.text or "")) != decision.target_hash
        ):
            _LOG.info("dedup %s target %s changed since the gate judged it (project=%s); write rolled back", decision.action, decision.target_id, owner)
            raise DedupTargetChanged(decision.target_id)
        return target

    def _refuse_written_twin(self, label: str, text: str, node_type: str, scope: str, project_id: str | None, owner: str) -> None:
        """Inside the write transaction: an owned live atom stating this very fact means a concurrent capture wrote it.

        ``DedupTargetChanged`` rolls the write back; the gate, run again, drops the atom as its duplicate.
        """
        twins = [
            node_id for node_id in self.memory_dedup.same_statement_ids(label, text, node_type, scope, project_id)
            if (twin := self.repository.get_node(node_id)) is not None and owned_by(twin, owner)
        ]
        if twins:
            _LOG.info("auto capture found node %s with the same statement written since the gate (project=%s); write rolled back", twins[0], owner)
            raise DedupTargetChanged(twins[0])

    def _supersede_in_transaction(
        self, node: MemoryNode, old: MemoryNode, decision: DedupDecision, candidate_id: str
    ) -> tuple[MemoryNode, str]:
        """``node`` replaces ``old``: SUPERSEDES edge, ``old`` retired, dedup event; returns ``(node, edge id)``.

        Runs in the caller's transaction, nothing best-effort.
        """
        edge = self.repository.add_edge(node.id, old.id, "SUPERSEDES", node.scope, 0.9)
        old.metadata = {**dict(old.metadata or {}), "invalid_at": node.created_at, "superseded_by": node.id}
        self.repository.upsert_node(old)
        node.metadata = {**dict(node.metadata or {}), "dedup_action": "update", "supersedes": old.id}
        node = self.repository.upsert_node(node)
        self.repository.record_memory_event(old.id, "superseded", details={"superseded_by": node.id, "invalid_at": node.created_at})
        self.repository.record_memory_event(
            node.id, "dedup", actor="memory_candidate", details={**decision.to_dict(), "edge_id": edge.id, "candidate_id": candidate_id},
        )
        _LOG.info("node %s supersedes %s (candidate %s, edge %s)", node.id, old.id, candidate_id, edge.id)
        return node, edge.id

    def _hold_memory_candidate(
        self, candidate: dict[str, Any], held: MemoryNode, *, refresh_duplicates: bool = True
    ) -> dict[str, Any]:
        """Close a candidate whose fact another project already stored: rejected, nothing written.

        ``dedup_held_by`` names that node; ``promoted_node_id`` stays empty, so
        ``undo_auto_capture`` never archives it.
        """
        expected = str(candidate.get("status") or "candidate")
        candidate["status"] = "rejected"
        candidate["rejected_at"] = utc_now()
        candidate["reject_reason"] = "already stored by another project"
        candidate["metadata"] = {**dict(candidate.get("metadata") or {}), "dedup_held_by": held.id}
        candidate = self.repository.transition_memory_candidate(candidate, expected=expected)
        _LOG.info(
            "memory candidate %s of project=%s held by node %s (author=%s)",
            candidate.get("id"), candidate.get("project_id"), held.id, held.author_project_id,
        )
        if refresh_duplicates:
            self._schedule_candidate_duplicate_refresh(candidate)
        return {"candidate": candidate, "memory": self._held_duplicate_result(held)}

    def _apply_revision_supersede(
        self, new_node: Any, old_id: str, candidate: dict[str, Any], caller_project_id: str | None = None
    ) -> tuple[Any, Any]:
        """Link new revision → old via SUPERSEDES and stamp invalid_at on the predecessor.

        Under ``caller_project_id`` a predecessor the project does not own is left
        as is, like a gate ``update`` of it: the new revision is flagged
        ``possible_duplicate_of`` it with an ``update`` suggestion for review.
        Returns the new node and the superseded one (None when nothing was
        superseded); the caller marks the facts about the old one stale.
        """
        old = self.repository.get_node(old_id)
        if not old:
            return new_node, None
        if not owned_by(old, caller_project_id):
            _LOG.warning(
                "revision %s of node %s (project=%s author=%s) not owned by project=%s: not superseded, flagged for review",
                new_node.id, old.id, old.project_id, old.author_project_id, caller_project_id,
            )
            suggestion = self._dedup_suggestion(DedupDecision(
                "update", target_id=old.id, target_label=str(old.label or ""),
                reason="revision of a node not owned by the caller project",
            ))
            new_node, _ = self._apply_dedup_relation(new_node, suggestion, {"source": "memory_candidate"}, caller_project_id)
            return new_node, None
        try:
            self.create_graph_edge({
                "source": new_node.id,
                "target": old_id,
                "type": "SUPERSEDES",
                "scope": str(candidate.get("scope") or new_node.scope or "project"),
                "confidence": 0.9,
            })
        except Exception:
            # Fallback: stamp invalid_at even if edge creation fails (e.g. missing mixin).
            apply = getattr(self, "_apply_supersede", None)
            if callable(apply):
                apply(new_node, old)
            else:
                from .models import utc_now as _utc_now
                meta = dict(old.metadata or {})
                meta.setdefault("invalid_at", str(getattr(new_node, "created_at", "") or _utc_now()))
                meta["superseded_by"] = new_node.id
                old.metadata = meta
                self.repository.upsert_node(old)
        return new_node, old

    def _mark_related_facts_source_stale(self, old_node: Any, new_node: Any, caller_project_id: str | None = None) -> None:
        """Downrank Lesson/Decision nodes that reference the revised code path (not auto-SUPERSEDES).

        Under ``caller_project_id`` only nodes that project owns are marked.
        """
        path = str(dict(old_node.metadata or {}).get("source_ref") or dict(old_node.metadata or {}).get("path") or "").strip()
        if not path:
            return
        path_lower = path.lower()
        rel = path_lower
        # Prefer relative path segment if absolute was stored.
        if "/" in rel:
            # Match on the relative source_ref style used by AutoScan.
            pass
        from .models import utc_now as _utc_now
        when = str(getattr(new_node, "created_at", "") or _utc_now())
        for node in self.repository.list_nodes():
            if node.status != "active" or node.id in {old_node.id, new_node.id} or not owned_by(node, caller_project_id):
                continue
            if str(node.type or "") not in {"Lesson", "Decision", "Requirement"}:
                continue
            meta = dict(node.metadata or {})
            if meta.get("invalid_at"):
                continue
            blob = " ".join(
                [
                    str(node.label or ""),
                    str(node.text or ""),
                    str(meta.get("fact_subject") or ""),
                    str(meta.get("path") or ""),
                    str(meta.get("source_ref") or ""),
                ]
            ).lower()
            if path_lower not in blob and not any(
                part and part in blob for part in path_lower.replace("\\", "/").split("/")[-2:]
            ):
                continue
            meta["source_stale_at"] = when
            meta["source_stale_from"] = new_node.id
            node.metadata = meta
            self.repository.upsert_node(node)
    def _promoted_candidate_metadata(self, candidate: dict[str, Any]) -> dict[str, Any]:
        meta = dict(candidate.get("metadata") or {})
        payload = {
            "source": "memory_candidate",
            "candidate_id": candidate["id"],
            "source_type": candidate.get("source_type"),
            "source_ref": candidate.get("source_ref"),
        }
        origin_key = candidate_origin_key(candidate) or meta.get("origin_key")
        if origin_key:
            payload["origin_key"] = origin_key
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
            "auto_accepted",
            "chat_id",
            "session_revision",
            "session_start_message_index",
            "session_end_message_index",
            "meeting_id",
            "teams_meeting_id",
            "pull_request_id",
            "repository_id",
            "cluster",
            "root",
            "path",
            "content_hash",
            "structure_fingerprint",
            "import_normalized_hash",
            "symbol_body_hashes",
            "extension",
            "revision",
            "revision_of",
            "revision_of_label",
            "change_kind",
            "change_summary",
            "fact_key",
            "fact_subject",
            "kind",
            "evidence",
            "capture_signals",
        ):
            if meta.get(key) not in (None, "", [], {}):
                payload[key] = meta[key]
        if "evidence" in payload:
            # Rows queued before their evidence was redacted still hold the raw statement.
            payload["evidence"] = sanitize_payload(payload["evidence"])[0]
        return payload

    def _link_chat_session_relations(self, node, candidate: dict[str, Any]) -> None:
        """Link promoted summaries from the same chat in revision order."""
        metadata = dict(candidate.get("metadata") or {})
        if str(metadata.get("template") or "") != "chat_session_summary":
            return
        chat_id = str(metadata.get("chat_id") or candidate.get("source_ref") or "").strip()
        revision = int(metadata.get("session_revision") or 0)
        if not chat_id or revision <= 1:
            return
        previous: tuple[int, str] | None = None
        for item in self.repository.list_memory_candidates(str(candidate.get("project_id") or "architectos"), status=None, limit=500):
            item_meta = dict(item.get("metadata") or {})
            if str(item_meta.get("template") or "") != "chat_session_summary":
                continue
            if str(item_meta.get("chat_id") or item.get("source_ref") or "") != chat_id:
                continue
            item_revision = int(item_meta.get("session_revision") or 0)
            node_id = str(item.get("promoted_node_id") or "")
            if not node_id or item_revision >= revision:
                continue
            if previous is None or item_revision > previous[0]:
                previous = (item_revision, node_id)
        if previous:
            self.repository.add_edge(previous[1], node.id, "NEXT_SESSION", str(candidate.get("scope") or "project"), 0.95)

    def _link_azure_boards_relations(self, node, candidate: dict[str, Any], by_work_item: dict[str, Any] | None = None) -> None:
        metadata = dict(candidate.get("metadata") or {})
        relations = list(metadata.get("relations") or [])
        if not relations:
            return
        project_id = str(candidate.get("project_id") or "architectos")
        if by_work_item is None:
            by_work_item = {}
            for existing in self.repository.list_nodes():
                if existing.status != "active":
                    continue
                if existing.project_id not in {project_id, None}:
                    continue
                work_item_id = str(dict(existing.metadata or {}).get("work_item_id") or "").strip()
                if work_item_id:
                    by_work_item[work_item_id] = existing
        for relation in relations:
            if not isinstance(relation, dict):
                continue
            related_id = str(relation.get("work_item_id") or "").strip()
            target = by_work_item.get(related_id)
            if not target or target.id == node.id:
                continue
            edge_type = str(relation.get("link_type") or "related").replace(" ", "_")[:48] or "related"
            try:
                self.repository.add_edge(node.id, target.id, edge_type, "project", 0.86)
            except Exception:  # noqa: BLE001 - linking is best-effort
                continue

    def reject_memory_candidate(
        self,
        candidate_id: str,
        payload: dict[str, Any] | None = None,
        *,
        refresh_duplicates: bool = True,
    ) -> dict[str, Any]:
        candidate = self.repository.get_memory_candidate(candidate_id)
        if not candidate:
            raise ValueError("memory candidate not found")
        expected = str(candidate.get("status") or "candidate")
        candidate["status"] = "rejected"
        candidate["rejected_at"] = utc_now()
        candidate["reject_reason"] = str((payload or {}).get("reason") or "")
        updated = self.repository.transition_memory_candidate(candidate, expected=expected)
        if refresh_duplicates:
            self._schedule_candidate_duplicate_refresh(updated)
        return {"candidate": updated}

    def _refresh_candidate_duplicate_flags(self, candidate: dict[str, Any] | None = None, project_id: str | None = None) -> int:
        engine = getattr(self, "ingestion_engine", None)
        if engine is None:
            return 0
        pid = str(project_id or (candidate or {}).get("project_id") or "architectos")
        return int(engine.refresh_candidate_duplicate_flags(pid) or 0)

    def _schedule_candidate_duplicate_refresh(
        self, candidate: dict[str, Any] | None = None, project_id: str | None = None
    ) -> None:
        """Coalesce the duplicate-flag recomputes fired by single accept/reject.

        One recompute costs a full project rescan, so a burst of Accept clicks
        must collapse into a single pass instead of one pass per click. Falls
        back to running inline when the background worker is not enabled.
        """
        pid = str(project_id or (candidate or {}).get("project_id") or "architectos")
        if not getattr(self, "_dup_refresh_async", False):
            self._refresh_candidate_duplicate_flags(project_id=pid)
            return
        with self._dup_refresh_lock:
            self._dup_refresh_pending.add(pid)
            if self._dup_refresh_thread is not None and self._dup_refresh_thread.is_alive():
                return
            self._dup_refresh_thread = threading.Thread(
                target=self._drain_candidate_duplicate_refresh,
                name="candidate-dup-refresh",
                daemon=True,
            )
            self._dup_refresh_thread.start()

    def _drain_candidate_duplicate_refresh(self) -> None:
        while True:
            with self._dup_refresh_lock:
                if not self._dup_refresh_pending:
                    self._dup_refresh_thread = None
                    return
                pid = self._dup_refresh_pending.pop()
            try:
                self._refresh_candidate_duplicate_flags(project_id=pid)
            except Exception:  # noqa: BLE001 - background worker must not die on one project
                _LOG.exception("candidate duplicate refresh failed for project %s", pid)

    def batch_update_memory_candidates(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        project_id = str(payload.get("project_id") or "architectos")
        action = str(payload.get("action") or "").strip().lower()
        if action in {"accept", "approve", "promote"}:
            action = "promote"
        elif action in {"reject", "decline"}:
            action = "reject"
        else:
            raise ValueError("action must be promote/accept or reject")

        status_filter = self._normalize_candidate_batch_status(payload.get("status") or payload.get("filter"))
        duplicate_only = bool(payload.get("duplicate_only") or payload.get("duplicates_only") or status_filter == "duplicate")
        exclude_duplicates = bool(payload.get("exclude_duplicates") or False)
        duplicate_kind = str(payload.get("duplicate_kind") or "").strip().lower() or None
        if duplicate_kind not in {None, "memory", "candidate"}:
            raise ValueError("duplicate_kind must be memory, candidate, or omitted")
        if duplicate_kind:
            duplicate_only = True
        if status_filter == "duplicate":
            status_filter = "candidate"
            duplicate_only = True
        source_type = str(payload.get("source_type") or payload.get("source") or "").strip() or None
        process_all = bool(payload.get("all") or payload.get("process_all") or payload.get("entire_queue"))
        # Default page-sized batches stay modest; Accept/Reject all processes the full matching set.
        if process_all:
            limit = None
        else:
            limit = max(1, min(int(payload.get("limit") or 500), 5000))
        reason = str(payload.get("reason") or ("Batch rejected in Memory UI" if action == "reject" else ""))

        listed_status = None if status_filter in {None, "all"} else status_filter
        list_duplicate = True if duplicate_only else None
        candidates = self.repository.list_memory_candidates(
            project_id,
            listed_status,
            limit,
            source_type=source_type,
            duplicate=list_duplicate,
            duplicate_kind=duplicate_kind,
            hide_retry=True,  # a row waiting for its auto-capture retry is the retry loop's, never a batch's
        )
        selected: list[dict[str, Any]] = []
        for candidate in candidates:
            meta = dict(candidate.get("metadata") or {})
            is_duplicate = bool(meta.get("duplicate"))
            if duplicate_only and not is_duplicate:
                continue
            if exclude_duplicates and is_duplicate:
                continue
            if duplicate_kind and str(meta.get("duplicate_kind") or "") != duplicate_kind:
                continue
            selected.append(candidate)

        # Reject-duplicates must leave one survivor per candidate-candidate cluster.
        if action == "reject" and duplicate_only and selected and duplicate_kind != "memory":
            selected = self._select_duplicate_rejects_keep_one(project_id, selected, source_type=source_type)

        promoted = 0
        rejected = 0
        held = 0
        skipped = 0
        errors: list[str] = []
        results: list[dict[str, Any]] = []

        # Accept-all used to re-scan all memory nodes/edges per candidate (O(n²)).
        # Share indexes for the batch; embedding indexing is queued asynchronously
        # by the node-upsert listener, so no listener pausing is needed.
        by_work_item: dict[str, Any] | None = None
        hub_cache: dict[tuple[str, str | None, str], Any] | None = None
        existing_edge_ids: set[str] | None = None
        nodes_snapshot: list[Any] | None = None
        project_root_cache: dict[str, Any] | None = None
        if action == "promote" and selected:
            nodes_snapshot = list(self.repository.list_nodes())
            by_work_item = {}
            for existing in nodes_snapshot:
                if existing.status != "active":
                    continue
                if existing.project_id not in {project_id, None}:
                    continue
                work_item_id = str(dict(existing.metadata or {}).get("work_item_id") or "").strip()
                if work_item_id:
                    by_work_item[work_item_id] = existing
            hub_cache = {}
            project_root_cache = {}
            existing_edge_ids = {edge.id for edge in self.repository.list_edges()}

        for candidate in selected:
            candidate_id = str(candidate.get("id") or "")
            status = str(candidate.get("status") or "")
            try:
                if action == "promote":
                    if status == "promoted" and candidate.get("promoted_node_id"):
                        skipped += 1
                        continue
                    result = self.promote_memory_candidate(
                        candidate_id,
                        {},
                        by_work_item=by_work_item,
                        hub_cache=hub_cache,
                        existing_edge_ids=existing_edge_ids,
                        nodes_snapshot=nodes_snapshot,
                        project_root_cache=project_root_cache,
                        refresh_duplicates=False,
                        caller_project_id=str(candidate.get("project_id") or "").strip() or None,
                    )
                    memory = result.get("memory") or {}
                    if (result.get("candidate") or {}).get("status") != "promoted":
                        held += 1
                        results.append({"id": candidate_id, "status": "held", "memory_id": memory.get("id")})
                        continue
                    memory_id = memory.get("id")
                    if memory_id and by_work_item is not None:
                        work_item_id = str((memory.get("metadata") or {}).get("work_item_id") or "").strip()
                        if work_item_id and nodes_snapshot is not None:
                            # Prefer the node already appended to the snapshot.
                            node = next((item for item in reversed(nodes_snapshot) if item.id == memory_id), None)
                            if node is None:
                                node = self.repository.get_node(str(memory_id))
                            if node:
                                by_work_item[work_item_id] = node
                    promoted += 1
                    results.append({"id": candidate_id, "status": "promoted", "memory_id": memory_id})
                else:
                    if status == "rejected":
                        skipped += 1
                        continue
                    if status == "promoted":
                        # Do not delete durable memory on batch reject; only skip already promoted.
                        skipped += 1
                        continue
                    self.reject_memory_candidate(candidate_id, {"reason": reason}, refresh_duplicates=False)
                    rejected += 1
                    results.append({"id": candidate_id, "status": "rejected"})
            except Exception as exc:  # noqa: BLE001 - continue batch on single failures
                errors.append(f"{candidate_id}: {exc}")

        if promoted or rejected or held:
            self._refresh_candidate_duplicate_flags(project_id=project_id)

        counts = self.repository.count_memory_candidates_by_status(project_id)
        return {
            "project_id": project_id,
            "action": action,
            "status": listed_status or "all",
            "source_type": source_type,
            "duplicate_only": duplicate_only,
            "exclude_duplicates": exclude_duplicates,
            "duplicate_kind": duplicate_kind,
            "process_all": process_all,
            "matched": len(selected),
            "promoted": promoted,
            "rejected": rejected,
            "held": held,
            "skipped": skipped,
            "errors": errors[:50],
            "error_count": len(errors),
            "results": results[:100],
            "pending": counts.get("pending", 0),
            "accepted": counts.get("accepted", 0),
            "counts": counts,
        }

    def _select_duplicate_rejects_keep_one(
        self,
        project_id: str,
        selected: list[dict[str, Any]],
        *,
        source_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Keep one pending survivor per candidate-candidate cluster; reject the rest.

        Memory-kind duplicates (already in durable memory) are all rejected.
        """
        pending = self.repository.list_memory_candidates(project_id, "candidate", None)
        by_id = {str(item.get("id") or ""): item for item in pending if item.get("id")}
        selected_ids = {str(item.get("id") or "") for item in selected if item.get("id")}

        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        # Seed clusters from all pending so keepers outside the source filter still protect the group.
        fingerprint_groups: dict[str, list[str]] = {}
        for item in pending:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            parent.setdefault(cid, cid)
            stored = dict(item.get("metadata") or {})
            meta = current_fingerprint_metadata(str(item.get("label") or ""), str(item.get("text") or ""), stored)
            dup_of = str(meta.get("duplicate_of") or "").strip()
            # A link an older build derived from its own tokens is not evidence;
            # one resting on a shared work item id still is.
            if dup_of in by_id and (
                meta is stored or shares_work_item(meta, dict(by_id[dup_of].get("metadata") or {}))
            ):
                union(cid, dup_of)
            fp = str(meta.get("fingerprint") or "").strip()
            if fp:
                fingerprint_groups.setdefault(fp, []).append(cid)

        for ids in fingerprint_groups.values():
            if len(ids) < 2:
                continue
            root = ids[0]
            for other in ids[1:]:
                union(root, other)

        clusters: dict[str, list[dict[str, Any]]] = {}
        for item in pending:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            clusters.setdefault(find(cid), []).append(item)

        keepers: set[str] = set()
        for members in clusters.values():
            if len(members) <= 1:
                # Orphan duplicate badges / memory lookalikes: reject as selected.
                continue
            kinds = {
                str(dict(m.get("metadata") or {}).get("duplicate_kind") or "")
                for m in members
                if bool(dict(m.get("metadata") or {}).get("duplicate"))
            }
            # Memory duplicates already exist in durable memory — reject all selected.
            if "memory" in kinds:
                continue
            keeper = self._pick_duplicate_cluster_keeper(members)
            if keeper and keeper.get("id"):
                keepers.add(str(keeper["id"]))

        result: list[dict[str, Any]] = []
        for item in selected:
            cid = str(item.get("id") or "")
            if not cid or cid not in selected_ids:
                continue
            if cid in keepers:
                continue
            if source_type and str(item.get("source_type") or "") != source_type:
                continue
            result.append(item)
        return result

    def _pick_duplicate_cluster_keeper(self, members: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not members:
            return None

        def sort_key(item: dict[str, Any]) -> tuple:
            meta = dict(item.get("metadata") or {})
            is_dup = 1 if bool(meta.get("duplicate")) else 0
            created = str(item.get("created_at") or "")
            cid = str(item.get("id") or "")
            return (is_dup, created, cid)

        return sorted(members, key=sort_key)[0]

    def _normalize_candidate_batch_status(self, value: Any) -> str | None:
        raw = str(value or "").strip().lower()
        if not raw or raw in {"pending", "candidate", "all_pending"}:
            return "candidate"
        if raw in {"rejected", "reject"}:
            return "rejected"
        if raw in {"promoted", "promote", "accepted"}:
            return "promoted"
        if raw in {"duplicate", "duplicates"}:
            return "duplicate"
        if raw in {"all", "*"}:
            return "all"
        raise ValueError("status/filter must be pending, duplicate, rejected, promoted, or all")
