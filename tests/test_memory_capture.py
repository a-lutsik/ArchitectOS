"""Memory capture policy (stage A): one extractor, the mode decides a fact's fate."""
from __future__ import annotations

import itertools
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from backend.architectos.chat_session_service import nearest_rank
from backend.architectos.memory_capture import (
    DEFAULT_MEMORY_CAPTURE,
    capture_from_legacy,
    filter_facts_for_policy,
    legacy_mirror,
    normalize_capture_settings,
)
from backend.architectos.memory_dedup import DedupDecision
from backend.architectos.models import MemoryNode
from backend.architectos.service import ArchitectOSService

DECISION = "Architecture decision: never commit directly to main."
CONSTRAINT = "Constraint: always use pytest for tests in this repository."

# Atom pairs with the verdict and the auto outcome the design requires (docs/notes/auto-capture-architect.md, Q1).
DEDUP_PAIRS: list[dict[str, Any]] = [
    json.loads(line)
    for line in (Path(__file__).parent / "data" / "dedup_pairs.jsonl").read_text(encoding="utf-8").splitlines()
    if line.strip()
]
# Every capture atom template; chat_fact_keeper has no producer left (stored legacy candidates only), so the
# end-to-end scenarios run the two templates a turn builds: Ask and MCP.
ATOM_TEMPLATES = ("chat_session_atom", "mcp_turn_atom", "chat_fact_keeper")
TURN_TEMPLATES = ATOM_TEMPLATES[:2]
_TEMPLATE_ARGS: dict[str, dict[str, str]] = {
    "chat_session_atom": {},
    "mcp_turn_atom": {"source_type": "mcp", "template": "mcp_turn_atom", "id_kind": "mcp_turn_atom"},
}
_OWN_PROJECT = object()
_PROJECT_IDS = itertools.count()

RATE_5000 = "The API rate limit is 5000 requests per hour for every client token"
RATE_7000 = RATE_5000.replace("5000", "7000")
RATE_9000 = RATE_5000.replace("5000", "9000")
RATE_5000_RU = "Лимит запросов к API составляет 30 запросов в минуту для каждого токена клиента"
REDIS = "We use Redis for the session cache in the production environment of the billing service"
REDIS_NOT = "We do not use Redis for the session cache in the production environment of the billing service"
PREFERENCE = "I prefer answers in 5 short bullet points with the key command first"


def new_project() -> str:
    return f"project_{next(_PROJECT_IDS)}"


def enqueue_atoms(
    service: ArchitectOSService,
    texts: list[str],
    *,
    chat: str = "chat-1",
    project: str = "project_a",
    template: str = "chat_session_atom",
    confidence: float = 0.9,
    kind: str = "project",
    node_type: str = "Decision",
    revision: int = 1,
    caller: Any = _OWN_PROJECT,
) -> list[dict[str, Any]]:
    """Capture facts the way a turn does: ``_enqueue_session_fact_atoms`` builds the real label and body."""
    facts = [{"text": text, "confidence": confidence, "kind": kind, "type": node_type, "source": "user_statement"} for text in texts]
    return service._enqueue_session_fact_atoms(  # noqa: SLF001 - the seam both Ask and MCP turns go through
        project, chat, revision, facts, mode="strict", trigger="test",
        caller_project_id=project if caller is _OWN_PROJECT else caller, **_TEMPLATE_ARGS[template],
    )


def atom_nodes(service: ArchitectOSService, project_id: str | None = None) -> list[MemoryNode]:
    """Nodes written from capture atoms (stored as in the graph: active or not), in store order (``updated_at``, to the second)."""
    nodes = [node for node in service.repository.list_nodes() if (node.metadata or {}).get("template") in ATOM_TEMPLATES]
    return [node for node in nodes if project_id is None or node.project_id == project_id]


def is_live(node: MemoryNode) -> bool:
    return node.status == "active" and not node.metadata.get("invalid_at")


def live_atoms(service: ArchitectOSService, project_id: str | None = None) -> list[MemoryNode]:
    return [node for node in atom_nodes(service, project_id) if is_live(node)]


def node_with(service: ArchitectOSService, fact: str, project_id: str | None = None) -> MemoryNode:
    found = [node for node in atom_nodes(service, project_id) if node.text.endswith(fact)]
    assert len(found) == 1, f"expected one node for {fact!r}, found {len(found)}"
    return found[0]


def supersedes_edges(service: ArchitectOSService) -> list[tuple[str, str]]:
    return [(edge.source, edge.target) for edge in service.repository.list_edges() if edge.type == "SUPERSEDES"]


_READ_STATS = frozenset({"access_count", "last_accessed_at", "memory_score", "last_refresh_reason"})


def node_view(service: ArchitectOSService, node_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A node and its events as a write could change them (``updated_at`` and read statistics left out)."""
    node = service.repository.get_node(node_id).to_dict()
    node["metadata"] = {key: value for key, value in node["metadata"].items() if key not in _READ_STATS}
    node.pop("updated_at")
    return node, service.repository.list_memory_events(node_id)


def candidates_of(service: ArchitectOSService, project_id: str, status: str | None = None) -> list[dict[str, Any]]:
    items = service.repository.list_memory_candidates(project_id, status, 500)
    return [item for item in items if (item.get("metadata") or {}).get("template") in ATOM_TEMPLATES]


def queued_atoms(service: ArchitectOSService, project_id: str) -> list[dict[str, Any]]:
    """Capture atoms the Review Queue listing shows (it lists status ``candidate``)."""
    items = service.list_memory_candidates(project_id, status="candidate", limit=500)["candidates"]
    return [item for item in items if (item.get("metadata") or {}).get("template") in ATOM_TEMPLATES]


def close_reasons(candidate: dict[str, Any]) -> set[str]:
    """Why a candidate was closed: ``reject_reason`` and ``metadata.auto_capture`` (reason, outcome), normalized."""
    capture = dict((candidate.get("metadata") or {}).get("auto_capture") or {})
    raw = (candidate.get("reject_reason"), capture.get("reason"), capture.get("outcome"))
    return {re.sub(r"[\s\-]+", "_", str(value).strip().lower()) for value in raw if value}


def closed_for(service: ArchitectOSService, project_id: str, reason: str) -> list[dict[str, Any]]:
    """Capture atoms of the project closed as ``rejected`` for ``reason``."""
    return [
        item for item in candidates_of(service, project_id, "rejected")
        if any(reason in found for found in close_reasons(item))
    ]


def pair_templates(row: dict[str, Any]) -> list[tuple[str, str]]:
    return [tuple(row["templates"])] if row.get("templates") else [(name, name) for name in TURN_TEMPLATES]  # type: ignore[misc]


def pairs_with(outcome: str, verdict: str | None = None) -> list[dict[str, Any]]:
    return [
        row for row in DEDUP_PAIRS
        if not row["residual"] and row["outcome"] == outcome and (verdict is None or row["verdict"] == verdict)
    ]


class CapturePolicyUnitTests(unittest.TestCase):
    def test_defaults_are_auto_normal(self) -> None:
        policy = normalize_capture_settings(None)
        self.assertEqual((policy["mode"], policy["aggressiveness"], policy["min_confidence"]), ("auto", "normal", 0.7))
        self.assertEqual(policy["chat_memory_mode"], "strict")

    def test_bogus_values_fall_back(self) -> None:
        policy = normalize_capture_settings({"mode": "yolo", "aggressiveness": "max", "min_confidence": "x"})
        self.assertEqual(policy["mode"], DEFAULT_MEMORY_CAPTURE["mode"])
        self.assertEqual(policy["aggressiveness"], "normal")
        self.assertEqual(policy["min_confidence"], 0.7)
        self.assertEqual(normalize_capture_settings({"min_confidence": 7})["min_confidence"], 1.0)

    def test_legacy_mapping(self) -> None:
        self.assertEqual(capture_from_legacy({"chat_memory_mode": "off"})["mode"], "off")
        review = capture_from_legacy({"chat_memory_mode": "strict", "chat_auto_accept": False})
        self.assertEqual((review["mode"], review["aggressiveness"]), ("review", "normal"))
        eager = capture_from_legacy({"chat_memory_mode": "aggressive", "chat_auto_accept": True})
        self.assertEqual((eager["mode"], eager["aggressiveness"], eager["chat_memory_mode"]), ("auto", "eager", "aggressive"))
        self.assertEqual(capture_from_legacy({})["mode"], "auto")

    def test_mirror_round_trips(self) -> None:
        for raw in ({"mode": "off"}, {"mode": "review", "aggressiveness": "eager"}, {"mode": "auto", "aggressiveness": "conservative"}):
            policy = normalize_capture_settings(raw)
            back = capture_from_legacy(legacy_mirror(policy))
            self.assertEqual(back["mode"], policy["mode"])
            self.assertEqual(back["chat_memory_mode"], policy["chat_memory_mode"])

    def test_conservative_keeps_only_user_facts(self) -> None:
        facts = [
            {"text": "a", "source": "user_statement"},
            {"text": "b", "source": "assistant_extract"},
            {"text": "c", "source": "turn_compact"},
        ]
        self.assertEqual(filter_facts_for_policy(facts, {"aggressiveness": "conservative"}), facts[:1])
        self.assertEqual(filter_facts_for_policy(facts, {"aggressiveness": "normal"}), facts)


class CapturePolicyServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = ArchitectOSService(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _finalize(self, message: str) -> dict[str, Any]:
        result = self.service.post_chat_message({"project_id": "architectos", "message": message, "provider_id": "local-memory"})
        return self.service.finalize_chat_session(result["chat"]["id"], force=True, trigger="manual")

    def _atoms(self, status: str | None) -> list[dict[str, Any]]:
        items = self.service.list_memory_candidates("architectos", status=status)["candidates"]
        return [item for item in items if (item.get("metadata") or {}).get("template") == "chat_session_atom"]

    def test_fresh_install_defaults_to_auto_and_exposes_settings(self) -> None:
        settings = self.service.settings()
        capture = settings["memory_capture"]
        self.assertEqual(capture["mode"], "auto")
        self.assertIn("stats_7d", capture)
        self.assertTrue(settings["memory_lifecycle"]["chat_auto_accept"])

    def test_legacy_install_without_policy_is_derived(self) -> None:
        self.service.repository.set_setting("memory_lifecycle", {
            **self.service.repository.get_setting("memory_lifecycle"), "chat_memory_mode": "aggressive", "chat_auto_accept": False,
        })
        self.service.repository.set_setting("memory_capture", {})
        policy = self.service.memory_capture_settings()
        self.assertEqual((policy["mode"], policy["aggressiveness"]), ("review", "eager"))

    def test_policy_patch_mirrors_into_legacy_keys(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review", "aggressiveness": "eager"}})
        life = self.service.repository.get_setting("memory_lifecycle")
        self.assertEqual((life["chat_memory_mode"], life["chat_auto_accept"]), ("aggressive", False))
        self.service.update_settings({"memory_capture": {"mode": "off"}})
        self.assertEqual(self.service.repository.get_setting("memory_lifecycle")["chat_memory_mode"], "off")

    def test_legacy_patch_rederives_policy(self) -> None:
        self.service.update_settings({"memory_lifecycle": {"chat_auto_accept": False}})
        self.assertEqual(self.service.memory_capture_settings()["mode"], "review")
        self.service.update_settings({"memory_lifecycle": {"chat_memory_mode": "off"}})
        self.assertEqual(self.service.memory_capture_settings()["mode"], "off")

    def test_auto_mode_writes_decisions_and_constraints_at_once(self) -> None:
        finalized = self._finalize(f"{DECISION}\n{CONSTRAINT}")
        atoms = finalized["atoms"]
        self.assertGreaterEqual(len(atoms), 2)
        self.assertTrue(all(item["status"] == "promoted" for item in atoms))
        self.assertEqual(self._atoms("candidate"), [])
        types = {item["type"] for item in atoms}
        self.assertTrue(types & {"Decision", "Constraint"})
        for item in atoms:
            node = self.service.repository.get_node(item["promoted_node_id"])
            assert node is not None
            self.assertEqual(node.status, "active")
            self.assertTrue(item["metadata"].get("auto_accepted"))

    def test_review_mode_queues_everything(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        finalized = self._finalize(f"{DECISION}\n{CONSTRAINT}")
        self.assertTrue(all(item["status"] == "candidate" for item in finalized["atoms"]))
        self.assertGreaterEqual(len(self._atoms("candidate")), 2)

    def test_off_mode_captures_nothing_but_explicit_saves(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "off"}})
        finalized = self._finalize(DECISION)
        self.assertEqual(finalized.get("atoms") or [], [])
        self.assertEqual(self.service.list_memory_candidates("architectos", status=None)["candidates"], [])
        turn = self.service.capture_memory_turn(DECISION, project_id="architectos")
        self.assertFalse(turn["kept"])
        self.assertEqual(turn["capture_mode"], "off")
        explicit = self.service.add_memory({"label": "Branching", "text": DECISION, "type": "Decision"})
        self.assertTrue(explicit.get("id"))

    def test_min_confidence_drops_low_confidence_facts_instead_of_queueing_them(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "auto", "min_confidence": 0.9}})
        self._finalize(DECISION)
        self.assertEqual(self._atoms("candidate"), [], "nothing waits in the Review Queue")
        dropped = self._atoms("rejected")
        self.assertTrue(dropped)
        self.assertTrue(all(any("low_confidence" in reason for reason in close_reasons(item)) for item in dropped))
        self.assertEqual(atom_nodes(self.service), [])

    def test_conservative_drops_assistant_mined_facts(self) -> None:
        # A short, non-durable user question; the facts come from the assistant reply only.
        user = "what did we agree on for the cache?"
        assistant = "Decision: we will use Redis for session cache.\n- Constraint: never store secrets in the database."
        self.service.update_settings({"memory_capture": {"mode": "review", "aggressiveness": "conservative"}})
        turn = self.service.capture_memory_turn(user, assistant, project_id="architectos")
        self.assertTrue(turn["kept"])
        self.assertEqual(turn["atoms"], [])
        self.service.update_settings({"memory_capture": {"aggressiveness": "normal"}})
        turn = self.service.capture_memory_turn(user, assistant, project_id="architectos")
        self.assertTrue(turn["atoms"])

    def test_undo_archives_node_and_rejects_candidate(self) -> None:
        turn = self.service.capture_memory_turn(DECISION, project_id="architectos")
        saved = turn["auto_accepted"][0]
        undone = self.service.undo_auto_capture({"candidate_id": saved["id"]})
        self.assertEqual(undone["candidate"]["status"], "rejected")
        node = self.service.repository.get_node(saved["promoted_node_id"])
        assert node is not None
        self.assertEqual(node.status, "archived")
        self.assertEqual(node.metadata.get("archived_reason"), "auto_capture_undo")
        with self.assertRaises(ValueError):
            self.service.undo_auto_capture({"candidate_id": saved["id"]})
        with self.assertRaises(ValueError):
            self.service.undo_auto_capture({"candidate_id": "missing"})

    def test_undo_refuses_manually_promoted_candidate(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        turn = self.service.capture_memory_turn(DECISION, project_id="architectos")
        queued = turn["queued"][0]
        self.service.promote_memory_candidate(queued["id"])
        with self.assertRaises(ValueError):
            self.service.undo_auto_capture({"candidate_id": queued["id"]})

    def test_stats_count_recent_policy_outcomes(self) -> None:
        turn = self.service.capture_memory_turn(DECISION, project_id="architectos")
        self.service.undo_auto_capture({"candidate_id": turn["auto_accepted"][0]["id"]})
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        self.service.capture_memory_turn(CONSTRAINT, project_id="architectos")
        stats = self.service.memory_capture_stats(days=7)
        self.assertGreaterEqual(stats["auto_saved"], 1)
        self.assertGreaterEqual(stats["undone"], 1)
        self.assertGreaterEqual(stats["queued"], 1)
        self.assertEqual(stats["days"], 7)

    def test_turn_reports_timing_and_pack_tokens(self) -> None:
        turn = self.service.capture_memory_turn(DECISION, project_id="architectos")
        timing = turn["timing"]
        self.assertEqual(set(timing), {"search_ms", "stable_ms", "pack_ms", "extractor_ms", "capture_ms", "total_ms"})
        self.assertTrue(all(value >= 0 for value in timing.values()))
        self.assertGreater(timing["capture_ms"], 0, "the decision is written, so capture took time")
        parts = timing["search_ms"] + timing["stable_ms"] + timing["pack_ms"] + timing["extractor_ms"] + timing["capture_ms"]
        self.assertLessEqual(parts, timing["total_ms"] + 0.5)
        self.assertEqual(turn["pack_tokens"], max(1, round(len(turn["context"]) / 4)))

    def test_turn_event_keeps_counters_without_dialogue_text(self) -> None:
        turn = self.service.capture_memory_turn(DECISION, project_id="architectos", client="codex")
        events = [item for item in self.service.repository.list_keeper_events("architectos") if item.get("kind") == "agent_turn"]
        self.assertEqual(len(events), 1)
        meta = events[0]["metadata"]
        self.assertEqual(meta["timing"], turn["timing"])
        self.assertEqual(meta["pack_tokens"], turn["pack_tokens"])
        self.assertEqual(meta["trigger"], "hook_turn:codex")
        self.assertNotIn("never commit", json.dumps(events[0]).lower())

    def test_stats_split_prompt_and_response_turns(self) -> None:
        empty = self.service.memory_capture_stats(days=7)["agent_turns"]
        self.assertEqual(empty, {
            "count": 0,
            "sources": {"hook": 0, "mcp": 0},
            "prompt": {"count": 0, "latency_ms": {"p50": 0.0, "p95": 0.0}, "pack_tokens_avg": 0.0, "empty_pack_share": 0.0},
            "response": {"count": 0, "latency_ms": {"p50": 0.0, "p95": 0.0}},
        })
        # Empty store: the prompt turn finds nothing; Stop turns only capture.
        first = self.service.capture_memory_turn(DECISION, project_id="architectos", client="claude")
        stops = [
            self.service.capture_memory_turn("", "Switched the cache to Redis with a 15 minute TTL.", project_id="architectos", client="claude"),
            self.service.capture_memory_turn("", CONSTRAINT, project_id="architectos", client="cursor"),
        ]
        second = self.service.capture_memory_turn("Should I commit directly to main?", project_id="architectos")
        self.assertFalse(first["hits"])
        self.assertTrue(second["hits"])
        agent = self.service.memory_capture_stats(days=7)["agent_turns"]
        self.assertEqual(agent["count"], 4)
        self.assertEqual(agent["sources"], {"hook": 3, "mcp": 1})
        prompt = agent["prompt"]
        self.assertEqual(prompt["count"], 2)
        self.assertEqual(prompt["latency_ms"]["p95"], max(first["timing"]["total_ms"], second["timing"]["total_ms"]))
        self.assertEqual(prompt["pack_tokens_avg"], float(second["pack_tokens"]), "a pack with no hits is never injected")
        self.assertEqual(prompt["empty_pack_share"], 0.5)
        response = agent["response"]
        self.assertEqual(response["count"], 2)
        self.assertEqual(response["latency_ms"]["p95"], max(turn["timing"]["total_ms"] for turn in stops))
        self.assertEqual(self.service.memory_capture_stats(days=7, project_id="other")["agent_turns"]["count"], 0)

    def test_turn_event_records_kind_and_source(self) -> None:
        self.service.capture_memory_turn(DECISION, project_id="architectos")
        self.service.capture_memory_turn("", CONSTRAINT, project_id="architectos", client="codex")
        events = self.service.repository.list_keeper_events("architectos", limit=50)
        kinds = sorted(
            (item["metadata"]["turn"], item["metadata"]["source"], item["metadata"]["client"])
            for item in events if item.get("kind") == "agent_turn"
        )
        self.assertEqual(kinds, [("prompt", "mcp", ""), ("response", "hook", "codex")])

    def test_prune_drops_only_old_agent_turn_events(self) -> None:
        self.service.capture_memory_turn(DECISION, project_id="architectos")
        repository = self.service.repository
        old = "2000-01-01T00:00:00Z"
        for status in ("agent_turn", "skipped"):
            repository.add_keeper_event({"project_id": "architectos", "chat_id": "c", "kind": "test", "status": status, "message": "old"})
        with repository._connect() as conn:  # noqa: SLF001 - backdate the rows just written
            conn.execute("UPDATE keeper_events SET updated_at = ? WHERE chat_id = 'c'", (old,))
        self.assertEqual(self.service.prune_agent_turn_events(days=30), 1)
        statuses = [item["status"] for item in repository.list_keeper_events("architectos", limit=50)]
        self.assertEqual(statuses.count("agent_turn"), 1, "the fresh turn stays")
        self.assertIn("skipped", statuses, "other keeper events are never pruned")

    def test_keeper_status_index_exists(self) -> None:
        with self.service.repository._connect() as conn:  # noqa: SLF001 - schema check
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT count(*) FROM keeper_events WHERE status = 'agent_turn' AND updated_at >= ?",
                ("2026-01-01T00:00:00Z",),
            ).fetchall()
        self.assertIn("idx_keeper_events_status", " ".join(str(row[-1]) for row in plan))

    # -- auto mode without a queue: a fact is written or dropped, never left for review ------------------
    def _store(self, text: str, project: str, *, template: str = "chat_session_atom", chat: str = "chat-1") -> MemoryNode:
        """Capture ``text`` as the first fact of a project and return its node (the setup must write exactly one)."""
        enqueue_atoms(self.service, [text], project=project, template=template, chat=chat)
        stored = atom_nodes(self.service, project)
        self.assertEqual(len(stored), 1, "setup: the first fact is written")
        return stored[0]

    def _beside(self, project: str, old: MemoryNode) -> MemoryNode:
        """The one atom node of the project other than ``old``."""
        others = [node for node in atom_nodes(self.service, project) if node.id != old.id]
        self.assertEqual(len(others), 1, "the incoming fact is written as one new node")
        return others[0]

    def _assert_queue_empty(self, project: str) -> None:
        self.assertEqual([item["label"] for item in queued_atoms(self.service, project)], [])

    def test_fact_below_min_confidence_is_dropped_with_a_reason(self) -> None:
        facts = {"en": "The deploy pipeline keeps build artifacts for fourteen days", "ru": "Пайплайн деплоя хранит артефакты сборки четырнадцать дней"}
        for template, (lang, text) in itertools.product(TURN_TEMPLATES, facts.items()):
            with self.subTest(template=template, lang=lang):
                project = new_project()
                enqueue_atoms(self.service, [text], project=project, template=template, confidence=0.6)
                self.assertEqual(atom_nodes(self.service, project), [])
                self.assertEqual(len(closed_for(self.service, project, "low_confidence")), 1)
                self._assert_queue_empty(project)

    def test_project_fact_from_min_confidence_up_is_written_and_min_confidence_is_the_only_threshold(self) -> None:
        for confidence in (0.7, 0.75):
            with self.subTest(confidence=confidence):
                project = new_project()
                enqueue_atoms(self.service, [RATE_5000], project=project, confidence=confidence, kind="project")
                self.assertEqual(len(live_atoms(self.service, project)), 1)
                self.assertEqual([item["status"] for item in candidates_of(self.service, project)], ["promoted"])
                self._assert_queue_empty(project)
        self.service.update_settings({"memory_capture": {"min_confidence": 0.9}})
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project, confidence=0.8)
        self.assertEqual(atom_nodes(self.service, project), [])
        self.assertEqual(len(closed_for(self.service, project, "low_confidence")), 1)
        self._assert_queue_empty(project)

    def test_low_confidence_reject_does_not_block_a_later_capture_of_the_same_fact(self) -> None:
        for template, text in (("chat_session_atom", RATE_5000), ("mcp_turn_atom", RATE_5000_RU)):
            with self.subTest(template=template):
                project = new_project()
                enqueue_atoms(self.service, [text], project=project, template=template, chat="chat-1", confidence=0.5)
                self.assertEqual(len(closed_for(self.service, project, "low_confidence")), 1)
                self.assertEqual(atom_nodes(self.service, project), [])
                enqueue_atoms(self.service, [text], project=project, template=template, chat="chat-2", confidence=0.95)
                self.assertEqual(len(live_atoms(self.service, project)), 1, "the same fact at 0.95 is written")
                self._assert_queue_empty(project)

    def test_zero_edit_restatement_is_a_duplicate_and_writes_nothing(self) -> None:
        texts = [row["a"] for row in pairs_with("reject", "duplicate")] + [RATE_5000_RU]
        for text, (stored_template, incoming_template) in itertools.product(texts, itertools.product(TURN_TEMPLATES, repeat=2)):
            with self.subTest(text=text[:40], stored=stored_template, incoming=incoming_template):
                project = new_project()
                stored = self._store(text, project, template=stored_template)
                enqueue_atoms(self.service, [text], project=project, template=incoming_template, chat="chat-2")
                self.assertEqual([node.id for node in atom_nodes(self.service, project)], [stored.id])
                self.assertEqual(len(closed_for(self.service, project, "duplicate")), 1)
                self._assert_queue_empty(project)

    def test_duplicate_claim_is_suppressed_only_while_its_target_is_active(self) -> None:
        project = new_project()
        stored = self._store(RATE_5000, project)
        for chat in ("chat-2", "chat-3"):
            enqueue_atoms(self.service, [RATE_5000], project=project, chat=chat)
            self.assertEqual([node.id for node in atom_nodes(self.service, project)], [stored.id], chat)
            self._assert_queue_empty(project)
        self.assertGreaterEqual(len(closed_for(self.service, project, "duplicate")), 1)
        stored.status = "archived"
        self.service.repository.upsert_node(stored)
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-4")
        written = live_atoms(self.service, project)
        self.assertEqual([node.text.endswith(RATE_5000) for node in written], [True], "the claim is free again once its target is gone")
        self._assert_queue_empty(project)

    def test_one_inserted_negation_is_a_conflict_and_changes_nothing(self) -> None:
        for row in pairs_with("reject", "conflict"):
            for stored_template, incoming_template in pair_templates(row):
                with self.subTest(pair=row["id"], stored=stored_template, incoming=incoming_template):
                    project = new_project()
                    stored = self._store(row["a"], project, template=stored_template)
                    before, edges = node_view(self.service, stored.id), len(self.service.repository.list_edges())
                    enqueue_atoms(self.service, [row["b"]], project=project, template=incoming_template, chat="chat-2")
                    self.assertEqual([node.id for node in atom_nodes(self.service, project)], [stored.id])
                    self.assertEqual(node_view(self.service, stored.id), before)
                    self.assertEqual(len(self.service.repository.list_edges()), edges)
                    self.assertEqual(len(closed_for(self.service, project, "conflict")), 1)
                    self._assert_queue_empty(project)

    def test_conflict_reject_does_not_block_a_later_capture_of_the_same_fact(self) -> None:
        project = new_project()
        stored = self._store(REDIS, project)
        enqueue_atoms(self.service, [REDIS_NOT], project=project, chat="chat-2")
        self.assertEqual(len(closed_for(self.service, project, "conflict")), 1)
        stored.status = "archived"
        self.service.repository.upsert_node(stored)
        enqueue_atoms(self.service, [REDIS_NOT], project=project, chat="chat-3")
        self.assertEqual([node.text.endswith(REDIS_NOT) for node in live_atoms(self.service, project)], [True])
        self._assert_queue_empty(project)

    def test_value_change_from_another_turn_replaces_the_own_head(self) -> None:
        changes = [(row["a"], row["b"], pair_templates(row)) for row in pairs_with("replace", "update")]
        changes.append((RATE_5000, RATE_9000, pair_templates({})))
        changes.append((RATE_5000_RU, RATE_5000_RU.replace("30", "90"), pair_templates({})))
        for old_text, new_text, templates in changes:
            for stored_template, incoming_template in templates:
                with self.subTest(old=old_text[:40], stored=stored_template, incoming=incoming_template):
                    project = new_project()
                    stored = self._store(old_text, project, template=stored_template)
                    enqueue_atoms(self.service, [new_text], project=project, template=incoming_template, chat="chat-2")
                    new = self._beside(project, stored)
                    self.assertEqual([node.id for node in live_atoms(self.service, project)], [new.id])
                    old = self.service.repository.get_node(stored.id)
                    assert old is not None
                    self.assertTrue(old.metadata.get("invalid_at"))
                    self.assertEqual(old.metadata.get("superseded_by"), new.id)
                    self.assertIn((new.id, stored.id), supersedes_edges(self.service))
                    self.assertEqual(sorted(item["status"] for item in candidates_of(self.service, project)), ["promoted", "promoted"])
                    self._assert_queue_empty(project)
                    hits = {hit["node"]["id"] for hit in self.service.search_memory(new_text, project_id=project)["hits"]}
                    self.assertIn(new.id, hits)
                    self.assertNotIn(stored.id, hits, "the replaced fact is out of search")

    def test_value_change_that_may_not_replace_keeps_both_facts(self) -> None:
        same_turn = [(RATE_5000, RATE_9000, template, template, "chat-1") for template in TURN_TEMPLATES]
        # The gate says update, but a number that names the item ("Stage 2", "Спринт 15") never replaces.
        numbered = [
            (row["a"], row["b"], stored, incoming, "chat-2")
            for row in pairs_with("keep_both", "update") for stored, incoming in pair_templates(row)
        ]
        for old_text, new_text, stored_template, incoming_template, chat in same_turn + numbered:
            with self.subTest(old=old_text[:40], stored=stored_template, chat=chat):
                project = new_project()
                stored = self._store(old_text, project, template=stored_template, chat="chat-1")
                enqueue_atoms(self.service, [new_text], project=project, template=incoming_template, chat=chat)
                new = self._beside(project, stored)
                self.assertEqual(sorted(node.id for node in live_atoms(self.service, project)), sorted([stored.id, new.id]))
                self.assertEqual(new.metadata.get("possible_duplicate_of"), stored.id)
                self.assertEqual((new.metadata.get("dedup_suggestion") or {}).get("action"), "update")
                self.assertEqual(supersedes_edges(self.service), [])
                self._assert_queue_empty(project)

    def test_a_value_that_flips_back_never_overwrites_a_replaced_fact(self) -> None:
        # A replaced fact stays in store as history: a later replacement with the same text takes a new id.
        long_value = next(row for row in DEDUP_PAIRS if row["id"] == "replace_ru")  # the value sits past the 72-char label
        for (old_text, new_text), caller in itertools.product(((RATE_5000, RATE_9000), (long_value["a"], long_value["b"])), (_OWN_PROJECT, None)):
            with self.subTest(old=old_text[:40], caller=caller):
                project = new_project()
                retired: set[str] = set()
                for step in range(5):
                    enqueue_atoms(self.service, [new_text if step % 2 else old_text], project=project, chat=f"chat-{step}", caller=caller)
                    nodes = atom_nodes(self.service, project)
                    self.assertEqual(len(nodes), step + 1, f"step {step}: every replacement is a new node")
                    self.assertEqual(len([node for node in nodes if is_live(node)]), 1, f"step {step}")
                    self.assertTrue(retired <= {node.id for node in nodes if node.metadata.get("invalid_at")}, f"step {step}: a replaced fact stays retired")
                    retired = {node.id for node in nodes if node.metadata.get("invalid_at")}
                edges = supersedes_edges(self.service)
                self.assertEqual([edge for edge in edges if edge[::-1] in edges], [])
                self._assert_queue_empty(project)

    def test_value_change_in_a_later_revision_of_the_same_chat_replaces_the_head(self) -> None:
        # An Ask chat is finalized again after the person continued it: same chat, next session revision.
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                stored = self._store(RATE_5000, project, template=template, chat="chat-1")
                enqueue_atoms(self.service, [RATE_9000], project=project, template=template, chat="chat-1", revision=2)
                new = self._beside(project, stored)
                self.assertEqual([node.id for node in live_atoms(self.service, project)], [new.id])
                self.assertIn((new.id, stored.id), supersedes_edges(self.service))
                self._assert_queue_empty(project)

    def test_a_number_that_designates_an_item_never_replaces_the_stored_fact(self) -> None:
        invoice = {
            "en": ("Invoice № 5 is issued to the customer on the first day of every month",
                   "Invoice № 6 is issued to the customer on the first day of every month"),
            "ru": ("Счёт № 5 выставляется заказчику в первый день каждого месяца",
                   "Счёт № 6 выставляется заказчику в первый день каждого месяца"),
        }
        for lang, (old_text, new_text) in invoice.items():
            for template in TURN_TEMPLATES:
                with self.subTest(lang=lang, template=template):
                    project = new_project()
                    stored = self._store(old_text, project, template=template)
                    enqueue_atoms(self.service, [new_text], project=project, template=template, chat="chat-2")
                    new = self._beside(project, stored)
                    self.assertEqual(sorted(node.id for node in live_atoms(self.service, project)), sorted([stored.id, new.id]))
                    self.assertEqual(new.metadata.get("possible_duplicate_of"), stored.id)
                    self.assertEqual(supersedes_edges(self.service), [])
                    self._assert_queue_empty(project)

    def test_near_neighbour_without_the_judge_is_written_with_possible_duplicate_of(self) -> None:
        near = [row for row in DEDUP_PAIRS if row["id"] in {"alive_function_word_ru", "alive_swap_counts_en", "alive_swapped_roles_en"}]
        self.assertEqual(len(near), 3)
        for row in near:
            with self.subTest(pair=row["id"]):
                project = new_project()
                stored = self._store(row["a"], project)
                enqueue_atoms(self.service, [row["b"]], project=project, chat="chat-2")
                new = self._beside(project, stored)
                self.assertEqual(sorted(node.id for node in live_atoms(self.service, project)), sorted([stored.id, new.id]))
                self.assertEqual(new.metadata.get("possible_duplicate_of"), stored.id)
                self.assertEqual(supersedes_edges(self.service), [])
                self._assert_queue_empty(project)

    def test_legacy_chat_fact_keeper_candidate_follows_the_same_rules(self) -> None:
        # No producer builds this template any more; candidates stored earlier still go through the auto path.
        body = "Durable fact extracted from Ask (not a full transcript).\n\n"

        def legacy(project: str, fact: str, confidence: float, node_type: str = "Decision") -> dict[str, Any]:
            return self.service.repository.upsert_memory_candidate({
                "id": f"legacy-{project}", "project_id": project, "source_type": "chat", "source_ref": "chat-old", "status": "candidate",
                "label": f"Chat fact: {fact[:72]}", "type": node_type, "scope": "project", "text": f"{body}{fact}", "confidence": confidence,
                "metadata": {"template": "chat_fact_keeper", "kind": "project", "fact_key": fact},
            })

        low = new_project()
        self.service._maybe_auto_accept_chat_candidate(legacy(low, RATE_5000, 0.6), caller_project_id=low)  # noqa: SLF001
        self.assertEqual(atom_nodes(self.service, low), [])
        self.assertEqual(len(closed_for(self.service, low, "low_confidence")), 1)
        wrong_type = new_project()
        self.service._maybe_auto_accept_chat_candidate(legacy(wrong_type, RATE_5000, 0.9, "Meeting"), caller_project_id=wrong_type)  # noqa: SLF001
        self.assertEqual(atom_nodes(self.service, wrong_type), [])
        self.assertEqual(len(closed_for(self.service, wrong_type, "type")), 1)
        ok = new_project()
        self.service._maybe_auto_accept_chat_candidate(legacy(ok, RATE_5000, 0.75), caller_project_id=ok)  # noqa: SLF001
        self.assertEqual(len(live_atoms(self.service, ok)), 1)
        for project in (low, wrong_type, ok):
            self._assert_queue_empty(project)

    def test_a_different_fact_about_the_same_topic_is_written_beside_the_old_one(self) -> None:
        for row in pairs_with("write"):
            for stored_template, incoming_template in pair_templates(row):
                with self.subTest(pair=row["id"], stored=stored_template, incoming=incoming_template):
                    project = new_project()
                    stored = self._store(row["a"], project, template=stored_template)
                    enqueue_atoms(self.service, [row["b"]], project=project, template=incoming_template, chat="chat-2")
                    new = self._beside(project, stored)
                    self.assertEqual(sorted(node.id for node in live_atoms(self.service, project)), sorted([stored.id, new.id]))
                    self.assertEqual(supersedes_edges(self.service), [])
                    self._assert_queue_empty(project)

    def test_two_unrelated_facts_about_one_file_both_stay_alive(self) -> None:
        facts = {
            "en": ("`storage.py` opens every SQLite connection with a 30 second busy timeout",
                   "`storage.py` stores each memory node as one JSON payload row"),
            "ru": ("В `storage.py` каждое соединение SQLite открывается с таймаутом блокировки 30 секунд",
                   "В `storage.py` каждый узел памяти хранится одной строкой с JSON"),
        }
        for (lang, (first, second)), template in itertools.product(facts.items(), TURN_TEMPLATES):
            with self.subTest(lang=lang, template=template):
                project = new_project()
                stored = self._store(first, project, template=template)
                enqueue_atoms(self.service, [second], project=project, template=template, chat="chat-2")
                new = self._beside(project, stored)
                self.assertEqual(sorted(node.id for node in live_atoms(self.service, project)), sorted([stored.id, new.id]))
                self.assertEqual(supersedes_edges(self.service), [])
                self.assertEqual([item["status"] for item in candidates_of(self.service, project, "candidate")], [])
                self._assert_queue_empty(project)

    def test_value_change_of_a_turn_is_not_skipped_before_the_gate(self) -> None:
        # Both turns go through capture_memory_turn: the lexical near-duplicate of the old limit must not drop the new one.
        # The facts score 0.84, under the former project threshold: it is ignored now, set low so the first turn is written on HEAD too.
        self.service.update_settings({"memory_capture": {"auto_project_min_confidence": 0.7}})
        first = self.service.capture_memory_turn("Architecture decision: the API rate limit is 5000 requests per hour.", project_id="project_a")
        second = self.service.capture_memory_turn("Architecture decision: the API rate limit is 9000 requests per hour.", project_id="project_a")
        self.assertEqual((len(first["auto_accepted"]), first["queued"]), (1, []))
        self.assertEqual((len(second["auto_accepted"]), second["queued"]), (1, []))
        nodes = atom_nodes(self.service, "project_a")
        self.assertEqual(len(nodes), 2)
        # By relation, not by position: the store lists nodes by updated_at, to the second.
        old = next(node for node in nodes if node.metadata.get("superseded_by"))
        new = next(node for node in nodes if node.id != old.id)
        self.assertTrue(new.text.endswith("9000 requests per hour."))
        self.assertEqual([node.id for node in live_atoms(self.service, "project_a")], [new.id])
        self.assertIn((new.id, old.id), supersedes_edges(self.service))
        self._assert_queue_empty("project_a")

    def test_facts_of_one_turn_reach_the_gate_instead_of_being_collapsed(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                enqueue_atoms(self.service, [REDIS, REDIS_NOT], project=project, template=template)
                self.assertEqual([node.text.endswith(REDIS) for node in live_atoms(self.service, project)], [True])
                self.assertEqual(len(closed_for(self.service, project, "conflict")), 1, "the contradiction is judged, not folded away")
                self._assert_queue_empty(project)

    def test_ask_session_keeps_two_value_facts_of_one_turn(self) -> None:
        finalized = self._finalize(
            "Architecture decision: the rate limit is 5000 requests per hour.\n"
            "Architecture decision: the rate limit is 9000 requests per hour."
        )
        self.assertEqual(len(finalized["atoms"]), 2)
        nodes = live_atoms(self.service, "architectos")
        self.assertEqual(len(nodes), 2, "one turn never replaces its own fact")
        self.assertEqual(supersedes_edges(self.service), [])
        self._assert_queue_empty("architectos")

    def test_type_outside_the_auto_accept_set_is_rejected_with_a_reason(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                enqueue_atoms(self.service, [RATE_5000], project=project, template=template, node_type="Meeting")
                self.assertEqual(atom_nodes(self.service, project), [])
                self.assertEqual(len(closed_for(self.service, project, "type")), 1)
                self._assert_queue_empty(project)

    def test_review_mode_still_queues_every_atom(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        for template, confidence in itertools.product(TURN_TEMPLATES, (0.9, 0.6)):
            with self.subTest(template=template, confidence=confidence):
                project = new_project()
                enqueue_atoms(self.service, [RATE_5000], project=project, template=template, confidence=confidence)
                self.assertEqual(atom_nodes(self.service, project), [])
                self.assertEqual([item["status"] for item in candidates_of(self.service, project)], ["candidate"])
                self.assertEqual(len(queued_atoms(self.service, project)), 1)

    def test_a_fact_rejected_by_a_person_stays_rejected_in_auto_mode(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project)
        queued = queued_atoms(self.service, project)
        self.assertEqual(len(queued), 1)
        self.service.reject_memory_candidate(queued[0]["id"], {"reason": "not durable"})
        self.service.update_settings({"memory_capture": {"mode": "auto"}})
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-2")
        self.assertEqual(atom_nodes(self.service, project), [])
        self._assert_queue_empty(project)

    def test_candidate_closed_by_another_path_is_not_promoted(self) -> None:
        repository = self.service.repository
        real_upsert = repository.upsert_memory_candidate
        project = new_project()

        def upsert_then_reject_elsewhere(candidate: dict[str, Any]) -> dict[str, Any]:
            saved = real_upsert(candidate)
            # Review (or the TTL sweep) decides the very card the turn just opened.
            repository.update_memory_candidate({**saved, "status": "rejected", "reject_reason": "rejected in review"})
            return saved

        with mock.patch.object(repository, "upsert_memory_candidate", side_effect=upsert_then_reject_elsewhere):
            enqueue_atoms(self.service, [RATE_5000], project=project)
        self.assertEqual(atom_nodes(self.service, project), [], "a decided candidate writes nothing")
        decided = candidates_of(self.service, project)
        self.assertEqual([(item["status"], item["reject_reason"]) for item in decided], [("rejected", "rejected in review")])
        self.assertFalse(decided[0].get("promoted_node_id"))
        self._assert_queue_empty(project)

    def test_candidate_status_change_is_a_compare_and_swap(self) -> None:
        # Seam of docs/notes/auto-capture-no-queue.md section 5:
        # repository.transition_memory_candidate(candidate, expected="candidate") is UPDATE ... WHERE id = ? AND status = expected.
        repository = self.service.repository
        self.assertTrue(
            hasattr(repository, "transition_memory_candidate"),
            "missing seam: repository.transition_memory_candidate(candidate, expected='candidate')",
        )
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project)
        stale = queued_atoms(self.service, project)[0]
        decided = repository.transition_memory_candidate({**stale, "status": "rejected", "reject_reason": "rejected in review"}, expected="candidate")
        self.assertEqual(decided["status"], "rejected")
        with self.assertRaises(Exception):  # noqa: B017 - the exception type is the implementation's choice
            repository.transition_memory_candidate({**stale, "status": "promoted", "promoted_node_id": "node_x"}, expected="candidate")
        stored = repository.get_memory_candidate(stale["id"])
        assert stored is not None
        self.assertEqual((stored["status"], stored["reject_reason"]), ("rejected", "rejected in review"))
        self.assertFalse(stored.get("promoted_node_id"))

    def test_two_concurrent_replacements_of_one_head_leave_one_live_head(self) -> None:
        project = new_project()
        stored = self._store(RATE_5000, project)
        service = self.service
        real_gate = service._gate_decision  # noqa: SLF001
        both_decided = threading.Barrier(2)
        waited = threading.local()
        raced: list[int] = []

        def gate_then_wait(*args: Any, **kwargs: Any) -> Any:
            decided = real_gate(*args, **kwargs)
            if not getattr(waited, "done", False):
                waited.done = True
                try:
                    both_decided.wait(timeout=2)  # both writers decided on the same head before either writes
                    raced.append(threading.get_ident())
                except threading.BrokenBarrierError:
                    pass
            return decided

        errors: list[BaseException] = []

        def capture(text: str, chat: str) -> None:
            try:
                enqueue_atoms(service, [text], project=project, chat=chat)
            except BaseException as exc:  # noqa: BLE001 - reported by the main thread
                errors.append(exc)

        with mock.patch.object(service, "_gate_decision", side_effect=gate_then_wait):
            threads = [threading.Thread(target=capture, args=(RATE_7000, "chat-2")), threading.Thread(target=capture, args=(RATE_9000, "chat-3"))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertEqual(errors, [])
        heads = live_atoms(self.service, project)
        self.assertEqual(len(heads), 1, [node.text[-30:] for node in heads])
        self.assertNotEqual(heads[0].id, stored.id, "the old head was replaced")
        self.assertEqual([target for _, target in supersedes_edges(self.service)].count(stored.id), 1, "the old head is replaced once")
        self.assertEqual([item["status"] for item in candidates_of(self.service, project, "candidate")], [])
        self._assert_queue_empty(project)
        self.assertEqual(len(raced), 2, "premise: both writers took their decision on the same head before either wrote")


class CallerProjectCaptureTests(unittest.TestCase):
    """Auto-accept runs the gate under the project the capture ran under."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = ArchitectOSService(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _promote_callers(self, run: Any) -> list[str | None]:
        service = self.service
        with mock.patch.object(service, "promote_memory_candidate", wraps=service.promote_memory_candidate) as promote:
            run()
        self.assertTrue(promote.called)
        return [call.kwargs.get("caller_project_id") for call in promote.call_args_list]

    # Retrieval (memory_turn packs context first) records reads on the hits it returns.
    _READ_KEYS = frozenset({"access_count", "last_accessed_at", "memory_score", "last_refresh_reason"})

    def _gate_view(self, node_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """A node and its events as the dedup gate could change them (retrieval read stats left out)."""
        node = self.service.repository.get_node(node_id).to_dict()
        node["metadata"] = {key: value for key, value in node["metadata"].items() if key not in self._READ_KEYS}
        node.pop("updated_at")
        return node, self.service.repository.list_memory_events(node_id)

    def _statuses(self, project_id: str) -> set[str]:
        return {str(event.get("status")) for event in self.service.repository.list_keeper_events(project_id=project_id, limit=200)}

    def test_turn_auto_accept_passes_the_callers_project_to_promote(self) -> None:
        callers = self._promote_callers(lambda: self.service.capture_memory_turn(DECISION, project_id="project_a"))
        self.assertEqual(set(callers), {"project_a"})

    def test_unbound_turn_has_no_caller_project(self) -> None:
        turns: list[dict[str, Any]] = []
        callers = self._promote_callers(lambda: turns.append(self.service.capture_memory_turn(DECISION)))
        self.assertEqual(set(callers), {None})
        self.assertEqual(turns[0]["project_id"], "architectos")

    def test_ask_chat_finalize_passes_the_chat_project(self) -> None:
        def finalize() -> None:
            chat = self.service.post_chat_message({"project_id": "project_a", "message": DECISION, "provider_id": "local-memory"})
            self.service.finalize_chat_session(chat["chat"]["id"], force=True, trigger="manual")

        self.assertEqual(set(self._promote_callers(finalize)), {"project_a"})

    def test_held_auto_accept_writes_and_queues_nothing(self) -> None:
        service = self.service
        # The gate is stubbed to answer held; the node's text must not flag the atoms as duplicates first.
        held_node = service.repository.add_node(
            "Decision", "Release train", "shared", "Release trains leave every second Tuesday.", None, author_project_id="project_b",
        )
        before = service.memory_capture_stats(project_id="project_a")["auto_saved"]
        with (
            mock.patch.object(service, "_gate_decision", return_value=(DedupDecision(), held_node)),
            mock.patch.object(service, "promote_memory_candidate") as promote,
        ):
            chat = service.post_chat_message({"project_id": "project_a", "message": DECISION, "provider_id": "local-memory"})
            service.finalize_chat_session(chat["chat"]["id"], force=True, trigger="manual")
            turn = service.capture_memory_turn("Architecture decision: always squash merge pull requests.", project_id="project_a")
        promote.assert_not_called()
        self.assertEqual((turn["auto_accepted"], turn["queued"]), ([], []))
        self.assertEqual(service.memory_capture_stats(project_id="project_a")["auto_saved"], before)
        held = service.repository.list_memory_candidates(project_id="project_a", status="rejected", limit=50)
        self.assertEqual({item["metadata"]["template"] for item in held}, {"chat_session_atom", "mcp_turn_atom"})
        # Held atoms are neither saved nor queued (auto mode queues nothing, so no such event at all).
        logged = {
            str((event.get("metadata") or {}).get("candidate_id"))
            for event in service.repository.list_keeper_events(project_id="project_a", limit=200)
            if event.get("status") in {"auto_accepted", "candidate_created"}
        }
        self.assertFalse(logged & {item["id"] for item in held})
        for candidate in held:
            self.assertEqual(candidate["metadata"]["dedup_held_by"], held_node.id)
            self.assertNotIn("auto_accepted", candidate["metadata"])
            with self.assertRaisesRegex(ValueError, "not auto-captured"):
                service.undo_auto_capture({"candidate_id": candidate["id"]})

    # -- auto mode isolation: a project's capture never changes a node another project owns ---------------
    def _shared_preference(self, service: ArchitectOSService) -> MemoryNode:
        """A global (visible to every project) fact that project_a owns."""
        enqueue_atoms(service, [PREFERENCE], project="project_a", kind="user", node_type="Preference")
        stored = atom_nodes(service)
        self.assertEqual([(node.scope, node.author_project_id) for node in stored], [("global", "project_a")])
        return stored[0]

    def _capture_for_b(self, service: ArchitectOSService, text: str, template: str, *, caller: Any = "project_b", chat: str = "chat-b") -> None:
        enqueue_atoms(service, [text], project="project_b", template=template, kind="user", node_type="Preference", chat=chat, caller=caller)

    def _service_for(self, name: str) -> ArchitectOSService:
        return ArchitectOSService(Path(self._tmp.name) / name)

    def test_zero_edit_restatement_of_a_shared_fact_of_another_project_is_held(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                service = self._service_for(f"held-{template}")
                shared = self._shared_preference(service)
                before = node_view(service, shared.id)
                for chat in ("chat-b1", "chat-b2"):
                    self._capture_for_b(service, PREFERENCE, template, chat=chat)
                    self.assertEqual([node.id for node in atom_nodes(service)], [shared.id], chat)
                    self.assertEqual(node_view(service, shared.id), before)
                    self.assertEqual(queued_atoms(service, "project_b"), [])
                held = candidates_of(service, "project_b", "rejected")
                self.assertGreaterEqual(len(held), 1)
                holders = {
                    item["metadata"].get("dedup_held_by") or (item["metadata"].get("auto_capture") or {}).get("target_id")
                    for item in held
                }
                self.assertEqual(holders, {shared.id})

    def test_value_change_of_a_shared_fact_of_another_project_is_written_beside_it(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                service = self._service_for(f"beside-{template}")
                shared = self._shared_preference(service)
                before = node_view(service, shared.id)
                self._capture_for_b(service, PREFERENCE.replace("5 short", "7 short"), template)
                self.assertEqual(node_view(service, shared.id), before, "the foreign node is not changed")
                own = [node for node in atom_nodes(service) if node.id != shared.id]
                self.assertEqual(len(own), 1)
                self.assertTrue(is_live(own[0]))
                self.assertEqual(own[0].metadata.get("possible_duplicate_of"), shared.id)
                self.assertEqual((own[0].metadata.get("dedup_suggestion") or {}).get("action"), "update")
                self.assertEqual(supersedes_edges(service), [])
                self.assertEqual(queued_atoms(service, "project_b"), [])

    def test_contradiction_of_a_shared_fact_of_another_project_is_rejected(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                service = self._service_for(f"conflict-{template}")
                shared = self._shared_preference(service)
                before, edges = node_view(service, shared.id), len(service.repository.list_edges())
                self._capture_for_b(service, PREFERENCE.replace("I prefer", "I do not prefer"), template)
                self.assertEqual([node.id for node in atom_nodes(service)], [shared.id])
                self.assertEqual(node_view(service, shared.id), before)
                self.assertEqual(len(service.repository.list_edges()), edges)
                self.assertEqual(len(closed_for(service, "project_b", "conflict")), 1)
                self.assertEqual(queued_atoms(service, "project_b"), [])

    def test_unbound_capture_owns_by_the_candidates_project_not_by_everyone(self) -> None:
        # No caller project (a hook from a folder no project owns): the candidate's project is the caller.
        service = self.service
        shared = self._shared_preference(service)
        before = node_view(service, shared.id)
        self._capture_for_b(service, PREFERENCE.replace("5 short", "7 short"), "chat_session_atom", caller=None)
        self.assertEqual(node_view(service, shared.id), before, "a node of another project is never replaced")
        own = [node for node in atom_nodes(service) if node.id != shared.id]
        self.assertEqual([is_live(node) for node in own], [True])
        self.assertEqual(own[0].metadata.get("possible_duplicate_of"), shared.id)
        self.assertEqual(supersedes_edges(service), [])
        self.assertEqual(queued_atoms(service, "project_b"), [])
        # The candidate's own project does own its node: the unbound value change replaces it.
        enqueue_atoms(service, [RATE_5000], project="project_b", chat="chat-b1")
        old = node_with(service, RATE_5000, "project_b")
        enqueue_atoms(service, [RATE_9000], project="project_b", chat="chat-b2", caller=None)
        new = node_with(service, RATE_9000, "project_b")
        self.assertEqual([node.id for node in live_atoms(service, "project_b")], [new.id])
        self.assertIn((new.id, old.id), supersedes_edges(service))
        self.assertEqual(queued_atoms(service, "project_b"), [])

    def test_capture_of_a_fact_another_project_stored_saves_nothing(self) -> None:
        # A user preference is a global (projectless) fact: project_b's copy is not project_a's.
        service = self.service
        preference = "I prefer answers in Russian with short bullet lists."
        stored = service.capture_memory_turn(preference, project_id="project_b")["auto_accepted"]
        self.assertTrue(stored)
        node = service.repository.get_node(stored[0]["promoted_node_id"])
        self.assertEqual(node.author_project_id, "project_b")
        snapshot = self._gate_view(node.id)
        nodes_before = len(service.repository.list_nodes())
        before = service.memory_capture_stats(project_id="project_a")["auto_saved"]
        turn = service.capture_memory_turn(preference, project_id="project_a")
        self.assertEqual(turn["auto_accepted"], [])
        self.assertEqual(service.memory_capture_stats(project_id="project_a")["auto_saved"], before)
        self.assertEqual(len(service.repository.list_nodes()), nodes_before)
        self.assertEqual(self._gate_view(node.id), snapshot)

    def test_failed_auto_accept_stays_an_ordinary_review_candidate(self) -> None:
        service = self.service
        with mock.patch.object(service, "promote_memory_candidate", side_effect=ValueError("boom")):
            turn = service.capture_memory_turn(DECISION, project_id="project_a")
        self.assertEqual(turn["auto_accepted"], [])
        self.assertEqual(len(turn["queued"]), 1)
        candidate = service.repository.get_memory_candidate(turn["queued"][0]["id"])
        self.assertEqual(candidate["status"], "candidate")
        self.assertNotIn("auto_accepted", candidate["metadata"])
        self.assertIn("candidate_created", self._statuses("project_a"))
        self.assertNotIn("auto_accepted", self._statuses("project_a"))

    def test_failure_after_a_written_auto_accept_keeps_it_undoable(self) -> None:
        service = self.service
        with mock.patch.object(service, "_schedule_candidate_duplicate_refresh", side_effect=RuntimeError("refresh failed")):
            turn = service.capture_memory_turn(DECISION, project_id="project_a")
        self.assertEqual(len(turn["auto_accepted"]), 1)
        candidate = service.repository.get_memory_candidate(turn["auto_accepted"][0]["id"])
        self.assertEqual(candidate["status"], "promoted")
        self.assertTrue(candidate["metadata"].get("auto_accepted"))
        self.assertIn("auto_accepted", self._statuses("project_a"))
        undone = service.undo_auto_capture({"candidate_id": candidate["id"]})
        self.assertEqual(undone["memory"]["status"], "archived")

    def test_undo_never_archives_a_node_the_project_does_not_own(self) -> None:
        service = self.service
        turn = service.capture_memory_turn(DECISION, project_id="project_a")
        candidate = service.repository.get_memory_candidate(turn["auto_accepted"][0]["id"])
        foreign = service.repository.add_node("Decision", "Branching", "shared", DECISION, None, author_project_id="project_b")
        candidate["promoted_node_id"] = foreign.id
        service.repository.update_memory_candidate(candidate)
        undone = service.undo_auto_capture({"candidate_id": candidate["id"]})
        self.assertEqual(undone["candidate"]["status"], "rejected")
        self.assertEqual(service.repository.get_node(foreign.id).status, "active")

    def test_undo_of_an_unbound_capture_archives_the_node_as_before(self) -> None:
        service = self.service
        turn = service.capture_memory_turn("I prefer answers in Russian with short bullet lists.")
        candidate = service.repository.get_memory_candidate(turn["auto_accepted"][0]["id"])
        self.assertEqual(candidate["project_id"], "architectos")
        node = service.repository.get_node(candidate["promoted_node_id"])
        self.assertEqual((node.scope, node.author_project_id), ("global", None))
        undone = service.undo_auto_capture({"candidate_id": candidate["id"]})
        self.assertEqual(undone["candidate"]["status"], "rejected")
        self.assertEqual(service.repository.get_node(node.id).status, "archived")
        self.assertIsNone(candidate["metadata"]["auto_accepted_by"])

    def test_auto_accept_classifies_an_atom_once(self) -> None:
        for project_id in ("project_a", None):
            with self.subTest(project=project_id):
                service = ArchitectOSService(Path(self._tmp.name) / str(project_id))
                real_classify = service.memory_dedup.classify
                with mock.patch.object(service.memory_dedup, "classify", side_effect=real_classify) as classify:
                    turn = service.capture_memory_turn(DECISION, project_id=project_id)
                self.assertEqual(len(turn["auto_accepted"]), 1)
                self.assertEqual(classify.call_count, 1)
                candidate = service.repository.get_memory_candidate(turn["auto_accepted"][0]["id"])
                self.assertEqual(candidate["metadata"]["auto_accepted_by"], project_id)

    def test_finalize_summary_candidate_runs_under_the_chat_project(self) -> None:
        service = self.service
        chat = service.post_chat_message({"project_id": "project_a", "message": DECISION, "provider_id": "local-memory"})
        summary = {"has_facts": True, "facts": [{"text": DECISION}], "text": f"Session summary: {DECISION}", "type": "Decision", "confidence": 0.9}
        with (
            mock.patch.object(service, "_summarize_chat_session", return_value=summary),
            mock.patch.object(service, "_enqueue_session_fact_atoms", return_value=[]),
            mock.patch.object(service, "_facts_already_captured_as_mcp", return_value=False),
            mock.patch.object(service, "_maybe_auto_accept_chat_candidate", return_value=None) as auto_accept,
        ):
            service.finalize_chat_session(chat["chat"]["id"], force=True, trigger="manual")
        auto_accept.assert_called_once()
        self.assertEqual(auto_accept.call_args.args[0]["metadata"]["template"], "chat_session_summary")
        self.assertEqual(auto_accept.call_args.kwargs["caller_project_id"], "project_a")

class NearestRankTests(unittest.TestCase):
    def test_nearest_rank_picks_an_observed_value(self) -> None:
        self.assertEqual(nearest_rank([], 0.5), 0.0)
        self.assertEqual(nearest_rank([1.0, 2.0], 0.5), 1.0)
        self.assertEqual(nearest_rank([1.0, 2.0, 3.0, 4.0], 0.5), 2.0)
        self.assertEqual(nearest_rank([1.0, 2.0, 3.0, 4.0], 0.95), 4.0)
        self.assertEqual(nearest_rank([float(value) for value in range(1, 21)], 0.95), 19.0)

if __name__ == "__main__":
    unittest.main()
