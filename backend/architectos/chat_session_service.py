"""Chat-session finalization, idle handling and per-turn memory capture.

Extracted from ``service.py``. Covers session activation/finalization, the idle
loop, session summarisation, the "keeper" candidate-capture helpers that turn
chat turns into memory candidates, plus the chat context pack, assistant-message
favorites, and the keeper retry entry point. Depends only on leaf modules,
never on ``service`` itself, so it introduces no import cycle. Repository
access, providers and council orchestration are reached through ``self`` via
the MRO on :class:`ArchitectOSService`.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, TypeGuard

from .adapters_base import is_local_memory_stub_text
from .candidate_identity import AUTO_CAPTURE_MODE, candidate_claim_key, candidate_origin_key, candidate_statement
from .capture_noise import split_harness_prompt, statement_noise
from .chat_memory import (
    collapse_similar_facts,
    evaluate_chat_turn,
    facts_from_markdown_summary,
    infer_fact_subject,
)
from .fact_signals import KEEP_REQUEST_SIGNALS
from .ingestion_candidates import DedupTargetChanged
from .mcp_server import MCP_BIND_FILENAME, read_mcp_bind_project_id
from .memory_capture import annotate_fact, auto_threshold, filter_facts_for_policy
from .memory_dedup import replacement_allowed, source_hash
from .models import MemoryNode, owned_by, stable_id, utc_now
from .storage import sanitize_text
from .storage_candidates import CandidateStatusChanged
from .usage import estimate_tokens_from_text

_LOG = logging.getLogger("architectos.service")
AGENT_TURN_RETENTION_DAYS = 30
# Pause before the next attempt after the 1st..4th failed auto-capture write; the 5th failure drops the atom.
AUTO_CAPTURE_RETRY_MINUTES = (1, 5, 15, 60)
# Auto-capture outcomes the capture stats count as saved, and the dropped ones per reason shown.
AUTO_CAPTURE_SAVED_OUTCOMES = ("written", "beside", "folded")
# Auto-capture closures that restate their target: a later one confirms the target's value.
AUTO_CAPTURE_RESTATING_OUTCOMES = ("duplicate", "held")
AUTO_CAPTURE_SKIP_REASONS = {
    "duplicate": ("duplicate", "held", "claim_held"),
    "conflict": ("conflict",),
    "low_confidence": ("low_confidence",),
    "other": ("type", "missing_source_ref", "stale", "write_failed"),
    "noise": ("noise",),
}


class UndoConflict(ValueError):
    """An undo of a replacement that a later change built on: a later replacement (undo that one first) or a change of its node."""


def nearest_rank(ordered: list[float], q: float) -> float:
    """Nearest-rank percentile of an already sorted list (0.0 when empty)."""
    if not ordered:
        return 0.0
    return round(ordered[max(0, math.ceil(q * len(ordered)) - 1)], 1)


def _latency(turns: list[dict[str, Any]]) -> dict[str, float]:
    ordered = sorted(float(turn["total_ms"]) for turn in turns)
    return {"p50": nearest_rank(ordered, 0.5), "p95": nearest_rank(ordered, 0.95)}


class ChatSessionServiceMixin:
    """Chat-session lifecycle finalization and per-turn memory capture."""

    def finalize_chat_session(
        self,
        chat_id: str,
        *,
        force: bool = False,
        trigger: str = "manual",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Close an active chat session and enqueue per-fact review candidates (summary is context-only)."""
        chat = self.repository.get_chat(chat_id)
        if not chat:
            raise ValueError("chat not found")
        chat = dict(chat)
        caller_project_id = str(chat.get("project_id") or project_id or "").strip() or None
        actual_project_id = caller_project_id or "architectos"
        life = self.memory_lifecycle.settings()
        policy = self.memory_capture_settings()
        mode = policy["chat_memory_mode"]
        if mode == "off" and not force and trigger != "manual":
            return {"chat": chat, "candidate": None, "skipped": True, "reason": "memory_capture=off"}

        all_messages = list(chat.get("messages") or [])
        start_index = max(0, min(int(chat.get("session_start_message_index") or 0), len(all_messages)))
        session_messages = all_messages[start_index:]
        messages = [m for m in session_messages if str(m.get("text") or "").strip()]
        if len(messages) < 2:
            self._record_keeper_event(
                actual_project_id,
                chat_id,
                "session_keeper",
                "skipped",
                "Skipped session summary: chat has no complete turn yet.",
                {"trigger": trigger},
            )
            return {"chat": chat, "candidate": None, "skipped": True, "reason": "empty_chat"}

        status = str(chat.get("session_status") or "active")
        if status == "complete" and not force:
            return {"chat": chat, "candidate": None, "skipped": True, "reason": "already_complete"}

        with self._chat_finalize_lock:
            if chat_id in self._chat_finalize_inflight:
                return {"chat": chat, "candidate": None, "skipped": True, "reason": "in_progress"}
            self._chat_finalize_inflight.add(chat_id)

        try:
            chat["session_status"] = "finalizing"
            chat = self.repository.upsert_chat(chat)
            revision = max(1, int(chat.get("session_revision") or 1))
            summary = self._summarize_chat_session(chat, session_messages=session_messages)
            if not summary.get("has_facts"):
                current = self.repository.get_chat(chat_id) or chat
                if int(current.get("session_revision") or 1) == revision and str(current.get("session_status") or "") == "finalizing":
                    current["session_status"] = "complete"
                    current["session_finalized_at"] = utc_now()
                    current["session_finalize_trigger"] = trigger
                    current["session_finalized_message_index"] = len(all_messages)
                    chat = self.repository.upsert_chat(current)
                else:
                    chat = current
                self.repository.upsert_chat_context_summary({
                    "chat_id": chat_id,
                    "project_id": actual_project_id,
                    "summary_type": "session_summary",
                    "summary_text": str(summary.get("text") or ""),
                    "covered_until": utc_now(),
                    "metadata": {"trigger": trigger, "revision": revision, "empty": True, "start_message_index": start_index, "end_message_index": len(all_messages)},
                })
                self.repository.upsert_chat_context_summary({
                    "chat_id": chat_id,
                    "project_id": actual_project_id,
                    "summary_type": f"session_summary:{revision}",
                    "summary_text": str(summary.get("text") or ""),
                    "covered_until": utc_now(),
                    "metadata": {"trigger": trigger, "revision": revision, "empty": True, "start_message_index": start_index, "end_message_index": len(all_messages)},
                })
                self._record_keeper_event(
                    actual_project_id,
                    chat_id,
                    "session_keeper",
                    "skipped",
                    "Session closed without durable facts for the candidate queue.",
                    {"trigger": trigger, "revision": revision},
                )
                return {"chat": chat, "candidate": None, "skipped": True, "reason": "no_durable_facts", "summary": summary}

            facts = list(summary.get("facts") or [])
            # In auto the dedup gate drops what MCP already stored; skipping by origin would also skip
            # a fact whose MCP node was replaced since.
            skip_ask_card = policy["mode"] != AUTO_CAPTURE_MODE and self._facts_already_captured_as_mcp(actual_project_id, facts)
            saved = None
            atoms: list[dict[str, Any]] = []
            # mode=off: the session still closes with a context-only summary,
            # but nothing enters memory or the Review Queue without an explicit save.
            if not skip_ask_card and policy["mode"] != "off":
                atoms = self._enqueue_session_fact_atoms(
                    actual_project_id,
                    chat_id,
                    revision,
                    facts,
                    mode=mode,
                    trigger=trigger,
                    caller_project_id=caller_project_id,
                )
                if not atoms and summary.get("has_facts"):
                    candidate = {
                        "id": stable_id("candidate", actual_project_id, "chat_session_summary", chat_id, str(revision)),
                        "project_id": actual_project_id,
                        "source_type": "chat",
                        "source_ref": chat_id,
                        "label": f"Chat session {revision}: {str(chat.get('title') or chat_id)[:64]}",
                        "type": str(summary.get("type") or "Lesson"),
                        "scope": "project",
                        "text": str(summary.get("text") or "").strip(),
                        "confidence": float(summary.get("confidence") or 0.72),
                        "metadata": {
                            "chat_id": chat_id,
                            "template": "chat_session_summary",
                            "source": "session_keeper",
                            "source_type": "chat",
                            "trigger": trigger,
                            "session_revision": revision,
                            "session_start_message_index": start_index,
                            "session_end_message_index": len(all_messages),
                            "message_count": len(messages),
                            "facts": facts[:12],
                            "chat_memory_mode": mode,
                        },
                    }
                    prepared = self.ingestion_engine.prepare_candidates(actual_project_id, [candidate], 1)
                    saved = self.repository.upsert_memory_candidate(prepared[0]) if prepared else None
            if skip_ask_card or saved or atoms:
                self.ingestion_engine.retire_autoscan_chat_dumps(actual_project_id, chat_id)
            if skip_ask_card:
                self._record_keeper_event(
                    actual_project_id,
                    chat_id,
                    "session_keeper",
                    "skipped",
                    "Skipped Ask summary: the same facts are already queued as MCP.",
                    {"trigger": trigger, "revision": revision},
                )
            elif saved:
                promoted = self._maybe_auto_accept_chat_candidate(saved, policy, caller_project_id=caller_project_id)
                if self._auto_saved(promoted):
                    self._record_keeper_event(
                        actual_project_id,
                        chat_id,
                        "session_keeper",
                        "auto_accepted",
                        f"Auto-accepted session summary: {saved.get('label')}",
                        {"candidate_id": saved.get("id"), "node_id": (promoted.get("memory") or {}).get("id"), "trigger": trigger},
                    )
                elif not promoted:
                    self._record_keeper_event(
                        actual_project_id,
                        chat_id,
                        "session_keeper",
                        "candidate_created",
                        f"Created session summary candidate: {saved.get('label')}",
                        {"candidate_id": saved.get("id"), "trigger": trigger, "revision": revision},
                    )
            elif not atoms:
                self._record_keeper_event(
                    actual_project_id,
                    chat_id,
                    "session_keeper",
                    "skipped",
                    "Skipped session facts: duplicate or low-value candidate.",
                    {"trigger": trigger, "revision": revision},
                )

            self.repository.upsert_chat_context_summary({
                "chat_id": chat_id,
                "project_id": actual_project_id,
                "summary_type": "session_summary",
                "summary_text": str(summary.get("text") or ""),
                "covered_until": utc_now(),
                "metadata": {"trigger": trigger, "revision": revision, "candidate_id": (saved or {}).get("id")},
            })
            self.repository.upsert_chat_context_summary({
                "chat_id": chat_id,
                "project_id": actual_project_id,
                "summary_type": f"session_summary:{revision}",
                "summary_text": str(summary.get("text") or ""),
                "covered_until": utc_now(),
                "metadata": {
                    "trigger": trigger,
                    "revision": revision,
                    "candidate_id": (saved or {}).get("id"),
                    "start_message_index": start_index,
                    "end_message_index": len(all_messages),
                },
            })
            current = self.repository.get_chat(chat_id) or chat
            if int(current.get("session_revision") or 1) == revision and str(current.get("session_status") or "") == "finalizing":
                current["session_status"] = "complete"
                current["session_finalized_at"] = utc_now()
                current["session_finalize_trigger"] = trigger
                current["session_finalized_message_index"] = len(all_messages)
                chat = self.repository.upsert_chat(current)
            else:
                # A new message reopened the chat while the previous revision was being summarized.
                chat = current
            return {"chat": chat, "candidate": saved, "atoms": atoms, "skipped": saved is None and not atoms, "summary": summary, "trigger": trigger}
        except Exception as exc:  # noqa: BLE001 - keep chat usable if summarization fails
            _LOG.warning("chat session finalize failed for %s: %s", chat_id, exc)
            chat["session_status"] = "active"
            chat = self.repository.upsert_chat(chat)
            self._record_keeper_event(
                actual_project_id,
                chat_id,
                "session_keeper",
                "error",
                f"Session finalize failed: {exc}",
                {"trigger": trigger},
            )
            raise
        finally:
            with self._chat_finalize_lock:
                self._chat_finalize_inflight.discard(chat_id)

    def _facts_already_captured_as_mcp(self, project_id: str, facts: list[dict[str, Any]]) -> bool:
        """True when every durable fact is already a pending/promoted MCP candidate."""
        keyed = [str(fact.get("text") or "").strip() for fact in facts if len(str(fact.get("text") or "").strip()) >= 18]
        if not keyed:
            return False
        owned = 0
        for text in keyed:
            origin = candidate_origin_key({
                "source_type": "mcp",
                "metadata": {"template": "mcp_turn_atom", "fact_key": sanitize_text(text)[0]},
            })
            existing = self.repository.find_memory_candidate_by_origin(project_id, origin) if origin else None
            if existing and str(existing.get("source_type") or "") == "mcp":
                owned += 1
        return owned == len(keyed)

    def _enqueue_session_fact_atoms(
        self,
        project_id: str,
        chat_id: str,
        revision: int,
        facts: list[dict[str, Any]],
        *,
        mode: str,
        trigger: str,
        source_type: str = "chat",
        template: str = "chat_session_atom",
        id_kind: str = "chat_session_atom",
        caller_project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """One candidate per durable fact, not one blob for the whole chat.

        The capture policy decides whether each atom is written or dropped at
        once (``mode=auto``) or waits in the Review Queue (``mode=review``). In
        ``auto`` every fact reaches the dedup gate: similar facts of one turn are
        not collapsed first (a negation or a changed value is another fact).
        """
        policy = self.memory_capture_settings()
        if policy["mode"] == "off":
            return []
        auto = policy["mode"] == AUTO_CAPTURE_MODE
        facts = filter_facts_for_policy(list(facts or []), policy)
        if not auto:
            facts = collapse_similar_facts(facts, limit=12)
        saved_atoms: list[dict[str, Any]] = []
        origin = "mcp" if source_type == "mcp" else "session_keeper"
        from_mcp = source_type == "mcp"
        label_prefix = "MCP fact" if from_mcp else "Chat fact"
        body_prefix = (
            "Durable fact captured from an MCP agent turn (not a full transcript)."
            if from_mcp
            else "Durable fact extracted from Ask (not a full transcript)."
        )
        for raw_fact in facts[:12]:
            fact = annotate_fact(raw_fact)
            fact_text = str(fact.get("text") or "").strip()
            if len(fact_text) < 18:
                continue
            # Redacted before the cut, as the evidence is: a key cut in two may no longer look like one.
            label_seed = sanitize_text(fact_text)[0][:72]
            fact_subject = str(fact.get("subject") or "").strip() or infer_fact_subject(fact_text)
            candidate = {
                # The whole statement: two facts of one turn that share a long opening are two candidates.
                "id": stable_id("candidate", project_id, id_kind, chat_id, str(revision), fact_text),
                "project_id": project_id,
                "source_type": source_type,
                "source_ref": chat_id,
                "label": f"{label_prefix}: {label_seed}",
                "type": str(fact.get("type") or "Lesson"),
                "scope": str(fact.get("scope") or "project"),
                "text": f"{body_prefix}\n\n{fact_text}".strip(),
                "confidence": float(fact.get("confidence") or 0.74),
                "metadata": {
                    "chat_id": chat_id,
                    "template": template,
                    "source": origin,
                    "source_type": source_type,
                    # The whole statement, redacted as the candidate text is (metadata is stored as given).
                    "fact_key": sanitize_text(fact_text)[0],
                    "fact_source": fact.get("source") or "session",
                    "kind": fact.get("kind") or "project",
                    # Redacted before the cut: a secret cut in two keeps a prefix too short to be redacted.
                    "evidence": sanitize_text(str(fact.get("evidence") or fact_text))[0][:240],
                    # A request to keep the fact the person made in their own words, also when the fact restates them.
                    "capture_signals": list(dict.fromkeys([*(fact.get("signals") or []), *(fact.get("requested") or [])])),
                    "trigger": trigger,
                    "session_revision": revision,
                    "chat_memory_mode": mode,
                    **({"fact_subject": fact_subject} if fact_subject else {}),
                    **({"capture_mode": AUTO_CAPTURE_MODE} if auto else {}),
                },
            }
            prepared = self.ingestion_engine.prepare_candidates(project_id, [candidate], 1)
            if not prepared:
                continue
            saved = self.repository.upsert_memory_candidate(prepared[0])
            if not saved:
                continue
            promoted = self._maybe_auto_accept_chat_candidate(saved, policy, caller_project_id=caller_project_id)
            # Written, dropped or left for review: the stored row tells (auto-accept may also have closed it).
            saved = self.repository.get_memory_candidate(str(saved.get("id") or "")) or saved
            if self._auto_saved(promoted):
                self._record_keeper_event(
                    project_id,
                    chat_id,
                    "session_keeper",
                    "auto_accepted",
                    f"Auto-accepted session fact: {saved.get('label')}",
                    {
                        "candidate_id": saved.get("id"),
                        "node_id": (promoted.get("memory") or {}).get("id"),
                        "trigger": trigger,
                        "revision": revision,
                        "template": str((saved.get("metadata") or {}).get("template") or "chat_session_atom"),
                    },
                )
            elif str(saved.get("status") or "") == "candidate" and not self._waits_for_retry(saved):
                self._record_keeper_event(
                    project_id,
                    chat_id,
                    "session_keeper",
                    "candidate_created",
                    f"Created session fact candidate: {saved.get('label')}",
                    {"candidate_id": saved.get("id"), "trigger": trigger, "revision": revision, "template": template},
                )
            saved_atoms.append(saved)
        if saved_atoms:
            self.ingestion_engine.refresh_candidate_duplicate_flags(project_id)
            saved_atoms = [
                self.repository.get_memory_candidate(str(item.get("id") or "")) or item
                for item in saved_atoms
            ]
        return saved_atoms

    def _activate_chat_session(self, chat: dict[str, Any]) -> dict[str, Any]:
        """Reopen a finalized/idle chat when the user continues the conversation."""
        chat = dict(chat)
        status = str(chat.get("session_status") or "active")
        chat.setdefault("session_revision", 1)
        chat.setdefault("last_activity_at", chat.get("updated_at") or chat.get("created_at") or utc_now())
        if status in {"complete", "finalizing"}:
            finalized_index = int(chat.get("session_finalized_message_index") or len(chat.get("messages") or []))
            chat["session_status"] = "active"
            chat["session_revision"] = max(1, int(chat.get("session_revision") or 1)) + 1
            chat["session_start_message_index"] = max(0, min(finalized_index, len(chat.get("messages") or [])))
            chat.pop("session_finalized_at", None)
            chat.pop("session_finalize_trigger", None)
        else:
            chat["session_status"] = "active"
        return chat

    def _chat_session_idle_loop(self, *, initial_delay_s: float = 90.0, interval_s: float = 60.0) -> None:
        """Finalize idle chat sessions so memory candidates are created after the conversation ends.

        Also replays agent-hook captures spooled while the app was closed: at
        start and on every sweep (see ``hook_maintenance``), and retries the
        auto-capture writes that are due (``retry_auto_capture``).
        """
        self.hook_maintenance()
        if self._chat_session_stop.wait(initial_delay_s):
            return
        while not self._chat_session_stop.is_set():
            try:
                self._finalize_idle_chat_sessions()
            except Exception as exc:  # noqa: BLE001 - background worker must not crash the app
                _LOG.warning("chat session idle sweep failed: %s", exc)
            try:
                self.retry_auto_capture()
            except Exception as exc:  # noqa: BLE001 - background worker must not crash the app
                _LOG.warning("auto capture retry sweep failed: %s", exc)
            self.hook_maintenance()
            if self._chat_session_stop.wait(interval_s):
                return

    def _finalize_idle_chat_sessions(self) -> dict[str, Any]:
        life = self.memory_lifecycle.settings()
        idle_minutes = int(life.get("chat_session_idle_minutes") or 0)
        if idle_minutes <= 0:
            return {"finalized": 0, "idle_minutes": idle_minutes, "disabled": True}
        if self.memory_capture_settings()["chat_memory_mode"] == "off":
            return {"finalized": 0, "idle_minutes": idle_minutes, "disabled": True}
        now = datetime.now(timezone.utc)
        finalized = 0
        for chat in self.repository.list_chats(None)[:200]:
            chat_id = str(chat.get("id") or "")
            if not chat_id:
                continue
            if str(chat.get("session_status") or "active") != "active":
                continue
            messages = [m for m in (chat.get("messages") or []) if str(m.get("text") or "").strip()]
            if len(messages) < 2:
                continue
            raw = str(chat.get("last_activity_at") or chat.get("updated_at") or "")
            then = self.memory_lifecycle._parse_time(raw) if raw else now
            age_minutes = max(0.0, (now - then).total_seconds() / 60.0)
            if age_minutes < idle_minutes:
                continue
            try:
                result = self.finalize_chat_session(chat_id, trigger="idle")
                if not result.get("skipped") or result.get("candidate"):
                    finalized += 1
            except Exception as exc:  # noqa: BLE001 - continue sweeping other chats
                _LOG.warning("idle finalize failed for %s: %s", chat_id, exc)
        return {"finalized": finalized, "idle_minutes": idle_minutes}

    def _summarize_chat_session(self, chat: dict[str, Any], *, session_messages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Build a factual session summary for the memory candidate queue."""
        source_messages = list(session_messages) if session_messages is not None else list(chat.get("messages") or [])
        messages = [m for m in source_messages if str(m.get("text") or "").strip()]
        facts: list[dict[str, Any]] = []
        decisions: list[str] = []
        for index in range(1, len(messages)):
            if messages[index].get("role") != "assistant":
                continue
            user_text = self._nearest_user_message_before(messages, index)
            assistant_text = str(messages[index].get("text") or "")
            verdict = evaluate_chat_turn(user_text, assistant_text, mode="aggressive")
            for fact in list(verdict.facts or [])[:5]:
                text = str(fact.get("text") or "").strip()
                if not text:
                    continue
                # Keep who said it: the capture policy scores a person's own
                # line higher than text mined from a reply.
                entry = {"text": text, "type": str(fact.get("type") or "Lesson"), "source": str(fact.get("source") or "session")}
                if fact.get("subject"):
                    entry["subject"] = str(fact.get("subject") or "")
                facts.append(entry)
            decision = self._decision_log_line(user_text, assistant_text)
            if decision:
                decisions.append(decision.lstrip("- ").strip())

        # Deduplicate while preserving order.
        seen_facts: set[str] = set()
        unique_facts: list[dict[str, Any]] = []
        for fact in facts:
            key = str(fact.get("text") or "").lower()
            if key in seen_facts:
                continue
            seen_facts.add(key)
            unique_facts.append(fact)
        extraction: dict[str, Any] = {"extractor": "heuristic"}
        policy = self.memory_capture_settings()
        if policy.get("mode") != "off" and messages and self.llm_extractor_active(policy):
            # One call for the whole session: the transcript as the dialog, the
            # retrieval pack for the first question as "already known".
            user_part = "\n".join(str(m.get("text") or "").strip() for m in messages if m.get("role") == "user")
            assistant_part = "\n".join(str(m.get("text") or "").strip() for m in messages if m.get("role") != "user")
            first_user = next((str(m.get("text") or "") for m in messages if m.get("role") == "user"), "")
            try:
                known = self.context(first_user or user_part[:400], project_id=str(chat.get("project_id") or "architectos"), limit=8).get("hits") or []
            except Exception:  # noqa: BLE001 - the known block is advisory
                known = []
            llm_facts, extraction = self.extract_capture_facts(
                user_part, assistant_part, project_id=str(chat.get("project_id") or "architectos"), heuristic_facts=unique_facts,
                known_hits=known, chat_id=str(chat.get("id") or ""), trigger="session_summary", policy=policy,
            )
            if extraction.get("extractor") == "llm":
                unique_facts = llm_facts
        # In auto every fact atom reaches the dedup gate: a negation or a changed value is not collapsed away.
        auto = policy.get("mode") == AUTO_CAPTURE_MODE
        facts = unique_facts[:12] if auto else collapse_similar_facts(unique_facts, limit=12)
        decisions = list(dict.fromkeys(decisions))[:8]

        previous_summaries = [
            item for item in self.repository.list_chat_context_summaries(str(chat.get("id") or ""))
            if str(item.get("summary_type") or "").startswith("session_summary:")
        ]
        previous_summaries.sort(key=lambda item: int((item.get("metadata") or {}).get("revision") or 0))
        previous_context = "\n\n".join(
            str(item.get("summary_text") or "")[:1800]
            for item in previous_summaries[-3:]
            if str(item.get("summary_text") or "").strip()
        )

        transcript_lines: list[str] = []
        for msg in messages[-24:]:
            role = "User" if msg.get("role") == "user" else "Assistant"
            transcript_lines.append(f"{role}: {str(msg.get('text') or '').strip()[:1200]}")
        transcript = "\n".join(transcript_lines)

        llm_summary = ""
        if facts or decisions or len(messages) >= 4:
            prompt = (
                "Summarize this finished chat into durable project memory facts only.\n"
                "Return plain Markdown with these sections when applicable:\n"
                "## Facts\n"
                "## Decisions\n"
                "## Constraints / Rules\n"
                "## Open questions\n"
                "Omit chitchat, process talk, and tool names. Prefer short bullets.\n"
                "Summarize ONLY the new session transcript. Earlier summaries are context for continuity and "
                "deduplication: do not repeat their facts unless needed briefly to make a new fact understandable.\n"
                "Make the new summary understandable on its own.\n"
                "If nothing durable was decided, reply with exactly: NO_DURABLE_FACTS\n\n"
                f"Chat title: {chat.get('title') or ''}\n\n"
                f"Earlier session summaries (context only):\n{previous_context or '(none)'}\n\n"
                "New session transcript:\n"
                f"{transcript}"
            )
            try:
                res = self.run_ai({
                    "message": prompt,
                    "provider_id": "auto",
                    "role": "review",
                    "limit": 1,
                    "enable_tools": False,
                })
                llm_summary = str(res.get("text") or "").strip()
            except Exception as exc:  # noqa: BLE001 - fall back to heuristic summary
                _LOG.warning("session LLM summary failed: %s", exc)

        if llm_summary:
            for extra in facts_from_markdown_summary(llm_summary, limit=12):
                key = str(extra.get("text") or "").lower()
                if not key or key in seen_facts:
                    continue
                seen_facts.add(key)
                facts.append(extra)
            facts = facts[:12] if auto else collapse_similar_facts(facts, limit=12)

        if llm_summary and "NO_DURABLE_FACTS" in llm_summary.upper() and not facts and not decisions:
            return {"text": "No durable project facts found in this chat session.", "has_facts": False, "facts": [], "type": "Lesson", "confidence": 0.4}

        llm_has_structure = bool(
            llm_summary
            and "NO_DURABLE_FACTS" not in llm_summary.upper()
            and any(marker in llm_summary for marker in ("## Facts", "## Decisions", "## Constraints", "- "))
        )
        # Without extracted facts/decisions, only trust an explicitly structured LLM summary.
        if not facts and not decisions and llm_summary and not llm_has_structure:
            llm_summary = ""

        sections: list[str] = [
            f"Session {int(chat.get('session_revision') or 1)} summary for chat: {chat.get('title') or chat.get('id')}",
            "",
        ]
        if llm_summary and "NO_DURABLE_FACTS" not in llm_summary.upper():
            sections.append(llm_summary.strip())
        else:
            if facts:
                sections.append("## Facts")
                sections.extend(f"- {item['text']}" for item in facts)
            if decisions:
                sections.append("## Decisions")
                sections.extend(f"- {item}" for item in decisions)
            if not facts and not decisions:
                # Keep a compact heuristic digest so manual finalize still produces a reviewable candidate
                # when the chat is substantive but fact extraction is sparse.
                bullets = []
                for msg in messages:
                    if msg.get("role") != "user":
                        continue
                    text = " ".join(str(msg.get("text") or "").split())
                    if len(text) < 40:
                        continue
                    bullets.append(f"- {text[:220]}")
                if not bullets:
                    return {"text": "No durable project facts found in this chat session.", "has_facts": False, "facts": [], "type": "Lesson", "confidence": 0.4}
                sections.append("## Topics discussed")
                sections.extend(bullets[:8])

        summary_text = "\n".join(sections).strip()
        memory_type = "Decision" if decisions or any(item.get("type") == "Decision" for item in facts) else (
            "Constraint" if any(item.get("type") == "Constraint" for item in facts) else "Lesson"
        )
        has_facts = bool(facts or decisions or llm_has_structure)
        # Heuristic topic digests count as reviewable session candidates too.
        if not has_facts and "## Topics discussed" in summary_text:
            has_facts = True
        return {
            "text": summary_text,
            "has_facts": has_facts,
            "facts": facts,
            "extractor": extraction.get("extractor"),
            "type": memory_type,
            "confidence": 0.78 if facts or decisions else 0.62,
        }

    def _chat_for_agent_turn(self, project_id: str, chat_id: str, message: str) -> dict[str, Any]:
        chat = self.repository.get_chat(chat_id) if chat_id else None
        if chat:
            return chat
        now = utc_now()
        return {
            "id": chat_id or stable_id("chat", project_id, message[:60], utc_now()),
            "project_id": project_id,
            "title": message[:60] or "New council dialog",
            "messages": [],
            "favorite": False,
            "created_at": now,
            "last_activity_at": now,
            "session_status": "active",
            "session_revision": 1,
        }

    def _council_assistant_text(self, result: dict[str, Any]) -> str:
        synthesis = str(result.get("synthesis") or "").strip()
        if is_local_memory_stub_text(synthesis):
            synthesis = ""
        answers = result.get("answers") or []
        if synthesis:
            details = []
            for answer in answers:
                if not str(answer.get("text") or "").strip():
                    continue
                label = answer.get("label") or answer.get("provider_id") or "Model"
                details.append(f"<summary>{label}</summary>\n\n{answer.get('text')}")
            if len(details) > 1:
                blocks = "\n\n".join(f"<details>\n{d}\n</details>" for d in details)
                return f"{synthesis}\n\n---\n**Individual model answers**\n\n{blocks}".strip()
            return synthesis
        parts = []
        for answer in answers:
            label = answer.get("label") or answer.get("provider_id") or "Model"
            parts.append(f"\n\n— {label} —\n{answer.get('text') or '(no answer)'}")
        return "".join(parts).strip()

    # Fact types the extractor produces. Rules-keeper cards ("Rule", template
    # rules_keeper) and raw turn dumps are not fact atoms and always go to review.
    CHAT_AUTO_ACCEPT_TYPES = {"Lesson", "Decision", "Constraint", "Requirement", "Preference"}
    CHAT_AUTO_ACCEPT_TEMPLATES = {"chat_session_atom", "chat_fact_keeper", "mcp_turn_atom"}

    def undo_auto_capture(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Take back what the ``auto`` policy wrote for one candidate, in one transaction.

        - written (or beside): the node is archived;
        - replaced: the SUPERSEDES edge is removed, the replaced node is the live
          fact again and the new one is archived; only the latest replacement of a
          chain may be undone (``UndoConflict`` names the later candidate);
        - folded: the merge is reverted on the stored node (text, hits, type),
          which stays active; refused when the node was edited since.

        The ids on the candidate are data: they must name this candidate's own
        nodes, edge and event, owned by the project the capture ran under (the
        candidate's project for an unbound capture), or the undo is refused
        (ValueError) and nothing changes. The candidate ends ``rejected`` with
        outcome ``undone`` through the compare-and-swap; a second undo answers
        ``already_undone`` and changes nothing.
        """
        candidate_id = str(payload.get("candidate_id") or "").strip()
        with self.repository.transaction():
            candidate = self.repository.get_memory_candidate(candidate_id) if candidate_id else None
            if not candidate:
                raise ValueError("memory candidate not found")
            meta = dict(candidate.get("metadata") or {})
            record = dict(meta.get("auto_capture") or {})
            node = self.repository.get_node(str(candidate.get("promoted_node_id") or ""))
            if record.get("outcome") == "undone" or meta.get("auto_capture_undone"):
                return {"candidate": candidate, "memory": node.to_dict() if node else None, "already_undone": True}
            if not meta.get("auto_accepted") or candidate.get("status") != "promoted":
                raise ValueError("candidate was not auto-captured")
            owner = str(meta.get("auto_accepted_by") or candidate.get("project_id") or "architectos")
            if node is None or not owned_by(node, owner):
                raise ValueError(f"memory node of candidate {candidate_id} is not owned by project {owner}")
            # A row from before the outcome record: dedup_merged means it folded into a node that existed before.
            outcome = str(record.get("outcome") or ("folded" if meta.get("dedup_merged") else "written"))
            if outcome == "replaced":
                node = self._undo_auto_replacement(candidate, node, owner)
            elif outcome == "folded":
                node = self._undo_auto_fold(candidate, node)
            elif node.status == "active":
                node = self._archive_auto_captured(node, candidate_id)
            candidate = self.repository.transition_memory_candidate({
                **candidate,
                "status": "rejected",
                "rejected_at": utc_now(),
                "reject_reason": "auto capture undone",
                "metadata": {**meta, "auto_capture_undone": True, "auto_capture": {**record, "outcome": "undone", "undone": outcome}},
            }, expected="promoted")
        _LOG.info("auto capture candidate=%s project=%s undone (%s) node=%s", candidate_id, candidate.get("project_id"), outcome, node.id)
        self._record_keeper_event(
            str(candidate.get("project_id") or "architectos"),
            str(candidate.get("source_ref") or ""),
            "session_keeper",
            "undone",
            f"Undid auto-captured fact: {candidate.get('label')}",
            {"candidate_id": candidate_id, "node_id": node.id, "outcome": outcome},
        )
        return {"candidate": candidate, "memory": node.to_dict(), "already_undone": False}

    def _archive_auto_captured(self, node: MemoryNode, candidate_id: str) -> MemoryNode:
        node.status = "archived"
        node.metadata["archived_at"] = utc_now()
        node.metadata["archived_reason"] = "auto_capture_undo"
        node = self.repository.upsert_node(node)
        self.repository.record_memory_event(node.id, "archived", actor="ui", details={"reason": "auto_capture_undo", "candidate_id": candidate_id})
        return node

    def _undo_auto_replacement(self, candidate: dict[str, Any], node: MemoryNode, owner: str) -> MemoryNode:
        """Restore the node ``node`` replaced and archive ``node`` (inside the undo transaction)."""
        candidate_id = str(candidate.get("id") or "")
        later_id = str(node.metadata.get("superseded_by") or "")
        if later_id:
            later = self.repository.get_node(later_id)
            later_candidate = str((later.metadata if later else {}).get("candidate_id") or later_id)
            raise UndoConflict(f"undo the later replacement first: candidate {later_candidate}")
        meta = dict(candidate.get("metadata") or {})
        replaced = dict(meta.get("auto_replaced") or {})
        if node.status != "active" or source_hash(str(node.label or ""), str(node.text or "")) != meta.get("auto_replaced_hash"):
            # A fold into it, a person's edit, a merge or an archive since: archiving it would lose that change.
            raise UndoConflict(f"memory node {node.id} changed since the replacement ({node.status}); it is not undone")
        old = self.repository.get_node(str(replaced.get("old_id") or ""))
        edge = next((item for item in self.repository.list_edges_touching([node.id]) if item.id == replaced.get("edge_id")), None)
        if (
            old is None
            or edge is None
            or edge.type != "SUPERSEDES"
            or edge.source != node.id
            or edge.target != old.id
            or not owned_by(old, owner)
            or old.metadata.get("superseded_by") != node.id
        ):
            raise ValueError(f"replacement of candidate {candidate_id} does not match its nodes and edge")
        self.repository.delete_edge(edge.id)
        old.metadata = {key: value for key, value in old.metadata.items() if key not in {"invalid_at", "superseded_by"}}
        self.repository.upsert_node(old)
        self.repository.record_memory_event(old.id, "unsuperseded", actor="ui", details={"superseded_by": node.id, "edge_id": edge.id, "candidate_id": candidate_id})
        return self._archive_auto_captured(node, candidate_id)

    def _undo_auto_fold(self, candidate: dict[str, Any], node: MemoryNode) -> MemoryNode:
        """Revert the fold of ``candidate`` into ``node``; the node stays (inside the undo transaction)."""
        candidate_id = str(candidate.get("id") or "")
        event_id = str(dict(candidate.get("metadata") or {}).get("auto_fold_event_id") or "")
        event = self.repository.get_memory_event(event_id) if event_id else None
        details = dict((event or {}).get("details") or {})
        meta = dict(node.metadata or {})
        undone = list(meta.get("dedup_undone") or [])
        if (
            event is None
            or event.get("event_type") != "dedup"
            or details.get("action") not in {"enrich", "duplicate"}
            or event.get("node_id") != node.id
            or details.get("candidate_id") != candidate_id
            or event_id in undone
        ):
            raise ValueError(f"fold of candidate {candidate_id} does not match its node and event")
        self._revert_fold(node, meta, details)
        meta["dedup_undone"] = [*undone, event_id]
        node.metadata = meta
        node = self.repository.upsert_node(node)
        self.repository.record_memory_event(node.id, "dedup_undo", actor="ui", details={"event_id": event_id, "action": details.get("action"), "candidate_id": candidate_id})
        return node

    def memory_capture_stats(self, days: int = 7, project_id: str | None = None) -> dict[str, Any]:
        """Counters behind the capture setting: what the policy did lately."""
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
        counts = self.repository.count_keeper_events_since(since, project_id)
        turns = self.repository.list_agent_turn_metrics_since(since, project_id)
        prompts = [turn for turn in turns if turn["turn"] == "prompt"]
        responses = [turn for turn in turns if turn["turn"] != "prompt"]
        # Only a pack with hits can be injected; an empty one keeps the hook silent.
        packed = [turn["pack_tokens"] for turn in prompts if turn["hits"]]
        outcomes = self.repository.count_auto_capture_outcomes_since(since, project_id)
        return {
            "days": int(days),
            "auto_saved": int(counts.get("auto_accepted", 0)),
            "queued": int(counts.get("candidate_created", 0)),
            "undone": int(counts.get("undone", 0)),
            "skipped": int(counts.get("skipped", 0)),
            "llm_calls": int(counts.get("llm_ok", 0)),
            "llm_fallbacks": int(counts.get("llm_fallback", 0)),
            # What auto capture did with each atom, read from the candidate rows (retrying: waiting now).
            "auto_capture": {
                "saved": sum(outcomes.get(outcome, 0) for outcome in AUTO_CAPTURE_SAVED_OUTCOMES),
                "replaced": outcomes.get("replaced", 0),
                "skipped": {reason: sum(outcomes.get(outcome, 0) for outcome in group) for reason, group in AUTO_CAPTURE_SKIP_REASONS.items()},
                "undone": outcomes.get("undone", 0),
                "retrying": outcomes.get("retry", 0),
            },
            # Prompt turns pay for retrieval before the answer; response turns
            # (Stop / afterAgentResponse) only capture, so their latency is apart.
            "agent_turns": {
                "count": len(turns),
                "sources": {source: sum(1 for turn in turns if turn["source"] == source) for source in ("hook", "mcp")},
                "prompt": {
                    "count": len(prompts),
                    "latency_ms": _latency(prompts),
                    "pack_tokens_avg": round(sum(packed) / len(packed), 1) if packed else 0.0,
                    "empty_pack_share": round(1 - len(packed) / len(prompts), 3) if prompts else 0.0,
                },
                "response": {"count": len(responses), "latency_ms": _latency(responses)},
            },
        }

    def prune_agent_turn_events(self, days: int = AGENT_TURN_RETENTION_DAYS) -> int:
        """Drop ``agent_turn`` counters older than ``days``; other keeper events stay."""
        before = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
        removed = self.repository.delete_keeper_events_before("agent_turn", before)
        _LOG.info("agent turn events pruned · removed=%s older_than_days=%s", removed, days)
        return removed

    def project_id_for_path(self, path: str | None) -> str | None:
        """Map a working directory to the project that owns it.

        Agent hooks only know the cwd they fired in, so the caller cannot supply a
        project id. The MCP server's folder bind (``.architectos.json`` walked up
        from the path) wins, so a hook and the MCP server in one folder always
        agree; otherwise the longest matching project root wins. Returns None when
        neither applies.
        """
        raw = str(path or "").strip()
        if not raw:
            return None
        try:
            target = Path(raw).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        bound_id = read_mcp_bind_project_id(target)
        if bound_id:
            _LOG.debug("project for %s: %s from %s", target, bound_id, MCP_BIND_FILENAME)
            return bound_id
        best_id: str | None = None
        best_depth = -1
        for project in self.repository.list_projects():
            root = str(getattr(project, "root_path", "") or "").strip()
            if not root:
                continue
            try:
                candidate = Path(root).expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if candidate != target and candidate not in target.parents:
                continue
            depth = len(candidate.parts)
            if depth > best_depth:
                best_id = str(project.id)
                best_depth = depth
        _LOG.debug("project for %s: %s by root_path (no project_id in %s)", target, best_id, MCP_BIND_FILENAME)
        return best_id

    def capture_memory_turn(
        self,
        user_text: str,
        assistant_text: str = "",
        *,
        project_id: str | None = None,
        scope: str | None = None,
        limit: int = 8,
        cwd: str | None = None,
        client: str | None = None,
        hook: bool = False,
        capture: bool = True,
        include_stable: bool = True,
        exclude_ids: Iterable[str] = (),
        vector_timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Per-turn hook for MCP agents and IDE hooks: pack memory, enqueue fact atoms.

        Atoms land in the review queue (TTL) unless they are low-risk Lessons,
        which auto-promote to short-term memory. Raw dialogue is not stored.
        ``cwd`` resolves the project when the caller is a hook that only knows a
        working directory; ``client`` is recorded on candidates for auditing.
        ``hook`` swaps the ``context()`` pack for the smaller ``hook_context`` one
        (``include_stable``, ``exclude_ids`` and ``vector_timeout_ms`` shape it);
        ``capture=False`` only packs. ``timing`` and ``pack_tokens`` are also kept
        on an ``agent_turn`` keeper event, which ``memory_capture_stats`` aggregates.
        """
        started = time.perf_counter()
        caller_project_id = str(project_id or self.project_id_for_path(cwd) or "").strip() or None
        actual_project_id = caller_project_id or "architectos"
        user = str(user_text or "").strip()
        assistant = str(assistant_text or "").strip()
        # Only the person's words are mined; harness text (reminders, notifications) never is.
        human, harness_blocks = split_harness_prompt(str(user_text or ""))
        if hook:
            packed = self.hook_context(
                user or assistant, project_id=actual_project_id, scope=scope, limit=limit,
                include_stable=include_stable, exclude_ids=exclude_ids, vector_timeout_ms=vector_timeout_ms,
            )
        else:
            packed = self.context(user or assistant, project_id=actual_project_id, scope=scope, limit=limit)
        extract_started = time.perf_counter()
        policy = self.memory_capture_settings()
        mode = policy["chat_memory_mode"]
        source_ref = stable_id("mcp_turn", actual_project_id, user[:240], assistant[:240])
        trigger = f"hook_turn:{client}" if client else "mcp_turn"
        if capture and harness_blocks and not human:
            # A machine-written turn: the reply to it is no person's dialog either.
            facts, extraction, kept, reason = [], {"extractor": None}, False, "harness_turn"
        elif capture:
            verdict = evaluate_chat_turn(human, assistant, mode=mode)
            facts, extraction = self._capture_facts_for_turn(
                human, assistant, verdict, project_id=actual_project_id, known_hits=packed.get("hits") or [],
                chat_id=source_ref, trigger=trigger, policy=policy,
            )
            kept = bool(facts) if extraction.get("extractor") == "llm" else bool(verdict.keep)
            reason = verdict.reason if extraction.get("extractor") != "llm" else ("llm_keep" if facts else "llm_nothing_durable")
        else:
            facts, extraction, kept, reason = [], {"extractor": None}, False, "inject_only"
        capture_started = time.perf_counter()
        atoms: list[dict[str, Any]] = []
        if kept:
            atoms = self._enqueue_session_fact_atoms(
                actual_project_id,
                source_ref,
                1,
                facts,
                mode=mode,
                trigger=trigger,
                source_type="mcp",
                template="mcp_turn_atom",
                id_kind="mcp_turn_atom",
                caller_project_id=caller_project_id,
            )
        queued = [item for item in atoms if str(item.get("status") or "") == "candidate" and not self._waits_for_retry(item)]
        accepted = [item for item in atoms if str(item.get("status") or "") == "promoted"]
        finished = time.perf_counter()
        context_timing = packed.get("timing") or {}
        timing = {
            "search_ms": float(context_timing.get("search_ms") or 0.0),
            "stable_ms": float(context_timing.get("stable_ms") or 0.0),
            "pack_ms": float(context_timing.get("pack_ms") or 0.0),
            **({"cache_ms": float(context_timing["cache_ms"])} if "cache_ms" in context_timing else {}),
            "extractor_ms": round((capture_started - extract_started) * 1000.0, 1),
            "capture_ms": round((finished - capture_started) * 1000.0, 1),
            "total_ms": round((finished - started) * 1000.0, 1),
        }
        context = str(packed.get("context") or "")
        hits = packed.get("hits") or []
        pack_tokens = estimate_tokens_from_text(context)
        try:
            self._record_keeper_event(
                actual_project_id,
                source_ref,
                "agent_turn",
                "agent_turn",
                f"Agent turn: {len(hits)} hit(s), {pack_tokens} pack tokens, {timing['total_ms']} ms",
                {
                    # A hook capturing question + answer on turn end is a response turn.
                    "turn": "prompt" if user and not (hook and assistant) else "response",
                    "source": "hook" if client else "mcp",
                    "client": client or "",
                    "trigger": trigger,
                    "timing": timing,
                    "pack_tokens": pack_tokens,
                    "hits": len(hits),
                    "atoms": len(atoms),
                    "extractor": extraction.get("extractor"),
                    **({"reason": reason, "harness_blocks": harness_blocks} if harness_blocks else {}),
                },
            )
        except Exception as exc:  # noqa: BLE001 - counters must never break the turn
            _LOG.warning("agent turn event skipped for project %s: %s", actual_project_id, exc)
        if harness_blocks:
            _LOG.info(
                "memory turn project=%s trigger=%s: harness text cut (%s), human chars=%d, reason=%s atoms=%d",
                actual_project_id, trigger, ",".join(harness_blocks), len(human), reason, len(atoms),
            )
        _LOG.debug(
            "memory turn project=%s trigger=%s hits=%s atoms=%s pack_tokens=%s timing=%s",
            actual_project_id, trigger, len(hits), len(atoms), pack_tokens, timing,
        )
        return {
            "project_id": actual_project_id,
            "context": context,
            **({"shown": packed["shown"]} if "shown" in packed else {}),
            "hits": hits,
            "stable": packed.get("stable") or [],
            **({"stable_every_turns": packed["stable_every_turns"]} if "stable_every_turns" in packed else {}),
            "kept": kept,
            "reason": reason,
            "extractor": extraction.get("extractor"),
            "capture_mode": policy["mode"],
            "atoms": atoms,
            "queued": queued,
            "auto_accepted": accepted,
            "timing": timing,
            "pack_tokens": pack_tokens,
        }

    def _capture_facts_for_turn(
        self,
        user_text: str,
        assistant_text: str,
        verdict: Any,
        *,
        project_id: str,
        known_hits: list[dict[str, Any]],
        chat_id: str,
        trigger: str,
        policy: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Tier 1 decides whether a turn is worth a model call; tier 2 extracts.

        Chit-chat, empty turns and ``mode=off`` never reach the model. Short
        turns the heuristics already rejected are also skipped unless there is
        enough text for the model to find what keywords missed.
        """
        heuristic = list(getattr(verdict, "facts", None) or [])
        if policy.get("mode") == "off" or str(getattr(verdict, "reason", "")) in {"chitchat", "empty_turn", "chat_memory_mode=off"}:
            return heuristic, {"extractor": "heuristic"}
        if not getattr(verdict, "keep", False) and len(str(user_text or "")) + len(str(assistant_text or "")) < 120:
            return heuristic, {"extractor": "heuristic"}
        return self.extract_capture_facts(
            user_text, assistant_text, project_id=project_id, heuristic_facts=heuristic,
            known_hits=known_hits, chat_id=chat_id, trigger=trigger, policy=policy,
        )

    def _maybe_auto_accept_chat_candidate(
        self,
        candidate: dict[str, Any] | None,
        settings: dict[str, Any] | None = None,
        *,
        caller_project_id: str | None = None,
        refresh_duplicates: bool = True,
    ) -> dict[str, Any] | None:
        """Write or drop an extracted fact atom at once when the capture policy is ``auto``.

        Only fact atoms (``CHAT_AUTO_ACCEPT_TEMPLATES``); other cards stay in
        review. An atom never waits: without a source_ref, below ``min_confidence``
        or of a type outside ``CHAT_AUTO_ACCEPT_TYPES`` it is dropped, otherwise the dedup
        gate decides (``_write_auto_capture``). A dropped atom is a ``rejected``
        candidate whose ``metadata.auto_capture`` records ``outcome``, ``reason`` and
        ``target_id``. Returns the promote result when memory was written, else None.
        A written node has metadata.auto_accepted=True so ``undo_auto_capture`` can
        reverse it. ``refresh_duplicates=False`` leaves the duplicate flags of the
        project's open cards to the caller (a pass refreshes them once at its end).
        """
        policy = settings if settings and "mode" in settings else self.memory_capture_settings()
        if policy.get("mode") != "auto":
            return None
        if not candidate or str(candidate.get("status") or "candidate") != "candidate":
            return None
        meta = dict(candidate.get("metadata") or {})
        if str(meta.get("template") or "") not in self.CHAT_AUTO_ACCEPT_TEMPLATES:
            return None
        candidate_id = str(candidate.get("id") or "")
        try:
            return self._auto_capture_outcome(candidate, policy, caller_project_id, refresh_duplicates=refresh_duplicates)
        except CandidateStatusChanged:
            _LOG.info("auto capture of candidate %s: decided by another path, nothing written", candidate_id)
            return None
        except Exception as exc:  # noqa: BLE001 - auto-accept must never break the chat turn
            current = self.repository.get_memory_candidate(candidate_id) or candidate
            if str(current.get("status") or "") == "promoted":
                # The node is written; only a later step failed. It stays auto-accepted (undoable).
                _LOG.warning("chat auto-accept of %s wrote node %s, then failed: %s", candidate_id, current.get("promoted_node_id"), exc)
                node = self.repository.get_node(str(current.get("promoted_node_id") or ""))
                return {"candidate": current, "memory": node.to_dict() if node else None}
            try:
                self._schedule_auto_capture_retry(current, exc)
            except Exception as retry_exc:  # noqa: BLE001 - the turn goes on; the atom stays a plain candidate
                _LOG.error("auto capture of candidate %s failed (%s) and its retry could not be scheduled: %s", candidate_id, type(exc).__name__, retry_exc)
            return None

    def _auto_capture_outcome(
        self, candidate: dict[str, Any], policy: dict[str, Any], caller_project_id: str | None, *, refresh_duplicates: bool = True
    ) -> dict[str, Any] | None:
        """Drop the atom without a source turn, of harness or workflow residue, below ``min_confidence`` or of a type auto capture does not write, else let the gate decide."""
        meta = dict(candidate.get("metadata") or {})
        if not str(candidate.get("source_ref") or "").strip():
            return self._close_auto_capture(candidate, "missing_source_ref", "the atom names no turn it came from")
        asked = any(name in (meta.get("capture_signals") or []) for name in KEEP_REQUEST_SIGNALS)
        noise = "" if asked else statement_noise(candidate_statement(candidate))
        if noise:
            _LOG.info("auto capture candidate=%s project=%s: noise rule %s", candidate.get("id"), candidate.get("project_id"), noise.split(":", 1)[0])
            return self._close_auto_capture(candidate, "noise", noise)
        confidence = float(candidate.get("confidence") or 0.0)
        threshold = auto_threshold(policy, str(meta.get("kind") or "project"))
        if confidence < threshold:
            return self._close_auto_capture(candidate, "low_confidence", f"confidence {confidence:.2f} is below min_confidence {threshold:.2f}")
        node_type = str(candidate.get("type") or "")
        if node_type not in self.CHAT_AUTO_ACCEPT_TYPES:
            return self._close_auto_capture(candidate, "type", f"type {node_type or 'none'} is not captured automatically")
        # A retried or queued row is judged after its capture: an undo, a reject or a duplicate closure since then holds its claim.
        holder = self.repository.claim_holder(str(candidate.get("project_id") or "architectos"), candidate_claim_key(candidate))
        if holder is not None:
            self._close_auto_capture(candidate, "claim_held", f"the claim is held by candidate {holder.get('id')}")
            return None
        try:
            return self._write_auto_capture(candidate, caller_project_id, refresh_duplicates=refresh_duplicates)
        except DedupTargetChanged:
            # Another writer changed the node the gate judged: judge once more, never fall back to writing beside it.
            _LOG.info("auto capture of candidate %s: target changed, re-running the gate once", candidate.get("id"))
            return self._write_auto_capture(candidate, caller_project_id, refresh_duplicates=refresh_duplicates)

    @staticmethod
    def _auto_capture_now() -> datetime:
        """The clock of the auto-capture retry (aware UTC)."""
        return datetime.now(timezone.utc)

    def _schedule_auto_capture_retry(self, candidate: dict[str, Any], exc: Exception) -> None:
        """Keep an atom whose write failed for a later attempt, hidden from the Review Queue.

        The candidate stays ``candidate`` with ``metadata.auto_capture = {state: "retry",
        attempts, last_error, next_at}``; the failed turn is attempt 1 and the pauses
        after attempts 1..4 are ``AUTO_CAPTURE_RETRY_MINUTES``. The 5th failure drops
        the atom as ``write_failed``. ``last_error`` is the exception type and message.
        """
        candidate_id = str(candidate.get("id") or "")
        state = dict(dict(candidate.get("metadata") or {}).get("auto_capture") or {})
        attempts = int(state.get("attempts") or 0) + 1 if state.get("state") == "retry" else 1
        error = f"{type(exc).__name__}: {exc}"[:300]
        project_id = str(candidate.get("project_id") or "architectos")
        chat_id = str(candidate.get("source_ref") or "")
        if attempts > len(AUTO_CAPTURE_RETRY_MINUTES):
            _LOG.error("auto capture of candidate %s failed %d times, dropped as write_failed: %s", candidate_id, attempts, error)
            self._close_auto_capture(candidate, "write_failed", error)
            self._record_keeper_event(
                project_id, chat_id, "session_keeper", "dropped_write_failed", f"Dropped session fact after {attempts} failed writes: {candidate.get('label')}",
                {"candidate_id": candidate_id, "attempts": attempts, "error": error},
            )
            return
        next_at = self._auto_capture_now() + timedelta(minutes=AUTO_CAPTURE_RETRY_MINUTES[attempts - 1])
        retry = {"state": "retry", "attempts": attempts, "last_error": error, "next_at": next_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
        try:
            self.repository.transition_memory_candidate(
                {**candidate, "metadata": {**dict(candidate.get("metadata") or {}), "auto_capture": retry}}, expected="candidate",
            )
        except CandidateStatusChanged:
            _LOG.info("auto capture of candidate %s: decided by another path, no retry scheduled", candidate_id)
            return
        _LOG.warning("auto capture of candidate %s failed (attempt %d), retry at %s: %s", candidate_id, attempts, retry["next_at"], error)
        self._record_keeper_event(
            project_id, chat_id, "session_keeper", "retry_scheduled", f"Session fact write failed, retry scheduled: {candidate.get('label')}",
            {"candidate_id": candidate_id, "attempts": attempts, "next_at": retry["next_at"]},
        )

    def retry_auto_capture(self, limit: int = 50) -> dict[str, int]:
        """Retry the auto-capture atoms whose ``next_at`` is due (``_chat_session_idle_loop`` runs this).

        The mode and each row are read again before the row is retried: a switch out of
        ``auto`` mid-cycle releases the rows still waiting to Review (here or in the
        process that switched), and those are never decided by the auto rules.
        """
        policy = self.memory_capture_settings()
        if policy.get("mode") != AUTO_CAPTURE_MODE:
            # Rows another process left waiting when it switched the mode.
            self.release_auto_capture_retries(str(policy.get("mode")))
            return {"due": 0, "written": 0}
        due = self.repository.list_auto_capture_retries(self._auto_capture_now().strftime("%Y-%m-%dT%H:%M:%SZ"), limit)
        written = 0
        for listed in due:
            policy = self.memory_capture_settings()
            if policy.get("mode") != AUTO_CAPTURE_MODE:
                _LOG.info("auto capture retry stopped: memory_capture.mode is %s", policy.get("mode"))
                self.release_auto_capture_retries(str(policy.get("mode")))
                break
            candidate = self.repository.get_memory_candidate(str(listed.get("id") or ""))
            if candidate is None or not self._waits_for_retry(candidate):
                _LOG.info("auto capture retry of candidate %s skipped: released to review or decided since it was listed", listed.get("id"))
                continue
            # The capture's caller is not kept: the candidate's own project is the effective caller.
            promoted = self._maybe_auto_accept_chat_candidate(candidate, policy, caller_project_id=str(candidate.get("project_id") or "") or None)
            if self._auto_saved(promoted):
                written += 1
                self._record_keeper_event(
                    str(candidate.get("project_id") or "architectos"),
                    str(candidate.get("source_ref") or ""),
                    "session_keeper",
                    "auto_accepted",
                    f"Auto-accepted session fact on retry: {candidate.get('label')}",
                    {"candidate_id": candidate.get("id"), "node_id": (promoted.get("memory") or {}).get("id"), "trigger": "retry"},
                )
        if due:
            _LOG.info("auto capture retry: due=%d written=%d", len(due), written)
        return {"due": len(due), "written": written}

    def release_auto_capture_retries(self, mode: str) -> int:
        """Outside ``auto`` no retry runs: rows waiting for one become plain Review cards."""
        released = self.repository.release_auto_capture_retries()
        if released:
            _LOG.info("auto capture retry: memory_capture.mode=%s, %d row(s) waiting for a retry released to review", mode, released)
        return released

    def _write_auto_capture(
        self, candidate: dict[str, Any], caller_project_id: str | None, *, refresh_duplicates: bool = True
    ) -> dict[str, Any] | None:
        """Apply the dedup gate verdict for one auto-capture atom.

        Ownership is judged for the caller project or, for an unbound capture, the
        candidate's own project. A repeat (zero edit, or judged a duplicate) is
        dropped: ``duplicate`` when the caller owns the stored node, ``held`` when
        another project does. A contradiction is dropped as ``conflict``. A value
        ``update`` of the caller's own head replaces it only when
        ``replacement_allowed``; otherwise, like an update of a node the caller
        does not own, the fact is written beside it with ``possible_duplicate_of``.
        ``enrich`` folds into the caller's node; anything else is written, flagged
        when a close neighbour exists.
        """
        owner = caller_project_id or str(candidate.get("project_id") or "architectos")
        meta = dict(candidate.get("metadata") or {})
        scope = str(candidate.get("scope") or "project")
        text = str(candidate.get("text") or "")
        decision, held = self._gate_decision(
            str(candidate.get("label") or ""), text, str(candidate.get("type") or "Lesson"), scope,
            self._memory_project_id_for_scope(scope, candidate.get("project_id")), owner,
        )
        if held is not None:
            return self._close_auto_capture(candidate, "held", "already stored by another project", held.id, held_by=held.id)
        suggested = str(decision.details.get("suggested_action") or "")
        verdict = suggested or decision.action
        target_id = decision.target_id or decision.near_id
        target = self.repository.get_node(target_id) if target_id else None
        reason = str(decision.details.get("suggested_reason") or decision.reason)
        if verdict == "duplicate":
            outcome = "duplicate" if target is None or owned_by(target, owner) else "held"
            return self._close_auto_capture(candidate, outcome, reason, target_id)
        if verdict == "conflict":
            return self._close_auto_capture(candidate, "conflict", reason, target_id)
        outcome = "written"
        if decision.action in {"update", "enrich"} and target is not None:
            target_meta = dict(target.metadata or {})
            same_turn = (
                str(target_meta.get("source_ref") or "") == str(candidate.get("source_ref") or "")
                and int(target_meta.get("session_revision") or 0) == int(meta.get("session_revision") or 0)
            )
            head = not target_meta.get("invalid_at") and not target_meta.get("superseded_by")
            if decision.action == "update" and not (head and replacement_allowed(text, str(target.text or ""), same_turn=same_turn)):
                decision = self._dedup_suggestion(decision)
                outcome = "beside"
            elif decision.action == "update" and self._captured_after(target, candidate):
                # A retried or queued row would replace a value a later turn wrote: that value stays.
                self._close_auto_capture(candidate, "stale", "the head states a value captured after this one", target_id)
                return None
            else:
                outcome = "replaced" if decision.action == "update" else "folded"
        elif decision.near_id and (suggested or decision.near_score >= self.memory_dedup.NEAR_DUPLICATE_SIMILARITY):
            outcome = "beside"
        record = {"outcome": outcome, "reason": reason, **({"target_id": target_id} if target_id and outcome != "written" else {})}
        written = self.promote_memory_candidate(
            str(candidate.get("id") or ""),
            caller_project_id=caller_project_id,
            gate_decision=(decision, None),
            auto_capture=record,
            refresh_duplicates=refresh_duplicates,
        )
        _LOG.info(
            "auto capture candidate=%s project=%s caller=%s outcome=%s node=%s target=%s",
            candidate.get("id"), candidate.get("project_id"), caller_project_id, outcome,
            (written.get("memory") or {}).get("id"), record.get("target_id", ""),
        )
        return written

    def _captured_after(self, node: MemoryNode, candidate: dict[str, Any]) -> bool:
        """Whether ``node``'s value was last confirmed after ``candidate`` was captured.

        Its confirmations: the row its own candidate came from (else its write), a row
        of any project that restated it (closed as its ``duplicate`` or ``held``, or
        accepted by folding into it, in Review too) and a fold no candidate row stands
        behind (``memory_add``) at its event's time. Rows count by capture time: a card
        accepted or a queued row decided today is still the turn it came from. Only
        what was decided on this write of the node counts: an id written anew over its
        archived or deleted node does not inherit that node's confirmations.
        """
        candidate_id = str(candidate.get("id") or "")
        source_id = str(node.metadata.get("candidate_id") or "")
        order = self.repository.candidate_capture_order([candidate_id, source_id])
        mine = order.get(candidate_id)
        if mine is None:
            return False
        written = str(node.created_at or "")
        undone = set(node.metadata.get("dedup_undone") or [])
        folds = [
            (str(event["timestamp"]), 0)
            for event in self.repository.list_memory_events_of_type(node.id, "dedup")
            if str(event["timestamp"]) >= written
            and event["id"] not in undone
            and event["details"].get("action") in {"duplicate", "enrich"}
            and event["actor"] != "memory_candidate"
            and not event["details"].get("candidate_id")
        ]
        restated = self.repository.restatement_capture_order(node.id, AUTO_CAPTURE_RESTATING_OUTCOMES, written)
        return max([order.get(source_id, (written, 0)), *restated.values(), *folds]) > mine

    def _close_auto_capture(
        self, candidate: dict[str, Any], outcome: str, reason: str, target_id: str = "", *, held_by: str = ""
    ) -> None:
        """Drop an auto-capture atom: ``rejected`` with its ``metadata.auto_capture`` record, nothing written.

        ``held_by`` names a node another project owns that states this very fact
        (``dedup_held_by``, as a held Review accept records it).
        """
        record = {"outcome": outcome, "reason": reason, **({"target_id": target_id} if target_id else {})}
        closed = {
            **candidate,
            "status": "rejected",
            "rejected_at": utc_now(),
            "reject_reason": f"auto capture: {outcome}",
            "metadata": {
                **dict(candidate.get("metadata") or {}),
                "auto_capture": record,
                **({"dedup_held_by": held_by} if held_by else {}),
            },
        }
        try:
            self.repository.transition_memory_candidate(closed, expected="candidate")
        except CandidateStatusChanged:
            _LOG.info("auto capture of candidate %s: decided by another path, not dropped as %s", candidate.get("id"), outcome)
            return None
        _LOG.info(
            "auto capture candidate=%s project=%s outcome=%s target=%s: dropped",
            candidate.get("id"), candidate.get("project_id"), outcome, target_id,
        )
        return None

    @staticmethod
    def _waits_for_retry(candidate: dict[str, Any]) -> bool:
        """An auto-capture atom whose write failed and waits for ``retry_auto_capture`` (not a Review card)."""
        return dict(dict(candidate.get("metadata") or {}).get("auto_capture") or {}).get("state") == "retry"

    @staticmethod
    def _auto_saved(promoted: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
        """Whether auto-accept wrote memory (its candidate is ``promoted``)."""
        if not promoted or not promoted.get("memory"):
            return False
        return str((promoted.get("candidate") or {}).get("status") or "") == "promoted"

    def _capture_favorite_message_candidate(self, project_id: str, chat_id: str, message_index: int, user_text: str, assistant_text: str) -> dict[str, Any] | None:
        # Explicit ★ save always creates a candidate (opt-in), but still prefer facts when possible.
        verdict = evaluate_chat_turn(user_text, assistant_text, mode="aggressive")
        facts = list(verdict.facts or [])
        if facts:
            fact = facts[0]
            text = (
                "Favorited durable fact from assistant reply.\n\n"
                f"{fact.get('text')}\n\n"
                f"User:\n{user_text[:800]}\n\nAssistant excerpt:\n{assistant_text[:1200]}"
            ).strip()
            label = f"Favorite: {str(fact.get('text') or '')[:64]}"
            fact_type = str(fact.get("type") or self._chat_turn_memory_type(user_text, assistant_text))
        else:
            text = f"Favorited assistant reply.\n\nUser:\n{user_text[:1200]}\n\nAssistant:\n{assistant_text[:2600]}".strip()
            label = f"Favorite reply: {(user_text or assistant_text)[:72]}"
            fact_type = self._chat_turn_memory_type(user_text, assistant_text)
        candidate = {
            "id": stable_id("candidate", project_id, "assistant_favorite", chat_id, str(message_index), assistant_text[:240]),
            "project_id": project_id,
            "source_type": "chat_favorite",
            "source_ref": chat_id,
            "label": label,
            "type": fact_type,
            "scope": "project",
            "text": text,
            "confidence": 0.86,
            "metadata": {
                "chat_id": chat_id,
                "message_index": message_index,
                "template": "assistant_favorite",
                "explicit_save": True,
            },
        }
        prepared = self.ingestion_engine.prepare_candidates(project_id, [candidate], 1)
        return self.repository.upsert_memory_candidate(prepared[0]) if prepared else None

    def _after_chat_turn(self, project_id: str, chat_id: str, user_text: str, assistant_text: str, *, source: str) -> None:
        self._update_chat_summaries(project_id, chat_id, user_text, assistant_text)
        mode = self.memory_capture_settings()["chat_memory_mode"]
        if mode == "off":
            return
        # Rules keeper only when the turn already looks durable (avoid chitchat → rule spam).
        verdict = evaluate_chat_turn(user_text, assistant_text, mode=mode)
        if not verdict.keep:
            return
        rule_candidate = self._capture_rules_candidate(project_id, chat_id, user_text, assistant_text, source=source)
        if rule_candidate:
            self._record_keeper_event(project_id, chat_id, "rules_keeper", "candidate_created", f"Created rule candidate: {rule_candidate.get('label')}", {"candidate_id": rule_candidate.get("id")})

    def _chat_turn_worth_memory(self, user_text: str, assistant_text: str) -> bool:
        mode = self.memory_capture_settings()["chat_memory_mode"]
        return evaluate_chat_turn(user_text, assistant_text, mode=mode).keep

    def _chat_turn_memory_title(self, user_text: str) -> str:
        cleaned = " ".join(str(user_text or "").split())
        return f"Chat turn: {cleaned[:72] or 'memory candidate'}"

    def _chat_turn_memory_type(self, user_text: str, assistant_text: str) -> str:
        haystack = f"{user_text} {assistant_text}".lower()
        if any(word in haystack for word in ("decision", "решен", "adr", "architecture", "архитект")):
            return "Decision"
        if any(word in haystack for word in ("requirement", "требован", "must", "долж")):
            return "Requirement"
        if any(word in haystack for word in ("constraint", "огранич", "rule", "правил")):
            return "Constraint"
        return "Lesson"

    def _update_chat_summaries(self, project_id: str, chat_id: str, user_text: str, assistant_text: str) -> None:
        old = self.repository.get_chat_context_summary(chat_id, "rolling") or {}
        old_text = str(old.get("summary_text") or "")
        bullet = self._compact_turn_line(user_text, assistant_text)
        parts = [line for line in old_text.splitlines() if line.strip()]
        parts.append(f"- {bullet}")
        summary_text = "\n".join(parts[-12:])
        self.repository.upsert_chat_context_summary({
            "chat_id": chat_id,
            "project_id": project_id,
            "summary_type": "rolling",
            "summary_text": summary_text,
            "covered_until": utc_now(),
        })
        decision = self._decision_log_line(user_text, assistant_text)
        if decision:
            existing = self.repository.get_chat_context_summary(chat_id, "decision_log") or {}
            lines = [line for line in str(existing.get("summary_text") or "").splitlines() if line.strip()]
            if decision not in lines:
                lines.append(decision)
            self.repository.upsert_chat_context_summary({
                "chat_id": chat_id,
                "project_id": project_id,
                "summary_type": "decision_log",
                "summary_text": "\n".join(lines[-30:]),
                "covered_until": utc_now(),
            })

    def _capture_rules_candidate(self, project_id: str, chat_id: str, user_text: str, assistant_text: str, *, source: str) -> dict[str, Any] | None:
        haystack = f"{user_text}\n{assistant_text}".lower()
        if not any(word in haystack for word in ("rule", "rules", "constraint", "forbidden", "must", "never", "always", "правил", "огранич", "нельзя", "всегда", "долж")):
            return None
        if len(user_text.strip()) < 20:
            return None
        candidate = {
            "id": stable_id("candidate", project_id, "rules_keeper", chat_id, user_text[:240]),
            "project_id": project_id,
            "source_type": "rules_keeper",
            "source_ref": chat_id,
            "label": f"Rule: {self._chat_turn_memory_title(user_text).replace('Chat turn: ', '')}",
            "type": "Rule",
            "scope": "project",
            "text": f"Rule candidate from chat.\n\nUser:\n{user_text[:1800]}\n\nContext:\n{assistant_text[:1200]}",
            "confidence": 0.7,
            "metadata": {"chat_id": chat_id, "template": "rules_keeper", "source": source},
        }
        prepared = self.ingestion_engine.prepare_candidates(project_id, [candidate], 1)
        return self.repository.upsert_memory_candidate(prepared[0]) if prepared else None

    def _record_keeper_event(self, project_id: str, chat_id: str, kind: str, status: str, message: str, metadata: dict[str, Any] | None = None) -> None:
        """Audit and stats only: a store that cannot take the event never fails the write it follows."""
        try:
            self.repository.add_keeper_event({
                "project_id": project_id,
                "chat_id": chat_id,
                "kind": kind,
                "status": status,
                "message": message,
                "metadata": dict(metadata or {}),
                "created_at": utc_now(),
            })
        except sqlite3.Error as exc:
            _LOG.warning("keeper event %s/%s of project %s (chat %s) not recorded: %s", kind, status, project_id, chat_id, exc)

    def _compact_turn_line(self, user_text: str, assistant_text: str) -> str:
        user = " ".join(str(user_text or "").split())[:180]
        assistant = " ".join(str(assistant_text or "").split())[:180]
        return f"User asked: {user}. Assistant answered: {assistant}"

    def _decision_log_line(self, user_text: str, assistant_text: str) -> str:
        text = f"{user_text} {assistant_text}".lower()
        if not any(word in text for word in ("decision", "decided", "решен", "choose", "выбира", "долж", "must", "rule", "constraint", "огранич")):
            return ""
        source = " ".join(str(user_text or assistant_text or "").split())[:220]
        return f"- {utc_now()}: {source}"

    @staticmethod
    def _nearest_user_message_before(messages: list[dict[str, Any]], index: int) -> str:
        for item in reversed(messages[:index]):
            if item.get("role") == "user":
                return str(item.get("text") or "")
        return ""

    def chat_context_pack(self, chat_id: str, query: str = "", project_id: str | None = None) -> dict[str, Any]:
        chat = self.repository.get_chat(chat_id)
        if not chat:
            raise ValueError("chat not found")
        actual_project_id = str(chat.get("project_id") or project_id or "architectos")
        q = str(query or "").strip()
        if not q:
            messages = [m for m in chat.get("messages") or [] if str(m.get("text") or "").strip()]
            q = str(messages[-1].get("text") or "") if messages else str(chat.get("title") or "")
        summaries = self.repository.list_chat_context_summaries(chat_id)
        candidates = self.repository.list_memory_candidates(actual_project_id, "candidate", 20)
        relevant = self.search_memory(q or "memory", project_id=actual_project_id, limit=8, refresh=False)["hits"] if q else []
        events = self.repository.list_keeper_events(actual_project_id, chat_id, 20)
        return {
            "chat": chat,
            "summaries": summaries,
            "rolling_summary": next((s for s in summaries if s.get("summary_type") == "rolling"), None),
            "decision_log": next((s for s in summaries if s.get("summary_type") == "decision_log"), None),
            "relevant_memory": relevant,
            "pending_candidates": [c for c in candidates if str(c.get("source_ref") or "") == chat_id or str((c.get("metadata") or {}).get("chat_id") or "") == chat_id],
            "keeper_events": events,
        }

    def favorite_chat_message(self, chat_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        chat = self.repository.get_chat(chat_id)
        if not chat:
            raise ValueError("chat not found")
        raw_index: Any = payload.get("message_index")
        index = int(raw_index)
        messages = list(chat.get("messages") or [])
        if index < 0 or index >= len(messages):
            raise ValueError("message_index out of range")
        message = dict(messages[index])
        if message.get("role") != "assistant":
            raise ValueError("only assistant messages can be favorited into memory")
        favorite = bool(payload.get("favorite", True))
        message["favorite"] = favorite
        messages[index] = message
        chat["messages"] = messages
        chat = self.repository.upsert_chat(chat)
        candidate = None
        if favorite:
            user_text = self._nearest_user_message_before(messages, index)
            candidate = self._capture_favorite_message_candidate(str(chat.get("project_id") or "architectos"), chat_id, index, user_text, str(message.get("text") or ""))
        self._record_keeper_event(str(chat.get("project_id") or "architectos"), chat_id, "favorite", "candidate_created" if candidate else "updated", "Assistant favorite updated.", {"message_index": index, "candidate_id": (candidate or {}).get("id")})
        return {"chat": chat, "candidate": candidate}

    def retry_chat_keeper(self, chat_id: str) -> dict[str, Any]:
        return self.finalize_chat_session(chat_id, force=True, trigger="manual_retry")
