"""Memory candidate queue persistence for SQLiteMemoryRepository.

Split out of ``storage`` so the review-queue CRUD stays together without
bloating core node/edge repository methods. ``SQLiteMemoryRepository``
inherits ``StorageCandidatesMixin``.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterable
from uuid import uuid4

from .candidate_identity import (
    AUTO_CAPTURE_HOLDING_OUTCOMES,
    AUTO_CAPTURE_MODE,
    AUTO_CAPTURE_OPEN_OUTCOMES,
    auto_capture_outcome,
    candidate_claim_key,
    candidate_origin_key,
)
from .models import stable_id, utc_now

_LOG = logging.getLogger(__name__)


_RETRY_STATE = "json_extract(payload, '$.metadata.auto_capture.state')"
# When the row was last captured (an upsert stamps it); "" keeps a row without it in the keyset order.
_CREATED_AT = "COALESCE(json_extract(payload, '$.created_at'), '')"


class CandidateStatusChanged(ValueError):
    """A candidate status change found the row no longer in the expected status (decided by another path)."""


def _sanitize_text(value: str) -> tuple[str, bool]:
    # Late import: ``storage`` composes this mixin and defines ``sanitize_text``.
    from .storage import sanitize_text

    return sanitize_text(value)


def _sanitize_payload(value: Any) -> tuple[Any, bool]:
    from .storage import sanitize_payload

    return sanitize_payload(value)


class StorageCandidatesMixin:
    def upsert_memory_candidate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        candidate = dict(candidate)
        clean_label, label_redacted = _sanitize_text(str(candidate.get("label") or "Memory candidate"))
        clean_text, text_redacted = _sanitize_text(str(candidate.get("text") or ""))
        clean_source, source_redacted = _sanitize_text(str(candidate.get("source_ref") or ""))
        if not clean_text or len(clean_text) < 4:
            raise ValueError("candidate text must contain at least 4 non-secret characters")
        candidate["label"] = clean_label[:180]
        candidate["text"] = clean_text[:4000]
        candidate["source_ref"] = clean_source[:500]
        candidate.setdefault("project_id", "architectos")
        candidate.setdefault("source_type", "manual")
        candidate.setdefault("type", "Lesson")
        candidate.setdefault("scope", "project")
        candidate.setdefault("status", "candidate")
        candidate.setdefault("confidence", 0.62)
        candidate.setdefault("created_at", utc_now())
        candidate["updated_at"] = utc_now()
        if label_redacted or text_redacted or source_redacted:
            metadata = dict(candidate.get("metadata") or {})
            metadata["redacted"] = True
            candidate["metadata"] = metadata
        origin_key = candidate_origin_key(candidate)
        if origin_key:
            metadata = dict(candidate.get("metadata") or {})
            metadata["origin_key"] = origin_key
            candidate["metadata"] = metadata
        candidate.setdefault("id", stable_id("candidate", candidate["project_id"], candidate["source_type"], candidate["source_ref"], candidate["label"]))
        existing = self.get_memory_candidate(candidate["id"])
        incoming_meta = dict(candidate.get("metadata") or {})
        auto = incoming_meta.get("capture_mode") == AUTO_CAPTURE_MODE
        if auto:
            # An auto-capture atom is judged by the dedup gate: only a row that settled the same
            # claim keeps it out, never a decided row of the same origin or subject.
            holder = self.claim_holder(str(candidate["project_id"]), candidate_claim_key(candidate))
            if holder is not None:
                return holder
        elif not existing and origin_key:
            existing = self.find_memory_candidate_by_origin(str(candidate["project_id"]), origin_key)
            if existing and existing.get("id"):
                candidate["id"] = existing["id"]
        if existing and existing.get("status") in {"promoted", "rejected"} and (auto or auto_capture_outcome(existing) in AUTO_CAPTURE_OPEN_OUTCOMES):
            # The same fact of the same turn again, to be judged anew (by the gate, or in review after an
            # auto drop that settled nothing): the decided row keeps its audit, this capture gets its own.
            candidate["id"] = stable_id("candidate", str(candidate["project_id"]), existing["id"], uuid4().hex)
            existing = None
        if existing and existing.get("status") in {"promoted", "rejected"} and candidate.get("status") == "candidate":
            # Sticky origins normally stay decided. Revisions (significant content
            # change) must open a fresh review card instead of returning the old one.
            existing_meta = dict(existing.get("metadata") or {})
            is_revision = bool(incoming_meta.get("revision"))
            new_hash = str(incoming_meta.get("content_hash") or "").strip()
            old_hash = str(existing_meta.get("content_hash") or "").strip()
            if is_revision and (not old_hash or not new_hash or new_hash != old_hash):
                candidate["id"] = stable_id(
                    "candidate-rev",
                    str(candidate.get("project_id") or ""),
                    origin_key or candidate["id"],
                    new_hash or utc_now(),
                )
                existing = None
            else:
                return existing
        existing_meta = dict((existing or {}).get("metadata") or {})
        if (
            existing
            and existing.get("status") in {"candidate", "duplicate"}
            and str(candidate.get("status") or "candidate") == "candidate"
        ):
            existing_src = str(existing.get("source_type") or "").strip().lower()
            incoming_src = str(candidate.get("source_type") or "").strip().lower()
            # Ask vs MCP: one fact, one card. Do not recast the channel.
            if existing_src in {"chat", "mcp"} and incoming_src in {"chat", "mcp"} and existing_src != incoming_src:
                return existing
        if (
            existing
            and existing.get("status") in {"candidate", "duplicate"}
            and str(candidate.get("status") or "candidate") == "candidate"
            and incoming_meta.get("duplicate")
            and str(incoming_meta.get("duplicate_kind") or "") == "candidate"
            and not existing_meta.get("duplicate")
        ):
            # Same queue id as an unmarked original: keep the original so
            # "Reject duplicates" cannot wipe the only copy that should become memory.
            return existing
        retry = dict(existing_meta.get("auto_capture") or {})
        if existing and retry.get("state") == "retry":
            # The turn captured again while its write waits for a retry: the attempts go on counting.
            candidate["metadata"] = {**dict(candidate.get("metadata") or {}), "auto_capture": retry}
        source_col = str(candidate.get("source_type") or "manual").strip() or "manual"
        candidate["source_type"] = source_col
        values = (candidate["project_id"], source_col, candidate["status"], candidate["updated_at"], json.dumps(candidate, sort_keys=True), candidate["id"])
        # Write only over the row as it was read: another process may have decided it, or
        # scheduled a retry of its auto capture, since then.
        with self._connect() as conn:
            if existing is None:
                cursor = conn.execute(
                    "INSERT INTO memory_candidates(project_id, source_type, status, updated_at, payload, id) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                    values,
                )
            else:
                cursor = conn.execute(
                    f"UPDATE memory_candidates SET project_id = ?, source_type = ?, status = ?, updated_at = ?, payload = ? "
                    f"WHERE id = ? AND status = ? AND {_RETRY_STATE} IS ?",
                    (*values, existing.get("status"), dict(dict(existing.get("metadata") or {}).get("auto_capture") or {}).get("state")),
                )
        if cursor.rowcount == 0:
            stored = self.get_memory_candidate(candidate["id"])
            if stored is None:
                return self.upsert_memory_candidate(candidate)
            _LOG.info("memory candidate %s changed while it was saved (now %s); kept as stored", candidate["id"], stored.get("status"))
            return stored
        return candidate

    def find_memory_candidate_by_origin(self, project_id: str, origin_key: str) -> dict[str, Any] | None:
        """The decided candidate of an origin (else a pending one); auto-capture closures that settle nothing are skipped."""
        key = str(origin_key or "").strip()
        if not key:
            return None
        pending: dict[str, Any] | None = None
        # A row waiting for its auto-capture retry holds no origin yet.
        for item in self.list_memory_candidates(project_id, status=None, limit=None, hide_retry=True):
            if candidate_origin_key(item) != key:
                continue
            if item.get("status") in {"promoted", "rejected"}:
                if auto_capture_outcome(item) in AUTO_CAPTURE_OPEN_OUTCOMES:
                    continue
                return item
            if pending is None:
                pending = item
        return pending

    def claim_holder(self, project_id: str, claim: str) -> dict[str, Any] | None:
        """A rejected candidate that keeps ``claim`` out of auto capture, or None.

        A person's reject and an undone auto capture hold the claim for good (until
        purged); a ``duplicate`` or ``held`` closure, and a reject of a card flagged
        as already in memory (Review's "Reject duplicates"), only while that node is
        active and current. Other auto-capture closures, a reject of a card that
        repeats another card, and TTL expiry hold nothing.
        """
        if not claim:
            return None
        for item in self.list_memory_candidates(project_id, "rejected", None):
            if candidate_claim_key(item) != claim:
                continue
            meta = dict(item.get("metadata") or {})
            outcome = auto_capture_outcome(item)
            if meta.get("auto_capture_undone"):
                return item
            stored_in_memory = not outcome and meta.get("duplicate") and meta.get("duplicate_kind") == "memory"
            if outcome in AUTO_CAPTURE_HOLDING_OUTCOMES or (not outcome and meta.get("dedup_held_by")) or stored_in_memory:
                target_id = dict(meta.get("auto_capture") or {}).get("target_id") or meta.get("dedup_held_by") or meta.get("duplicate_of")
                target = self.get_node(str(target_id or ""))
                if target is not None and target.status == "active" and not dict(target.metadata or {}).get("invalid_at"):
                    return item
                continue
            if not outcome and not meta.get("expired_by_ttl") and not meta.get("duplicate"):
                return item
        return None

    def candidate_capture_order(self, candidate_ids: Iterable[str]) -> dict[str, tuple[str, int]]:
        """When each row was captured: ``(created_at, rowid)``, the rowid ordering captures of one second."""
        ids = [candidate_id for candidate_id in candidate_ids if candidate_id]
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(f"SELECT id, {_CREATED_AT} AS created_at, rowid FROM memory_candidates WHERE id IN ({marks})", ids).fetchall()
        return {str(row["id"]): (str(row["created_at"]), int(row["rowid"])) for row in rows}

    def restatement_capture_order(self, node_id: str, outcomes: Iterable[str], since: str) -> dict[str, tuple[str, int]]:
        """When each row of any project that restated ``node_id`` at or after ``since`` was captured.

        A row restated it when its auto capture closed on it with one of ``outcomes``,
        or when it was accepted (in Review or by auto capture) by folding into it.
        ``since`` is when this node was written: an id written anew after its node was
        archived or deleted does not take the rows decided on the earlier node.
        """
        names = sorted(outcomes)
        marks = ", ".join("?" for _ in names)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, {_CREATED_AT} AS created_at, rowid FROM memory_candidates "
                "WHERE (json_extract(payload, '$.metadata.auto_capture.target_id') = ? "
                f"AND json_extract(payload, '$.metadata.auto_capture.outcome') IN ({marks}) "
                "AND json_extract(payload, '$.rejected_at') >= ?) "
                "OR (status = 'promoted' AND json_extract(payload, '$.promoted_node_id') = ? AND json_extract(payload, '$.metadata.dedup_merged') "
                "AND json_extract(payload, '$.promoted_at') >= ?)",
                [node_id, *names, since, node_id, since],
            ).fetchall()
        return {str(row["id"]): (str(row["created_at"]), int(row["rowid"])) for row in rows}

    def list_auto_capture_retries(self, due_at: str, limit: int) -> list[dict[str, Any]]:
        """Auto-capture atoms waiting for a retry whose ``next_at`` is at or before ``due_at``, earliest first."""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT payload FROM memory_candidates WHERE status = 'candidate' AND {_RETRY_STATE} = 'retry' "
                "AND json_extract(payload, '$.metadata.auto_capture.next_at') <= ? "
                "ORDER BY json_extract(payload, '$.metadata.auto_capture.next_at'), id LIMIT ?",
                (due_at, int(limit)),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    @staticmethod
    def _capture_queue_clause(templates: Iterable[str]) -> tuple[str, list[Any]]:
        """Open capture atoms of ``templates`` that no retry waits on, every project."""
        names = sorted(templates)
        marks = ", ".join("?" for _ in names)
        return (
            f"status = 'candidate' AND json_extract(payload, '$.metadata.template') IN ({marks}) AND {_RETRY_STATE} IS NOT 'retry'",
            list(names),
        )

    def count_capture_queue(self, templates: Iterable[str]) -> int:
        clause, params = self._capture_queue_clause(templates)
        with self._connect() as conn:
            return int(conn.execute(f"SELECT count(*) FROM memory_candidates WHERE {clause}", params).fetchone()[0])

    def list_capture_queue(self, templates: Iterable[str], after: tuple[str, str] | None, limit: int) -> list[dict[str, Any]]:
        """The next ``limit`` open capture atoms in ``(created_at, id)`` order, after the keyset ``after``."""
        clause, params = self._capture_queue_clause(templates)
        if after is not None:
            clause += f" AND ({_CREATED_AT}, id) > (?, ?)"
            params.extend(after)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT payload FROM memory_candidates WHERE {clause} ORDER BY {_CREATED_AT}, id LIMIT ?", (*params, int(limit)),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def count_auto_capture_outcomes_since(self, since: str, project_id: str | None = None) -> dict[str, int]:
        """Rows per ``metadata.auto_capture.outcome`` decided since ``since`` (ISO), and ``retry``: rows waiting for a retry now."""
        outcome = "json_extract(payload, '$.metadata.auto_capture.outcome')"
        decided_at = "COALESCE(json_extract(payload, '$.rejected_at'), json_extract(payload, '$.promoted_at'))"
        # updated_at is never before the decision, so it cheaply narrows the rows whose payload is read.
        sql = (
            f"SELECT COALESCE({outcome}, {_RETRY_STATE}) AS outcome, count(*) AS n FROM memory_candidates"
            f" WHERE ((status = 'candidate' AND {_RETRY_STATE} = 'retry') OR (updated_at >= ? AND {outcome} IS NOT NULL AND {decided_at} >= ?))"
        )
        params: list[Any] = [since, since]
        if project_id:
            sql += " AND project_id = ?"
            params.append(project_id)
        with self._connect() as conn:
            rows = conn.execute(sql + " GROUP BY 1", params).fetchall()
        return {str(row["outcome"]): int(row["n"]) for row in rows}

    def release_auto_capture_retries(self) -> int:
        """Rows waiting for an auto-capture retry lose the mark: they are plain Review cards again."""
        now = utc_now()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE memory_candidates SET payload = json_set(json_remove(payload, '$.metadata.auto_capture'), '$.updated_at', ?), updated_at = ? "
                f"WHERE status = 'candidate' AND {_RETRY_STATE} = 'retry'",
                (now, now),
            )
        return cursor.rowcount

    def get_memory_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM memory_candidates WHERE id = ?", (candidate_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def delete_memory_candidate(self, candidate_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM memory_candidates WHERE id = ?", (candidate_id,))
        return cursor.rowcount > 0

    def _memory_candidate_filter_clauses(
        self,
        project_id: str | None = None,
        status: str | None = "candidate",
        *,
        source_type: str | None = None,
        duplicate: bool | None = None,
        duplicate_kind: str | None = None,
        revision: bool | None = None,
        hide_retry: bool = False,
    ) -> tuple[list[str], list[Any]]:
        """``hide_retry`` leaves out the rows waiting for an auto-capture retry whatever the status (``candidate`` always does)."""
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if status == "candidate" or hide_retry:
            # An auto-capture atom waiting for a retry of its write is no Review card.
            clauses.append(f"{_RETRY_STATE} IS NOT 'retry'")
        if source_type:
            # Prefer payload.source_type — that is what the review UI displays.
            clauses.append(
                "COALESCE("
                "NULLIF(TRIM(COALESCE(json_extract(payload, '$.source_type'), '')), ''), "
                "NULLIF(TRIM(source_type), ''), "
                "'manual') = ?"
            )
            params.append(str(source_type))
        if duplicate is True:
            clauses.append(
                "json_extract(payload, '$.metadata.duplicate') IS NOT NULL "
                "AND json_extract(payload, '$.metadata.duplicate') != 0 "
                "AND json_extract(payload, '$.metadata.duplicate') != 'false'"
            )
        elif duplicate is False:
            clauses.append(
                "(json_extract(payload, '$.metadata.duplicate') IS NULL "
                "OR json_extract(payload, '$.metadata.duplicate') = 0 "
                "OR json_extract(payload, '$.metadata.duplicate') = 'false')"
            )
        kind = str(duplicate_kind or "").strip().lower()
        if kind in {"memory", "candidate"}:
            clauses.append("json_extract(payload, '$.metadata.duplicate_kind') = ?")
            params.append(kind)
        if revision is True:
            clauses.append(
                "json_extract(payload, '$.metadata.revision') IS NOT NULL "
                "AND json_extract(payload, '$.metadata.revision') != 0 "
                "AND json_extract(payload, '$.metadata.revision') != 'false'"
            )
        elif revision is False:
            clauses.append(
                "(json_extract(payload, '$.metadata.revision') IS NULL "
                "OR json_extract(payload, '$.metadata.revision') = 0 "
                "OR json_extract(payload, '$.metadata.revision') = 'false')"
            )
        return clauses, params

    def list_memory_candidates(
        self,
        project_id: str | None = None,
        status: str | None = "candidate",
        limit: int | None = 50,
        *,
        offset: int = 0,
        source_type: str | None = None,
        duplicate: bool | None = None,
        duplicate_kind: str | None = None,
        revision: bool | None = None,
        hide_retry: bool = False,
    ) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM memory_candidates"
        clauses, params = self._memory_candidate_filter_clauses(
            project_id,
            status,
            source_type=source_type,
            duplicate=duplicate,
            duplicate_kind=duplicate_kind,
            revision=revision,
            hide_retry=hide_retry,
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
            if offset and int(offset) > 0:
                sql += " OFFSET ?"
                params.append(int(offset))
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def count_memory_candidates_filtered(
        self,
        project_id: str | None = None,
        status: str | None = "candidate",
        *,
        source_type: str | None = None,
        duplicate: bool | None = None,
        duplicate_kind: str | None = None,
        revision: bool | None = None,
        hide_retry: bool = False,
    ) -> int:
        sql = "SELECT COUNT(*) AS n FROM memory_candidates"
        clauses, params = self._memory_candidate_filter_clauses(
            project_id,
            status,
            source_type=source_type,
            duplicate=duplicate,
            duplicate_kind=duplicate_kind,
            revision=revision,
            hide_retry=hide_retry,
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._connect() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
        return int(row["n"] or 0) if row else 0

    def list_memory_candidate_sources(
        self,
        project_id: str | None = None,
        status: str | None = None,
        *,
        duplicate: bool | None = None,
        hide_retry: bool = False,
    ) -> list[dict[str, Any]]:
        # Prefer payload.source_type so the dropdown matches the chips on cards.
        src_expr = (
            "COALESCE("
            "NULLIF(TRIM(COALESCE(json_extract(payload, '$.source_type'), '')), ''), "
            "NULLIF(TRIM(source_type), ''), "
            "'manual')"
        )
        sql = f"SELECT {src_expr} AS src, COUNT(*) AS n FROM memory_candidates"
        clauses, params = self._memory_candidate_filter_clauses(
            project_id, status, duplicate=duplicate, hide_retry=hide_retry
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " GROUP BY src ORDER BY n DESC, src ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            {"id": str(row["src"] or "manual"), "count": int(row["n"] or 0)}
            for row in rows
            if str(row["src"] or "").strip()
        ]

    def iter_memory_candidate_ids(self, project_id: str | None = None, status: str | None = "candidate") -> list[str]:
        sql = "SELECT id FROM memory_candidates"
        params: list[Any] = []
        clauses = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC"
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [str(row["id"]) for row in rows]

    def count_memory_candidates_by_status(self, project_id: str | None = None) -> dict[str, int]:
        sql = "SELECT status, COUNT(*) AS n FROM memory_candidates"
        params: list[Any] = []
        if project_id:
            sql += " WHERE project_id = ?"
            params.append(project_id)
        sql += " GROUP BY status"
        counts = {"candidate": 0, "promoted": 0, "rejected": 0}
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            for row in rows:
                key = str(row["status"] or "")
                counts[key] = int(row["n"] or 0)
            retry_sql = f"SELECT COUNT(*) AS n FROM memory_candidates WHERE status = 'candidate' AND {_RETRY_STATE} = 'retry'"
            if project_id:
                retry_sql += " AND project_id = ?"
            # Rows waiting for an auto-capture retry are not pending review.
            counts["candidate"] -= int(conn.execute(retry_sql, tuple(params)).fetchone()["n"] or 0)
            dup_sql = (
                "SELECT COUNT(*) AS n FROM memory_candidates "
                "WHERE status = 'candidate' "
                "AND json_extract(payload, '$.metadata.duplicate') IS NOT NULL "
                "AND json_extract(payload, '$.metadata.duplicate') != 0 "
                "AND json_extract(payload, '$.metadata.duplicate') != 'false'"
            )
            dup_params: list[Any] = []
            if project_id:
                dup_sql = (
                    "SELECT COUNT(*) AS n FROM memory_candidates "
                    "WHERE project_id = ? AND status = 'candidate' "
                    "AND json_extract(payload, '$.metadata.duplicate') IS NOT NULL "
                    "AND json_extract(payload, '$.metadata.duplicate') != 0 "
                    "AND json_extract(payload, '$.metadata.duplicate') != 'false'"
                )
                dup_params = [project_id]
            try:
                duplicates = int(conn.execute(dup_sql, tuple(dup_params)).fetchone()["n"] or 0)
            except Exception:
                duplicates = 0
                for item in self.list_memory_candidates(project_id, "candidate", min(500, max(counts.get("candidate", 0), 1))):
                    if (item.get("metadata") or {}).get("duplicate"):
                        duplicates += 1
            rev_sql = (
                "SELECT COUNT(*) AS n FROM memory_candidates "
                "WHERE status = 'candidate' "
                "AND json_extract(payload, '$.metadata.revision') IS NOT NULL "
                "AND json_extract(payload, '$.metadata.revision') != 0 "
                "AND json_extract(payload, '$.metadata.revision') != 'false'"
            )
            rev_params: list[Any] = []
            if project_id:
                rev_sql = (
                    "SELECT COUNT(*) AS n FROM memory_candidates "
                    "WHERE project_id = ? AND status = 'candidate' "
                    "AND json_extract(payload, '$.metadata.revision') IS NOT NULL "
                    "AND json_extract(payload, '$.metadata.revision') != 0 "
                    "AND json_extract(payload, '$.metadata.revision') != 'false'"
                )
                rev_params = [project_id]
            try:
                revisions = int(conn.execute(rev_sql, tuple(rev_params)).fetchone()["n"] or 0)
            except Exception:
                revisions = 0
                for item in self.list_memory_candidates(project_id, "candidate", min(500, max(counts.get("candidate", 0), 1))):
                    if (item.get("metadata") or {}).get("revision"):
                        revisions += 1
        return {
            "pending": int(counts.get("candidate") or 0),
            "accepted": int(counts.get("promoted") or 0),
            "rejected": int(counts.get("rejected") or 0),
            "duplicate": duplicates,
            "revision": revisions,
            "total": int(counts.get("candidate") or 0) + int(counts.get("promoted") or 0) + int(counts.get("rejected") or 0),
        }

    def transition_memory_candidate(self, candidate: dict[str, Any], *, expected: str) -> dict[str, Any]:
        """Write ``candidate`` (its new status and payload) only while the stored row is still in ``expected`` status.

        Compare-and-swap for every status change (auto capture, Review accept/reject,
        TTL sweep): a row another path decided in between is never overwritten, and
        ``CandidateStatusChanged`` is raised instead. The evidence is redacted: rows
        captured before it was redacted at capture keep no secret once decided.
        """
        candidate = dict(candidate)
        meta = dict(candidate.get("metadata") or {})
        if "evidence" in meta:
            candidate["metadata"] = {**meta, "evidence": _sanitize_payload(meta["evidence"])[0]}
        candidate["updated_at"] = utc_now()
        source_col = str(candidate.get("source_type") or "manual").strip() or "manual"
        candidate["source_type"] = source_col
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE memory_candidates SET status = ?, source_type = ?, updated_at = ?, payload = ? WHERE id = ? AND status = ?",
                (candidate["status"], source_col, candidate["updated_at"], json.dumps(candidate, sort_keys=True), candidate["id"], expected),
            )
        if cursor.rowcount == 0:
            _LOG.info("memory candidate %s is no longer %s; %s not written", candidate["id"], expected, candidate["status"])
            raise CandidateStatusChanged(f"memory candidate {candidate['id']} is no longer {expected}")
        return candidate

    def update_memory_candidate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        candidate = dict(candidate)
        candidate["updated_at"] = utc_now()
        source_col = str(candidate.get("source_type") or "manual").strip() or "manual"
        candidate["source_type"] = source_col
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO memory_candidates(id, project_id, source_type, status, updated_at, payload) VALUES (?, ?, ?, ?, ?, ?)",
                (candidate["id"], candidate["project_id"], source_col, candidate["status"], candidate["updated_at"], json.dumps(candidate, sort_keys=True)),
            )
        return candidate
