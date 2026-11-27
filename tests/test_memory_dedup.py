"""Regression tests for memory dedup on non-ASCII text and exact restatements."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from backend.architectos.memory_dedup import normalize_fact_text
from backend.architectos.memory_ingestion import (
    DUPLICATE_STOPWORDS,
    FINGERPRINT_VERSION,
    NO_TEMPLATE_CONTENT,
    _token_set,
    candidate_fingerprint,
    candidate_tokens,
    fingerprint_from_tokens,
)
from backend.architectos.service import ArchitectOSService
from backend.architectos.storage import SCHEMA_VERSION, SQLiteMemoryRepository
from backend.architectos.storage_defaults import MIGRATIONS


def _atom(fact_key: str, text: str) -> dict[str, Any]:
    return {
        "label": text[:40],
        "text": text,
        "type": "Decision",
        "scope": "project",
        "project_id": "architectos",
        "source_type": "mcp",
        "metadata": {"template": "mcp_turn_atom", "fact_key": fact_key},
    }


class DedupTokenizerTests(unittest.TestCase):
    def test_cyrillic_words_are_tokens(self) -> None:
        tokens = _token_set("Проект использует PostgreSQL 16 для хранения данных.", DUPLICATE_STOPWORDS)
        self.assertEqual(tokens, {"использует", "postgresql", "хранения", "данных"})

    def test_yo_and_sentence_dot_are_folded(self) -> None:
        self.assertEqual(
            _token_set("Ёмкость кэша в SQLite.", DUPLICATE_STOPWORDS),
            _token_set("емкость кэша в sqlite", DUPLICATE_STOPWORDS),
        )
        # A dot inside a token is content (file names, versions).
        self.assertIn("file.py", _token_set("see file.py.", DUPLICATE_STOPWORDS))

    def test_short_fingerprint_keeps_readable_format(self) -> None:
        self.assertEqual(fingerprint_from_tokens({"beta", "alpha"}), "alpha|beta")

    def test_long_fingerprints_differ_when_only_the_tail_differs(self) -> None:
        shared = " ".join(f"aaa{i:02d}" for i in range(18))
        left = candidate_fingerprint("x", f"{shared} uses postgres")
        right = candidate_fingerprint("x", f"{shared} uses mysql")
        self.assertNotEqual(left, right)
        self.assertEqual(left, candidate_fingerprint("x", f"{shared} uses postgres"))


class DedupIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = ArchitectOSService(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_distinct_cyrillic_atoms_in_one_batch_are_all_kept(self) -> None:
        engine = self.service.ingestion_engine
        prepared = engine.prepare_candidates("architectos", [
            _atom("база данных sqlite", "Проект хранит данные в SQLite"),
            _atom("язык интерфейса русский", "Интерфейс по умолчанию на русском"),
            _atom("бэкенд без зависимостей", "Бэкенд работает только на stdlib"),
        ], 0)
        self.assertEqual(len(prepared), 3)
        self.assertEqual(engine.skipped_reviewed, 0)
        for item in prepared:
            self.assertTrue(item["metadata"]["fingerprint"])
            self.assertEqual(item["metadata"]["fingerprint_version"], FINGERPRINT_VERSION)

    def test_repeated_cyrillic_atom_in_one_batch_is_still_skipped(self) -> None:
        engine = self.service.ingestion_engine
        prepared = engine.prepare_candidates("architectos", [
            _atom("бэкенд без зависимостей", "Бэкенд работает только на stdlib"),
            _atom("бэкенд без зависимостей", "Бэкенд работает только на stdlib"),
        ], 0)
        self.assertEqual(len(prepared), 1)
        self.assertEqual(engine.skipped_reviewed, 1)

    def test_atoms_without_content_tokens_are_not_batch_duplicates(self) -> None:
        engine = self.service.ingestion_engine
        prepared = engine.prepare_candidates("architectos", [
            _atom("это так", "Это так"),
            _atom("все уже", "Все уже"),
        ], 0)
        self.assertEqual(len(prepared), 2)

    def test_restatement_with_case_punctuation_and_yo_is_merged(self) -> None:
        first = self.service.add_memory(
            {"label": "Хранилище", "text": "Всё хранится в локальной базе SQLite", "type": "Decision"}
        )
        again = self.service.add_memory(
            {"label": "хранилище", "text": "  все хранится в локальной базе sqlite. ", "type": "Decision"}
        )
        self.assertTrue(again.get("dedup_merged"))
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["metadata"]["dedup_hits"], 1)

    def test_facts_differing_by_a_number_are_not_merged(self) -> None:
        # Distinct labels: nodes with the same type+scope+label share a stable id
        # and replace each other in add_node, which is a separate (stage 1) issue.
        first = self.service.add_memory({"label": "Лимит API", "text": "Лимит запросов 5000 в час", "type": "Constraint"})
        second = self.service.add_memory({"label": "Лимит API.", "text": "Лимит запросов 9000 в час", "type": "Constraint"})
        self.assertFalse(second.get("dedup_merged"))
        self.assertNotEqual(first["id"], second["id"])

    def test_leading_minus_is_not_stripped_as_punctuation(self) -> None:
        normalize = normalize_fact_text
        self.assertEqual(normalize("«Данные в SQLite.»"), normalize("данные в sqlite"))
        self.assertNotEqual(normalize("-5 градусов"), normalize("5 градусов"))

    def test_same_fact_as_lesson_then_decision_keeps_the_decision(self) -> None:
        lesson = self.service.add_memory(
            {"label": "Деплой", "text": "Деплой идёт через GitHub Actions", "type": "Lesson"}
        )
        decision = self.service.add_memory(
            {"label": "Деплой", "text": "Деплой идёт через GitHub Actions.", "type": "Decision"}
        )
        self.assertTrue(decision.get("dedup_merged"))
        self.assertEqual(decision["id"], lesson["id"])
        self.assertEqual(decision["type"], "Decision")
        stored = self.service.repository.get_node(lesson["id"])
        assert stored is not None
        self.assertEqual(stored.type, "Decision")
        self.assertEqual(stored.metadata.get("dedup_type_from"), "Lesson")
        self.assertEqual(stored.metadata.get("memory_tier"), "long_term")
        events = self.service.repository.list_memory_events(lesson["id"])
        self.assertTrue(any(
            event["event_type"] == "dedup" and event["details"].get("type_to") == "Decision"
            for event in events
        ))

    def test_weaker_type_restatement_does_not_downgrade(self) -> None:
        decision = self.service.add_memory({"label": "CI", "text": "CI runs on three OSes", "type": "Decision"})
        lesson = self.service.add_memory({"label": "CI", "text": "CI runs on three OSes", "type": "Lesson"})
        self.assertTrue(lesson.get("dedup_merged"))
        self.assertEqual(lesson["id"], decision["id"])
        self.assertEqual(lesson["type"], "Decision")

    def test_non_fact_types_are_not_merged_across_types(self) -> None:
        artifact = self.service.add_memory({"label": "Readme", "text": "Project readme", "type": "Artifact"})
        lesson = self.service.add_memory({"label": "Readme", "text": "Project readme", "type": "Lesson"})
        self.assertFalse(lesson.get("dedup_merged"))
        self.assertNotEqual(artifact["id"], lesson["id"])


class TemplateBoilerplateDedupTests(unittest.TestCase):
    """Scan templates wrap every file in the same words; dedup must compare the files, not the wrapper."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.service = ArchitectOSService(Path(self._tmp.name))
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _scan(self, source: str) -> list[dict[str, Any]]:
        return self.service._ingest_file_candidates("architectos", self.root, [source])

    def _prepare(self, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self.service.ingestion_engine.prepare_candidates("architectos", batch, 0)

    def _store_as_memory(self, candidate: dict[str, Any]) -> str:
        # No content hash: scan_project stores none, and identity must not need it.
        node = self.service.repository.add_node(
            candidate["type"], candidate["label"], "project", candidate["text"], project_id="architectos",
        )
        return node.id

    def test_code_stubs_of_distinct_files_are_not_duplicates(self) -> None:
        for index in range(300):
            self._write(f"config/settings_{index:03d}.json", f'{{"setting": {index}}}\n')
        batch = self._scan("code")
        self.assertEqual(len(batch), 300)
        # Every file is a stub: the summary has no structure, only the template.
        self.assertTrue(all(item["text"].endswith("No high-level code structure detected.") for item in batch))

        prepared = self._prepare(batch)

        self.assertEqual(len(prepared), 300)
        flagged = [item["source_ref"] for item in prepared if item["metadata"].get("duplicate")]
        self.assertEqual(flagged, [])

    def test_code_stub_with_identical_text_is_still_a_duplicate(self) -> None:
        self._write("config/settings.json", '{"setting": 1}\n')
        stub = self._scan("code")[0]
        node_id = self._store_as_memory(stub)

        prepared = self._prepare([stub])

        meta = prepared[0]["metadata"]
        self.assertTrue(meta["duplicate"])
        self.assertEqual(meta["duplicate_of"], node_id)
        self.assertEqual(meta["duplicate_score"], 1.0)

    def test_doc_mentioning_a_code_stub_path_is_not_its_duplicate(self) -> None:
        self._write("db/0001_api.sql", "-- api settings\n")
        stub = self._scan("code")[0]
        self._write("notes/review.md", "Review of db/0001_api.sql: batch size and device ids look fine\n")
        doc = next(item for item in self._scan("docs") if item["source_ref"] == "notes/review.md")

        for batch in ([stub, doc], [doc, stub]):
            with self.subTest(first=batch[0]["label"]):
                prepared = self._prepare(copy.deepcopy(batch))
                self.assertEqual([item["metadata"].get("duplicate") for item in prepared], [False, False])

    def test_doc_mentioning_the_path_of_a_scanned_stub_node_is_not_its_duplicate(self) -> None:
        self._write("db/x.sql", "-- settings\n")
        # What scan_project stores: the relative path as label, no content hash.
        self.service.repository.add_node(
            "Artifact", "db/x.sql", "project", self.service._summarize_file(self.root / "db/x.sql", self.root),
            project_id="architectos", metadata={"source": "project_scan", "path": "db/x.sql"},
        )
        self._write("notes/review.md", "Review of db/x.sql: batch size, device ids and retry policy look fine\n")
        doc = next(item for item in self._scan("docs") if item["source_ref"] == "notes/review.md")

        prepared = self._prepare([doc])

        self.assertFalse(prepared[0]["metadata"]["duplicate"])

    def test_candidates_of_files_scan_project_already_indexed_are_exact_duplicates(self) -> None:
        self._write("src/app.py", "def handle_payment():\n    pass\n")
        self._write("cfg/a.json", '{"a": 1}\n')
        self._write("cfg/b.yaml", "a: 1\n")
        self._write("notes/n.md", "Deploy with blue-green rollout\n")
        self.service.scan_project({"project_id": "architectos", "root_path": str(self.root), "limit": 50})
        nodes = {node.label: node for node in self.service.repository.list_nodes() if node.metadata.get("source") == "project_scan"}
        self.assertEqual(sorted(nodes), ["cfg/a.json", "cfg/b.yaml", "notes/n.md", "src/app.py"])
        project_id = nodes["cfg/a.json"].project_id
        self._write("cfg/c.json", '{"c": 3}\n')
        batch = self.service._ingest_file_candidates(project_id, self.root, ["code", "docs"])

        prepared = {item["source_ref"]: item["metadata"] for item in self.service.ingestion_engine.prepare_candidates(project_id, batch, 0)}

        for relative in ("cfg/a.json", "cfg/b.yaml", "notes/n.md", "src/app.py"):
            with self.subTest(file=relative):
                meta = prepared[relative]
                self.assertEqual(
                    (meta.get("duplicate"), meta.get("duplicate_kind"), meta.get("duplicate_of"), meta.get("duplicate_score")),
                    (True, "memory", nodes[relative].id, 1.0),
                )
        # A file not indexed yet is new, not a lookalike of its neighbours.
        self.assertFalse(prepared["cfg/c.json"]["duplicate"])

    def test_docs_differing_by_a_word_are_not_pushed_over_the_threshold_by_the_template(self) -> None:
        shared = "alpha bravo charlie delta echo foxtrot golf"
        self._write("notes/one.md", f"{shared} hotel\n")
        self._write("notes/two.md", f"{shared} india\n")
        batch = self._scan("docs")
        self.assertEqual(len(batch), 2)

        prepared = self._prepare(batch)

        # 7 of 9 content tokens shared scores 0.66; the "Doc:" label word every
        # doc carries made it 8 of 10 = exactly the 0.68 threshold.
        self.assertEqual([item["metadata"].get("duplicate") for item in prepared], [False, False])

    def test_doc_with_identical_text_is_still_a_duplicate(self) -> None:
        self._write("notes/one.md", "alpha bravo charlie\n")
        doc = self._scan("docs")[0]
        node_id = self._store_as_memory(doc)

        prepared = self._prepare([doc])

        meta = prepared[0]["metadata"]
        self.assertTrue(meta["duplicate"])
        self.assertEqual(meta["duplicate_of"], node_id)
        self.assertEqual(meta["duplicate_score"], 1.0)

    def test_scan_template_words_are_not_dedup_tokens(self) -> None:
        template_words = {
            "code", "structure", "high-level", "detected", "doc", "dropped", "adr", "issue", "tracker",
            "item", "pull", "request", "semantic", "commit", "cluster", "suggests", "durable",
        }
        self._write("src/app.py", "def handle_payment():\n    pass\n")
        self._write("src/empty.json", "{}\n")
        self._write("docs/guide.md", "Deploy with blue-green rollout\n")
        notes = self._write("notes/plan.md", "# Rollout plan\n\nShip on Friday\n")
        candidates = self._scan("code") + self._scan("docs") + [
            self.service._build_adr_candidate("architectos", self.root, notes, notes.read_text()),
            self.service._build_issue_candidate("architectos", self.root, notes, notes.read_text()),
            self.service._build_pr_candidate("architectos", self.root, notes, notes.read_text()),
            self.service._build_meeting_candidate("architectos", self.root, notes, notes.read_text()),
            *self.service._build_git_cluster_candidates(
                "architectos", self.root, [("abc1234", "fix: rollout on friday"), ("def5678", "fix: payment retry")], 5,
            ),
        ]
        for candidate in candidates:
            with self.subTest(label=candidate["label"]):
                tokens = set(candidate_tokens(candidate["label"], candidate["text"], candidate["metadata"]))
                self.assertTrue(tokens)
                self.assertEqual(tokens & template_words, set())


class DedupMigrationTests(unittest.TestCase):
    def test_v2_candidates_are_restamped_with_cyrillic_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = SQLiteMemoryRepository(Path(tmp))
            candidate = {
                "id": "cand-ru",
                "project_id": "architectos",
                "source_type": "docs",
                "source_ref": "ru.md",
                "label": "Хранилище",
                "type": "Lesson",
                "scope": "project",
                "text": "Проект хранит данные в SQLite",
                "status": "candidate",
                # What the ASCII-only tokenizer stored for this text.
                "metadata": {"fingerprint": "sqlite", "tokens": ["sqlite"], "fingerprint_version": 2},
            }
            repository.upsert_memory_candidate(candidate)
            with repository._connect() as conn:
                conn.execute("PRAGMA user_version=5")
            before = repository.get_memory_candidate("cand-ru")
            assert before is not None

            repository._migrate()

            after = repository.get_memory_candidate("cand-ru")
            assert after is not None
            meta = after["metadata"]
            self.assertEqual(meta["fingerprint_version"], FINGERPRINT_VERSION)
            self.assertEqual(meta["fingerprint"], candidate_fingerprint(candidate["label"], candidate["text"], {}))
            self.assertIn("хранит", meta["tokens"])
            self.assertEqual(after["updated_at"], before["updated_at"])

    def test_v3_code_stubs_are_restamped_without_template_words(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = SQLiteMemoryRepository(Path(tmp))
            label = "Code: config/settings.json"
            text = "Code file config/settings.json structure:\n\nNo high-level code structure detected."
            repository.upsert_memory_candidate({
                "id": "cand-stub",
                "project_id": "architectos",
                "source_type": "code",
                "source_ref": "config/settings.json",
                "label": label,
                "type": "Artifact",
                "scope": "project",
                "text": text,
                "status": "candidate",
                # What v3 stored: the template words outnumber the path.
                "metadata": {
                    "content_hash": "f7b9a3b609d43012",
                    "fingerprint": "code|config/settings.json|detected|high-level|structure",
                    "tokens": ["code", "config/settings.json", "detected", "high-level", "structure"],
                    "fingerprint_version": 3,
                },
            })
            with repository._connect() as conn:
                conn.execute("PRAGMA user_version=6")

            repository._migrate()

            after = repository.get_memory_candidate("cand-stub")
            assert after is not None
            meta = after["metadata"]
            self.assertEqual(meta["fingerprint_version"], FINGERPRINT_VERSION)
            self.assertEqual(meta["tokens"], ["config/settings.json", NO_TEMPLATE_CONTENT])
            self.assertEqual(meta["fingerprint"], candidate_fingerprint(label, text, meta))

    def test_v3_similarity_duplicate_flags_do_not_rebuild_a_cluster_of_distinct_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ArchitectOSService(Path(tmp))
            repository = service.repository
            same_text = "File notes/a.md imported into ArchitectOS memory.\n\nDeploy with blue-green rollout"
            rows = [
                # Distinct stubs that v3 tokens made 0.68 duplicates of cand-0.
                _v3_stub("cand-0", 0),
                _v3_stub("cand-1", 1, {"duplicate_of": "cand-0", "duplicate_score": 0.68}),
                _v3_stub("cand-2", 2, {"duplicate_of": "cand-0", "duplicate_score": 1.0, "duplicate_reason": "canonicalized pending cluster"}),
                # Exact copies stay exact under v4.
                _stored("doc-a", "Doc: notes/a.md", same_text),
                _stored("doc-b", "Doc: notes/a.md", same_text, {"duplicate_of": "doc-a", "duplicate_score": 1.0}),
                # Same work item, different wording; a refresh renamed the reason.
                _stored("wi-a", "Work item 7", "Retry policy for imports", extra={"work_item_id": "7"}),
                _stored("wi-b", "Work item 7 rev 2", "Dashboard palette for billing", {
                    "duplicate_of": "wi-a", "duplicate_score": 1.0, "duplicate_reason": "canonicalized pending cluster",
                }, extra={"work_item_id": "7"}),
                _stored("mem-exact", "Doc: notes/c.md", "Rollout notes", {
                    "duplicate_kind": "memory", "duplicate_of": "node-1", "duplicate_score": 1.0,
                }),
                _stored("mem-near", "Doc: notes/d.md", "Rollout notes again", {
                    "duplicate_kind": "memory", "duplicate_of": "node-1", "duplicate_score": 0.7,
                }),
                # A decided card keeps whatever the user saw when deciding.
                _v3_stub("rejected-3", 3, {"duplicate_of": "cand-0", "duplicate_score": 0.68}, status="rejected"),
            ]
            for row in rows:
                repository.upsert_memory_candidate(row)
            with repository._connect() as conn:
                conn.execute("PRAGMA user_version=6")

            repository._migrate()

            def meta(candidate_id: str) -> dict[str, Any]:
                item = repository.get_memory_candidate(candidate_id)
                assert item is not None
                return item["metadata"]

            for candidate_id in ("cand-1", "cand-2", "mem-near"):
                self.assertFalse(meta(candidate_id)["duplicate"], candidate_id)
                self.assertNotIn("duplicate_of", meta(candidate_id))
            self.assertEqual(meta("doc-b")["duplicate_of"], "doc-a")
            self.assertEqual(meta("wi-b")["duplicate_of"], "wi-a")
            self.assertEqual(meta("mem-exact")["duplicate_of"], "node-1")
            self.assertEqual(meta("rejected-3")["duplicate_of"], "cand-0")
            # The pre-flag confidence was never stored, so it is not invented.
            stored = repository.get_memory_candidate("cand-1")
            assert stored is not None
            self.assertEqual(stored["confidence"], 0.45)

            service.ingestion_engine.refresh_candidate_duplicate_flags("architectos")

            for candidate_id in ("cand-0", "cand-1", "cand-2"):
                self.assertFalse(meta(candidate_id)["duplicate"], candidate_id)
            self.assertEqual(meta("doc-b")["duplicate_of"], "doc-a")

    def test_refresh_recomputes_tokens_an_older_build_wrote_after_the_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ArchitectOSService(Path(tmp))
            # A process still running the v3 module stores these after user_version moved on,
            # with the link its own tokens produced.
            service.repository.upsert_memory_candidate(_v3_stub("cand-0", 0))
            for index in (1, 2):
                service.repository.upsert_memory_candidate(
                    _v3_stub(f"cand-{index}", index, {"duplicate_of": "cand-0", "duplicate_score": 0.68})
                )

            service.ingestion_engine.refresh_candidate_duplicate_flags("architectos")

            for index in range(3):
                item = service.repository.get_memory_candidate(f"cand-{index}")
                assert item is not None
                self.assertFalse(item["metadata"].get("duplicate"), item["id"])

    def test_work_item_duplicate_survives_restamp_migration_and_refresh(self) -> None:
        for migrate in (True, False):
            with self.subTest(migrate=migrate), tempfile.TemporaryDirectory() as tmp:
                service = ArchitectOSService(Path(tmp))
                engine, repository = service.ingestion_engine, service.repository

                def work_item(index: int, text: str) -> dict[str, Any]:
                    return {
                        "id": f"wi-{index}", "project_id": "architectos", "source_type": "azure_boards",
                        "source_ref": f"https://dev.azure.com/x/_workitems/edit/77?rev={index}",
                        "label": f"Work item 77 rev {index}", "type": "Task", "scope": "project", "text": text,
                        "status": "candidate", "confidence": 0.7, "metadata": {"work_item_id": "77", "template": "generic"},
                    }

                for item in engine.prepare_candidates("architectos", [
                    work_item(1, "Import retries must back off exponentially"),
                    work_item(2, "Dashboard colour palette for the billing page"),
                ], 0):
                    repository.upsert_memory_candidate(item)
                engine.refresh_candidate_duplicate_flags("architectos")
                # As stamped by v3 (an install still on schema 6, or an old process writing late).
                for candidate_id in ("wi-1", "wi-2"):
                    item = repository.get_memory_candidate(candidate_id)
                    assert item is not None
                    item["metadata"]["fingerprint_version"] = 3
                    repository.upsert_memory_candidate(item)
                if migrate:
                    with repository._connect() as conn:
                        conn.execute("PRAGMA user_version=6")
                    repository._migrate()

                engine.refresh_candidate_duplicate_flags("architectos")

                second = repository.get_memory_candidate("wi-2")
                assert second is not None
                self.assertTrue(second["metadata"]["duplicate"])
                self.assertEqual(second["metadata"]["duplicate_of"], "wi-1")

    def test_migrations_skip_a_malformed_payload(self) -> None:
        for version in (5, 6, 7):
            with self.subTest(user_version=version), tempfile.TemporaryDirectory() as tmp:
                repository = SQLiteMemoryRepository(Path(tmp))
                repository.upsert_memory_candidate(_v3_stub("cand-0", 0))
                with repository._connect() as conn:
                    conn.execute(
                        "INSERT INTO memory_candidates VALUES (?,?,?,?,?,?)",
                        ("bad", "architectos", "code", "candidate", "2025-01-01", "{not json"),
                    )
                    conn.execute(f"PRAGMA user_version={version}")

                repository._migrate()

                with repository._connect() as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                    self.assertEqual(conn.execute("SELECT payload FROM memory_candidates WHERE id = 'bad'").fetchone()[0], "{not json")

    def test_migration_rewrites_every_page_across_rowid_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = SQLiteMemoryRepository(Path(tmp))
            for index in range(12):
                duplicate = {"duplicate_of": "cand-0", "duplicate_score": 0.68} if index else None
                repository.upsert_memory_candidate(_v3_stub(f"cand-{index}", index, duplicate))
            with repository._connect() as conn:
                conn.execute("DELETE FROM memory_candidates WHERE rowid % 4 = 2")
                kept = [row[0] for row in conn.execute("SELECT id FROM memory_candidates ORDER BY rowid")]
                conn.execute("PRAGMA user_version=6")
            self.assertEqual(len(kept), 9)

            # Five pages of two rows, with holes in between.
            with mock.patch("backend.architectos.storage_defaults._MIGRATION_PAGE_ROWS", 2):
                repository._migrate()

            for candidate_id in kept:
                item = repository.get_memory_candidate(candidate_id)
                assert item is not None
                self.assertEqual(item["metadata"]["fingerprint_version"], FINGERPRINT_VERSION, candidate_id)
                self.assertFalse(item["metadata"].get("duplicate"), candidate_id)

    def test_stub_stamped_v4_with_its_content_hash_still_matches_its_scan_node(self) -> None:
        label = "Code: cfg/a.json"
        text = "Code file cfg/a.json structure:\n\nNo high-level code structure detected."
        # Early v4 builds stood the content hash in for a stub's missing content.
        early_v4 = {
            "id": "cand-a", "project_id": "architectos", "source_type": "code", "source_ref": "cfg/a.json",
            "label": label, "type": "Artifact", "scope": "project", "text": text, "status": "candidate", "confidence": 0.6,
            "metadata": {
                "template": "generic", "content_hash": "da39a3ee5e6b4b0d", "fingerprint_version": 4,
                "fingerprint": "cfg/a.json|da39a3ee5e6b4b0d", "tokens": ["cfg/a.json", "da39a3ee5e6b4b0d"],
            },
        }
        for user_version in (8, None):
            with self.subTest(migrated_from=user_version), tempfile.TemporaryDirectory() as tmp:
                service = ArchitectOSService(Path(tmp))
                repository = service.repository
                node = repository.add_node(
                    "Artifact", "cfg/a.json", "project", text, project_id="architectos",
                    metadata={"source": "project_scan", "path": "cfg/a.json"},
                )
                repository.upsert_memory_candidate(copy.deepcopy(early_v4))
                if user_version is not None:
                    with repository._connect() as conn:
                        conn.execute(f"PRAGMA user_version={user_version}")
                    repository._migrate()

                service.ingestion_engine.refresh_candidate_duplicate_flags("architectos")

                item = repository.get_memory_candidate("cand-a")
                assert item is not None
                meta = item["metadata"]
                self.assertEqual(
                    (meta.get("duplicate"), meta.get("duplicate_kind"), meta.get("duplicate_of"), meta.get("duplicate_score")),
                    (True, "memory", node.id, 1.0),
                )

    def test_steps_8_and_9_clear_similarity_badges_without_touching_updated_at(self) -> None:
        steps = dict(MIGRATIONS)
        for version in (7, 8):
            with self.subTest(user_version=version), tempfile.TemporaryDirectory() as tmp:
                repository = SQLiteMemoryRepository(Path(tmp))
                repository.upsert_memory_candidate(_v3_stub("cand-0", 0))
                repository.upsert_memory_candidate(_v3_stub("cand-1", 1, {"duplicate_of": "cand-0", "duplicate_score": 0.68}))
                before = repository.get_memory_candidate("cand-1")
                assert before is not None
                with repository._connect() as conn:
                    conn.execute(f"PRAGMA user_version={version}")

                repository._migrate()

                after = repository.get_memory_candidate("cand-1")
                assert after is not None
                self.assertFalse(after["metadata"]["duplicate"])
                self.assertEqual(after["updated_at"], before["updated_at"])
        # Each step clears on its own: a database already past one step relies on the next.
        for version in (8, 9):
            with self.subTest(step=version), tempfile.TemporaryDirectory() as tmp:
                repository = SQLiteMemoryRepository(Path(tmp))
                repository.upsert_memory_candidate(_v3_stub("cand-0", 0))
                repository.upsert_memory_candidate(_v3_stub("cand-1", 1, {"duplicate_of": "cand-0", "duplicate_score": 0.68}))
                with repository._connect() as conn:
                    steps[version](repository, conn)
                after = repository.get_memory_candidate("cand-1")
                assert after is not None
                self.assertFalse(after["metadata"]["duplicate"])

    def test_reject_duplicates_ignores_stale_links_but_keeps_work_item_clusters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ArchitectOSService(Path(tmp))
            # Written by an older build: every card carries a badge its tokens produced.
            stale = [
                _v3_stub("cand-0", 0, {"duplicate_of": "cand-1", "duplicate_score": 0.68}),
                _v3_stub("cand-1", 1, {"duplicate_of": "cand-0", "duplicate_score": 0.68}),
                _stored("wi-1", "Work item 7", "Retry policy for imports", {"duplicate_of": "wi-2", "duplicate_score": 1.0}, extra={"work_item_id": "7"}),
                _stored("wi-2", "Work item 7 rev 2", "Dashboard palette for billing", {"duplicate_of": "wi-1", "duplicate_score": 1.0}, extra={"work_item_id": "7"}),
            ]
            for row in stale:
                service.repository.upsert_memory_candidate(row)
            selected = service.repository.list_memory_candidates("architectos", "candidate", None)

            rejected = service._select_duplicate_rejects_keep_one("architectos", selected)

            # Different files are not one cluster, so neither is kept back; the work
            # item pair is one, so exactly one of it survives.
            self.assertEqual(sorted(item["id"] for item in rejected), ["cand-0", "cand-1", "wi-2"])


def _stored(
    candidate_id: str, label: str, text: str, duplicate: dict[str, Any] | None = None,
    *, status: str = "candidate", extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"template": "generic", "fingerprint_version": 3, **(extra or {})}
    metadata["fingerprint"] = candidate_fingerprint(label, text, metadata)
    metadata["tokens"] = candidate_tokens(label, text, metadata)
    if duplicate:
        metadata.update({"duplicate": True, "duplicate_kind": "candidate", **duplicate})
    return {
        "id": candidate_id, "project_id": "architectos", "source_type": "docs", "source_ref": f"{candidate_id}.md",
        "label": label, "type": "Doc", "scope": "project", "text": text, "status": status,
        "confidence": 0.45 if duplicate else 0.68, "metadata": metadata,
    }


def _v3_stub(candidate_id: str, index: int, duplicate: dict[str, Any] | None = None, *, status: str = "candidate") -> dict[str, Any]:
    path = f"config/s{index}.json"
    metadata: dict[str, Any] = {
        "template": "generic", "content_hash": f"{index:016x}", "fingerprint_version": 3,
        # What v3 stored: four template words and the path.
        "tokens": ["code", path, "detected", "high-level", "structure"],
        "fingerprint": f"code|{path}|detected|high-level|structure",
    }
    if duplicate:
        metadata.update({"duplicate": True, "duplicate_kind": "candidate", **duplicate})
    return {
        "id": candidate_id, "project_id": "architectos", "source_type": "code", "source_ref": path,
        "label": f"Code: {path}", "type": "Artifact", "scope": "project", "status": status,
        "text": f"Code file {path} structure:\n\nNo high-level code structure detected.",
        "confidence": 0.45 if duplicate else 0.6, "metadata": metadata,
    }


if __name__ == "__main__":
    unittest.main()
