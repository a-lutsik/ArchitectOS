"""prepare_candidates dedup: indexed lookup matches the old linear scan and scales."""
from __future__ import annotations

import copy
import random
import subprocess
import time
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from backend.architectos.memory_ingestion import FINGERPRINT_VERSION, MemoryIngestionEngine, _ReferenceIndex
from backend.architectos.models import MemoryNode
from backend.architectos.storage_candidates import CandidateStatusChanged

PROJECT = "architectos"
ENGINE_SOURCE = "backend/architectos/memory_ingestion.py"


def _baseline_engine_type() -> type[MemoryIngestionEngine] | None:
    """MemoryIngestionEngine as committed before the reference index, or None without git.

    HEAD is the baseline until the index is committed; after that, the parent of
    the commit that introduced it, found on the first-parent history: for a merged
    branch that is the merge, so the baseline stays the mainline engine HEAD was
    before the merge was committed, not the older one the branch started from.
    """
    root = Path(__file__).resolve().parents[1]

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True, timeout=30).stdout

    try:
        source = git("show", f"HEAD:{ENGINE_SOURCE}")
        if "class _ReferenceIndex" in source:
            introduced = git("log", "--first-parent", "-m", "--format=%H", "-S", "class _ReferenceIndex", "--", ENGINE_SOURCE).split()
            if not introduced:
                return None
            source = git("show", f"{introduced[-1]}^:{ENGINE_SOURCE}")
    except (OSError, subprocess.SubprocessError):
        return None
    module = types.ModuleType("backend.architectos._memory_ingestion_baseline")
    module.__package__ = "backend.architectos"
    exec(compile(source, f"baseline:{ENGINE_SOURCE}", "exec"), module.__dict__)
    # The version stamp is not dedup behaviour. The synthetic texts carry no
    # template wording, so fingerprints and tokens must still match exactly.
    module.FINGERPRINT_VERSION = FINGERPRINT_VERSION
    return module.MemoryIngestionEngine


class _FakeRepository:
    """The slice of SQLiteMemoryRepository the dedup engine reads and writes."""

    def __init__(self, nodes: list[MemoryNode], candidates: list[dict[str, Any]]) -> None:
        self.nodes = nodes
        self.candidates = candidates
        self.updates: list[dict[str, Any]] = []

    def list_nodes(self) -> list[MemoryNode]:
        return list(self.nodes)

    def list_memory_candidates(
        self, project_id: str, status: str | None = None, limit: int | None = None, *, hide_retry: bool = False,
    ) -> list[dict[str, Any]]:
        # As the repository: a row waiting for an auto-capture retry is left out of ``candidate`` lists and on ``hide_retry``.
        hide = status == "candidate" or hide_retry
        items = [
            copy.deepcopy(item) for item in self.candidates
            if item.get("project_id") == project_id and (status is None or item.get("status") == status)
            and not (hide and ((item.get("metadata") or {}).get("auto_capture") or {}).get("state") == "retry")
        ]
        return items if limit is None else items[:limit]

    def get_node(self, node_id: str) -> MemoryNode | None:
        return next((node for node in self.nodes if node.id == node_id), None)

    def get_memory_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        found = next((item for item in self.candidates if item.get("id") == candidate_id), None)
        return copy.deepcopy(found) if found else None

    def transition_memory_candidate(self, candidate: dict[str, Any], *, expected: str) -> dict[str, Any]:
        # As the repository: compare-and-swap on the stored status, CandidateStatusChanged when another path decided it.
        for position, stored in enumerate(self.candidates):
            if stored.get("id") == candidate["id"] and stored.get("status") == expected:
                self.candidates[position] = copy.deepcopy(candidate)
                self.updates.append(copy.deepcopy(candidate))
                return candidate
        raise CandidateStatusChanged(f"memory candidate {candidate['id']} is no longer {expected}")

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield


class _LinearScanEngine(MemoryIngestionEngine):
    """The pre-index dedup: every candidate scans every reference (and every pending pair)."""

    def _find_duplicate(self, candidate: dict[str, Any], index: Any, by_fingerprint: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        references: list[dict[str, Any]] = index.references
        metadata = dict(candidate.get("metadata") or {})
        candidate_tokens = set(metadata.get("tokens") or [])
        candidate_fp = str(metadata.get("fingerprint") or "")
        candidate_meeting_id = str(metadata.get("meeting_id") or "").strip()
        candidate_work_item_id = str(metadata.get("work_item_id") or "").strip()
        candidate_source = str(candidate.get("source_type") or metadata.get("source") or "")
        if by_fingerprint is not None and candidate_fp:
            exact = by_fingerprint.get(candidate_fp)
            if exact and not self._is_same_queue_item(candidate, exact):
                return self._duplicate_hit(exact, 1.0)
        best: dict[str, Any] | None = None
        threshold = 0.82 if candidate_source == "granola" and len(candidate_tokens) < 16 else 0.68
        for reference in references:
            if self._is_same_queue_item(candidate, reference):
                continue
            ref_meeting_id = str(reference.get("meeting_id") or "").strip()
            ref_work_item_id = str(reference.get("work_item_id") or "").strip()
            if candidate_meeting_id and ref_meeting_id and candidate_meeting_id != ref_meeting_id:
                continue
            if candidate_work_item_id and ref_work_item_id and candidate_work_item_id != ref_work_item_id:
                continue
            if candidate_work_item_id and ref_work_item_id and candidate_work_item_id == ref_work_item_id:
                return self._duplicate_hit(reference, 1.0, "same Azure Boards work item id")
            if by_fingerprint is None and reference.get("fingerprint") == candidate_fp:
                score = 1.0
            else:
                ref_tokens = reference.get("tokens")
                if not isinstance(ref_tokens, set):
                    ref_tokens = set(ref_tokens or ())
                score = self._similarity(candidate_tokens, ref_tokens)
            if score >= threshold and (not best or score > float(best["duplicate_score"])):
                best = self._duplicate_hit(reference, score)
        return best

    def _similar_pending_pairs(self, pending: list[dict[str, Any]], pending_index: Any) -> list[tuple[str, str]]:
        pending_refs: list[dict[str, Any]] = pending_index.references
        pairs: list[tuple[str, str]] = []
        for i, left in enumerate(pending):
            left_id = str(left.get("id") or "")
            if not left_id:
                continue
            left_meta = dict(left.get("metadata") or {})
            left_tokens = set(left_meta.get("tokens") or pending_refs[i].get("tokens") or [])
            for j in range(i + 1, len(pending)):
                right = pending[j]
                right_id = str(right.get("id") or "")
                if not right_id:
                    continue
                right_meta = dict(right.get("metadata") or {})
                right_tokens = set(right_meta.get("tokens") or pending_refs[j].get("tokens") or [])
                score = self._similarity(left_tokens, right_tokens)
                threshold = 0.82 if str(left.get("source_type") or "") == "granola" and len(left_tokens) < 16 else 0.68
                if score >= threshold:
                    pairs.append((left_id, right_id))
        return pairs


def _word(rng: random.Random, pool: int) -> str:
    # Cubed draw skews towards low indices, so a few words are very frequent.
    return f"w{int(pool * rng.random() ** 3):05d}"


def _synthetic_batch(seed: int, count: int, pool: int = 4000) -> tuple[list[MemoryNode], list[dict[str, Any]], list[dict[str, Any]]]:
    """Memory nodes, stored pending candidates and an incoming batch with heavy token overlap.

    Covers near-duplicate families (score ties), Granola stubs with meeting ids,
    work item ids (shared and conflicting), repeated ids and source refs (same
    queue item), fact atoms and candidates without any content tokens.
    """
    rng = random.Random(seed)
    history: list[list[str]] = []

    def fresh(size: int) -> list[str]:
        words = [_word(rng, pool) for _ in range(size)]
        words.append(f"u{rng.randrange(10 ** 9)}")
        return words

    def near(words: list[str]) -> list[str]:
        mutated = list(words)
        for _ in range(rng.randrange(3)):
            if len(mutated) > 2:
                mutated.pop(rng.randrange(len(mutated)))
        for _ in range(rng.randrange(3)):
            mutated.append(_word(rng, pool))
        return mutated

    def body(words: list[str]) -> tuple[str, str]:
        return words[0], " ".join(words[1:])

    nodes: list[MemoryNode] = []
    for index in range(300):
        words = fresh(rng.randrange(4, 60))
        history.append(words)
        meta: dict[str, Any] = {}
        roll = rng.random()
        if roll < 0.1:
            meta["meeting_id"] = f"m{rng.randrange(30)}"
        elif roll < 0.2:
            meta["work_item_id"] = str(rng.randrange(40))
        label, text = body(words)
        nodes.append(MemoryNode(
            id=f"node-{index}", type="Lesson", label=label, scope="project", text=text,
            project_id=PROJECT, metadata=meta,
        ))

    def candidate(index: int) -> dict[str, Any]:
        roll = rng.random()
        words = near(rng.choice(history)) if history and rng.random() < 0.45 else fresh(rng.randrange(1, 30))
        meta: dict[str, Any] = {}
        item: dict[str, Any] = {"type": "Lesson", "scope": "project", "project_id": PROJECT, "confidence": 0.7, "source_type": "notes"}
        if roll < 0.12:
            # Around the 16-token stub boundary, with partial overlap so both thresholds matter.
            words = words[: rng.randrange(1, 22)] + [_word(rng, pool) for _ in range(rng.randrange(4))]
            item["source_type"] = "granola"
            meta["meeting_id"] = f"m{rng.randrange(30)}"
        elif roll < 0.2:
            item["source_type"] = rng.choice(["azure-boards", "manual"])
            meta["work_item_id"] = f" {rng.randrange(40)} "
        elif roll < 0.25:
            words = ["ab", "cd"]
        elif roll < 0.3:
            meta["template"] = "mcp_turn_atom"
            meta["fact_key"] = " ".join(words)
            if rng.random() < 0.5:
                meta["fact_subject"] = f"subject {rng.randrange(20)}"
        elif roll < 0.38:
            item["id"] = f"cand-{rng.randrange(max(1, count // 8))}"
        elif roll < 0.44:
            item["source_type"] = "web"
            item["source_ref"] = f"https://example.test/{rng.randrange(50)}"
        history.append(words)
        item["label"], item["text"] = body(words)
        item["metadata"] = meta
        return item

    stored: list[dict[str, Any]] = []
    for index in range(200):
        item = candidate(index)
        item.setdefault("id", f"stored-{index}")
        item["status"] = rng.choice(["candidate", "candidate", "duplicate", "rejected"])
        stored.append(item)
    batch = [candidate(index) for index in range(count)]
    return nodes, stored, batch


def _dense_batch(seed: int) -> tuple[list[MemoryNode], list[dict[str, Any]], list[dict[str, Any]]]:
    """A small run over a 25-token vocabulary, so every rule meets every other.

    References smaller than the probe are common (the reference-side prefix
    matters), work item ids come with meeting ids that may conflict, and ids
    repeat across memory nodes, stored and incoming candidates (first reference
    with an id must win for fact-subject revisions).
    """
    rng = random.Random(seed)
    vocabulary = [f"tok{index}" for index in range(25)]
    shared_ids = [f"n{index}" for index in range(4)] + [f"c{index}" for index in range(4)]

    def words() -> list[str]:
        return [rng.choice(vocabulary) for _ in range(rng.randrange(1, 24))]

    def identity(meta: dict[str, Any]) -> None:
        if rng.random() < 0.5:
            meta["meeting_id"] = rng.choice(["m0", "m1", " m1 "])
        if rng.random() < 0.5:
            meta["work_item_id"] = rng.choice(["0", "1", " 1 "])

    nodes: list[MemoryNode] = []
    for index in range(rng.randrange(0, 20)):
        meta: dict[str, Any] = {}
        identity(meta)
        if rng.random() < 0.4:
            meta["fact_subject"] = f"s{rng.randrange(2)}"
            if rng.random() < 0.5:
                meta["fact_key"] = f"key{rng.randrange(3)}"
        text = words()
        nodes.append(MemoryNode(
            id=f"n{index}", type="Lesson", label=text[0], scope="project", text=" ".join(text),
            project_id=PROJECT, metadata=meta,
        ))

    def candidate() -> dict[str, Any]:
        meta: dict[str, Any] = {}
        item: dict[str, Any] = {
            "type": "Lesson", "scope": "project", "project_id": PROJECT, "confidence": 0.7,
            "source_type": rng.choice(["granola", "notes", "web"]),
        }
        identity(meta)
        if rng.random() < 0.3:
            meta["template"] = "mcp_turn_atom"
            meta["fact_subject"] = f"s{rng.randrange(2)}"
            if rng.random() < 0.5:
                meta["fact_key"] = f"key{rng.randrange(3)}"
        if rng.random() < 0.4:
            item["id"] = rng.choice(shared_ids)
        if rng.random() < 0.3:
            item["source_ref"] = f"ref{rng.randrange(3)}"
        text = words()
        item["label"], item["text"], item["metadata"] = text[0], " ".join(text), meta
        return item

    stored: list[dict[str, Any]] = []
    for index in range(rng.randrange(0, 12)):
        item = candidate()
        item.setdefault("id", f"st{index}")
        item["status"] = rng.choice(["candidate", "duplicate", "rejected", "promoted"])
        stored.append(item)
    batch = [candidate() for _ in range(rng.randrange(1, 40))]
    return nodes, stored, batch


def _as_pending(batch: list[dict[str, Any]], stored: list[dict[str, Any]], unnamed_every: int) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for index, item in enumerate(batch + stored):
        item = copy.deepcopy(item)
        item["id"] = f"pending-{index}" if index % unnamed_every else ""
        item["status"] = "candidate"
        pending.append(item)
    return pending


def _refresh_writes(engine_type: type[MemoryIngestionEngine], nodes: list[MemoryNode], pending: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    repository = _FakeRepository(copy.deepcopy(nodes), copy.deepcopy(pending))
    updated = engine_type(repository).refresh_candidate_duplicate_flags(PROJECT)  # type: ignore[arg-type]
    return updated, repository.updates


def _prepare(engine_type: type[MemoryIngestionEngine], data: tuple[list[MemoryNode], list[dict[str, Any]], list[dict[str, Any]]], limit: int) -> tuple[list[dict[str, Any]], int]:
    nodes, stored, batch = copy.deepcopy(data)
    engine = engine_type(_FakeRepository(nodes, stored))  # type: ignore[arg-type]
    prepared = engine.prepare_candidates(PROJECT, batch, limit)
    return prepared, engine.skipped_reviewed


class PrepareCandidatesEquivalenceTests(unittest.TestCase):
    def test_indexed_dedup_matches_linear_scan(self) -> None:
        for seed in (1, 7, 42):
            with self.subTest(seed=seed):
                data = _synthetic_batch(seed, 2500)
                expected, expected_skipped = _prepare(_LinearScanEngine, data, 0)
                actual, actual_skipped = _prepare(MemoryIngestionEngine, data, 0)
                duplicates = [item for item in expected if item["metadata"].get("duplicate")]
                # The data must exercise every rule, or equality proves nothing.
                self.assertGreater(len(duplicates), 300)
                self.assertTrue(any(item["metadata"].get("duplicate_reason") == "same Azure Boards work item id" for item in duplicates))
                self.assertTrue(any(item["metadata"].get("duplicate_score") not in (None, 1.0) for item in duplicates))
                self.assertEqual(actual_skipped, expected_skipped)
                self.assertEqual(len(actual), len(expected))
                for position, (got, want) in enumerate(zip(actual, expected)):
                    self.assertEqual(got, want, f"candidate #{position} differs")

    def test_limit_stops_at_the_same_candidate(self) -> None:
        data = _synthetic_batch(3, 800)
        self.assertEqual(_prepare(MemoryIngestionEngine, data, 150), _prepare(_LinearScanEngine, data, 150))

    def test_refresh_duplicate_flags_matches_linear_scan(self) -> None:
        for seed in (5, 11):
            with self.subTest(seed=seed):
                nodes, stored, batch = _synthetic_batch(seed, 1500)
                pending = _as_pending(batch, stored, 50)
                expected = _refresh_writes(_LinearScanEngine, nodes, pending)
                self.assertGreater(len(expected[1]), 100)
                self.assertEqual(_refresh_writes(MemoryIngestionEngine, nodes, pending), expected)


class CommittedEngineEquivalenceTests(unittest.TestCase):
    """The whole engine against the committed pre-index one, not only the replaced scans."""

    baseline: type[MemoryIngestionEngine] | None = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline = _baseline_engine_type()

    def setUp(self) -> None:
        if self.baseline is None:
            self.skipTest("git baseline of memory_ingestion.py is unavailable")

    def test_prepare_matches_committed_engine_on_dense_batches(self) -> None:
        reasons: set[str] = set()
        revisions = 0
        for seed in range(600):
            data = _dense_batch(seed)
            for limit in (0, 3):
                expected = _prepare(self.baseline, data, limit)  # type: ignore[arg-type]
                self.assertEqual(_prepare(MemoryIngestionEngine, data, limit), expected, f"seed={seed} limit={limit}")
                for item in expected[0]:
                    reasons.add(str(item["metadata"].get("duplicate_reason") or ""))
                    revisions += item["metadata"].get("change_kind") == "logic"
        # The batches must reach the work item rule and fact-subject revisions.
        self.assertIn("same Azure Boards work item id", reasons)
        self.assertGreater(revisions, 20)

    def test_prepare_matches_committed_engine_at_scale(self) -> None:
        data = _synthetic_batch(13, 1500)
        self.assertEqual(_prepare(MemoryIngestionEngine, data, 0), _prepare(self.baseline, data, 0))  # type: ignore[arg-type]

    def test_refresh_matches_committed_engine(self) -> None:
        for seed in range(300):
            nodes, stored, batch = _dense_batch(seed)
            pending = _as_pending(batch, stored, 7)
            self.assertEqual(
                _refresh_writes(MemoryIngestionEngine, nodes, pending),
                _refresh_writes(self.baseline, nodes, pending),  # type: ignore[arg-type]
                f"seed={seed}",
            )


class PrepareCandidatesScalingTests(unittest.TestCase):
    def test_twenty_thousand_candidates_prepare_quickly(self) -> None:
        data = _synthetic_batch(2026, 20000)
        engine = MemoryIngestionEngine(_FakeRepository(*data[:2]))  # type: ignore[arg-type]
        started = time.monotonic()
        prepared = engine.prepare_candidates(PROJECT, data[2], 0)
        elapsed = time.monotonic() - started
        self.assertGreater(len(prepared), 15000)
        # Linear scanning took minutes here; the index keeps it to seconds.
        self.assertLess(elapsed, 30.0)

    def test_auto_captured_atom_builds_no_reference_index(self) -> None:
        # Auto capture prepares one fact at a time, and an auto atom skips every rule the index serves.
        nodes, stored, _ = _synthetic_batch(2026, 2000)
        statement = "Deploys run only from the release branch."
        atom = {
            "id": "atom-1", "project_id": PROJECT, "source_type": "mcp", "source_ref": "turn-1",
            "label": "MCP fact: deploys", "type": "Constraint", "scope": "project", "text": statement,
            "metadata": {"template": "mcp_turn_atom", "fact_key": statement, "capture_mode": "auto"},
        }
        engine = MemoryIngestionEngine(_FakeRepository(nodes, stored))  # type: ignore[arg-type]
        with mock.patch("backend.architectos.memory_ingestion._ReferenceIndex", wraps=_ReferenceIndex) as index:
            prepared = engine.prepare_candidates(PROJECT, [atom], 1)
        index.assert_not_called()
        self.assertEqual([item["id"] for item in prepared], ["atom-1"])


if __name__ == "__main__":
    unittest.main()
