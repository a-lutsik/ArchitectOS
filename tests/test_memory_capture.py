"""Memory capture policy (stage A): one extractor, the mode decides a fact's fate."""
from __future__ import annotations

import io
import itertools
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

from backend.architectos.capture_noise import HOOK_PROMPT_MAX_CHARS, split_harness_prompt, statement_noise
from backend.architectos.chat_session_service import nearest_rank
from backend.architectos.cli import main as cli_main
from backend.architectos.memory_capture import (
    DEFAULT_MEMORY_CAPTURE,
    capture_from_legacy,
    filter_facts_for_policy,
    legacy_mirror,
    normalize_capture_settings,
)
from backend.architectos.memory_dedup import DedupDecision
from backend.architectos.memory_ingestion import MemoryIngestionEngine
from backend.architectos.models import MemoryNode, stable_id
from backend.architectos.server import ROUTES, ArchitectOSHandler
from backend.architectos.service import ArchitectOSService
from backend.architectos.storage import SQLiteMemoryRepository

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
# Two statements that share their first 240 characters and differ in the tail only (no number, no negation).
LONG_FACT = (
    "The nightly export job copies every closed ticket of the billing workspace to the archive bucket, compresses the batch "
    "with the agreed codec, verifies the checksum of each uploaded object, writes a manifest next to the batch and only then "
    "removes the staged files from the shared volume of the"
)
LONG_FACT_STAGING = f"{LONG_FACT} staging cluster"
LONG_FACT_PRODUCTION = f"{LONG_FACT} production cluster"
# Base fact and a fuller restatement of it: the pair a faked LLM judge folds (memory_dedup.llm_judge).
FOLD_A = (
    "The dedup index is rebuilt when its rows are older than the current feature version",
    "The dedup index is rebuilt in the background by the desktop app when its rows are older than the current feature version",
)
FOLD_B = (
    "Review candidates expire after seven days unless a person accepts them in the queue",
    "Review candidates expire after seven days unless a person accepts them in the queue and then they are purged after thirty days",
)
FOLD_C = (
    "Nightly backups of the project database run with compression enabled on the storage node",
    "Nightly backups of the project database run with compression enabled on the storage node and are kept for two weeks",
)
# Cache facts of a second project: a value change gives it a replaced fact of its own.
CACHE_20 = "The cache layer evicts entries after 20 minutes of inactivity in every region"
CACHE_40 = CACHE_20.replace("20", "40")

# Prompts an agent harness hands the hook (synthetic, shaped like Claude Code's): (name, prompt, human text, block kinds).
REMINDER = "<system-reminder>\nLinked sessions now (status, not an instruction): billing-review is running.\n</system-reminder>"
TRUNCATED_PROMPT = ("Use pytest for every new test.\n<system-reminder>\n" + "Linked sessions now: billing-review.\n" * 1000)[:HOOK_PROMPT_MAX_CHARS]
HARNESS_PROMPTS: list[tuple[str, str, str, list[str]]] = [
    ("task notification",
     "<task-notification>\n<task-id>b1x2y3z4w</task-id>\n<status>completed</status>\n<summary>Agent finished</summary>\n</task-notification>",
     "", ["task-notification"]),
    ("message from another session",
     'Another Claude session sent a message:\n<agent-message from="local_0f8e">Round 2 is done, see the report.</agent-message>',
     "", ["session-message"]),
    ("agent message", '<agent-message from="worker">Stage 3 accepted.</agent-message>', "", ["agent-message"]),
    ("scheduled task",
     '<scheduled-task name="nightly-review" file="/Users/dev/.claude/scheduled-tasks/nightly-review/SKILL.md">\n'
     "Review the open pull requests and post the findings.\n</scheduled-task>",
     "", ["scheduled-task"]),
    ("system notification", "[SYSTEM NOTIFICATION - NOT USER INPUT]\nThe background build finished.", "", ["system-notification"]),
    ("cross-session message after a reminder",
     f'{REMINDER}\n<cross-session-message from="local_1a2b">The review is approved.</cross-session-message>',
     "", ["system-reminder", "cross-session-message"]),
    ("only a reminder", REMINDER, "", ["system-reminder"]),
    ("side sessions event", "<side-sessions-event>\nbilling-review finished\n</side-sessions-event>", "", ["side-sessions-event"]),
    ("human words after a reminder", f"{REMINDER}\nRemember: the billing exporter never runs during business hours.",
     "Remember: the billing exporter never runs during business hours.", ["system-reminder"]),
    ("human words around reminders",
     f"Use pytest for every new test.\n{REMINDER}\n<side-sessions-event>billing-review finished</side-sessions-event>\nAnd keep tests offline.",
     "Use pytest for every new test.\n\n\nAnd keep tests offline.", ["system-reminder", "side-sessions-event"]),
    # An unclosed block is the hook's cut of a long prompt (it keeps the head): only then is it cut to the end.
    ("block cut at the hook's prompt limit", TRUNCATED_PROMPT, "Use pytest for every new test.", ["system-reminder"]),
    ("short unclosed block", "Use pytest for every new test.\n<system-reminder>\nLinked sessions now: billing-revi",
     "Use pytest for every new test.\n<system-reminder>\nLinked sessions now: billing-revi", []),
    ("unclosed tag opening a human sentence", "<system-reminder> blocks must be stripped by the hook.\nRemember: never deploy on Fridays.",
     "<system-reminder> blocks must be stripped by the hook.\nRemember: never deploy on Fridays.", []),
    ("unclosed tag on a human line mid-prompt",
     "Why do I see this in the prompt?\n<system-reminder> appears on every turn.\nRemember: never deploy on Fridays.",
     "Why do I see this in the prompt?\n<system-reminder> appears on every turn.\nRemember: never deploy on Fridays.", []),
    ("unclosed tag in a code fence", "```\n<system-reminder>\nfoo\n```\nRemember: never deploy on Fridays.",
     "```\n<system-reminder>\nfoo\n```\nRemember: never deploy on Fridays.", []),
    ("case and leading whitespace", "  \n<TASK-NOTIFICATION>\n<status>completed</status>\n</TASK-NOTIFICATION>", "", ["task-notification"]),
    ("reminder in another case", "<System-Reminder>noise</System-Reminder>\nKeep tests offline.", "Keep tests offline.", ["system-reminder"]),
    # A person's prompt that starts with the words of a machine prefix, not with its exact form.
    ("a person writes about another session",
     "Another Claude session sent a message yesterday and broke my branch. Remember: sessions must never push to main.",
     "Another Claude session sent a message yesterday and broke my branch. Remember: sessions must never push to main.", []),
    ("a person quotes the session phrase without a message block", "another claude session sent a message: hi",
     "another claude session sent a message: hi", []),
    ("a person opens with a notification tag", "<task-notification> blocks should be ignored by capture. Remember: never deploy on Fridays.",
     "<task-notification> blocks should be ignored by capture. Remember: never deploy on Fridays.", []),
    ("a person writes a bracketed notification", "[system notification] build done", "[system notification] build done", []),
    ("a person names a table like a tag", "<scheduled-tasks> is our table name. Never drop it.",
     "<scheduled-tasks> is our table name. Never drop it.", []),
    ("a tag mentioned in prose", "Why does the hook keep the <system-reminder> block in the prompt?",
     "Why does the hook keep the <system-reminder> block in the prompt?", []),
    ("a notification quoted in a code span", "`<task-notification>` blocks are machine text, drop them.",
     "`<task-notification>` blocks are machine text, drop them.", []),
    ("plain human text", "  Never commit directly to main.  ", "Never commit directly to main.", []),
    ("empty", "", "", []),
]

# Fact statements that carry what only the agent harness writes: (rule that drops them, statement). Synthetic.
NOISE_STATEMENTS: list[tuple[str, str]] = [
    ("harness_markup", "<task-notification> the billing review agent completed its pass over the exporter"),
    # A row stored while the redaction still ate "sk-" out of "task-notification".
    ("harness_markup", "<ta[REDACTED]> the billing review agent completed its pass over the exporter"),
    ("harness_markup", "the billing review agent completed its pass over the exporter </task-notification>"),
    ("harness_id", "The billing migration belongs to session local_0f8e1c2a-3b4d-4e5f-8a9b-0c1d2e3f4a5b"),
    ("harness_id", "The billing review answer came back from toolu_01AbCdEfGhIjKlMnOpQr"),
    ("harness_path", "Billing review notes are kept in /private/tmp/claude-501/billing/notes.md"),
    ("harness_path", "The billing agent wrote its output to /tasks/b1x2y3z4w.output"),
]
# Statements no noise rule may drop: a person writes them too.
NOT_NOISE = [
    "The parser returns List<String> for every billing export",
    "The hook drops prompts that open with a <task-notification> block",
    "`<task-notification>` blocks are machine text and are never stored",
    "The hook must cut everything up to </system-reminder> before extraction",
    "The `task-id` column is the primary key of the billing jobs",
    "Every request must carry a task-id header",
    "Task abc123def is a recurring cleanup of the billing exports",
    "Tool ids look like `toolu_01AbCdEfGhIjKlMnOpQr` in the transcript",
    "The tenant GUID 0f8e1c2a-3b4d-4e5f-8a9b-0c1d2e3f4a5b identifies the billing workspace",
    "Project project_8240c6430c554559 binds node_c4df01d2235579b3 to the billing constraint",
    "Commit 7c8b656 introduced the batch indexing of decided candidates",
    "PR 16512 introduced the supplier scope of the billing import",
    "The billing freeze starts on 2026-12-01 at 18:00 for every team",
    "The billing data migration must run on 2026-12-01 before the release",
    "The billing migration must be run on 2026-12-01 before the release",
    "**Never** commit directly to main",
    "We always round 5 up to the nearest ten",
    "Interview round 2 is the system-design round",
    "Раунд 2 собеседования всегда посвящён системному дизайну",
    "requirements-*.txt are generated by pip-compile and never edited by hand",
    "Product decisions live in docs/Product-brief.md",
    "1. Never commit directly to main",
    "- Always run pytest before pushing",
]
NOISE_FACT = dict(NOISE_STATEMENTS)["harness_id"]

CLOCK_START = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
# Delay before the next attempt after the 1st, 2nd, 3rd and 4th failed attempt (the failed turn is attempt 1); the 5th failure closes the row.
BACKOFF_MINUTES = (1, 5, 15, 60)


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


class FakeClock:
    """The time source of the auto-capture retry: the seam is ``service._auto_capture_now() -> aware UTC datetime``."""

    def __init__(self) -> None:
        self.now = CLOCK_START

    def __call__(self) -> datetime:
        return self.now


def locked() -> sqlite3.OperationalError:
    return sqlite3.OperationalError("database is locked")


def stored_rows(service: ArchitectOSService, project_id: str) -> list[dict[str, Any]]:
    """Every candidate row of the project as stored, whatever the Review Queue listing hides."""
    with service.repository._connect() as conn:  # noqa: SLF001 - a listing may hide the very rows the test inspects
        rows = conn.execute("SELECT payload FROM memory_candidates WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def capture_state(row: dict[str, Any]) -> dict[str, Any]:
    return dict((row.get("metadata") or {}).get("auto_capture") or {})


def parse_time(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def clock_stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def world(service: ArchitectOSService) -> dict[str, Any]:
    """Every node (with events), edge and candidate row as a write could change them."""
    repository = service.repository
    with repository._connect() as conn:  # noqa: SLF001
        rows = conn.execute("SELECT id, payload FROM memory_candidates ORDER BY id").fetchall()
    return {
        "nodes": {node.id: node_view(service, node.id) for node in repository.list_nodes()},
        "edges": sorted((edge.id, edge.source, edge.target, edge.type) for edge in repository.list_edges()),
        "candidates": {row["id"]: json.loads(row["payload"]) for row in rows},
    }


def capture_one(service: ArchitectOSService, project: str, text: str, chat: str, **kwargs: Any) -> tuple[MemoryNode, dict[str, Any]]:
    """Capture one fact in its own chat and return the node it was promoted to (or folded into) and its candidate."""
    enqueue_atoms(service, [text], project=project, chat=chat, **kwargs)
    found = [item for item in candidates_of(service, project, "promoted") if (item.get("metadata") or {}).get("chat_id") == chat]
    assert len(found) == 1, f"expected one promoted candidate of {chat}, found {len(found)}"
    node = service.repository.get_node(str(found[0]["promoted_node_id"]))
    assert node is not None
    return node, found[0]


def capture_fold(
    service: ArchitectOSService, project: str, pair: tuple[str, str], chats: tuple[str, str] = ("chat-1", "chat-2")
) -> tuple[MemoryNode, dict[str, Any], dict[str, Any]]:
    """Write ``pair[0]``, then let a faked LLM judge fold ``pair[1]`` into it: the node, the fold candidate and its dedup event."""
    service.update_settings({"memory_dedup": {"llm_judge": True}})
    node, _ = capture_one(service, project, pair[0], chats[0])
    verdict = {"action": "enrich", "confidence": 0.9, "reason": "adds detail", "provider": "test"}
    with (
        mock.patch.object(service, "_semantic_dedup_scores", return_value={node.id: 0.9}),
        mock.patch.object(service, "_judge_dedup_pair", return_value=verdict),
    ):
        _, candidate = capture_one(service, project, pair[1], chats[1])
    assert candidate["metadata"].get("dedup_merged"), "setup: the second fact is folded"
    events = [
        event for event in service.repository.list_memory_events(node.id)
        if event["event_type"] == "dedup" and event["details"].get("action") == "enrich"
    ]
    assert len(events) == 1
    folded = service.repository.get_node(node.id)
    assert folded is not None
    return folded, candidate, events[0]


class _HandlerStub:
    """What an ``ArchitectOSHandler`` method needs of ``self``, without a socket."""

    def __init__(self, service: ArchitectOSService) -> None:
        self._service = service
        self.sent: tuple[dict[str, Any], HTTPStatus] | None = None

    def get_service(self) -> ArchitectOSService:
        return self._service

    def _json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        self.sent = (payload, status)


def call_handler(service: ArchitectOSService, handler: str, payload: dict[str, Any]) -> tuple[dict[str, Any], HTTPStatus]:
    """Run a POST route handler the way ``_handle`` does: an exception goes through ``_error``."""
    stub = _HandlerStub(service)
    try:
        getattr(ArchitectOSHandler, handler)(stub, None, {}, payload)
    except Exception as exc:  # noqa: BLE001 - what _handle funnels into _error
        ArchitectOSHandler._error(stub, exc)  # type: ignore[arg-type]
    assert stub.sent is not None
    return stub.sent


def age_row(service: ArchitectOSService, candidate_id: str, days: int) -> None:
    """Make a decided candidate row ``days`` old (its decision time, which the purge windows count from)."""
    row = service.repository.get_memory_candidate(candidate_id)
    assert row is not None
    stamp = clock_stamp(datetime.now(timezone.utc) - timedelta(days=days))
    for key in ("rejected_at", "promoted_at"):
        if row.get(key):
            row[key] = stamp
    capture = capture_state(row)
    if "closed_at" in capture:
        row["metadata"]["auto_capture"] = {**capture, "closed_at": stamp}
    service.repository.update_memory_candidate(row)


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

    def test_statement_noise_names_the_rule_a_statement_matches(self) -> None:
        for rule, statement in NOISE_STATEMENTS:
            with self.subTest(statement=statement):
                self.assertEqual(statement_noise(statement).split(":", 1)[0], rule)
        for statement in NOT_NOISE:
            with self.subTest(statement=statement):
                self.assertEqual(statement_noise(statement), "")

    def test_split_harness_prompt_separates_machine_text_from_the_person_s_words(self) -> None:
        for name, prompt, human, blocks in HARNESS_PROMPTS:
            with self.subTest(name=name):
                self.assertEqual(split_harness_prompt(prompt), (human, blocks))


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
        self.assertEqual(capture_state(undone["candidate"]).get("outcome"), "undone")
        node = self.service.repository.get_node(saved["promoted_node_id"])
        assert node is not None
        self.assertEqual(node.status, "archived")
        self.assertEqual(node.metadata.get("archived_reason"), "auto_capture_undo")
        # Stage 3 (section 8): a second undo is safe and changes nothing, it is no error any more.
        self.assertTrue(self.service.undo_auto_capture({"candidate_id": saved["id"]}).get("already_undone"))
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

    def _seed_outcome(self, project: str, outcome: str, *, status: str = "rejected", days: int = 0) -> None:
        """A decided capture row with ``outcome``, decided ``days`` ago (for the outcomes a turn rarely reaches)."""
        decided_key = "rejected_at" if status == "rejected" else "promoted_at"
        self.service.repository.update_memory_candidate({
            "id": f"seed-{project}-{outcome}-{days}", "project_id": project, "source_type": "mcp", "source_ref": "chat-s",
            "status": status, "label": f"seeded {outcome}", "text": f"seeded {outcome} fact", "type": "Decision",
            decided_key: clock_stamp(datetime.now(timezone.utc) - timedelta(days=days)),
            "metadata": {"template": "mcp_turn_atom", "auto_capture": {"outcome": outcome, "reason": "seeded"}},
        })

    def test_stats_count_auto_capture_outcomes_of_the_window_by_reason(self) -> None:
        project, other = new_project(), new_project()
        capture_one(self.service, project, REDIS, "chat-1")
        capture_one(self.service, project, RATE_5000, "chat-2")
        capture_one(self.service, project, RATE_7000, "chat-3")
        enqueue_atoms(self.service, [RATE_9000], project=project, chat="chat-3")
        _, undone = capture_one(self.service, project, CACHE_20, "chat-4")
        self._undo(undone)
        enqueue_atoms(self.service, [REDIS], project=project, chat="chat-5")
        enqueue_atoms(self.service, [REDIS_NOT], project=project, chat="chat-6")
        enqueue_atoms(self.service, [PREFERENCE], project=project, chat="chat-7", confidence=0.5)
        enqueue_atoms(self.service, [LONG_FACT_STAGING], project=project, chat="chat-8", node_type="Meeting")
        capture_fold(self.service, project, FOLD_A, ("chat-9", "chat-10"))
        for outcome in ("held", "claim_held", "missing_source_ref", "stale", "write_failed", "noise"):
            self._seed_outcome(project, outcome)
        self._seed_outcome(project, "written", status="promoted", days=8)
        self._seed_outcome(project, "conflict", days=8)
        self.service.repository.upsert_memory_candidate(self._retry_row(project, LONG_FACT_PRODUCTION))
        self._seed_outcome(other, "written", status="promoted")
        self.service.repository.upsert_memory_candidate(self._retry_row(other, RATE_5000))
        outcomes = Counter(capture_state(row).get("outcome") or capture_state(row).get("state") for row in stored_rows(self.service, project))
        self.assertEqual(
            {name: outcomes[name] for name in ("written", "replaced", "beside", "folded", "duplicate", "conflict", "low_confidence", "type", "undone", "retry")},
            {"written": 4, "replaced": 1, "beside": 1, "folded": 1, "duplicate": 1, "conflict": 2, "low_confidence": 1, "type": 1, "undone": 1, "retry": 1},
            "setup: the turns reach these outcomes (one written and one conflict row lie outside the window)",
        )

        stats = self.service.memory_capture_stats(days=7, project_id=project)

        self.assertEqual(stats["auto_capture"], {
            # written REDIS, RATE_5000 and FOLD_A[0]; beside RATE_9000; folded FOLD_A[1]. The undone CACHE_20 counts as undone only.
            "saved": 5,
            "replaced": 1,
            "skipped": {"duplicate": 3, "conflict": 1, "low_confidence": 1, "other": 4, "noise": 1},
            "undone": 1,
            "retrying": 1,
        })
        everywhere = self.service.memory_capture_stats(days=7)["auto_capture"]
        self.assertEqual((everywhere["saved"], everywhere["retrying"]), (6, 2), "without a project every project counts")
        self.assertEqual(self.service.memory_capture_stats(days=10, project_id=project)["auto_capture"]["saved"], 6, "a wider window takes the older row in")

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

    def test_a_machine_written_turn_captures_nothing_and_its_event_says_why(self) -> None:
        answer = f"Noted. {DECISION} {CONSTRAINT}"
        for name, prompt, human, blocks in HARNESS_PROMPTS:
            if not blocks or human:
                continue
            with self.subTest(name=name):
                project = new_project()
                with mock.patch.object(self.service, "extract_capture_facts", wraps=self.service.extract_capture_facts) as extractor:
                    turn = self.service.capture_memory_turn(prompt, answer, project_id=project, client="claude", hook=True)
                extractor.assert_not_called()
                self.assertEqual((turn["kept"], turn["reason"], turn["atoms"]), (False, "harness_turn", []))
                self.assertEqual(self.service.repository.list_memory_candidates(project, None, 500), [], "the answer is not mined either")
                events = [item for item in self.service.repository.list_keeper_events(project) if item.get("kind") == "agent_turn"]
                self.assertEqual([(event["metadata"]["reason"], event["metadata"]["harness_blocks"]) for event in events], [("harness_turn", blocks)])

    def test_the_person_s_words_after_a_reminder_are_captured_without_the_reminder(self) -> None:
        project = new_project()
        turn = self.service.capture_memory_turn(f"{REMINDER}\n{DECISION}", project_id=project, client="claude")
        self.assertTrue(turn["kept"])
        texts = [item["text"] for item in turn["atoms"]]
        self.assertTrue(texts and all(text.endswith(DECISION) for text in texts), texts)
        self.assertNotIn("Linked sessions", json.dumps(turn["atoms"]))
        event = [item for item in self.service.repository.list_keeper_events(project) if item.get("kind") == "agent_turn"][0]
        self.assertEqual(event["metadata"]["harness_blocks"], ["system-reminder"])
        self.assertNotIn("billing-review", json.dumps(event))
        raw_turn = stable_id("mcp_turn", project, f"{REMINDER}\n{DECISION}"[:240], "")
        self.assertEqual({item["source_ref"] for item in turn["atoms"]}, {raw_turn}, "the turn is named by its raw text")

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


    # -- undo of an auto capture (docs/notes/auto-capture-no-queue.md section 8) --------------------------
    def _undo(self, candidate: dict[str, Any]) -> dict[str, Any]:
        return self.service.undo_auto_capture({"candidate_id": candidate["id"]})

    def _replacement_event(self, new: MemoryNode, candidate: dict[str, Any]) -> dict[str, Any]:
        events = [
            event for event in self.service.repository.list_memory_events(new.id)
            if event["event_type"] == "dedup" and event["details"].get("candidate_id") == candidate["id"]
        ]
        self.assertEqual(len(events), 1, "the replacement is logged as one dedup event of the new node")
        return events[0]

    def _chain(self, texts: list[str]) -> tuple[str, list[MemoryNode], list[dict[str, Any]]]:
        """One project where every text replaces the previous head: its nodes and candidates, oldest first."""
        project = new_project()
        captured = [capture_one(self.service, project, text, f"chat-{step}") for step, text in enumerate(texts)]
        return project, [node for node, _ in captured], [candidate for _, candidate in captured]

    def _closed_as(self, candidate: dict[str, Any]) -> tuple[Any, Any]:
        row = self.service.repository.get_memory_candidate(candidate["id"])
        assert row is not None
        return row["status"], capture_state(row).get("outcome")

    def test_undo_of_a_written_fact_archives_the_node_and_marks_the_candidate_undone(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                node, candidate = capture_one(self.service, project, RATE_5000, "chat-1", template=template)
                result = self._undo(candidate)
                self.assertFalse(result.get("already_undone"))
                self.assertEqual(self.service.repository.get_node(node.id).status, "archived")
                self.assertEqual(self._closed_as(candidate), ("rejected", "undone"))
                self.assertEqual(live_atoms(self.service, project), [])
                before = world(self.service)
                self.assertTrue(self._undo(candidate).get("already_undone"), "a second undo is safe")
                self.assertEqual(world(self.service), before, "and changes nothing")

    def test_an_undone_claim_is_not_captured_again_by_a_later_turn(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                node, candidate = capture_one(self.service, project, RATE_5000, "chat-1", template=template)
                self._undo(candidate)
                for chat in ("chat-2", "chat-3"):
                    enqueue_atoms(self.service, [RATE_5000], project=project, template=template, chat=chat)
                    self.assertEqual([item.id for item in atom_nodes(self.service, project)], [node.id], chat)
                    self.assertEqual(live_atoms(self.service, project), [], chat)
                    self._assert_queue_empty(project)
        # The same through the turn an MCP agent or a hook runs.
        project = new_project()
        turn = self.service.capture_memory_turn(DECISION, project_id=project)
        self.assertEqual(len(turn["auto_accepted"]), 1)
        self.service.undo_auto_capture({"candidate_id": turn["auto_accepted"][0]["id"]})
        nodes_before = len(atom_nodes(self.service, project))
        again = self.service.capture_memory_turn(DECISION, project_id=project)
        self.assertEqual((again["auto_accepted"], again["queued"]), ([], []))
        self.assertEqual(len(atom_nodes(self.service, project)), nodes_before)

    def test_a_replacement_records_its_old_node_and_edge_on_the_candidate(self) -> None:
        # Seam of the approach note (sections 4 and 8): metadata.auto_replaced = {old_id, edge_id}.
        project = new_project()
        old, _ = capture_one(self.service, project, RATE_5000, "chat-1")
        _, candidate = capture_one(self.service, project, RATE_9000, "chat-2")
        edges = [edge for edge in self.service.repository.list_edges() if edge.type == "SUPERSEDES"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(candidate["metadata"].get("auto_replaced"), {"old_id": old.id, "edge_id": edges[0].id})

    def test_a_fold_records_its_dedup_event_on_the_candidate(self) -> None:
        # Seam of the approach note (sections 4 and 8): metadata.auto_fold_event_id.
        _, candidate, event = capture_fold(self.service, new_project(), FOLD_A)
        self.assertEqual(candidate["metadata"].get("auto_fold_event_id"), event["id"])

    def test_undo_of_a_replacement_brings_the_old_value_back_in_one_step(self) -> None:
        for entry in ("candidate", "dedup_event"):
            with self.subTest(entry=entry):
                project = new_project()
                old, _ = capture_one(self.service, project, RATE_5000, "chat-1")
                new, candidate = capture_one(self.service, project, RATE_9000, "chat-2")
                self.assertEqual([node.id for node in live_atoms(self.service, project)], [new.id])
                event = self._replacement_event(new, candidate)

                def undo() -> dict[str, Any]:
                    if entry == "candidate":
                        return self._undo(candidate)
                    return self.service.undo_memory_dedup({"event_id": event["id"]})

                undo()
                restored = self.service.repository.get_node(old.id)
                assert restored is not None
                self.assertTrue(is_live(restored), "the old value is the live fact again")
                self.assertNotIn("superseded_by", restored.metadata)
                self.assertFalse(restored.metadata.get("invalid_at"))
                self.assertEqual(self.service.repository.get_node(new.id).status, "archived")
                self.assertEqual(supersedes_edges(self.service), [])
                self.assertEqual([node.id for node in live_atoms(self.service, project)], [old.id])
                self.assertEqual(self._closed_as(candidate), ("rejected", "undone"))
                hits = {hit["node"]["id"] for hit in self.service.search_memory(RATE_5000, project_id=project)["hits"]}
                self.assertIn(old.id, hits, "the restored value is searchable again")
                self.assertNotIn(new.id, hits)
                self.assertIn("unsuperseded", [item["event_type"] for item in self.service.repository.list_memory_events(old.id)])
                before = world(self.service)
                self.assertTrue(undo().get("already_undone"), "a second undo is safe")
                self.assertEqual(world(self.service), before)

    def test_undo_of_a_replacement_is_one_transaction(self) -> None:
        project = new_project()
        old, _ = capture_one(self.service, project, RATE_5000, "chat-1")
        _, candidate = capture_one(self.service, project, RATE_9000, "chat-2")
        before = world(self.service)
        with mock.patch.object(self.service.repository, "transition_memory_candidate", side_effect=locked()):
            with self.assertRaises(Exception, msg="the undo writes its candidate status through the compare-and-swap"):  # noqa: B017
                self._undo(candidate)
        self.assertEqual(world(self.service), before, "the edge, both nodes and the candidate are rolled back together")
        self._undo(candidate)
        self.assertTrue(is_live(self.service.repository.get_node(old.id)))

    def test_undo_of_a_replacement_goes_back_one_step_at_a_time(self) -> None:
        project, (x, y, z), (_, cy, cz) = self._chain([RATE_5000, RATE_7000, RATE_9000])
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [z.id])
        before = world(self.service)
        with self.assertRaises(ValueError, msg="Y is not the head: Z replaced it"):
            self._undo(cy)
        self.assertEqual(world(self.service), before, "a refused undo changes nothing")
        self._undo(cz)
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [y.id], "Y is back, X stays retired")
        retired = self.service.repository.get_node(x.id)
        assert retired is not None
        self.assertEqual((bool(retired.metadata.get("invalid_at")), retired.metadata.get("superseded_by")), (True, y.id))
        self.assertEqual(self.service.repository.get_node(z.id).status, "archived")
        self.assertEqual(supersedes_edges(self.service), [(y.id, x.id)])
        hits = {hit["node"]["id"] for hit in self.service.search_memory(RATE_7000, project_id=project)["hits"]}
        self.assertEqual(hits & {x.id, y.id, z.id}, {y.id})
        self._undo(cy)
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [x.id])
        self.assertEqual(self.service.repository.get_node(y.id).status, "archived")
        self.assertEqual(supersedes_edges(self.service), [])

    def test_undo_of_a_value_that_flipped_back_restores_the_previous_value_not_the_first(self) -> None:
        project, (x, y, x_again), (_, cy, cx_again) = self._chain([RATE_5000, RATE_9000, RATE_5000])
        self.assertEqual(len({x.id, y.id, x_again.id}), 3, "setup: the flip back is a node of its own")
        self._undo(cx_again)
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [y.id], "the first value is not revived")
        self.assertEqual(self.service.repository.get_node(x_again.id).status, "archived")
        self._undo(cy)
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [x.id])

    def test_undo_out_of_order_is_a_conflict_on_both_http_entries(self) -> None:
        _, (_, y, _), (_, cy, cz) = self._chain([RATE_5000, RATE_7000, RATE_9000])
        event_of_y = self._replacement_event(y, cy)
        before = world(self.service)
        for handler, payload in (
            ("_post_memory_capture_undo", {"candidate_id": cy["id"]}),
            ("_post_memory_dedup_undo", {"event_id": event_of_y["id"]}),
        ):
            body, status = call_handler(self.service, handler, payload)
            self.assertEqual(status, HTTPStatus.CONFLICT, handler)
            self.assertIn(cz["id"], body["error"], "the answer names the later replacement to undo first")
        self.assertEqual(world(self.service), before)
        _, status = call_handler(self.service, "_post_memory_capture_undo", {"candidate_id": cz["id"]})
        self.assertEqual(status, HTTPStatus.OK)

    def test_undo_of_a_fold_reverts_the_merge_and_keeps_the_stored_node(self) -> None:
        for entry in ("candidate", "dedup_event"):
            with self.subTest(entry=entry):
                project = new_project()
                node, candidate, event = capture_fold(self.service, project, FOLD_A)
                previous_text = str(event["details"]["previous_text"])
                self.assertEqual(node.metadata.get("dedup_hits"), 1)

                def undo() -> dict[str, Any]:
                    if entry == "candidate":
                        return self._undo(candidate)
                    return self.service.undo_memory_dedup({"event_id": event["id"]})

                undo()
                kept = self.service.repository.get_node(node.id)
                assert kept is not None
                self.assertEqual(kept.status, "active", "the pre-existing node is never archived")
                self.assertEqual(kept.text, previous_text)
                self.assertEqual((kept.metadata.get("dedup_hits") or 0, kept.metadata.get("dedup_enrichments") or 0), (0, 0))
                self.assertIn(event["id"], kept.metadata.get("dedup_undone") or [])
                self.assertEqual([item.id for item in atom_nodes(self.service, project)], [node.id], "the folded fact is not restored as a node")
                self.assertEqual(self._closed_as(candidate), ("rejected", "undone"))
                before = world(self.service)
                self.assertTrue(undo().get("already_undone"), "a second undo is safe")
                self.assertEqual(world(self.service), before)

    def test_an_undone_fold_is_not_folded_again(self) -> None:
        project = new_project()
        node, candidate, _ = capture_fold(self.service, project, FOLD_A)
        self._undo(candidate)
        undone_state = node_view(self.service, node.id)
        verdict = {"action": "enrich", "confidence": 0.9, "reason": "adds detail", "provider": "test"}
        with (
            mock.patch.object(self.service, "_semantic_dedup_scores", return_value={node.id: 0.9}),
            mock.patch.object(self.service, "_judge_dedup_pair", return_value=verdict),
        ):
            enqueue_atoms(self.service, [FOLD_A[1]], project=project, chat="chat-3")
        self.assertEqual(node_view(self.service, node.id), undone_state, "the undone claim neither folds nor is written again")
        self.assertEqual([item.id for item in atom_nodes(self.service, project)], [node.id])
        self._assert_queue_empty(project)

    def test_undo_of_a_fold_is_refused_when_the_node_was_edited_since(self) -> None:
        project = new_project()
        node, candidate, _ = capture_fold(self.service, project, FOLD_A)
        node.text = f"{node.text} (edited by a person)"
        self.service.repository.upsert_node(node)
        before = world(self.service)
        with self.assertRaises(ValueError):
            self._undo(candidate)
        self.assertEqual(world(self.service), before)

    def _replacement_pair(self, project: str) -> dict[str, Any]:
        old, _ = capture_one(self.service, project, CACHE_20, "chat-1")
        new, candidate = capture_one(self.service, project, CACHE_40, "chat-2")
        edge = next(edge for edge in self.service.repository.list_edges() if edge.type == "SUPERSEDES" and edge.source == new.id)
        return {"old": old, "new": new, "candidate": candidate, "edge": edge.id}

    @staticmethod
    def _point_at(row: dict[str, Any], old_id: str, edge_id: str) -> None:
        row["metadata"]["auto_capture"] = {**capture_state(row), "target_id": old_id}
        row["metadata"]["auto_replaced"] = {"old_id": old_id, "edge_id": edge_id}

    def test_undo_of_a_replacement_with_forged_ids_is_refused_and_changes_nothing(self) -> None:
        # The ids of the candidate row are data: they may name nothing but this candidate's own replacement.
        forgeries = {
            "promoted node of another project": lambda row, own, other: row.update(promoted_node_id=other["new"].id),
            "old node of another project": lambda row, own, other: self._point_at(row, other["new"].id, own["edge"]),
            "old node and edge of another project": lambda row, own, other: self._point_at(row, other["old"].id, other["edge"]),
            "edge of another project": lambda row, own, other: self._point_at(row, own["old"].id, other["edge"]),
            "caller project of another project": lambda row, own, other: row["metadata"].update(auto_accepted_by=other["project"]),
        }
        for name, forge in forgeries.items():
            with self.subTest(forgery=name):
                own = self._replacement_pair(new_project())
                foreign_project = new_project()
                other = {**self._replacement_pair(foreign_project), "project": foreign_project}
                row = self.service.repository.get_memory_candidate(own["candidate"]["id"])
                assert row is not None
                forge(row, own, other)
                self.service.repository.update_memory_candidate(row)
                before = world(self.service)
                with self.assertRaises(ValueError):
                    self._undo(row)
                self.assertEqual(world(self.service), before, "no node archived or restored, no edge removed, the candidate stays promoted")

    def test_undo_of_a_fold_with_forged_ids_is_refused_and_changes_nothing(self) -> None:
        forgeries = {
            "fold event of another project": lambda row, own, other: row["metadata"].update(auto_fold_event_id=other["event"]["id"]),
            "fold event of another node": lambda row, own, other: row["metadata"].update(auto_fold_event_id=own["second_event"]["id"]),
            "folded node of another project": lambda row, own, other: row.update(promoted_node_id=other["node"].id),
        }
        for name, forge in forgeries.items():
            with self.subTest(forgery=name):
                project, foreign_project = new_project(), new_project()
                node, candidate, event = capture_fold(self.service, project, FOLD_A)
                _, _, second_event = capture_fold(self.service, project, FOLD_C, ("chat-3", "chat-4"))
                other_node, _, other_event = capture_fold(self.service, foreign_project, FOLD_B)
                row = self.service.repository.get_memory_candidate(candidate["id"])
                assert row is not None
                forge(row, {"node": node, "event": event, "second_event": second_event}, {"node": other_node, "event": other_event})
                self.service.repository.update_memory_candidate(row)
                before = world(self.service)
                with self.assertRaises(ValueError):
                    self._undo(row)
                self.assertEqual(world(self.service), before)

    # -- retry after a technical failure (docs/notes/auto-capture-no-queue.md section 7) --------------------
    # Seams the tests pin: candidate.metadata.auto_capture = {state: "retry", attempts, last_error, next_at};
    # service._auto_capture_now() is the one clock; service.retry_auto_capture(limit=50) retries the due rows.
    def _clocked(self) -> tuple[FakeClock, Any]:
        clock = FakeClock()
        return clock, mock.patch.object(self.service, "_auto_capture_now", side_effect=clock, create=True)

    def _retry_due(self) -> Any:
        self.assertTrue(
            hasattr(self.service, "retry_auto_capture"),
            "missing seam: service.retry_auto_capture(limit=50) retries the rows whose next_at is due on service._auto_capture_now()",
        )
        return self.service.retry_auto_capture()

    def _statuses(self, project: str) -> set[str]:
        return {str(event.get("status")) for event in self.service.repository.list_keeper_events(project_id=project, limit=200)}

    def _only_row(self, project: str) -> dict[str, Any]:
        rows = stored_rows(self.service, project)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _assert_waits_for_retry(self, project: str, attempts: int) -> dict[str, Any]:
        """The one candidate row of the project waits for a retry: still ``candidate``, hidden from the Review Queue."""
        row = self._only_row(project)
        state = capture_state(row)
        self.assertEqual(row["status"], "candidate")
        self.assertEqual((state.get("state"), state.get("attempts")), ("retry", attempts))
        self.assertEqual(queued_atoms(self.service, project), [], "a row waiting for a retry is not in the Review Queue")
        return row

    def test_a_technical_write_failure_leaves_a_hidden_retry_row_that_a_later_retry_writes(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                clock, patched_clock = self._clocked()
                with patched_clock:
                    with mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
                        enqueue_atoms(self.service, [RATE_5000], project=project, template=template)  # the turn must not fail
                    self.assertEqual(atom_nodes(self.service, project), [])
                    row = self._assert_waits_for_retry(project, attempts=1)
                    state = capture_state(row)
                    self.assertEqual(parse_time(state["next_at"]), CLOCK_START + timedelta(minutes=BACKOFF_MINUTES[0]))
                    self.assertIn("OperationalError", state["last_error"])
                    self.assertIn("database is locked", state["last_error"])
                    self.assertNotIn(RATE_5000, state["last_error"], "the error carries no fact text")
                    self.assertIn("retry_scheduled", self._statuses(project))
                    self.assertNotIn("candidate_created", self._statuses(project), "nothing was queued for review")
                    clock.now = parse_time(state["next_at"]) - timedelta(seconds=1)
                    self._retry_due()
                    self.assertEqual(self._only_row(project), row, "a row that is not due is left untouched")
                    self.assertEqual(atom_nodes(self.service, project), [])
                    clock.now = parse_time(state["next_at"])
                    self._retry_due()
                self.assertEqual(len(live_atoms(self.service, project)), 1, "the retry writes the fact")
                done = self._only_row(project)
                self.assertEqual(done["status"], "promoted")
                self.assertEqual(capture_state(done).get("outcome"), "written")
                self.assertNotEqual(capture_state(done).get("state"), "retry")
                self._assert_queue_empty(project)

    def test_retry_backs_off_1_5_15_60_minutes_and_the_fifth_failure_closes_the_candidate(self) -> None:
        project = new_project()
        clock, patched_clock = self._clocked()
        with patched_clock, mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            enqueue_atoms(self.service, [RATE_5000], project=project)  # attempt 1 fails at CLOCK_START
            state = capture_state(self._assert_waits_for_retry(project, attempts=1))
            due = parse_time(state["next_at"])
            self.assertEqual(due, CLOCK_START + timedelta(minutes=BACKOFF_MINUTES[0]))
            for attempts, delay in enumerate(BACKOFF_MINUTES[1:], start=2):
                clock.now = due
                self._retry_due()
                state = capture_state(self._assert_waits_for_retry(project, attempts=attempts))
                self.assertEqual(parse_time(state["next_at"]), due + timedelta(minutes=delay), f"after failure {attempts}")
                due = parse_time(state["next_at"])
            clock.now = due
            self._retry_due()  # the fifth failed attempt
        closed = self._only_row(project)
        self.assertEqual(closed["status"], "rejected", "after the fifth failure the candidate is closed, not queued")
        self.assertEqual(capture_state(closed).get("outcome"), "write_failed")
        self.assertNotEqual(capture_state(closed).get("state"), "retry")
        self.assertEqual(len(closed_for(self.service, project, "write_failed")), 1)
        self.assertEqual(atom_nodes(self.service, project), [])
        self._assert_queue_empty(project)
        self.assertIn("dropped_write_failed", self._statuses(project))
        with patched_clock, mock.patch.object(self.service.repository, "add_node") as add_node:
            clock.now = due + timedelta(days=30)
            self._retry_due()
        add_node.assert_not_called()

    def test_a_failure_while_closing_a_candidate_does_not_fail_the_turn_and_is_retried(self) -> None:
        cases = {
            "low_confidence": ("low_confidence", None, {"confidence": 0.5}),
            "type": ("type", None, {"node_type": "Meeting"}),
            "duplicate": ("duplicate", RATE_5000, {}),
            "conflict": ("conflict", REDIS, {}),
        }
        incoming = {"low_confidence": RATE_5000, "type": RATE_5000, "duplicate": RATE_5000, "conflict": REDIS_NOT}
        for name, (reason, stored, kwargs) in cases.items():
            with self.subTest(close=name):
                project = new_project()
                real_transition = self.service.repository.transition_memory_candidate
                if stored:
                    capture_one(self.service, project, stored, "chat-0")
                nodes_before = [node.id for node in atom_nodes(self.service, project)]

                def reject_fails(candidate: dict[str, Any], *, expected: str) -> dict[str, Any]:
                    if candidate.get("status") == "rejected":
                        raise locked()
                    return real_transition(candidate, expected=expected)

                clock, patched_clock = self._clocked()
                with patched_clock:
                    with mock.patch.object(self.service.repository, "transition_memory_candidate", side_effect=reject_fails):
                        enqueue_atoms(self.service, [incoming[name]], project=project, chat="chat-1", **kwargs)
                    self.assertEqual([node.id for node in atom_nodes(self.service, project)], nodes_before, "nothing is written")
                    waiting = [row for row in stored_rows(self.service, project) if row["status"] == "candidate"]
                    self.assertEqual(len(waiting), 1, "the atom waits for a retry")
                    self.assertEqual(capture_state(waiting[0]).get("state"), "retry")
                    self._assert_queue_empty(project)
                    clock.now = parse_time(capture_state(waiting[0])["next_at"])
                    self._retry_due()
                self.assertEqual(len(closed_for(self.service, project, reason)), 1, "the retry closes it as the gate decides")
                self.assertEqual([node.id for node in atom_nodes(self.service, project)], nodes_before)
                self._assert_queue_empty(project)

    def test_a_replacement_whose_edge_write_fails_rolls_back_and_is_retried(self) -> None:
        project = new_project()
        stored, _ = capture_one(self.service, project, RATE_5000, "chat-1")
        before = world(self.service)
        real_add_edge = self.service.repository.add_edge

        def supersedes_fails(*args: Any, **kwargs: Any) -> Any:
            edge_type = kwargs.get("edge_type") or (args[2] if len(args) > 2 else None)
            if edge_type == "SUPERSEDES":
                raise locked()
            return real_add_edge(*args, **kwargs)

        clock, patched_clock = self._clocked()
        with patched_clock:
            with mock.patch.object(self.service.repository, "add_edge", side_effect=supersedes_fails):
                enqueue_atoms(self.service, [RATE_9000], project=project, chat="chat-2")
            after = world(self.service)
            waiting = [row for row in stored_rows(self.service, project) if row["status"] == "candidate"]
            self.assertEqual([item.id for item in atom_nodes(self.service, project)], [stored.id], "no new node")
            self.assertEqual(after["nodes"], before["nodes"], "the old head is untouched and live")
            self.assertEqual(after["edges"], before["edges"])
            self.assertTrue(is_live(self.service.repository.get_node(stored.id)))
            self.assertEqual(len(waiting), 1)
            self.assertEqual(capture_state(waiting[0]).get("state"), "retry", "the candidate is retryable")
            self._assert_queue_empty(project)
            clock.now = parse_time(capture_state(waiting[0])["next_at"])
            self._retry_due()
        new = node_with(self.service, RATE_9000, project)
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [new.id])
        self.assertIn((new.id, stored.id), supersedes_edges(self.service))
        self.assertEqual(sorted(item["status"] for item in stored_rows(self.service, project)), ["promoted", "promoted"])
        self.assertEqual(capture_state(next(item for item in stored_rows(self.service, project) if item["promoted_node_id"] == new.id)).get("outcome"), "replaced")

    def test_a_fold_whose_dedup_event_write_fails_rolls_back_and_is_retried(self) -> None:
        # The fold event is what undo reverts: it is written with the fold, never skipped as best-effort history.
        project = new_project()
        self.service.update_settings({"memory_dedup": {"llm_judge": True}})
        node, _ = capture_one(self.service, project, FOLD_A[0], "chat-1")
        before = node_view(self.service, node.id)
        real_event = self.service.repository.record_memory_event

        def dedup_event_fails(node_id: str, event_type: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            if event_type == "dedup":
                raise locked()
            return real_event(node_id, event_type, *args, **kwargs)

        verdict = {"action": "enrich", "confidence": 0.9, "reason": "adds detail", "provider": "test"}
        clock, patched_clock = self._clocked()
        with (
            patched_clock,
            mock.patch.object(self.service, "_semantic_dedup_scores", return_value={node.id: 0.9}),
            mock.patch.object(self.service, "_judge_dedup_pair", return_value=verdict),
        ):
            with mock.patch.object(self.service.repository, "record_memory_event", side_effect=dedup_event_fails):
                enqueue_atoms(self.service, [FOLD_A[1]], project=project, chat="chat-2")
            self.assertEqual(node_view(self.service, node.id), before, "the fold is rolled back with its event")
            waiting = [row for row in stored_rows(self.service, project) if row["status"] == "candidate"]
            self.assertEqual([capture_state(row).get("state") for row in waiting], ["retry"])
            clock.now = parse_time(capture_state(waiting[0])["next_at"])
            self._retry_due()
        folded = self.service.repository.get_memory_candidate(waiting[0]["id"])
        assert folded is not None
        event = self.service.repository.get_memory_event(str(folded["metadata"].get("auto_fold_event_id") or ""))
        assert event is not None
        self.assertEqual((event["node_id"], event["details"].get("candidate_id")), (node.id, folded["id"]))

    def test_the_idle_loop_retries_the_due_rows(self) -> None:
        project = new_project()
        clock, patched_clock = self._clocked()
        with patched_clock:
            with mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
                enqueue_atoms(self.service, [RATE_5000], project=project)
            row = self._only_row(project)
            # Whatever a failure stamped, the row is due and in the schema of the note (the loop is the subject here).
            row["metadata"]["auto_capture"] = {
                "state": "retry", "attempts": 1, "last_error": "OperationalError: database is locked", "next_at": clock_stamp(CLOCK_START),
            }
            self.service.repository.update_memory_candidate(row)
            clock.now = CLOCK_START + timedelta(minutes=2)
            beats: list[int] = []
            real_maintenance = self.service.hook_maintenance

            def maintenance_then_stop() -> None:
                beats.append(1)
                real_maintenance()
                if len(beats) >= 2:  # the start-up call, then the one after the first sweep
                    self.service._chat_session_stop.set()  # noqa: SLF001

            with mock.patch.object(self.service, "hook_maintenance", side_effect=maintenance_then_stop):
                self.service._chat_session_idle_loop(initial_delay_s=0, interval_s=0)  # noqa: SLF001
            self.service._chat_session_stop.clear()  # noqa: SLF001
        self.assertEqual(len(live_atoms(self.service, project)), 1, "one sweep of the idle loop retried the due row")
        self.assertEqual(self._only_row(project)["status"], "promoted")

    @staticmethod
    def _retry_row(project: str, fact: str, **extra: Any) -> dict[str, Any]:
        return {
            "id": f"retry-{project}", "project_id": project, "source_type": "mcp", "source_ref": "chat-r", "status": "candidate",
            "label": f"MCP fact: {fact[:72]}", "type": "Decision", "scope": "project", "confidence": 0.9,
            "text": f"Durable fact captured from an MCP agent turn (not a full transcript).\n\n{fact}",
            "metadata": {
                "template": "mcp_turn_atom", "kind": "project", "fact_key": fact, "capture_mode": "auto",
                "auto_capture": {"state": "retry", "attempts": 1, "last_error": "OperationalError: database is locked", "next_at": clock_stamp(CLOCK_START)},
            },
            **extra,
        }

    @staticmethod
    def _plain_row(project: str, fact: str, **extra: Any) -> dict[str, Any]:
        return {
            "id": f"plain-{project}", "project_id": project, "source_type": "chat", "source_ref": "chat-p", "status": "candidate",
            "label": f"Chat fact: {fact[:72]}", "type": "Decision", "scope": "project", "confidence": 0.9,
            "text": f"Durable fact extracted from Ask (not a full transcript).\n\n{fact}",
            "metadata": {"template": "chat_session_atom", "kind": "project", "fact_key": fact},
            **extra,
        }

    def test_a_row_waiting_for_a_retry_is_not_listed_in_the_review_queue(self) -> None:
        project = new_project()
        self.service.repository.upsert_memory_candidate(self._retry_row(project, RATE_5000))
        self.service.repository.upsert_memory_candidate(self._plain_row(project, REDIS))
        listed = self.service.list_memory_candidates(project, status="candidate", limit=50)
        self.assertEqual([item["id"] for item in listed["candidates"]], [f"plain-{project}"])
        self.assertEqual(listed["filtered_total"], 1)

    def test_the_ttl_sweep_does_not_reject_a_row_waiting_for_a_retry(self) -> None:
        self.service.update_settings({"memory_lifecycle": {"chat_candidate_ttl_days": 1}})
        project = new_project()
        old = "2020-01-01T00:00:00Z"
        self.service.repository.upsert_memory_candidate(self._retry_row(project, RATE_5000, created_at=old, updated_at=old))
        self.service.repository.upsert_memory_candidate(self._plain_row(project, REDIS, created_at=old, updated_at=old))
        swept = self.service.memory_lifecycle.expire_stale_chat_candidates(project)
        self.assertEqual(swept["chat_candidates_expired"], 1, "only the ordinary stale candidate expires")
        self.assertEqual(self.service.repository.get_memory_candidate(f"plain-{project}")["status"], "rejected")
        waiting = self.service.repository.get_memory_candidate(f"retry-{project}")
        self.assertEqual(waiting["status"], "candidate")
        self.assertEqual(capture_state(waiting).get("state"), "retry")

    def test_a_sweep_or_a_tag_write_never_overwrites_a_candidate_promoted_since_it_was_listed(self) -> None:
        repository = self.service.repository
        self.service.update_settings({"memory_lifecycle": {"chat_candidate_ttl_days": 1}})
        project = new_project()
        old = "2020-01-01T00:00:00Z"
        repository.upsert_memory_candidate(self._plain_row(project, REDIS, created_at=old, updated_at=old))
        memory = self.service.add_memory({"label": "Release train", "text": "Release trains leave every second Tuesday from the main branch.", "type": "Decision", "project_id": project})
        repository.upsert_memory_candidate({
            "id": f"tag-{project}", "project_id": project, "source_type": "docs", "source_ref": "a.md", "label": "Release train", "type": "Decision",
            "scope": "project", "text": "Release trains leave every second Tuesday from the main branch.", "status": "candidate", "metadata": {},
        })
        stale = [item for item in repository.list_memory_candidates(project, "candidate", None)]
        self.assertEqual(len(stale), 2)
        for item in stale:  # another path (a person, the turn) accepts both after the listing
            repository.transition_memory_candidate({**item, "status": "promoted", "promoted_node_id": memory["id"]}, expected="candidate")
        decided = {item["id"]: dict(item) for item in stale}
        with mock.patch.object(repository, "list_memory_candidates", return_value=stale):
            swept = self.service.memory_lifecycle.expire_stale_chat_candidates(project)
            tagged = self.service.ingestion_engine.refresh_candidate_duplicate_flags(project)
        self.assertEqual((swept["chat_candidates_expired"], tagged), (0, 0))
        for candidate_id in decided:
            stored = repository.get_memory_candidate(candidate_id)
            assert stored is not None
            self.assertEqual(stored["status"], "promoted", candidate_id)
            self.assertNotIn("expired_by_ttl", stored["metadata"])
            self.assertFalse(stored["metadata"].get("duplicate"), "no stale duplicate tags are written over the decision")

    # -- review of stage 2 ---------------------------------------------------------------------------------
    def test_a_second_process_never_overwrites_a_candidate_the_first_promoted_meanwhile(self) -> None:
        # Two services on one store capture the same turn (the app and an MCP server); the second reads the
        # candidate row before the first writes and promotes it, and saves only after that.
        project = new_project()
        second = ArchitectOSService(Path(self._tmp.name))
        real_get = second.repository.get_memory_candidate
        interleaved: list[str] = []

        def read_then_let_the_first_finish(candidate_id: str) -> dict[str, Any] | None:
            stored = real_get(candidate_id)
            if not interleaved:
                interleaved.append(candidate_id)
                enqueue_atoms(self.service, [RATE_5000], project=project)
            return stored

        with mock.patch.object(second.repository, "get_memory_candidate", side_effect=read_then_let_the_first_finish):
            enqueue_atoms(second, [RATE_5000], project=project)
        self.assertTrue(interleaved, "premise: the second service read the row before the first promoted it")
        rows = stored_rows(self.service, project)
        self.assertEqual([(row["status"], capture_state(row).get("outcome")) for row in rows], [("promoted", "written")])
        node = atom_nodes(self.service, project)
        self.assertEqual([item.id for item in node], [rows[0]["promoted_node_id"]])
        self.assertEqual(self.service.undo_auto_capture({"candidate_id": rows[0]["id"]})["memory"]["status"], "archived")

    def test_a_target_edited_while_the_judge_answers_is_judged_again(self) -> None:
        # The fold must apply to the text the gate judged: an edit between the verdict and the write re-runs the gate.
        project = new_project()
        self.service.update_settings({"memory_dedup": {"llm_judge": True}})
        node, _ = capture_one(self.service, project, FOLD_A[0], "chat-1")
        edited = f"{node.text} (edited by a person)"
        judged: list[str] = []

        def judge_while_a_person_edits(*args: Any, **kwargs: Any) -> dict[str, Any]:
            current = self.service.repository.get_node(node.id)
            assert current is not None
            judged.append(current.text)
            if len(judged) == 1:
                current.text = edited
                self.service.repository.upsert_node(current)
            return {"action": "enrich", "confidence": 0.9, "reason": "adds detail", "provider": "test"}

        with (
            mock.patch.object(self.service, "_semantic_dedup_scores", return_value={node.id: 0.9}),
            mock.patch.object(self.service, "_judge_dedup_pair", side_effect=judge_while_a_person_edits),
        ):
            enqueue_atoms(self.service, [FOLD_A[1]], project=project, chat="chat-2")
        self.assertEqual(judged, [node.text, edited], "the changed target goes through the gate once more")
        folded = [item for item in candidates_of(self.service, project, "promoted") if item["metadata"].get("dedup_merged")]
        self.assertEqual(len(folded), 1)
        event = self.service.repository.get_memory_event(folded[0]["metadata"]["auto_fold_event_id"])
        self.assertEqual(event["details"].get("previous_text"), edited, "the fold applies to the text the second gate judged")

    def test_an_ask_fact_already_seen_as_mcp_still_reaches_the_gate(self) -> None:
        # MCP wrote X, then Y replaced it; an Ask session restating X must be judged, not skipped as "already MCP".
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project, template="mcp_turn_atom", chat="turn-1")
        enqueue_atoms(self.service, [RATE_9000], project=project, template="mcp_turn_atom", chat="turn-2")
        self.assertEqual([node.text.endswith(RATE_9000) for node in live_atoms(self.service, project)], [True], "setup: Y replaced X")
        chat = self.service.post_chat_message({"project_id": project, "message": RATE_5000, "provider_id": "local-memory"})
        fact = {"text": RATE_5000, "type": "Decision", "kind": "project", "confidence": 0.9, "source": "user_statement"}
        summary = {"has_facts": True, "facts": [fact], "text": f"Session summary: {RATE_5000}", "type": "Decision", "confidence": 0.9}
        with mock.patch.object(self.service, "_summarize_chat_session", return_value=summary):
            self.service.finalize_chat_session(chat["chat"]["id"], force=True, trigger="manual")
        live = live_atoms(self.service, project)
        self.assertEqual([(node.metadata.get("template"), node.text.endswith(RATE_5000)) for node in live], [("chat_session_atom", True)])
        self._assert_queue_empty(project)

    def test_two_concurrent_captures_of_one_new_fact_write_one_node(self) -> None:
        project = new_project()
        service = self.service
        real_gate = service._gate_decision  # noqa: SLF001
        both_decided = threading.Barrier(2)
        waited = threading.local()
        raced: list[str] = []
        errors: list[BaseException] = []

        def gate_then_wait(*args: Any, **kwargs: Any) -> Any:
            decided = real_gate(*args, **kwargs)
            if not getattr(waited, "done", False):
                waited.done = True
                try:
                    both_decided.wait(timeout=2)  # both took "new" before either wrote
                    raced.append(decided[0].action)
                except threading.BrokenBarrierError:
                    pass
            return decided

        def capture(chat: str) -> None:
            try:
                enqueue_atoms(service, [RATE_5000], project=project, chat=chat)
            except BaseException as exc:  # noqa: BLE001 - reported by the main thread
                errors.append(exc)

        with mock.patch.object(service, "_gate_decision", side_effect=gate_then_wait):
            threads = [threading.Thread(target=capture, args=(chat,)) for chat in ("chat-1", "chat-2")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(raced, ["new", "new"], "premise: both writers judged the fact new")
        self.assertEqual(len(live_atoms(self.service, project)), 1, "one fact, one node")
        self.assertEqual(len(closed_for(self.service, project, "duplicate")), 1)
        self.assertEqual([row for row in stored_rows(self.service, project) if row["status"] == "candidate"], [])

    def test_with_the_dedup_gate_off_a_repeat_is_written_again(self) -> None:
        self.service.update_settings({"memory_dedup": {"mode": "off"}})
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-1")
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-2")
        self.assertEqual(len(live_atoms(self.service, project)), 2, "no gate: nothing is judged a repeat")
        self.assertEqual([row for row in stored_rows(self.service, project) if row["status"] != "promoted"], [])

    def test_a_batch_reject_of_an_already_stored_fact_holds_the_claim_only_while_that_node_is_active(self) -> None:
        # "Reject duplicates" in Review closes cards that repeat a stored node: no verdict on the claim beyond that node.
        project = new_project()
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-1")
        stored = self.service.add_memory({"label": "API rate limit", "text": RATE_5000, "type": "Decision", "project_id": project})
        self.service.ingestion_engine.refresh_candidate_duplicate_flags(project)
        self.assertEqual(queued_atoms(self.service, project)[0]["metadata"].get("duplicate_of"), stored["id"], "setup: the card repeats the node")
        rejected = self.service.batch_update_memory_candidates({
            "project_id": project, "action": "reject", "status": "candidate", "duplicate_only": True, "duplicate_kind": "memory",
        })
        self.assertEqual(rejected["rejected"], 1)
        self.service.update_settings({"memory_capture": {"mode": "auto"}})
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-2")
        self.assertEqual(atom_nodes(self.service, project), [], "held while the stored node is active")
        node = self.service.repository.get_node(stored["id"])
        node.status = "archived"
        self.service.repository.upsert_node(node)
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-3")
        self.assertEqual([item.text.endswith(RATE_5000) for item in live_atoms(self.service, project)], [True])
        self._assert_queue_empty(project)

    def test_an_atom_without_a_source_ref_is_dropped_with_a_reason(self) -> None:
        project = new_project()
        candidate = self.service.repository.upsert_memory_candidate(
            {**self._plain_row(project, RATE_5000), "source_ref": "", "metadata": {**self._plain_row(project, RATE_5000)["metadata"], "capture_mode": "auto"}},
        )
        self.service._maybe_auto_accept_chat_candidate(candidate, caller_project_id=project)  # noqa: SLF001
        self.assertEqual(atom_nodes(self.service, project), [])
        self.assertEqual(len(closed_for(self.service, project, "missing_source_ref")), 1)
        self._assert_queue_empty(project)

    def test_an_auto_atom_of_harness_residue_is_closed_as_noise_and_writes_nothing(self) -> None:
        for (rule, statement), template in itertools.product(NOISE_STATEMENTS, TURN_TEMPLATES):
            with self.subTest(statement=statement, template=template):
                project = new_project()
                enqueue_atoms(self.service, [statement], project=project, template=template)
                self.assertEqual(atom_nodes(self.service, project), [])
                closed = closed_for(self.service, project, "noise")
                self.assertEqual([capture_state(row)["reason"].split(":", 1)[0] for row in closed], [rule])
                self._assert_queue_empty(project)
        project = new_project()
        enqueue_atoms(self.service, [NOISE_FACT], project=project, confidence=0.5)
        self.assertEqual(len(closed_for(self.service, project, "noise")), 1, "judged before the confidence threshold")

    def test_an_atom_the_person_asked_to_keep_is_not_judged_as_noise(self) -> None:
        for statement in (f"Remember: {NOISE_FACT}", f"Decision: {NOISE_FACT}"):
            with self.subTest(statement=statement):
                project = new_project()
                enqueue_atoms(self.service, [statement], project=project)
                self.assertEqual([node.text.endswith(statement) for node in live_atoms(self.service, project)], [True])
                self.assertEqual(closed_for(self.service, project, "noise"), [])

    def test_review_mode_queues_an_atom_of_harness_residue_untouched(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        enqueue_atoms(self.service, [NOISE_FACT], project=project)
        queued = queued_atoms(self.service, project)
        self.assertEqual([capture_state(item) for item in queued], [{}])

    def test_a_noise_drop_does_not_block_a_later_capture_of_the_same_fact_or_subject(self) -> None:
        noise = "billing_exporter.py was reviewed in session local_0f8e1c2a-3b4d-4e5f-8a9b-0c1d2e3f4a5b"
        later = "billing_exporter.py never runs during business hours of the finance team"
        project = new_project()
        enqueue_atoms(self.service, [noise], project=project, chat="chat-1")
        self.assertEqual(len(closed_for(self.service, project, "noise")), 1, "setup: dropped as noise")
        enqueue_atoms(self.service, [noise], project=project, chat="chat-2")
        self.assertEqual(len(closed_for(self.service, project, "noise")), 2, "the same statement is judged again, not held")
        enqueue_atoms(self.service, [later], project=project, chat="chat-3")
        self.assertEqual([node.text.endswith(later) for node in live_atoms(self.service, project)], [True])
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        reviewed = new_project()
        self.service.update_settings({"memory_capture": {"mode": "auto"}})
        enqueue_atoms(self.service, [noise], project=reviewed, chat="chat-1")
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        enqueue_atoms(self.service, [later], project=reviewed, chat="chat-2")
        self.assertEqual(len(queued_atoms(self.service, reviewed)), 1, "a card of the same subject reaches review")

    def test_a_noise_drop_does_not_keep_the_same_turn_out_of_review(self) -> None:
        project = new_project()
        enqueue_atoms(self.service, [NOISE_FACT], project=project, chat="chat-1")
        self.assertEqual(len(closed_for(self.service, project, "noise")), 1, "setup: dropped in auto")
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        enqueue_atoms(self.service, [NOISE_FACT], project=project, chat="chat-1")  # the same turn again
        self.assertEqual(len(queued_atoms(self.service, project)), 1, "review gets its card")
        self.assertEqual(len(closed_for(self.service, project, "noise")), 1, "the auto drop stays as it was")

    def test_a_low_confidence_drop_does_not_keep_the_same_turn_out_of_review(self) -> None:
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-1", confidence=0.5)
        self.assertEqual(len(closed_for(self.service, project, "low_confidence")), 1, "setup: dropped in auto")
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-1", confidence=0.5)  # the same turn again
        self.assertEqual(len(queued_atoms(self.service, project)), 1, "review gets its card")
        self.assertEqual(len(closed_for(self.service, project, "low_confidence")), 1, "the auto drop stays as it was")

    def test_a_head_that_changed_owner_after_the_gate_is_not_replaced(self) -> None:
        # Same text (the hash matches), another owner: only the in-transaction ownership check stops the replacement.
        project, other = new_project(), new_project()
        stored, _ = capture_one(self.service, project, RATE_5000, "chat-1")
        real_gate = self.service._gate_decision  # noqa: SLF001
        moved: list[str] = []

        def gate_then_move_the_head(*args: Any, **kwargs: Any) -> Any:
            decided = real_gate(*args, **kwargs)
            if not moved:
                node = self.service.repository.get_node(stored.id)
                assert node is not None
                node.project_id = other
                self.service.repository.upsert_node(node)
                moved.append(decided[0].action)
            return decided

        with mock.patch.object(self.service, "_gate_decision", side_effect=gate_then_move_the_head):
            enqueue_atoms(self.service, [RATE_9000], project=project, chat="chat-2")
        self.assertEqual(moved, ["update"], "premise: the gate judged a replacement of the head")
        head = self.service.repository.get_node(stored.id)
        assert head is not None
        self.assertTrue(is_live(head), "a node the project no longer owns is never retired")
        self.assertEqual(supersedes_edges(self.service), [])
        self.assertEqual([node.text.endswith(RATE_9000) for node in live_atoms(self.service, project)], [True])

    def test_an_mcp_atom_dropped_as_low_confidence_does_not_skip_the_ask_card_in_review(self) -> None:
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project, template="mcp_turn_atom", chat="turn-1", confidence=0.5)
        self.assertEqual(len(closed_for(self.service, project, "low_confidence")), 1, "setup: dropped in auto")
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        chat = self.service.post_chat_message({"project_id": project, "message": RATE_5000, "provider_id": "local-memory"})
        fact = {"text": RATE_5000, "type": "Decision", "kind": "project", "confidence": 0.9, "source": "user_statement"}
        summary = {"has_facts": True, "facts": [fact], "text": f"Session summary: {RATE_5000}", "type": "Decision", "confidence": 0.9}
        with mock.patch.object(self.service, "_summarize_chat_session", return_value=summary):
            self.service.finalize_chat_session(chat["chat"]["id"], force=True, trigger="manual")
        self.assertEqual([item["metadata"]["template"] for item in queued_atoms(self.service, project)], ["chat_session_atom"])

    def test_a_reject_never_overwrites_a_candidate_accepted_since_it_was_read(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project)
        stale = queued_atoms(self.service, project)[0]
        self.service.promote_memory_candidate(stale["id"], caller_project_id=project)
        with mock.patch.object(self.service.repository, "get_memory_candidate", return_value=dict(stale)):
            with self.assertRaises(ValueError):
                self.service.reject_memory_candidate(stale["id"], {"reason": "late click"})
        stored = self.service.repository.get_memory_candidate(stale["id"])
        assert stored is not None
        self.assertEqual(stored["status"], "promoted")

    def test_undo_of_a_fold_refuses_the_event_of_a_later_fold_into_the_same_node(self) -> None:
        project = new_project()
        node, first, _ = capture_fold(self.service, project, FOLD_A)
        fuller = f"{FOLD_A[1]} and logs the duration of every pass"
        verdict = {"action": "enrich", "confidence": 0.9, "reason": "adds detail", "provider": "test"}
        with (
            mock.patch.object(self.service, "_semantic_dedup_scores", return_value={node.id: 0.9}),
            mock.patch.object(self.service, "_judge_dedup_pair", return_value=verdict),
        ):
            _, second = capture_one(self.service, project, fuller, "chat-3")
        self.assertEqual(second["promoted_node_id"], node.id, "setup: the second fact folds into the same node")
        row = self.service.repository.get_memory_candidate(first["id"])
        assert row is not None
        row["metadata"]["auto_fold_event_id"] = second["metadata"]["auto_fold_event_id"]
        self.service.repository.update_memory_candidate(row)
        before = world(self.service)
        with self.assertRaises(ValueError):
            self._undo(row)
        self.assertEqual(world(self.service), before, "the later fold is not reverted under the earlier candidate")

    def test_undo_of_a_replacement_refuses_another_supersedes_edge_of_the_same_node(self) -> None:
        project = new_project()
        pair = self._replacement_pair(project)
        unrelated, _ = capture_one(self.service, project, REDIS, "chat-3")
        stray = self.service.repository.add_edge(pair["new"].id, unrelated.id, "SUPERSEDES", "project", 0.9)  # a hand-edited store
        row = self.service.repository.get_memory_candidate(pair["candidate"]["id"])
        assert row is not None
        self._point_at(row, pair["old"].id, stray.id)
        self.service.repository.update_memory_candidate(row)
        before = world(self.service)
        with self.assertRaises(ValueError):
            self._undo(row)
        self.assertEqual(world(self.service), before)

    # -- carried over from stage 2 -----------------------------------------------------------------------
    def test_two_facts_that_share_their_first_240_characters_do_not_suppress_each_other(self) -> None:
        self.assertEqual(LONG_FACT_STAGING[:240], LONG_FACT_PRODUCTION[:240], "premise: the claims share their first 240 characters")
        self.assertGreater(len(LONG_FACT_STAGING), 240)
        control = new_project()
        enqueue_atoms(self.service, [LONG_FACT_STAGING], project=control, chat="chat-1")
        enqueue_atoms(self.service, [LONG_FACT_PRODUCTION], project=control, chat="chat-2")
        self.assertEqual(len(live_atoms(self.service, control)), 2, "control: with no closed claim between them both are written")
        for holder in ("duplicate", "undone"):
            with self.subTest(claim_closed_as=holder):
                project = new_project()
                first, candidate = capture_one(self.service, project, LONG_FACT_STAGING, "chat-1")
                if holder == "duplicate":
                    enqueue_atoms(self.service, [LONG_FACT_STAGING], project=project, chat="chat-2")
                    self.assertEqual(len(closed_for(self.service, project, "duplicate")), 1, "setup: the claim is held by a duplicate closure")
                else:
                    self._undo(candidate)
                enqueue_atoms(self.service, [LONG_FACT_PRODUCTION], project=project, chat="chat-3")
                written = [node for node in live_atoms(self.service, project) if node.text.endswith(LONG_FACT_PRODUCTION)]
                self.assertEqual(len(written), 1, "the other statement is another claim")
                self._assert_queue_empty(project)

    def test_two_long_facts_of_one_turn_that_share_their_first_240_characters_each_get_a_candidate_of_their_own(self) -> None:
        # The candidate id and the origin were cut at 240 characters: the second fact of one turn was stored over the first.
        self.assertEqual(LONG_FACT_STAGING[:240], LONG_FACT_PRODUCTION[:240], "premise: the claims share their first 240 characters")
        review = new_project()
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        # Each statement in a capture of its own: in one capture review merges similar facts (collapse_similar_facts), and its
        # prepare drops wording this close to a queued card; both would hide the identity under test.
        with mock.patch.object(self.service.ingestion_engine, "_find_duplicate", return_value=None):
            staging = enqueue_atoms(self.service, [LONG_FACT_STAGING], project=review, chat="chat-1")[0]
            production = enqueue_atoms(self.service, [LONG_FACT_PRODUCTION], project=review, chat="chat-1")[0]
            again = enqueue_atoms(self.service, [LONG_FACT_STAGING], project=review, chat="chat-1")[0]
        self.assertNotEqual(staging["id"], production["id"])
        self.assertNotEqual(staging["metadata"]["origin_key"], production["metadata"]["origin_key"])
        self.assertEqual((again["id"], again["metadata"]["origin_key"]), (staging["id"], staging["metadata"]["origin_key"]), "the same statement, the same card")
        self.assertEqual(sorted(item["text"].rsplit(" ", 2)[-2] for item in queued_atoms(self.service, review)), ["production", "staging"])
        self.service.update_settings({"memory_capture": {"mode": "auto"}})
        auto = new_project()
        enqueue_atoms(self.service, [LONG_FACT_STAGING, LONG_FACT_PRODUCTION], project=auto, chat="chat-1")
        ids = sorted(row["id"] for row in candidates_of(self.service, auto))
        self.assertEqual(len(ids), 2)
        self.assertEqual(sorted(node.text.rsplit(" ", 2)[-2] for node in live_atoms(self.service, auto)), ["production", "staging"], "both reach the gate")
        twin = ArchitectOSService(Path(self._tmp.name) / "twin")
        enqueue_atoms(twin, [LONG_FACT_STAGING, LONG_FACT_PRODUCTION], project=auto, chat="chat-1")
        self.assertEqual(sorted(row["id"] for row in candidates_of(twin, auto)), ids, "the ids follow from the turn and the statement alone")

    def test_the_fact_key_of_a_long_fact_keeps_no_secret_its_text_redacts(self) -> None:
        # The fact key holds the whole statement, so a secret past its first 240 characters reaches it too.
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD"
        project = new_project()
        enqueue_atoms(self.service, [f"{LONG_FACT_STAGING} and its upload key is {secret}"], project=project)
        row = candidates_of(self.service, project)[0]
        self.assertNotIn(secret, row["text"], "premise: the candidate text is redacted")
        self.assertNotIn(secret, row["metadata"]["fact_key"])
        node = self.service.repository.get_node(str(row["promoted_node_id"]))
        assert node is not None
        self.assertNotIn(secret, json.dumps(node.metadata))

    def test_the_evidence_of_a_fact_keeps_no_secret_its_text_redacts(self) -> None:
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD"
        lead = f"{LONG_FACT_STAGING} and its upload key is "
        facts = {
            "short": f"The nightly export job uploads with the key {secret}",
            # Ten characters of the secret before the 240th: cut first, they are too short to be redacted.
            "straddling": f"{(lead * 2)[:229]} {secret}",
        }
        for name, fact in facts.items():
            with self.subTest(fact=name):
                project = new_project()
                enqueue_atoms(self.service, [fact], project=project)
                row = candidates_of(self.service, project)[0]
                self.assertNotIn(secret[:10], row["text"], "premise: the candidate text is redacted")
                self.assertNotIn(secret[:10], json.dumps(row), "nowhere in the candidate row, its evidence included")
                node = self.service.repository.get_node(str(row["promoted_node_id"]))
                assert node is not None
                self.assertNotIn(secret[:10], json.dumps(node.metadata))

    # -- review of stage 3 ---------------------------------------------------------------------------------
    def _fail_then(self, project: str, text: str, template: str = "chat_session_atom", chat: str = "chat-1") -> Any:
        """Capture ``text`` in a turn whose write fails (a retry row of attempt 1); returns the patched clock context."""
        clock, patched_clock = self._clocked()
        with patched_clock, mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            enqueue_atoms(self.service, [text], project=project, template=template, chat=chat)
        self._assert_waits_for_retry(project, attempts=1)
        clock.now = CLOCK_START + timedelta(minutes=2)
        return patched_clock

    def test_a_retry_never_replaces_a_value_a_later_turn_wrote_meanwhile(self) -> None:
        for template in TURN_TEMPLATES:
            with self.subTest(template=template):
                project = new_project()
                patched_clock = self._fail_then(project, RATE_5000, template)
                newer, _ = capture_one(self.service, project, RATE_9000, "chat-2", template=template)
                with patched_clock:
                    self._retry_due()
                self.assertEqual([node.id for node in live_atoms(self.service, project)], [newer.id], "the later value stays the head")
                self.assertEqual(supersedes_edges(self.service), [edge for edge in supersedes_edges(self.service) if newer.id not in edge])
                old = next(row for row in stored_rows(self.service, project) if row["source_ref"] == "chat-1")
                self.assertEqual((old["status"], capture_state(old).get("outcome"), capture_state(old).get("target_id")), ("rejected", "stale", newer.id))
                self.assertNotEqual(capture_state(old).get("state"), "retry")

    def test_a_retry_cycle_stops_when_another_process_leaves_auto_between_two_rows(self) -> None:
        project = new_project()
        clock, patched_clock = self._clocked()
        with patched_clock, mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            enqueue_atoms(self.service, [RATE_5000, REDIS], project=project)
        self.assertEqual(sorted(capture_state(row).get("state") for row in stored_rows(self.service, project)), ["retry", "retry"], "setup")
        other = ArchitectOSService(Path(self._tmp.name))  # the process the user switches the mode in
        real = self.service._maybe_auto_accept_chat_candidate  # noqa: SLF001
        decided: list[str] = []

        def then_review(candidate: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
            try:
                return real(candidate, *args, **kwargs)
            finally:
                decided.append(str(candidate["id"]))
                other.update_settings({"memory_capture": {"mode": "review"}})  # releases the rows still waiting to Review

        clock.now = CLOCK_START + timedelta(minutes=2)
        with patched_clock, mock.patch.object(self.service, "_maybe_auto_accept_chat_candidate", side_effect=then_review):
            self._retry_due()
        self.assertEqual(len(decided), 1, "the second row is not decided by the auto rules")
        rest = [row for row in stored_rows(self.service, project) if row["id"] not in decided]
        self.assertEqual([(row["status"], capture_state(row)) for row in rest], [("candidate", {})], "it is a plain Review card")
        self.assertEqual([row["id"] for row in queued_atoms(self.service, project)], [rest[0]["id"]])

    def test_a_retry_never_replaces_a_head_the_user_repeated_meanwhile(self) -> None:
        project = new_project()
        head, _ = capture_one(self.service, project, RATE_5000, "chat-1")
        clock, patched_clock = self._clocked()
        with patched_clock, mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            enqueue_atoms(self.service, [RATE_9000], project=project, chat="chat-2")
        repeat = enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-3")[0]
        self.assertEqual((capture_state(repeat).get("outcome"), capture_state(repeat).get("target_id")), ("duplicate", head.id), "setup: «5000» said again")
        clock.now = CLOCK_START + timedelta(minutes=2)
        with patched_clock:
            self._retry_due()
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [head.id], "the value repeated after the failed turn stays the head")
        old = next(row for row in stored_rows(self.service, project) if row["source_ref"] == "chat-2")
        self.assertEqual((old["status"], capture_state(old).get("outcome"), capture_state(old).get("target_id")), ("rejected", "stale", head.id))

    def test_a_retry_never_replaces_a_head_an_explicit_add_restated_meanwhile(self) -> None:
        project = new_project()
        head, source = capture_one(self.service, project, RATE_5000, "chat-1")
        clock, patched_clock = self._clocked()
        with patched_clock, mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            failed = enqueue_atoms(self.service, [RATE_9000], project=project, chat="chat-2")[0]
        # Both turns were a while ago, in this order; the add below is now.
        for row, minute in ((source, 0), (failed, 1)):
            stamp_created(self.service, str(row["id"]), minute)
        restated = self.service.add_memory(
            {"label": head.label, "text": head.text, "type": head.type, "scope": head.scope, "project_id": project}, caller_project_id=project,
        )
        self.assertEqual((restated.get("id"), restated.get("dedup_merged")), (head.id, True), "setup: memory_add folded «5000» into the head")
        clock.now = CLOCK_START + timedelta(minutes=2)
        with patched_clock:
            self._retry_due()
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [head.id])
        self.assertEqual(capture_state(self.service.repository.get_memory_candidate(failed["id"]) or {}).get("outcome"), "stale")

    def test_a_retried_value_of_the_same_turn_is_kept_beside_the_other_one(self) -> None:
        # Two value facts of one turn are both kept (no replacement within a turn); a retry of one of them is no exception.
        project = new_project()
        real_add_node = self.service.repository.add_node

        def fail_for_20(*args: Any, **kwargs: Any) -> Any:
            if str(kwargs["text"] if "text" in kwargs else args[3]).endswith(CACHE_20):
                raise locked()
            return real_add_node(*args, **kwargs)

        clock, patched_clock = self._clocked()
        with patched_clock:
            with mock.patch.object(self.service.repository, "add_node", side_effect=fail_for_20):
                enqueue_atoms(self.service, [CACHE_20, CACHE_40], project=project, chat="chat-s")
            clock.now = CLOCK_START + timedelta(minutes=2)
            self._retry_due()
        self.assertEqual(sorted(node.text.rsplit("\n", 1)[-1] for node in live_atoms(self.service, project)), sorted([CACHE_20, CACHE_40]))

    def test_a_stale_drop_does_not_keep_a_later_capture_of_its_value_out(self) -> None:
        project = new_project()
        patched_clock = self._fail_then(project, RATE_5000)
        capture_one(self.service, project, RATE_9000, "chat-2")
        with patched_clock:
            self._retry_due()
        self.assertEqual(len(closed_for(self.service, project, "stale")), 1, "setup: the older value was dropped as stale")
        latest, _ = capture_one(self.service, project, RATE_5000, "chat-3")
        self.assertEqual([node.id for node in live_atoms(self.service, project)], [latest.id], "said again later, the value replaces the head")

    def test_a_retry_never_writes_a_claim_that_was_undone_or_rejected_meanwhile(self) -> None:
        for decision in ("undone", "rejected"):
            with self.subTest(claim=decision):
                project = new_project()
                patched_clock = self._fail_then(project, RATE_5000)
                if decision == "undone":
                    _, candidate = capture_one(self.service, project, RATE_5000, "chat-2")
                    self._undo(candidate)
                else:  # a person rejected the same statement in a review card of another chat (a card without a fact key)
                    self.service.repository.upsert_memory_candidate(self._plain_row(
                        project, RATE_5000, status="rejected", reject_reason="not true", metadata={"template": "chat_session_atom", "kind": "project"},
                    ))
                with patched_clock:
                    self._retry_due()
                self.assertEqual(live_atoms(self.service, project), [], "the claim stays out")
                retried = next(row for row in stored_rows(self.service, project) if row["source_ref"] == "chat-1")
                self.assertEqual((retried["status"], capture_state(retried).get("outcome")), ("rejected", "claim_held"))

    def test_switching_away_from_auto_turns_a_retry_row_into_a_plain_review_card(self) -> None:
        for mode in ("review", "off"):
            with self.subTest(mode=mode):
                self.service.update_settings({"memory_capture": {"mode": "auto"}})
                project = new_project()
                self._fail_then(project, RATE_5000)
                self.service.update_settings({"memory_capture": {"mode": mode}})
                row = self._only_row(project)
                self.assertEqual((row["status"], capture_state(row)), ("candidate", {}), "no retry mark is left")
                self.assertEqual([item["id"] for item in queued_atoms(self.service, project)], [row["id"]], "a card a person can decide")
                self.assertEqual(self.service.list_memory_candidates(project)["counts"]["pending"], 1)

    def test_the_retry_sweep_releases_retry_rows_when_the_mode_is_not_auto(self) -> None:
        # The mode was changed where the switch could not release them (another process wrote the setting).
        project = new_project()
        patched_clock = self._fail_then(project, RATE_5000)
        self.service.repository.set_setting("memory_capture", {**self.service.memory_capture_settings(), "mode": "review"})
        with patched_clock:
            self._retry_due()
        row = self._only_row(project)
        self.assertEqual((row["status"], capture_state(row)), ("candidate", {}))
        self.assertEqual(atom_nodes(self.service, project), [], "nothing is written outside auto")
        self.assertEqual(len(queued_atoms(self.service, project)), 1)

    def test_a_row_waiting_for_a_retry_is_in_no_listing_and_no_batch_decides_it(self) -> None:
        project = new_project()
        self.service.repository.upsert_memory_candidate(self._retry_row(project, RATE_5000))
        self.service.repository.upsert_memory_candidate(self._plain_row(project, REDIS))
        for status in ("all", "candidate", "pending", "duplicate"):
            with self.subTest(status=status):
                listed = self.service.list_memory_candidates(project, status=status, limit=50)
                self.assertNotIn(f"retry-{project}", [item["id"] for item in listed["candidates"]])
                self.assertEqual(listed["filtered_total"], len(listed["candidates"]))
                self.assertEqual(sum(source["count"] for source in listed["sources"]), len(listed["candidates"]))
        self.assertEqual(self.service.list_memory_candidates(project)["counts"]["pending"], 1)
        rejected = self.service.batch_update_memory_candidates({"project_id": project, "action": "reject", "status": "all", "all": True})
        self.assertEqual(rejected["rejected"], 1, "only the plain card")
        self.service.batch_update_memory_candidates({"project_id": project, "action": "accept", "status": "all", "all": True})
        waiting = self.service.repository.get_memory_candidate(f"retry-{project}")
        self.assertEqual((waiting["status"], capture_state(waiting).get("state")), ("candidate", "retry"), "the batch never touched it")
        self.assertEqual([node for node in atom_nodes(self.service, project) if node.text.endswith(RATE_5000)], [])

    def test_an_mcp_atom_waiting_for_a_retry_does_not_skip_the_ask_card(self) -> None:
        # In review an Ask fact an MCP turn already holds is skipped; a row waiting for its retry holds nothing.
        project = new_project()
        self._fail_then(project, RATE_5000, template="mcp_turn_atom", chat="turn-1")
        self.service.repository.set_setting("memory_capture", {**self.service.memory_capture_settings(), "mode": "review"})  # not released yet
        chat = self.service.post_chat_message({"project_id": project, "message": RATE_5000, "provider_id": "local-memory"})
        fact = {"text": RATE_5000, "type": "Decision", "kind": "project", "confidence": 0.9, "source": "user_statement"}
        summary = {"has_facts": True, "facts": [fact], "text": f"Session summary: {RATE_5000}", "type": "Decision", "confidence": 0.9}
        with mock.patch.object(self.service, "_summarize_chat_session", return_value=summary):
            self.service.finalize_chat_session(chat["chat"]["id"], force=True, trigger="manual")
        self.assertIn("chat_session_atom", [item["metadata"]["template"] for item in queued_atoms(self.service, project)], "the Ask card is queued")

    def _change_new_node(self, how: str, project: str, new: MemoryNode) -> None:
        """Change the node a replacement wrote, the way a later writer does."""
        if how == "fold":
            self.service.update_settings({"memory_dedup": {"llm_judge": True}})
            verdict = {"action": "enrich", "confidence": 0.9, "reason": "adds detail", "provider": "test"}
            with (
                mock.patch.object(self.service, "_semantic_dedup_scores", return_value={new.id: 0.9}),
                mock.patch.object(self.service, "_judge_dedup_pair", return_value=verdict),
            ):
                _, folded = capture_one(self.service, project, RATE_9000 + " and is enforced by the gateway of each region", "chat-fold")
            assert capture_state(folded).get("outcome") == "folded", "setup: a later fact folded into the new node"
        elif how == "edit":
            node = self.service.repository.get_node(new.id)
            assert node is not None
            node.text = f"{node.text} (corrected by a person: the EU tenant only)"
            self.service.repository.upsert_node(node)
        elif how == "merge":
            self.service.update_settings({"memory_dedup": {"mode": "off"}})
            twin, _ = capture_one(self.service, project, RATE_9000, "chat-twin")
            self.service.update_settings({"memory_dedup": {"mode": "auto"}})
            self.service._merge_into_keeper(new.id, twin.id, reason="same statement", actor="compaction")  # noqa: SLF001
        else:
            node = self.service.repository.get_node(new.id)
            assert node is not None
            node.status = "archived"
            self.service.repository.upsert_node(node)

    def test_undo_of_a_replacement_whose_new_node_changed_since_is_a_conflict_that_changes_nothing(self) -> None:
        for how in ("fold", "edit", "merge", "archive"):
            with self.subTest(changed_by=how):
                project = new_project()
                capture_one(self.service, project, RATE_5000, "chat-1")
                new, replacement = capture_one(self.service, project, RATE_9000, "chat-2")
                self.assertEqual(capture_state(replacement).get("outcome"), "replaced", "setup")
                self._change_new_node(how, project, new)
                before = world(self.service)
                body, status = call_handler(self.service, "_post_memory_capture_undo", {"candidate_id": replacement["id"]})
                self.assertEqual(status, HTTPStatus.CONFLICT, body)
                self.assertIn(new.id, body["error"], "the answer names the node that changed")
                self.assertEqual(world(self.service), before)

    def test_a_keeper_event_that_cannot_be_written_never_fails_the_turn_or_the_undo(self) -> None:
        real = self.service.repository.add_keeper_event

        def locked_for_outcomes(event: dict[str, Any]) -> dict[str, Any]:
            if event.get("status") in {"auto_accepted", "undone"}:
                raise locked()
            return real(event)

        project = new_project()
        with mock.patch.object(self.service.repository, "add_keeper_event", side_effect=locked_for_outcomes):
            enqueue_atoms(self.service, [RATE_5000, REDIS, CACHE_20], project=project)
            self.assertEqual(len(live_atoms(self.service, project)), 3, "every fact of the turn is written")
            candidate = candidates_of(self.service, project, "promoted")[0]
            body, status = call_handler(self.service, "_post_memory_capture_undo", {"candidate_id": candidate["id"]})
        self.assertEqual(status, HTTPStatus.OK, body)
        self.assertEqual(self._closed_as(candidate), ("rejected", "undone"))
        self.assertEqual(len(live_atoms(self.service, project)), 2)

    def test_a_replacement_event_whose_capture_was_purged_is_not_undone_on_the_old_path(self) -> None:
        project, (_, y, _), (cx, cy, _) = self._chain([RATE_5000, RATE_7000, RATE_9000])
        event_of_y = self._replacement_event(y, cy)
        for candidate in (cx, cy):
            age_row(self.service, candidate["id"], 120)
        self.service.memory_lifecycle.purge_memory_candidates(project, dry_run=False)
        self.assertIsNone(self.service.repository.get_memory_candidate(cy["id"]), "setup: the capture row is purged")
        before = world(self.service)
        body, status = call_handler(self.service, "_post_memory_dedup_undo", {"event_id": event_of_y["id"]})
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
        self.assertEqual(world(self.service), before)
        self.assertEqual(len(live_atoms(self.service, project)), 1, "one head")

    def test_undo_of_a_legacy_fold_without_its_record_never_archives_the_stored_node(self) -> None:
        # A row auto-accepted before the outcome record existed: dedup_merged says it folded into a node that was there before.
        node, candidate, _ = capture_fold(self.service, new_project(), FOLD_A)
        row = self.service.repository.get_memory_candidate(candidate["id"])
        assert row is not None
        for key in ("auto_capture", "auto_fold_event_id", "auto_accepted_by", "capture_mode"):
            row["metadata"].pop(key, None)
        self.service.repository.update_memory_candidate(row)
        before = world(self.service)
        body, status = call_handler(self.service, "_post_memory_capture_undo", {"candidate_id": candidate["id"]})
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
        self.assertEqual(world(self.service), before)
        self.assertEqual(self.service.repository.get_node(node.id).status, "active")

    def test_a_replay_of_the_same_turn_keeps_counting_the_attempts_of_its_retry(self) -> None:
        project = new_project()
        with mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            for _ in range(3):
                enqueue_atoms(self.service, [RATE_5000], project=project, chat="turn-x")
        self._assert_waits_for_retry(project, attempts=3)
        with mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            for _ in range(2):
                enqueue_atoms(self.service, [RATE_5000], project=project, chat="turn-x")
        self.assertEqual(len(closed_for(self.service, project, "write_failed")), 1, "the fifth failed attempt closes it")

    def test_a_retry_that_writes_counts_as_auto_saved(self) -> None:
        project = new_project()
        patched_clock = self._fail_then(project, RATE_5000)
        with patched_clock:
            self._retry_due()
        self.assertEqual(len(live_atoms(self.service, project)), 1, "setup: the retry wrote the fact")
        self.assertEqual(self.service.memory_capture_stats(project_id=project)["auto_saved"], 1)

    def test_a_turn_reports_no_atom_waiting_for_a_retry_as_queued(self) -> None:
        project = new_project()
        with mock.patch.object(self.service.repository, "add_node", side_effect=locked()):
            turn = self.service.capture_memory_turn(DECISION, project_id=project)
        self.assertTrue(turn["atoms"], "setup: the turn captured an atom")
        self.assertTrue(all(capture_state(atom).get("state") == "retry" for atom in turn["atoms"]), "setup: its write failed")
        self.assertEqual((turn["queued"], turn["auto_accepted"]), ([], []))

    def test_a_second_process_never_saves_a_card_over_the_decision_made_after_it_read_the_card(self) -> None:
        # Review: both processes capture the same turn; the second reads the open card, a person accepts it, the second saves.
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        card = enqueue_atoms(self.service, [RATE_5000], project=project)[0]
        second = ArchitectOSService(Path(self._tmp.name))
        real_get = second.repository.get_memory_candidate
        accepted: list[str] = []

        def read_then_accept(candidate_id: str) -> dict[str, Any] | None:
            stored = real_get(candidate_id)
            if candidate_id == card["id"] and not accepted:
                accepted.append(candidate_id)
                self.service.promote_memory_candidate(candidate_id, caller_project_id=project)
            return stored

        with mock.patch.object(second.repository, "get_memory_candidate", side_effect=read_then_accept):
            enqueue_atoms(second, [RATE_5000], project=project)
        self.assertEqual(accepted, [card["id"]], "premise: the second process read the card while it was open")
        stored = self.service.repository.get_memory_candidate(card["id"])
        assert stored is not None
        self.assertEqual(stored["status"], "promoted", "the accept is not overwritten by the stale card")

    # -- purge of decided rows ---------------------------------------------------------------------------
    def _auto_row(self, project: str, kind: str) -> dict[str, Any]:
        """A decided capture row of the given kind: dropped as low_confidence or duplicate, written, or undone."""
        if kind == "low_confidence":
            enqueue_atoms(self.service, [RATE_5000], project=project, confidence=0.5)
            return closed_for(self.service, project, "low_confidence")[0]
        if kind == "noise":
            enqueue_atoms(self.service, [NOISE_FACT], project=project)
            return closed_for(self.service, project, "noise")[0]
        if kind == "duplicate":
            capture_one(self.service, project, RATE_5000, "chat-1")
            enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-2")
            return closed_for(self.service, project, "duplicate")[0]
        _, candidate = capture_one(self.service, project, RATE_5000, "chat-1")
        if kind == "undone":
            self._undo(candidate)
        return self.service.repository.get_memory_candidate(candidate["id"]) or candidate

    def test_purge_deletes_auto_capture_rows_after_their_window_and_keeps_younger_ones(self) -> None:
        # Windows: dropped atoms 30 days (candidate_rejected_purge_days); written and undone ones 90 (candidate_promoted_purge_days).
        for kind, window in (("low_confidence", 30), ("duplicate", 30), ("noise", 30), ("written", 90), ("undone", 90)):
            for age, expected_present in ((window - 10, True), (window + 1, False)):
                with self.subTest(kind=kind, age_days=age):
                    project = new_project()
                    row = self._auto_row(project, kind)
                    age_row(self.service, row["id"], age)
                    self.service.memory_lifecycle.purge_memory_candidates(project, dry_run=False)
                    self.assertEqual(self.service.repository.get_memory_candidate(row["id"]) is not None, expected_present)

    def test_purge_keeps_an_old_decided_row_that_has_an_origin_key_and_no_auto_capture(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        enqueue_atoms(self.service, [RATE_5000], project=project)
        enqueue_atoms(self.service, [REDIS], project=project)
        rejected_id, accepted_id = (item["id"] for item in sorted(queued_atoms(self.service, project), key=lambda item: item["label"]))
        self.service.reject_memory_candidate(rejected_id, {"reason": "not durable"})
        self.service.promote_memory_candidate(accepted_id)
        no_origin = "cand-no-origin"
        self.service.repository.upsert_memory_candidate({
            "id": no_origin, "project_id": project, "source_type": "chat", "status": "rejected", "label": "old rejected",
            "text": "old rejected candidate body", "source_ref": "r1", "rejected_at": clock_stamp(datetime.now(timezone.utc) - timedelta(days=400)),
        })
        for candidate_id in (rejected_id, accepted_id):
            row = self.service.repository.get_memory_candidate(candidate_id)
            self.assertIsNone(capture_state(row).get("outcome"), "premise: decided by a person, not by the auto policy")
            age_row(self.service, candidate_id, 400)
        self.service.memory_lifecycle.purge_memory_candidates(project, dry_run=False)
        self.assertIsNone(self.service.repository.get_memory_candidate(no_origin), "control: a row without an origin key is purged")
        for candidate_id in (rejected_id, accepted_id):
            self.assertIsNotNone(self.service.repository.get_memory_candidate(candidate_id), "an origin row of a person's decision stays")

    def test_an_undone_claim_is_captured_again_once_its_row_is_purged(self) -> None:
        project = new_project()
        _, candidate = capture_one(self.service, project, RATE_5000, "chat-1")
        self._undo(candidate)
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-2")
        self.assertEqual(live_atoms(self.service, project), [], "held while the undone row exists")
        age_row(self.service, candidate["id"], 91)
        self.service.memory_lifecycle.purge_memory_candidates(project, dry_run=False)
        enqueue_atoms(self.service, [RATE_5000], project=project, chat="chat-3")
        self.assertEqual(len(live_atoms(self.service, project)), 1)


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

    def test_unbound_capture_of_a_global_fact_is_authored_by_the_candidates_project(self) -> None:
        service = self.service
        enqueue_atoms(service, [PREFERENCE], project="project_b", kind="user", node_type="Preference", caller=None)
        first = atom_nodes(service)
        self.assertEqual([(node.scope, node.author_project_id) for node in first], [("global", "project_b")])
        candidate = candidates_of(service, "project_b", "promoted")[0]
        self.assertIsNone(candidate["metadata"]["auto_accepted_by"], "no caller was bound")
        # The next unbound turn of the same project changes the value: it owns the fact, so it replaces it.
        changed = PREFERENCE.replace("5 short", "7 short")
        enqueue_atoms(service, [changed], project="project_b", chat="chat-b2", kind="user", node_type="Preference", caller=None)
        new = node_with(service, changed)
        self.assertEqual([node.id for node in live_atoms(service)], [new.id])
        self.assertIn((new.id, first[0].id), supersedes_edges(service))
        self.assertEqual(queued_atoms(service, "project_b"), [])

    def test_unbound_capture_never_takes_the_id_of_an_archived_node_of_another_project(self) -> None:
        # Same label, same scope: the plain id is the archived global node project_a wrote.
        service = self.service
        shared = self._shared_preference(service)
        shared.status = "archived"
        service.repository.upsert_node(shared)
        before = node_view(service, shared.id)
        self._capture_for_b(service, PREFERENCE, "chat_session_atom", caller=None)
        self.assertEqual(node_view(service, shared.id), before, "project_a's archived node is not written over")
        own = [node for node in atom_nodes(service) if node.id != shared.id]
        self.assertEqual([(is_live(node), node.author_project_id) for node in own], [(True, "project_b")])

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

    def test_failed_auto_accept_is_retried_and_never_reaches_the_review_queue(self) -> None:
        # Stage 3 (section 7) replaces "left in review": a failed write waits hidden for a retry.
        service = self.service
        with mock.patch.object(service, "promote_memory_candidate", side_effect=ValueError("boom")):
            turn = service.capture_memory_turn(DECISION, project_id="project_a")
        self.assertEqual(turn["auto_accepted"], [])
        rows = stored_rows(service, "project_a")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "candidate")
        state = capture_state(rows[0])
        self.assertEqual((state.get("state"), state.get("attempts")), ("retry", 1))
        self.assertIn("ValueError", state.get("last_error", ""))
        self.assertIn("boom", state.get("last_error", ""))
        self.assertNotIn("auto_accepted", rows[0]["metadata"])
        self.assertEqual(queued_atoms(service, "project_a"), [], "the Review Queue does not show it")
        self.assertIn("retry_scheduled", self._statuses("project_a"))
        self.assertNotIn("candidate_created", self._statuses("project_a"))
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
        before = world(service)
        # Stage 3 (section 8): a node the effective owner does not own is a refusal, not a rejected candidate.
        with self.assertRaises(ValueError):
            service.undo_auto_capture({"candidate_id": candidate["id"]})
        self.assertEqual(world(service), before)
        self.assertEqual(service.repository.get_node(foreign.id).status, "active")

    def test_undo_of_an_unbound_capture_archives_the_node_as_before(self) -> None:
        service = self.service
        turn = service.capture_memory_turn("I prefer answers in Russian with short bullet lists.")
        candidate = service.repository.get_memory_candidate(turn["auto_accepted"][0]["id"])
        self.assertEqual(candidate["project_id"], "architectos")
        node = service.repository.get_node(candidate["promoted_node_id"])
        # An unbound capture authors its global fact as the candidate's project (it owns the node), yet records no caller.
        self.assertEqual((node.scope, node.author_project_id), ("global", "architectos"))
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

# ---------------------------------------------------------------------------------------------------------
# Stage 4: the one-time pass over the capture candidates the old review mode left in the queue
# (docs/notes/auto-capture-no-queue.md section 9). Seams these tests pin (names for the implementer):
#   service.reprocess_capture_queue(*, dry_run: bool = True, limit: int | None = None, batch: int = 100) -> dict
#     {"status": "dry_run" | "applied" | "stopped" | "mode_not_auto" | "busy", "dry_run": bool, "processed": int,
#      "totals": {outcome: count}, "items": [{"candidate_id", "outcome", "target_id"?, "node_id"?}] in processing order,
#      "backup": {"path": ...} (apply only), "run_id": str}
#     outcome is the auto_capture outcome the row gets: written, replaced, folded, beside, duplicate, held, conflict,
#     low_confidence, type, missing_source_ref, or "retry" (technical failure). Every row is decided through
#     service._auto_capture_outcome(candidate, policy, caller_project_id); the caller is the candidate's own project.
#   ArchitectOSHandler._post_memory_capture_reprocess + the POST /api/memory/capture/reprocess route; body {"dry_run": bool}
#     (default true); 409 for mode_not_auto, busy and stopped.
#   cli.main(["capture-reprocess", "--apply"]): root from resolve_project_root() (ARCHITECTOS_ROOT) at call time, the result
#     dict printed to stdout as JSON, exit code 1 when the status is mode_not_auto, busy or stopped.
#   The lease is a row in the database (a second service on the same root sees it) and is released when the run ends, also
#   when it dies on an exception that is not an Exception.
# ---------------------------------------------------------------------------------------------------------
BILL_20 = 'The "billing" worker pauses its queue after 20 failed health checks in a row'
BILL_40 = BILL_20.replace("20", "40")
BILL_40_CURLY = BILL_40.replace('"billing"', "\u201cbilling\u201d")  # the same statement with typographic quotes: zero edit once normalized
# (key, project, text, chat, enqueue kwargs), in the order the turns happened; created_at follows the same order.
QUEUE_PLAN: list[tuple[str, str, str, str, dict[str, Any]]] = [
    ("v1", "project_p", RATE_5000, "chat-v1", {}),
    ("v2", "project_p", RATE_7000, "chat-v2", {}),
    ("v3", "project_p", RATE_9000, "chat-v3", {}),
    ("d1", "project_p", BILL_20, "chat-d1", {}),
    ("d2", "project_p", BILL_40, "chat-d2", {}),
    ("d3", "project_p", BILL_40_CURLY, "chat-d3", {}),
    ("r1", "project_p", REDIS, "chat-r1", {}),
    ("r2", "project_p", REDIS_NOT, "chat-r2", {}),
    ("s1", "project_p", CACHE_20, "chat-s", {}),
    ("s2", "project_p", CACHE_40, "chat-s", {}),
    ("low", "project_p", "The deploy pipeline keeps build artifacts for fourteen days", "chat-low", {"confidence": 0.5}),
    ("type", "project_p", "The architecture council meets every second Thursday to review open decisions", "chat-type", {"node_type": "Meeting"}),
    ("nosrc", "project_p", "The release checklist requires a signed-off changelog before tagging", "", {}),
    ("held", "project_q", PREFERENCE, "chat-h", {"kind": "user", "node_type": "Preference"}),
    ("beside", "project_q", PREFERENCE.replace("5 short", "7 short"), "chat-b", {"kind": "user", "node_type": "Preference"}),
    ("noise", "project_p", NOISE_FACT, "chat-n", {}),
    ("noise_path", "project_p", dict(NOISE_STATEMENTS)["harness_path"], "chat-m", {}),
    # The exact repeat in another project: review merges one project's repeats into one card.
    ("noise_again", "project_q", NOISE_FACT, "chat-n2", {}),
]
# What each row must end as (the requirement: duplicates and contradictions closed, a changed value replaces the project's
# own head, the rest is written) and the plan key of the node it points at ("shared" is the global fact project_p owns).
EXPECTED: dict[str, tuple[str, str | None]] = {
    "v1": ("written", None), "v2": ("replaced", "v1"), "v3": ("replaced", "v2"),
    "d1": ("written", None), "d2": ("replaced", "d1"), "d3": ("duplicate", "d2"),
    "r1": ("written", None), "r2": ("conflict", "r1"),
    "s1": ("written", None), "s2": ("beside", "s1"),
    "low": ("low_confidence", None), "type": ("type", None), "nosrc": ("missing_source_ref", None),
    "held": ("held", "shared"), "beside": ("beside", "shared"),
    "noise": ("noise", None), "noise_path": ("noise", None), "noise_again": ("noise", None),
}
KEYS = [key for key, *_ in QUEUE_PLAN]
FACT_FRAGMENTS = ("API rate limit", "Redis", "billing", "key command", "evicts entries", "health checks")


@dataclass
class OldQueue:
    ids: dict[str, str]  # plan key -> candidate id
    shared_id: str  # the global fact project_p owns before the queue is worked
    untouched: dict[str, dict[str, Any]]  # candidate id -> the row as the old queue left it (not capture, or decided)


def stamp_created(service: ArchitectOSService, candidate_id: str, minute: int) -> None:
    """Fix when the old queue received the row (``created_at`` has a one second resolution, a real queue has a history)."""
    row = service.repository.get_memory_candidate(candidate_id)
    assert row is not None
    row["created_at"] = f"2026-11-01T10:{minute:02d}:00Z"
    service.repository.update_memory_candidate(row)


def other_cards(project: str) -> list[dict[str, Any]]:
    """Open cards of the old queue that are not capture atoms: a session summary, a rules card, an Azure Boards card."""
    base = {"project_id": project, "status": "candidate", "type": "Decision", "scope": "project", "confidence": 0.9}
    return [
        {**base, "id": "card-summary", "source_type": "chat", "source_ref": "chat-n1", "label": "Session summary: billing retries",
         "text": "Session summary: the billing retry policy was agreed in the planning chat.", "metadata": {"template": "chat_session_summary", "chat_id": "chat-n1"}},
        {**base, "id": "card-rules", "source_type": "chat", "source_ref": "chat-n2", "label": "Rules keeper: commit rules",
         "text": "Rules keeper: commit messages state the reason of a change in the first line.", "metadata": {"template": "rules_keeper", "chat_id": "chat-n2"}},
        {**base, "id": "card-ado", "source_type": "azure-boards", "source_ref": "4711", "label": "Work item 4711: export timeout",
         "text": "Work item 4711 asks for a longer timeout of the nightly export.", "metadata": {"work_item_id": "4711", "template": "azure_boards_work_item"}},
    ]


def build_old_queue(service: ArchitectOSService) -> OldQueue:
    """The queue the old behavior left: capture turns taken in ``review`` mode, then the mode switched to ``auto``.

    Every atom is queued through the real ``_enqueue_session_fact_atoms`` (``mcp_turn_atom``, the caller of the turn is not
    kept). Review's prepare drops a value change, a contradiction or a repeat of a stored fact before it is queued (probes of
    the approach note, F1), so a queue holding them came from earlier releases; ``_find_duplicate`` is switched off while
    building to get such rows. Rows are stamped one minute apart in the order of the turns, the non-atom cards and the rows
    a person decided come first.
    """
    service.update_settings({"memory_capture": {"mode": "review"}})
    untouched: dict[str, dict[str, Any]] = {}
    ids: dict[str, str] = {}
    with mock.patch.object(service.ingestion_engine, "_find_duplicate", return_value=None):
        for card in other_cards("project_p"):
            service.repository.upsert_memory_candidate(card)
            untouched[card["id"]] = card
        decided: dict[str, str] = {}
        for name, text in (("accepted", "The staging database is refreshed from production snapshots every Monday morning"),
                           ("rejected", "Nightly exports are stored in the archive bucket for ninety days")):
            saved = enqueue_atoms(service, [text], project="project_p", template="mcp_turn_atom", chat=f"chat-{name}", caller=None)
            assert len(saved) == 1 and saved[0]["status"] == "candidate", f"setup: {name} is queued"
            decided[name] = saved[0]["id"]
        service.promote_memory_candidate(decided["accepted"], caller_project_id="project_p")
        service.reject_memory_candidate(decided["rejected"], {"reason": "not durable"})
        for key, project, text, chat, kwargs in QUEUE_PLAN:
            saved = enqueue_atoms(service, [text], project=project, template="mcp_turn_atom", chat=chat, caller=None, **kwargs)
            assert len(saved) == 1 and saved[0]["status"] == "candidate", f"setup: {key} is queued"
            ids[key] = saved[0]["id"]
    for minute, card_id in enumerate(list(untouched) + list(decided.values())):
        stamp_created(service, card_id, minute)
    for minute, key in enumerate(KEYS, start=10):
        stamp_created(service, ids[key], minute)
    for card_id in untouched:
        row = service.repository.get_memory_candidate(card_id)
        assert row is not None
        untouched[card_id] = row
    untouched.update({card_id: service.repository.get_memory_candidate(card_id) for card_id in decided.values()})
    service.update_settings({"memory_capture": {"mode": "auto"}})
    # A live turn of project_p wrote a global fact after project_q's cards were queued (review's prepare would not queue them
    # once it exists: an identical statement of a live origin is dropped there).
    enqueue_atoms(service, [PREFERENCE], project="project_p", kind="user", node_type="Preference", chat="chat-a")
    shared = [node for node in atom_nodes(service) if node.scope == "global"]
    assert [node.author_project_id for node in shared] == ["project_p"], "setup: project_p owns a shared fact"
    return OldQueue(ids=ids, shared_id=shared[0].id, untouched={card_id: dict(row) for card_id, row in untouched.items()})


def db_dump(service: ArchitectOSService) -> str:
    """Everything the database holds (every table), as SQL text: equal dumps mean nothing was written."""
    with service.repository._connect() as conn:  # noqa: SLF001
        return "\n".join(conn.iterdump())


def backup_files(root: Path) -> list[Path]:
    return sorted((root / "backups").glob("architectos-*.db"))


def plan_view(result: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(item["candidate_id"], item["outcome"], item.get("target_id") or "") for item in result["items"]]


def end_state(service: ArchitectOSService) -> dict[str, Any]:
    """What a pass leaves behind, free of clocks: every candidate row's fate, every node's liveness, every edge."""
    rows = {}
    for project in ("project_p", "project_q"):
        for row in stored_rows(service, project):
            state = capture_state(row)
            rows[row["id"]] = (row["status"], state.get("outcome"), state.get("target_id"), row.get("promoted_node_id"), state.get("state"))
    nodes = {node.id: (node.status, bool(node.metadata.get("invalid_at")), node.metadata.get("superseded_by")) for node in service.repository.list_nodes()}
    return {"rows": rows, "nodes": nodes, "edges": sorted((edge.source, edge.target, edge.type) for edge in service.repository.list_edges())}


def decisions_of(service: ArchitectOSService, after: Any = None) -> tuple[list[str], Any]:
    """Patch for ``_auto_capture_outcome``: the candidate ids it decides, in order; ``after(n)`` runs once n are decided."""
    real = service._auto_capture_outcome  # noqa: SLF001
    order: list[str] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        candidate = args[0] if args else kwargs["candidate"]
        try:
            result = real(*args, **kwargs)
        finally:
            order.append(str(candidate["id"]))
        if after is not None:
            after(len(order))
        return result

    return order, mock.patch.object(service, "_auto_capture_outcome", side_effect=spy)


class CaptureQueueReprocessTests(unittest.TestCase):
    """The one-time pass over open capture candidates by the ``auto`` rules.

    A new class: the fixture is a queue filled in ``review`` mode and then switched to ``auto`` (the state the user's database is
    in), which no existing class sets up; it is also built twice (an uninterrupted twin) where a run is compared with another.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "main"
        self.service = ArchitectOSService(self.root)
        self.queue = build_old_queue(self.service)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _reprocess(self, service: ArchitectOSService | None = None, **kwargs: Any) -> dict[str, Any]:
        target = service or self.service
        self.assertTrue(
            hasattr(target, "reprocess_capture_queue"),
            "missing seam: service.reprocess_capture_queue(*, dry_run=True, limit=None, batch=100) -> dict",
        )
        return target.reprocess_capture_queue(**kwargs)

    def _rows(self) -> dict[str, dict[str, Any]]:
        """The stored row of every plan key."""
        rows = {}
        for key, candidate_id in self.queue.ids.items():
            row = self.service.repository.get_memory_candidate(candidate_id)
            assert row is not None
            rows[key] = row
        return rows

    def _twin(self, name: str = "twin") -> ArchitectOSService:
        twin = ArchitectOSService(Path(self._tmp.name) / name)
        build_old_queue(twin)
        return twin

    def _expected_outcomes(self) -> list[tuple[str, str]]:
        return [(self.queue.ids[key], EXPECTED[key][0]) for key in KEYS]

    # -- dry run ---------------------------------------------------------------------------------------------
    def test_dry_run_is_the_default_writes_nothing_and_returns_the_exact_plan(self) -> None:
        before = db_dump(self.service)
        result = self._reprocess()
        self.assertEqual(db_dump(self.service), before, "not a row, node, edge, setting or event is written")
        self.assertEqual(backup_files(self.root), [], "a dry run leaves no backup behind")
        self.assertEqual((result["status"], result["dry_run"], result["processed"]), ("dry_run", True, len(KEYS)))
        self.assertEqual([(item["candidate_id"], item["outcome"]) for item in result["items"]], self._expected_outcomes(), "in (created_at, id) order")
        self.assertEqual(dict(result["totals"]), dict(Counter(outcome for outcome, _ in EXPECTED.values())))
        # The same default through the explicit flag, and a plan that is repeatable.
        self.assertEqual(plan_view(self._reprocess(dry_run=True)), plan_view(result))
        self.assertEqual(db_dump(self.service), before)

    def test_the_plan_says_why_a_row_was_dropped_and_names_the_noise_rule(self) -> None:
        plan = self._reprocess()
        by_key = dict(zip(KEYS, plan["items"], strict=True))
        rules = {"noise": "harness_id", "noise_path": "harness_path", "noise_again": "harness_id"}
        self.assertEqual({key: by_key[key]["reason"].split(":", 1)[0] for key in rules}, rules)
        self.assertNotIn("reason", by_key["v1"], "a written row has no reason to give")
        applied = dict(zip(KEYS, self._reprocess(dry_run=False)["items"], strict=True))
        rows = self._rows()
        for key in ("low", "type", "nosrc", "r2", *rules):
            with self.subTest(key=key):
                self.assertTrue(capture_state(rows[key])["reason"])
                self.assertEqual((by_key[key]["reason"], applied[key]["reason"]), (capture_state(rows[key])["reason"],) * 2)

    def test_the_plan_is_what_apply_then_does_on_the_same_data(self) -> None:
        plan = self._reprocess()
        applied = self._reprocess(dry_run=False)
        self.assertEqual((applied["status"], applied["dry_run"], applied["processed"]), ("applied", False, len(KEYS)))
        self.assertEqual(plan_view(applied), plan_view(plan), "chains included: v2 replaces v1's node, v3 replaces v2's, d3 repeats d2's")
        self.assertEqual(dict(applied["totals"]), dict(plan["totals"]))
        rows = self._rows()
        for key, (outcome, target_key) in EXPECTED.items():
            with self.subTest(key=key):
                state = capture_state(rows[key])
                self.assertEqual(state.get("outcome"), outcome)
                want = self.queue.shared_id if target_key == "shared" else (rows[target_key].get("promoted_node_id") if target_key else None)
                self.assertEqual(state.get("target_id"), want, "points at the node the earlier row wrote, or at the shared fact")
                self.assertEqual(rows[key]["status"], "promoted" if outcome in {"written", "replaced", "beside"} else "rejected")
        by_id = {item["candidate_id"]: item for item in applied["items"]}
        self.assertEqual(by_id[self.queue.ids["v2"]]["target_id"], rows["v1"]["promoted_node_id"], "the plan names the old node it replaces")

    def test_every_row_ends_as_a_live_auto_turn_would_have_decided_it(self) -> None:
        live = ArchitectOSService(Path(self._tmp.name) / "live")
        enqueue_atoms(live, [PREFERENCE], project="project_p", kind="user", node_type="Preference", chat="chat-a")
        for _key, project, text, chat, kwargs in QUEUE_PLAN:
            enqueue_atoms(live, [text], project=project, template="mcp_turn_atom", chat=chat, caller=None, **kwargs)
        control = {}
        for key in KEYS:
            row = live.repository.get_memory_candidate(self.queue.ids[key])
            assert row is not None, f"control: {key} was captured live"
            control[key] = capture_state(row).get("outcome")
        self.assertEqual(control, {key: EXPECTED[key][0] for key in KEYS}, "control: the table is what a live turn does")
        applied = self._reprocess(dry_run=False)
        self.assertEqual({key: outcome for key, (_, outcome, _) in zip(KEYS, plan_view(applied), strict=True)}, control)
        live_texts = {node.text.rsplit("\n", 1)[-1] for node in live_atoms(self.service)}
        self.assertEqual(live_texts, {node.text.rsplit("\n", 1)[-1] for node in live_atoms(live)} | {
            "The staging database is refreshed from production snapshots every Monday morning",
        }, "the same facts are alive (plus the one a person accepted in review)")

    # -- apply -----------------------------------------------------------------------------------------------
    def test_apply_leaves_no_capture_card_in_the_queue_and_writes_the_chains_as_one_head_each(self) -> None:
        self._reprocess(dry_run=False)
        for project in ("project_p", "project_q"):
            self.assertEqual(queued_atoms(self.service, project), [], project)
        rows = self._rows()
        node = lambda key: self.service.repository.get_node(rows[key]["promoted_node_id"])  # noqa: E731
        self.assertEqual([is_live(node(key)) for key in ("v1", "v2", "v3")], [False, False, True], "one head of the value chain")
        self.assertEqual([is_live(node(key)) for key in ("d1", "d2")], [False, True])
        self.assertEqual(sorted(supersedes_edges(self.service)), sorted([
            (node("v2").id, node("v1").id), (node("v3").id, node("v2").id), (node("d2").id, node("d1").id),
        ]))
        self.assertTrue(all(is_live(node(key)) for key in ("r1", "s1", "s2", "beside")))
        texts = [item.text.rsplit("\n", 1)[-1] for item in live_atoms(self.service, "project_p")]
        self.assertEqual(texts.count(REDIS), 1)
        self.assertNotIn(REDIS_NOT, texts)

    def test_apply_creates_the_backup_before_the_first_candidate_is_decided(self) -> None:
        seen: list[list[Path]] = []
        order, patched = decisions_of(self.service)
        real = self.service._auto_capture_outcome  # noqa: SLF001

        def first_check(*args: Any, **kwargs: Any) -> Any:
            if not seen:
                seen.append(backup_files(self.root))
            return real(*args, **kwargs)

        with patched, mock.patch.object(self.service, "_auto_capture_outcome", side_effect=first_check):
            result = self._reprocess(dry_run=False)
        self.assertEqual(len(seen[0]), 1, "the backup is already there when the first row is decided")
        backup = Path(result["backup"]["path"])
        self.assertEqual(backup_files(self.root), [backup])
        self.assertTrue(backup.is_file())
        with sqlite3.connect(backup) as conn:
            open_atoms = conn.execute(
                "SELECT count(*) FROM memory_candidates WHERE status = 'candidate' AND json_extract(payload, '$.metadata.template') = 'mcp_turn_atom'"
            ).fetchone()[0]
        self.assertEqual(open_atoms, len(KEYS), "the backup holds the queue as it was before the pass")

    def test_an_apply_that_decides_nothing_takes_no_backup(self) -> None:
        # A backup nobody needs would rotate an older one out.
        nothing = self._reprocess(dry_run=False, limit=0)
        self.assertEqual((nothing["status"], nothing["processed"], nothing["backup"]), ("applied", 0, None))
        self.assertEqual(backup_files(self.root), [])
        self._reprocess(dry_run=False)
        self.assertEqual(len(backup_files(self.root)), 1)
        emptied = self._reprocess(dry_run=False)
        self.assertEqual((emptied["processed"], emptied["backup"]), (0, None))
        self.assertEqual(len(backup_files(self.root)), 1, "an empty queue takes none either")

    def test_the_rows_the_pass_writes_count_as_auto_saved_like_a_live_turn(self) -> None:
        projects = ("project_p", "project_q")
        before = {project: self.service.memory_capture_stats(project_id=project)["auto_saved"] for project in projects}
        self._reprocess(dry_run=False)
        written = Counter(project for key, project, *_ in QUEUE_PLAN if EXPECTED[key][0] in {"written", "replaced", "beside", "folded"})
        for project in projects:
            with self.subTest(project=project):
                stats = self.service.memory_capture_stats(project_id=project)
                self.assertEqual(stats["auto_saved"] - before[project], written[project])
                events = [
                    event for event in self.service.repository.list_keeper_events(project_id=project, limit=200)
                    if event.get("status") == "auto_accepted" and (event.get("metadata") or {}).get("trigger") == "queue_reprocess"
                ]
                self.assertEqual(len(events), written[project], "one auto_accepted keeper event per written row, marked as the pass's")

    def test_the_pass_brings_an_outdated_dedup_index_up_to_date_before_it_plans_or_applies(self) -> None:
        with self.service.repository._connect() as conn:  # noqa: SLF001 - rows the background pass has not reached yet
            conn.execute("UPDATE memory_dedup_index SET version = version - 1")
        outdated = self.service.repository.dedup_index_status()["remaining"]
        self.assertGreater(outdated, 0, "setup")
        # More outdated rows than a gate decision recomputes on the fly.
        with mock.patch("backend.architectos.storage_dedup.MAX_STALE_RECOMPUTE", 0):
            plan = self._reprocess()
            self.assertEqual(self.service.repository.dedup_index_status()["remaining"], outdated, "a dry run brings only its copy up to date")
            applied = self._reprocess(dry_run=False)
        self.assertEqual([(item["candidate_id"], item["outcome"]) for item in plan["items"]], self._expected_outcomes())
        self.assertEqual(plan_view(applied), plan_view(plan))
        self.assertEqual(self.service.repository.dedup_index_status()["remaining"], 0)
        for result in (plan, applied):
            self.assertEqual(result["dedup_index"]["remaining"], 0)
            self.assertGreater(result["dedup_index"]["recomputed"], 0, "the response says how many rows were brought up to date")

    def test_a_dedup_index_left_outdated_by_a_lock_stops_the_run_before_any_row(self) -> None:
        locked_out = {"recomputed": 0, "stamped": 0, "added": 0, "locked": 1, "remaining": 3, "indexed": 10}
        with mock.patch.object(ArchitectOSService, "rebuild_memory_dedup_index", autospec=True, return_value=locked_out):
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    result = self._reprocess(dry_run=dry_run)
                    self.assertEqual((result["status"], result["processed"], result["dedup_index"]["remaining"]), ("stopped", 0, 3))
        self.assertEqual(len(queued_atoms(self.service, "project_p")) + len(queued_atoms(self.service, "project_q")), len(KEYS))
        self.assertEqual(backup_files(self.root), [])
        self.assertEqual(self._reprocess(dry_run=False)["status"], "applied", "no lease was left behind")

    def test_a_dedup_backfill_cut_short_by_a_lock_stops_the_run_before_any_row(self) -> None:
        # No row is outdated, so ``remaining`` stays 0; the batch adding rows for unindexed nodes hits the lock.
        backfill_locked = {"added": 0, "locked": 1, "remaining": 1, "cursor": 0}
        with mock.patch.object(SQLiteMemoryRepository, "index_missing_dedup_rows", autospec=True, return_value=backfill_locked):
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    result = self._reprocess(dry_run=dry_run)
                    index = result["dedup_index"]
                    self.assertEqual((result["status"], result["processed"], index["remaining"], index["locked"]), ("stopped", 0, 0, 1))
        self.assertEqual(len(queued_atoms(self.service, "project_p")) + len(queued_atoms(self.service, "project_q")), len(KEYS))
        self.assertEqual(backup_files(self.root), [])
        self.assertEqual(self._reprocess(dry_run=False)["status"], "applied", "no lease was left behind")

    def test_rows_that_are_not_open_capture_atoms_are_left_exactly_as_they_were(self) -> None:
        self.assertEqual(
            sorted(row["status"] for row in self.queue.untouched.values()), ["candidate"] * 3 + ["promoted", "rejected"],
            "setup: three open cards of other templates and two atoms a person decided",
        )
        result = self._reprocess(dry_run=False)
        self.assertFalse({item["candidate_id"] for item in result["items"]} & set(self.queue.untouched), "not even looked at")
        for card_id, row in self.queue.untouched.items():
            with self.subTest(card=card_id):
                self.assertEqual(self.service.repository.get_memory_candidate(card_id), row)

    def test_a_second_apply_changes_nothing_and_reports_zero_processed(self) -> None:
        self._reprocess(dry_run=False)
        after_first = world(self.service)
        again = self._reprocess(dry_run=False)
        self.assertEqual((again["status"], again["processed"], again["items"]), ("applied", 0, []))
        self.assertEqual(self._reprocess()["processed"], 0, "nothing is left to plan")
        self.assertEqual(world(self.service), after_first)

    def test_a_project_never_changes_a_node_another_project_owns(self) -> None:
        shared_before = node_view(self.service, self.queue.shared_id)
        applied = self._reprocess(dry_run=False)
        self.assertEqual(node_view(self.service, self.queue.shared_id), shared_before, "the global fact of project_p is untouched")
        by_key = dict(zip(KEYS, applied["items"], strict=True))
        self.assertEqual((by_key["held"]["outcome"], by_key["held"]["target_id"]), ("held", self.queue.shared_id), "project_q's exact restatement is held")
        self.assertEqual((by_key["beside"]["outcome"], by_key["beside"]["target_id"]), ("beside", self.queue.shared_id))
        own = [node for node in live_atoms(self.service) if node.author_project_id == "project_q"]
        self.assertEqual(len(own), 1, "project_q's changed value is a fact of its own")
        self.assertEqual(own[0].metadata.get("possible_duplicate_of"), self.queue.shared_id)
        self.assertFalse([edge for edge in supersedes_edges(self.service) if self.queue.shared_id in edge])
        # project_p's own value chain was replaced although the old queue did not keep who captured it.
        self.assertEqual(by_key["v2"]["outcome"], "replaced")

    def test_a_queue_built_by_real_review_turns_is_reprocessed(self) -> None:
        service = ArchitectOSService(Path(self._tmp.name) / "turns")
        service.update_settings({"memory_capture": {"mode": "review"}})
        project = new_project()
        for text in (DECISION, CONSTRAINT):
            service.capture_memory_turn(text, project_id=project)
        queued = queued_atoms(service, project)
        self.assertGreaterEqual(len(queued), 2, "setup: the turns queued their atoms the old way")
        self.assertEqual(live_atoms(service, project), [])
        service.update_settings({"memory_capture": {"mode": "auto"}})
        result = self._reprocess(service, dry_run=False)
        self.assertEqual({item["outcome"] for item in result["items"]}, {"written"})
        self.assertEqual(queued_atoms(service, project), [])
        self.assertEqual(len(live_atoms(service, project)), len(queued))

    def _accepted_head_and_queued_value(self, name: str) -> tuple[ArchitectOSService, dict[str, Any], dict[str, Any]]:
        """X «5000» accepted in review on 01.11, then Q «9000» queued on 01.11 after it; the mode is switched to auto."""
        service = ArchitectOSService(Path(self._tmp.name) / name)
        service.update_settings({"memory_capture": {"mode": "review"}})
        with mock.patch.object(service.ingestion_engine, "_find_duplicate", return_value=None):
            accepted = enqueue_atoms(service, [RATE_5000], project="project_p", template="mcp_turn_atom", chat="chat-x", caller=None)[0]
            service.promote_memory_candidate(accepted["id"], caller_project_id="project_p")
            queued = enqueue_atoms(service, [RATE_9000], project="project_p", template="mcp_turn_atom", chat="chat-q", caller=None)[0]
        stamp_created(service, accepted["id"], 1)
        stamp_created(service, queued["id"], 5)
        service.update_settings({"memory_capture": {"mode": "auto"}})
        return service, accepted, queued

    def _repeat_head(self, service: ArchitectOSService, chat: str) -> dict[str, Any]:
        """A live auto turn says «5000» again; its row is closed, nothing is written."""
        saved = enqueue_atoms(service, [RATE_5000], project="project_p", template="mcp_turn_atom", chat=chat)[0]
        self.assertEqual(saved["status"], "rejected", "setup: the repeat is closed, not written")
        return saved

    def _assert_queued_value_is_stale(self, service: ArchitectOSService, accepted: dict[str, Any], queued: dict[str, Any]) -> None:
        head = service.repository.get_memory_candidate(accepted["id"])
        assert head is not None
        result = self._reprocess(service, dry_run=False)
        self.assertEqual(plan_view(result), [(queued["id"], "stale", head["promoted_node_id"])], "the value repeated later stays the head")
        self.assertEqual([node.text.rsplit("\n", 1)[-1] for node in live_atoms(service, "project_p")], [RATE_5000])
        self.assertEqual(supersedes_edges(service), [])

    def test_a_queued_value_never_replaces_a_head_the_user_repeated_after_it_was_queued(self) -> None:
        service, accepted, queued = self._accepted_head_and_queued_value("repeat")
        repeat = self._repeat_head(service, "chat-26")
        self.assertEqual(capture_state(repeat).get("outcome"), "duplicate", "setup: the repeat of 26.11 is a duplicate of X")
        self._assert_queued_value_is_stale(service, accepted, queued)

    def test_queued_rows_whose_evidence_kept_a_secret_keep_none_once_the_pass_decided_them(self) -> None:
        # Rows queued before the evidence was redacted hold the raw statement there.
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD"
        service, _accepted, stale = self._accepted_head_and_queued_value("evidence")
        self._repeat_head(service, "chat-26")
        fact = f"The nightly export job uploads with the key {secret}"
        service.update_settings({"memory_capture": {"mode": "review"}})
        with mock.patch.object(service.ingestion_engine, "_find_duplicate", return_value=None):
            rows = [stale] + [
                enqueue_atoms(service, [text], project="project_p", template="mcp_turn_atom", chat=chat, caller=None)[0]
                for text, chat in ((fact, "chat-e1"), (f"{fact}.", "chat-e2"))
            ]
        service.update_settings({"memory_capture": {"mode": "auto"}})
        for minute, row in enumerate(rows, start=5):
            stored = service.repository.get_memory_candidate(row["id"]) or {}
            service.repository.update_memory_candidate({**stored, "created_at": f"2026-11-01T10:{minute:02d}:00Z", "metadata": {**stored["metadata"], "evidence": fact}})
        result = self._reprocess(service, dry_run=False)
        self.assertEqual([item["outcome"] for item in result["items"]], ["stale", "written", "duplicate"])
        for row in rows:
            with self.subTest(outcome=capture_state(service.repository.get_memory_candidate(row["id"]) or {}).get("outcome")):
                self.assertNotIn(secret[:10], json.dumps(service.repository.get_memory_candidate(row["id"])), "the decided row keeps no raw evidence")
        node = service.repository.get_node(result["items"][1]["node_id"])
        assert node is not None
        self.assertNotIn(secret[:10], json.dumps(node.metadata))

    def test_a_revived_node_id_does_not_inherit_the_confirmations_of_the_node_it_replaced(self) -> None:
        # The label id is the first 72 characters: «…after 30 minutes» revives the archived «…after 20 minutes» node's id in place.
        retries = "The nightly reconciliation job of the billing ledger service in the eu-west production region retries a failed batch after {} minutes"
        service = ArchitectOSService(Path(self._tmp.name) / "revived")
        first = enqueue_atoms(service, [retries.format(20)], project="project_p", template="mcp_turn_atom", chat="chat-0")[0]
        repeat = enqueue_atoms(service, [retries.format(20)], project="project_p", template="mcp_turn_atom", chat="chat-r")[0]
        stamp_created(service, first["id"], 0)
        decided = service.repository.get_memory_candidate(repeat["id"]) or {}
        self.assertEqual(capture_state(decided).get("outcome"), "duplicate", "setup: «20» repeated at 11:00")
        service.repository.update_memory_candidate({**decided, "created_at": "2026-11-01T11:00:00Z", "rejected_at": "2026-11-01T11:00:00Z"})
        old_id = str((service.repository.get_memory_candidate(first["id"]) or {}).get("promoted_node_id"))
        service.undo_auto_capture({"candidate_id": first["id"]})
        service.update_settings({"memory_capture": {"mode": "review"}})
        queued = []
        with mock.patch.object(service.ingestion_engine, "_find_duplicate", return_value=None):
            for value, chat in ((30, "chat-q30"), (40, "chat-q40")):
                queued.append(enqueue_atoms(service, [retries.format(value)], project="project_p", template="mcp_turn_atom", chat=chat, caller=None)[0])
        service.update_settings({"memory_capture": {"mode": "auto"}})
        for row, minute in zip(queued, (5, 6), strict=True):
            stamp_created(service, row["id"], minute)
        result = self._reprocess(service, dry_run=False)
        self.assertEqual([(item["outcome"], item.get("node_id") or item.get("target_id")) for item in result["items"]][0], ("written", old_id), "setup: «30» revives the id")
        self.assertEqual(result["items"][1]["outcome"], "replaced", "the repeat of 11:00 confirmed the archived «20», not «30»")
        self.assertEqual([node.text.rsplit("\n", 1)[-1] for node in live_atoms(service, "project_p")], [retries.format(40)])

    def test_a_node_id_written_anew_after_deletion_or_merge_does_not_inherit_an_explicit_add_on_the_earlier_node(self) -> None:
        retries = "The nightly reconciliation job of the billing ledger service in the eu-west production region retries a failed batch after {} minutes"
        for status in ("deleted", "merged"):
            with self.subTest(status=status):
                service = ArchitectOSService(Path(self._tmp.name) / f"gone-{status}")
                first = enqueue_atoms(service, [retries.format(20)], project="project_p", template="mcp_turn_atom", chat="chat-0")[0]
                stamp_created(service, first["id"], 0)
                node = service.repository.get_node(str((service.repository.get_memory_candidate(first["id"]) or {}).get("promoted_node_id")))
                assert node is not None
                restated = service.add_memory(
                    {"label": node.label, "text": node.text, "type": node.type, "scope": node.scope, "project_id": "project_p"}, caller_project_id="project_p",
                )
                self.assertEqual((restated.get("id"), restated.get("dedup_merged")), (node.id, True), "setup: memory_add folded «20» into the node")
                with service.repository._connect() as conn:  # noqa: SLF001 - the add happened at 11:00
                    conn.execute("UPDATE memory_node_events SET timestamp = ? WHERE node_id = ? AND event_type = 'dedup'", ("2026-11-01T11:00:00Z", node.id))
                gone = service.repository.get_node(node.id)
                assert gone is not None
                gone.status = status
                service.repository.upsert_node(gone)
                service.update_settings({"memory_capture": {"mode": "review"}})
                queued = []
                with mock.patch.object(service.ingestion_engine, "_find_duplicate", return_value=None):
                    for value, chat in ((30, "chat-q30"), (40, "chat-q40")):
                        queued.append(enqueue_atoms(service, [retries.format(value)], project="project_p", template="mcp_turn_atom", chat=chat, caller=None)[0])
                service.update_settings({"memory_capture": {"mode": "auto"}})
                for row, minute in zip(queued, (5, 6), strict=True):
                    stamp_created(service, row["id"], minute)
                result = self._reprocess(service, dry_run=False)
                self.assertEqual((result["items"][0]["outcome"], result["items"][0].get("node_id")), ("written", node.id), "setup: «30» writes the id anew")
                self.assertEqual(result["items"][1]["outcome"], "replaced", "the add of 11:00 restated the earlier node, not «30»")

    def test_a_card_accepted_late_confirms_the_head_when_it_was_said_not_when_it_was_accepted(self) -> None:
        # R1 and R2 «5000», then Q «9000» queued in review; R1 and R2 are accepted after Q, R2 folding into R1's node.
        service = ArchitectOSService(Path(self._tmp.name) / "late-accept")
        service.update_settings({"memory_capture": {"mode": "review"}})
        with mock.patch.object(service.ingestion_engine, "_find_duplicate", return_value=None):
            rows = [
                enqueue_atoms(service, [text], project="project_p", template="mcp_turn_atom", chat=chat, caller=None)[0]
                for text, chat in ((RATE_5000, "chat-r1"), (f"{RATE_5000}.", "chat-r2"), (RATE_9000, "chat-q"))
            ]
        for minute, row in enumerate(rows, start=1):
            stamp_created(service, row["id"], minute)
        first, second, queued = rows
        service.promote_memory_candidate(first["id"], caller_project_id="project_p")
        service.promote_memory_candidate(second["id"], caller_project_id="project_p")
        accepted = [service.repository.get_memory_candidate(row["id"]) or {} for row in (first, second)]
        self.assertEqual(accepted[1].get("promoted_node_id"), accepted[0].get("promoted_node_id"), "setup: R2 folded into R1's node")
        service.update_settings({"memory_capture": {"mode": "auto"}})
        result = self._reprocess(service, dry_run=False)
        self.assertEqual(plan_view(result), [(queued["id"], "replaced", accepted[0]["promoted_node_id"])], "Q was said after both: it replaces the head")

    # -- order, batches, limit -------------------------------------------------------------------------------
    def test_rows_are_decided_in_created_at_then_id_order_batch_by_batch_without_skipping_any(self) -> None:
        service = ArchitectOSService(Path(self._tmp.name) / "order")
        service.update_settings({"memory_capture": {"mode": "review"}})
        facts = [(RATE_5000, "project_p"), (REDIS, "project_q"), (BILL_20, "project_p"), (CACHE_20, "project_r"), (FOLD_A[0], "project_q"),
                 (FOLD_B[0], "project_r"), (FOLD_C[0], "project_p")]
        ids = []
        for number, (text, project) in enumerate(facts):
            saved = enqueue_atoms(service, [text], project=project, template="mcp_turn_atom", chat=f"chat-{number}", caller=None)
            ids.append(saved[0]["id"])
        for number, candidate_id in enumerate(ids):
            stamp_created(service, candidate_id, 5 if number % 2 == 0 else 6 + number)  # four rows share one second: the id breaks the tie
        service.update_settings({"memory_capture": {"mode": "auto"}})
        rows = [service.repository.get_memory_candidate(candidate_id) for candidate_id in ids]
        want = [row["id"] for row in sorted(rows, key=lambda row: (row["created_at"], row["id"]))]
        order, patched = decisions_of(service)
        with patched:
            result = self._reprocess(service, dry_run=False, batch=3)
        self.assertEqual(order, want)
        self.assertEqual([item["candidate_id"] for item in result["items"]], want)
        self.assertEqual({row["status"] for row in (service.repository.get_memory_candidate(i) for i in ids)}, {"promoted"}, "no row is skipped as the queue shrinks")

    def test_limit_stops_after_that_many_rows_and_the_rest_is_still_open(self) -> None:
        full = self._reprocess()
        limited_plan = self._reprocess(limit=3)
        self.assertEqual(plan_view(limited_plan), plan_view(full)[:3])
        applied = self._reprocess(dry_run=False, limit=3)
        self.assertEqual((applied["status"], applied["processed"]), ("applied", 3))
        self.assertEqual(plan_view(applied), plan_view(full)[:3])
        self.assertEqual(len(queued_atoms(self.service, "project_p")) + len(queued_atoms(self.service, "project_q")), len(KEYS) - 3)
        rest = self._reprocess(dry_run=False)
        self.assertEqual(plan_view(rest), plan_view(full)[3:])

    # -- mode guard ------------------------------------------------------------------------------------------
    def test_a_mode_other_than_auto_processes_nothing(self) -> None:
        for mode in ("review", "off"):
            for dry_run in (True, False):
                with self.subTest(mode=mode, dry_run=dry_run):
                    self.service.update_settings({"memory_capture": {"mode": mode}})
                    before = db_dump(self.service)
                    result = self._reprocess(dry_run=dry_run)
                    self.assertEqual((result["status"], result["processed"]), ("mode_not_auto", 0))
                    self.assertEqual(db_dump(self.service), before)
                    self.assertEqual(backup_files(self.root), [])

    def test_switching_to_review_in_the_middle_stops_the_run_and_a_resume_ends_as_an_uninterrupted_run(self) -> None:
        twin = self._twin()
        self._reprocess(twin, dry_run=False)

        def to_review(done: int) -> None:
            if done == 2:
                self.service.update_settings({"memory_capture": {"mode": "review"}})

        order, patched = decisions_of(self.service, after=to_review)
        with patched:
            stopped = self._reprocess(dry_run=False, batch=2)
        self.assertEqual((stopped["status"], stopped["processed"]), ("stopped", 2), "the mode is checked before every batch")
        self.assertEqual(len(order), 2)
        left = len(queued_atoms(self.service, "project_p")) + len(queued_atoms(self.service, "project_q"))
        self.assertEqual(left, len(KEYS) - 2, "no row of the next batch was touched")
        self.service.update_settings({"memory_capture": {"mode": "auto"}})
        resumed = self._reprocess(dry_run=False, batch=2)
        self.assertEqual((resumed["status"], resumed["processed"]), ("applied", len(KEYS) - 2))
        self.assertEqual(end_state(self.service), end_state(twin))

    # -- concurrency -----------------------------------------------------------------------------------------
    def test_a_second_apply_while_one_runs_is_refused_as_busy_and_the_lease_is_released_after(self) -> None:
        other = ArchitectOSService(self.root)  # another process on the same database
        seen: list[dict[str, Any]] = []

        def second_run(done: int) -> None:
            if done == 1:
                seen.append(self._reprocess(other, dry_run=False))

        order, patched = decisions_of(self.service, after=second_run)
        with patched:
            first = self._reprocess(dry_run=False)
        self.assertEqual((seen[0]["status"], seen[0]["processed"]), ("busy", 0))
        self.assertEqual((first["status"], first["processed"]), ("applied", len(KEYS)), "the first run is not disturbed")
        self.assertEqual(len(order), len(KEYS))
        self.assertEqual(self._reprocess(other, dry_run=False)["status"], "applied", "the lease is gone once the run has ended")

    def test_a_run_whose_lease_expired_during_a_row_stops_before_the_next_row_of_its_batch(self) -> None:
        other = ArchitectOSService(self.root)

        def lease_taken_over(done: int) -> None:
            if done == 2:
                owner = other.repository.all_settings()["capture_reprocess_lock"]["owner"]
                # The row ran past the lease: it expired and another run took it.
                self.assertTrue(other.repository.renew_setting_lease("capture_reprocess_lock", owner, -1))
                self.assertTrue(other.repository.acquire_setting_lease("capture_reprocess_lock", "next-run", 600))

        order, patched = decisions_of(self.service, after=lease_taken_over)
        with patched:
            result = self._reprocess(dry_run=False, batch=100)
        self.assertEqual((result["status"], result["processed"]), ("stopped", 2), "the lease is renewed before every row, not once per batch")
        self.assertEqual(len(order), 2)
        left = len(queued_atoms(self.service, "project_p")) + len(queued_atoms(self.service, "project_q"))
        self.assertEqual(left, len(KEYS) - 2)
        self.assertTrue(other.repository.renew_setting_lease("capture_reprocess_lock", "next-run", 600), "the other run keeps its lease")

    def test_the_pass_refreshes_duplicate_flags_once_per_project_after_its_rows_not_after_every_write(self) -> None:
        real = MemoryIngestionEngine.refresh_candidate_duplicate_flags
        projects: list[str] = []

        def counted(engine: MemoryIngestionEngine, project_id: str) -> int:
            projects.append(project_id)
            return real(engine, project_id)

        with mock.patch.object(MemoryIngestionEngine, "refresh_candidate_duplicate_flags", autospec=True, side_effect=counted):
            self._reprocess()
            self.assertEqual(projects, [], "a dry run refreshes nothing: its copy of the database is thrown away")
            applied = self._reprocess(dry_run=False)
        self.assertEqual(applied["processed"], len(KEYS))
        self.assertEqual(sorted(projects), ["project_p", "project_q"], "one refresh per project the pass decided rows of")

    def test_a_lease_left_by_a_run_that_died_is_taken_over_once_it_has_expired(self) -> None:
        other = ArchitectOSService(self.root)
        self.assertTrue(other.repository.acquire_setting_lease("capture_reprocess_lock", "live-run", 600), "setup: a run that is alive")
        self.assertEqual(self._reprocess(dry_run=False)["status"], "busy")
        self.assertEqual(len(queued_atoms(self.service, "project_p")) + len(queued_atoms(self.service, "project_q")), len(KEYS), "nothing decided")
        other.repository.release_setting_lease("capture_reprocess_lock", "live-run")
        self.assertTrue(other.repository.acquire_setting_lease("capture_reprocess_lock", "dead-run", -1), "setup: a run that died, its lease expired")
        self.assertEqual(self._reprocess(dry_run=False)["status"], "applied")
        self.assertFalse(other.repository.renew_setting_lease("capture_reprocess_lock", "dead-run", 600), "the dead run's lease was released with the new one")

    def test_a_live_capture_turn_during_the_pass_leaves_each_fact_written_once(self) -> None:
        other = ArchitectOSService(self.root)  # the MCP process taking a turn while the pass runs

        def live_turns(done: int) -> None:
            if done == 1:
                enqueue_atoms(other, [RATE_5000], project="project_p", template="mcp_turn_atom", chat="live-1")  # the row just decided
                enqueue_atoms(other, [REDIS], project="project_p", template="mcp_turn_atom", chat="live-2")  # a row still waiting

        order, patched = decisions_of(self.service, after=live_turns)
        with patched:
            self._reprocess(dry_run=False)
        texts = [node.text.rsplit("\n", 1)[-1] for node in live_atoms(self.service, "project_p")]
        rate = [text for text in texts if text in {RATE_5000, RATE_7000, RATE_9000}]
        # The live turn said «5000» after «7000» and «9000» were queued: that value was confirmed last and stays the head.
        self.assertEqual(rate, [RATE_5000], "the value chain still ends in one head")
        self.assertEqual(texts.count(REDIS), 1, "the fact a live turn wrote first is not written again by the queue")
        rows = self._rows()
        self.assertEqual([capture_state(rows[key]).get("outcome") for key in ("v2", "v3")], ["stale", "stale"])
        self.assertEqual(capture_state(rows["r1"]).get("outcome"), "duplicate", "the queued copy is closed as a duplicate of the live node")
        self.assertEqual(capture_state(rows["r2"]).get("outcome"), "conflict")
        live_rows = [row for row in stored_rows(self.service, "project_p") if row["source_ref"] in {"live-1", "live-2"}]
        self.assertEqual(sorted(row["status"] for row in live_rows), ["promoted", "rejected"], "the turn's repeat of a decided row is closed as a duplicate")
        self.assertEqual(queued_atoms(self.service, "project_p"), [])

    # -- failures --------------------------------------------------------------------------------------------
    def test_a_technical_failure_of_one_row_schedules_its_retry_and_the_run_goes_on(self) -> None:
        real_add_node = self.service.repository.add_node

        def flaky(*args: Any, **kwargs: Any) -> Any:
            text = kwargs["text"] if "text" in kwargs else args[3]
            if str(text).endswith(RATE_7000):
                raise locked()
            return real_add_node(*args, **kwargs)

        def runaway(done: int) -> None:
            self.assertLess(done, 60, "the pass keeps coming back to a row it has already left")

        order, patched = decisions_of(self.service, after=runaway)
        with patched, mock.patch.object(self.service.repository, "add_node", side_effect=flaky):
            result = self._reprocess(dry_run=False)
        self.assertEqual((result["status"], result["processed"]), ("applied", len(KEYS)))
        outcomes = dict(zip(KEYS, plan_view(result), strict=True))
        self.assertEqual(outcomes["v2"][1], "retry")
        self.assertEqual(result["totals"].get("retry"), 1)
        rows = self._rows()
        state = capture_state(rows["v2"])
        self.assertEqual((rows["v2"]["status"], state.get("state"), state.get("attempts")), ("candidate", "retry", 1))
        self.assertEqual(queued_atoms(self.service, "project_p"), [], "a row waiting for its retry is no Review card")
        # The rows after it were decided as the live path would: v3 finds v1's node as the head.
        self.assertEqual((outcomes["v3"][1], outcomes["v3"][2]), ("replaced", rows["v1"]["promoted_node_id"]))
        for key in KEYS:
            if key not in {"v2", "v3"}:
                self.assertEqual(rows[key]["status"] != "candidate", True, key)
        self.assertEqual(len(order), len(KEYS), "every row was decided once, the failed one included")
        before = self._rows()["v2"]
        again = self._reprocess(dry_run=False)
        self.assertEqual(again["processed"], 0, "a row in the retry state belongs to the retry loop, not to the pass")
        self.assertEqual(self._rows()["v2"], before)

    def test_a_pass_that_dies_midway_continues_from_the_rest_and_ends_as_an_uninterrupted_run(self) -> None:
        twin = self._twin()
        self._reprocess(twin, dry_run=False)

        def die(done: int) -> None:
            if done == 6:
                raise KeyboardInterrupt  # not an Exception: no handler of the pass may swallow it

        order, patched = decisions_of(self.service, after=die)
        with patched, self.assertRaises(KeyboardInterrupt):
            self._reprocess(dry_run=False, batch=4)
        self.assertEqual(len(order), 6)
        resumed = self._reprocess(dry_run=False, batch=4)
        self.assertEqual((resumed["status"], resumed["processed"]), ("applied", len(KEYS) - 6), "the lease died with the run; the rest is what is left")
        self.assertEqual(end_state(self.service), end_state(twin))

    # -- entry points ----------------------------------------------------------------------------------------
    def test_the_http_route_defaults_to_a_dry_run_and_applies_on_request(self) -> None:
        self.assertTrue(
            any(method == "POST" and pattern.match("/api/memory/capture/reprocess") and handler is getattr(ArchitectOSHandler, "_post_memory_capture_reprocess", None)
                for method, pattern, handler in ROUTES),
            "missing seam: POST /api/memory/capture/reprocess -> ArchitectOSHandler._post_memory_capture_reprocess",
        )
        before = db_dump(self.service)
        body, status = call_handler(self.service, "_post_memory_capture_reprocess", {})
        self.assertEqual((status, body["status"], body["dry_run"], body["processed"]), (HTTPStatus.OK, "dry_run", True, len(KEYS)))
        self.assertEqual(db_dump(self.service), before)
        body, status = call_handler(self.service, "_post_memory_capture_reprocess", {"dry_run": True})
        self.assertEqual((status, body["dry_run"]), (HTTPStatus.OK, True))
        body, status = call_handler(self.service, "_post_memory_capture_reprocess", {"dry_run": False})
        self.assertEqual((status, body["status"], body["processed"]), (HTTPStatus.OK, "applied", len(KEYS)))
        self.assertEqual(queued_atoms(self.service, "project_p"), [])

    def test_the_http_route_answers_409_when_the_mode_is_not_auto_or_a_run_is_in_progress(self) -> None:
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        body, status = call_handler(self.service, "_post_memory_capture_reprocess", {"dry_run": False})
        self.assertEqual((status, body.get("status")), (HTTPStatus.CONFLICT, "mode_not_auto"))
        self.service.update_settings({"memory_capture": {"mode": "auto"}})
        other = ArchitectOSService(self.root)
        seen: list[tuple[dict[str, Any], HTTPStatus]] = []

        def second_run(done: int) -> None:
            if done == 1:
                seen.append(call_handler(other, "_post_memory_capture_reprocess", {"dry_run": False}))

        order, patched = decisions_of(self.service, after=second_run)
        with patched:
            self._reprocess(dry_run=False)
        self.assertEqual((seen[0][1], seen[0][0].get("status")), (HTTPStatus.CONFLICT, "busy"))

    def _cli(self, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"ARCHITECTOS_ROOT": str(self.root)}), redirect_stdout(out), redirect_stderr(err):
            code = cli_main(["capture-reprocess", *argv])
        return code, out.getvalue()

    def test_the_cli_subcommand_is_a_dry_run_unless_apply_is_given(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            cli_main(["help"])
        self.assertIn("capture-reprocess", out.getvalue())
        before = db_dump(self.service)
        code, text = self._cli()
        self.assertEqual(code, 0)
        plan = json.loads(text)
        self.assertEqual((plan["status"], plan["dry_run"], plan["processed"]), ("dry_run", True, len(KEYS)))
        self.assertEqual(db_dump(self.service), before, "no --apply, no write")
        code, text = self._cli("--apply")
        self.assertEqual(code, 0)
        applied = json.loads(text)
        self.assertEqual((applied["status"], applied["dry_run"], applied["processed"]), ("applied", False, len(KEYS)))
        self.assertEqual(queued_atoms(self.service, "project_p"), [])
        self.assertEqual(len(backup_files(self.root)), 1)

    def test_the_cli_rejects_an_unknown_flag_and_refuses_outside_auto_mode(self) -> None:
        self.assertEqual(self._cli()[0], 0, "the subcommand exists")
        with self.assertRaises(SystemExit) as raised:
            self._cli("--no-such-flag")
        self.assertEqual(raised.exception.code, 2)
        self.service.update_settings({"memory_capture": {"mode": "review"}})
        before = db_dump(self.service)
        code, text = self._cli("--apply")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)["status"], "mode_not_auto")
        self.assertEqual(db_dump(self.service), before)

    def test_the_cli_and_the_http_route_report_a_stopped_run_as_not_done(self) -> None:
        real = ArchitectOSService._auto_capture_outcome  # noqa: SLF001

        def to_review_after_one_row(service: ArchitectOSService, *args: Any, **kwargs: Any) -> Any:
            try:
                return real(service, *args, **kwargs)
            finally:
                service.update_settings({"memory_capture": {"mode": "review"}})

        # On the class: the CLI builds a service of its own.
        with mock.patch.object(ArchitectOSService, "_auto_capture_outcome", autospec=True, side_effect=to_review_after_one_row):
            code, text = self._cli("--apply")
            self.assertEqual((code, json.loads(text)["status"], json.loads(text)["processed"]), (1, "stopped", 1))
            self.service.update_settings({"memory_capture": {"mode": "auto"}})
            body, status = call_handler(self.service, "_post_memory_capture_reprocess", {"dry_run": False})
        self.assertEqual((status, body["status"], body["processed"]), (HTTPStatus.CONFLICT, "stopped", 1))

    def test_a_locked_database_in_the_pass_s_own_steps_stops_the_run_with_its_json_and_frees_the_lease(self) -> None:
        repository_class = type(self.service.repository)
        real_renew = repository_class.renew_setting_lease
        renewals: list[int] = []

        def renew_then_locked(repository: Any, *args: Any, **kwargs: Any) -> bool:
            renewals.append(1)
            if len(renewals) == 3:
                raise locked()
            return real_renew(repository, *args, **kwargs)

        # On the class: the CLI builds a service of its own.
        with mock.patch.object(repository_class, "renew_setting_lease", autospec=True, side_effect=renew_then_locked):
            code, text = self._cli("--apply")
        result = json.loads(text)
        self.assertEqual((code, result["status"], result["processed"]), (1, "stopped", 2), "the lease renewal before the third row hit the lock")
        self.assertIn("database is locked", result["error"])
        self.assertTrue(self.service.repository.acquire_setting_lease("capture_reprocess_lock", "next-run", 600), "the lease was released")
        self.service.repository.release_setting_lease("capture_reprocess_lock", "next-run")

        real_item = ArchitectOSService._reprocessed_item  # noqa: SLF001
        reads: list[int] = []

        def item_then_locked(service: ArchitectOSService, candidate_id: str) -> dict[str, Any]:
            reads.append(1)
            if len(reads) == 2:
                raise locked()
            return real_item(service, candidate_id)

        with mock.patch.object(ArchitectOSService, "_reprocessed_item", autospec=True, side_effect=item_then_locked):
            result = self._reprocess(dry_run=False)
        self.assertEqual((result["status"], result["processed"]), ("stopped", 1))

        with mock.patch.object(repository_class, "release_setting_lease", autospec=True, side_effect=locked()):
            result = self._reprocess(dry_run=False)
        self.assertEqual(result["status"], "applied", "a lease that cannot be released expires by itself; the run is done")

    # -- logging ---------------------------------------------------------------------------------------------
    def test_the_pass_logs_start_batches_and_result_without_the_text_of_a_fact(self) -> None:
        with self.assertLogs(level="DEBUG") as logs:
            self._reprocess(dry_run=True)
            self._reprocess(dry_run=False, batch=4)
        records = [record for record in logs.records if record.name.startswith("architectos")]
        info = [record.getMessage() for record in records if record.levelno == logging.INFO and "reprocess" in record.getMessage().lower()]
        starts = [message for message in info if "dry_run=" in message]
        self.assertEqual(len(starts), 2, "one INFO start per run")
        self.assertTrue(any("dry_run=True" in message and f"candidates={len(KEYS)}" in message for message in starts))
        self.assertTrue(any("dry_run=False" in message and f"candidates={len(KEYS)}" in message for message in starts))
        results = [message for message in info if "processed=" in message and "duration" in message]
        self.assertEqual(len(results), 2, "one INFO result with the totals and the duration per run")
        self.assertTrue(any(f"processed={len(KEYS)}" in message for message in results))
        batches = [record for record in records if record.levelno == logging.DEBUG and "batch" in record.getMessage().lower() and "reprocess" in record.getMessage().lower()]
        self.assertGreaterEqual(len(batches), math.ceil(len(KEYS) / 4), "a DEBUG line per batch of the apply")
        for record in records:
            if record.levelno >= logging.INFO:
                for fragment in FACT_FRAGMENTS:
                    self.assertNotIn(fragment, record.getMessage(), f"{record.name}: the text of a fact is not logged at {record.levelname}")


class NearestRankTests(unittest.TestCase):
    def test_nearest_rank_picks_an_observed_value(self) -> None:
        self.assertEqual(nearest_rank([], 0.5), 0.0)
        self.assertEqual(nearest_rank([1.0, 2.0], 0.5), 1.0)
        self.assertEqual(nearest_rank([1.0, 2.0, 3.0, 4.0], 0.5), 2.0)
        self.assertEqual(nearest_rank([1.0, 2.0, 3.0, 4.0], 0.95), 4.0)
        self.assertEqual(nearest_rank([float(value) for value in range(1, 21)], 0.95), 19.0)

if __name__ == "__main__":
    unittest.main()
