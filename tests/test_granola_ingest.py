from __future__ import annotations

import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from backend.architectos.mcp import MCPError
from backend.architectos.service import ArchitectOSService


def _meeting_xml(meeting_id: str, title: str, participants: str = "Anton (note creator) (anton@example.com)", headers: str = "") -> str:
    header_xml = f"<note_headers>{headers}</note_headers>" if headers else ""
    return (
        f'<meeting id="{meeting_id}" title="{title}" date="Oct 1, 2026">'
        f"<known_participants>{participants}</known_participants>{header_xml}</meeting>"
    )


def _page(meetings: list[str], next_cursor: str = "", notice: bool = False) -> dict[str, Any]:
    pagination = (
        f'<pagination has_more="true" next_cursor="{next_cursor}" />'
        if next_cursor
        else '<pagination has_more="false" remaining_count="0" />'
    )
    access = "<access_notice>The free Granola plan only includes the last 30 days.</access_notice>" if notice else ""
    text = f'{access}<meetings_data count="{len(meetings)}">{"".join(meetings)}</meetings_data>{pagination}'
    return {"result": {"content": [{"type": "text", "text": text}]}}


class FakeGranolaMCP:
    """Mimics the official Granola MCP: list_meetings without a range returns only the last 7 days."""

    def __init__(
        self,
        pages: dict[str, list[str]],
        recent: list[str],
        details: dict[str, str] | None = None,
        notice: bool = False,
        list_errors: dict[str, Exception] | None = None,
        reject_arguments: Exception | dict[str, Any] | None = None,
        raw_list: str | None = None,
    ) -> None:
        self.pages = pages
        self.recent = recent
        self.details = details or {}
        self.notice = notice
        self.list_errors = list_errors or {}
        self.reject_arguments = reject_arguments
        self.raw_list = raw_list
        self.list_calls: list[dict[str, Any]] = []
        self.detail_ids: list[str] = []
        self.transcript_ids: list[str] = []

    def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if tool == "list_meetings":
            self.list_calls.append(dict(arguments))
            if self.raw_list is not None:
                return {"result": {"content": [{"type": "text", "text": self.raw_list}]}}
            if arguments and self.reject_arguments is not None:
                if isinstance(self.reject_arguments, Exception):
                    raise self.reject_arguments
                return {"result": self.reject_arguments}
            if "from_date" not in arguments:
                return _page(self.recent)
            cursor = str(arguments.get("cursor") or "")
            if cursor in self.list_errors:
                raise self.list_errors[cursor]
            order = list(self.pages)
            meetings = self.pages[cursor]
            position = order.index(cursor)
            next_cursor = order[position + 1] if position + 1 < len(order) else ""
            return _page(meetings[: int(arguments.get("limit") or len(meetings))], next_cursor, self.notice and not cursor)
        if tool == "get_meetings":
            ids = list(arguments.get("meeting_ids") or [])
            self.detail_ids.extend(ids)
            return {"result": {"meetings": [
                {"id": mid, "summary": self.details.get(mid, f"Detailed notes for {mid} about architecture decisions and next steps.")}
                for mid in ids
            ]}}
        if tool == "get_meeting_transcript":
            self.transcript_ids.append(str(arguments.get("meeting_id") or arguments.get("id") or ""))
            raise MCPError("paid only")
        raise MCPError(tool)


class GranolaIngestTests(unittest.TestCase):
    def _service(self, tmp: str, fake: FakeGranolaMCP, **config: Any) -> ArchitectOSService:
        service = ArchitectOSService(Path(tmp))
        service.mcp_manager = fake
        if config:
            source = next(
                item for item in service.ensure_project_sources("architectos")
                if dict(item.get("config") or {}).get("adapter") == "granola"
            )
            service.update_source(source["id"], {"kind": source["kind"], "config": {**source["config"], **config}})
        return service

    @staticmethod
    def _ingest(service: ArchitectOSService, limit: int = 50) -> dict[str, Any]:
        return service.ingest_memory({"ingest_mode": "candidates", "project_id": "architectos", "sources": ["granola"], "limit": limit})

    def test_list_requests_full_history_and_follows_pagination(self) -> None:
        fake = FakeGranolaMCP(
            pages={
                "": [_meeting_xml("m1", "Recent sync"), _meeting_xml("m2", "September planning")],
                "c2": [_meeting_xml("m3", "July kickoff")],
            },
            recent=[_meeting_xml("m1", "Recent sync")],
            notice=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            with self.assertLogs("architectos.service", level="INFO") as logs:
                result = self._ingest(service)

        self.assertEqual(result["warnings"], [])
        self.assertEqual({item["metadata"]["meeting_id"] for item in result["candidates"]}, {"m1", "m2", "m3"})
        self.assertEqual(len(fake.list_calls), 2)
        first, second = fake.list_calls
        self.assertEqual(first["from_date"], "2000-01-01")
        # Tomorrow, not today: the Granola user's timezone may already be on the next day.
        self.assertEqual(first["to_date"], (date.today() + timedelta(days=1)).isoformat())
        self.assertNotIn("cursor", first)
        self.assertEqual(second["cursor"], "c2")
        self.assertEqual((second["from_date"], second["to_date"]), (first["from_date"], first["to_date"]))
        self.assertTrue(any("access_notice" in line for line in logs.output))

    def test_since_config_sets_history_start(self) -> None:
        fake = FakeGranolaMCP(pages={"": [_meeting_xml("m1", "Recent sync")]}, recent=[])
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, since="2026-01-01")
            result = self._ingest(service)
        self.assertEqual(result["count"], 1)
        self.assertEqual(fake.list_calls[0]["from_date"], "2026-01-01")

    def test_invalid_since_is_reported_as_source_warning(self) -> None:
        fake = FakeGranolaMCP(pages={"": [_meeting_xml("m1", "Recent sync")]}, recent=[])
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, since="last month")
            result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        self.assertTrue(any("since" in warning for warning in result["warnings"]))
        self.assertEqual(fake.list_calls, [])

    def test_pagination_stops_at_max_items(self) -> None:
        fake = FakeGranolaMCP(
            pages={
                "": [_meeting_xml("m1", "One"), _meeting_xml("m2", "Two")],
                "c2": [_meeting_xml("m3", "Three")],
            },
            recent=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, max_items=2)
            result = self._ingest(service, limit=0)
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(fake.list_calls), 1)
        self.assertEqual(fake.list_calls[0]["limit"], 2)

    def test_exclusion_rules_drop_meetings_before_details_and_after_notes(self) -> None:
        fake = FakeGranolaMCP(
            pages={
                "": [
                    _meeting_xml("keep1", "Planning with Igor"),
                    _meeting_xml("a2a", "a2a defect triage"),
                    _meeting_xml("andrew", "LLM wrapper design with Andrew Wales"),
                    _meeting_xml("tatyana", "Weekly sync", participants="Tatyana Ivanova (tatyana@example.com)"),
                ],
                "c2": [
                    _meeting_xml("ru", "Встреча с Татьяной"),
                    _meeting_xml("headers", "Mapping review", headers="A2A Mapping File Review"),
                    _meeting_xml("notes", "Platform review"),
                    _meeting_xml("keep2", "Release MA2A planning"),
                ],
            },
            recent=[],
            details={"notes": "Agreed the A2A lookup rollout and next steps for the routing service."},
        )
        rules = {"keywords": ["A2A"], "participants": ["Andrew", "Эндрю", "Андрю", "Tatiana", "Tatyana", "Татьяна", "Татьян"]}
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude=rules)
            with self.assertLogs("architectos.service", level="INFO") as logs:
                result = self._ingest(service)

        self.assertEqual(result["warnings"], [])
        self.assertEqual({item["metadata"]["meeting_id"] for item in result["candidates"]}, {"keep1", "keep2"})
        # Metadata-level matches never reach the expensive detail/transcript calls.
        self.assertEqual(set(fake.detail_ids), {"keep1", "notes", "keep2"})
        self.assertNotIn("notes", fake.transcript_ids)
        excluded = [line for line in logs.output if "excluded meeting" in line]
        self.assertEqual(len(excluded), 6)
        self.assertTrue(any("id=a2a" in line and "keyword" in line and "title" in line for line in excluded))
        self.assertTrue(any("id=andrew" in line and "participant" in line for line in excluded))
        self.assertTrue(any("id=tatyana" in line and "attendees" in line for line in excluded))
        self.assertTrue(any("id=headers" in line and "note headers" in line for line in excluded))
        self.assertTrue(any("id=notes" in line and "summary" in line for line in excluded))
        self.assertTrue(any("6 meeting(s) excluded by rules" in line for line in logs.output))

    def test_unparsed_listing_text_is_checked_against_all_rules(self) -> None:
        fake = FakeGranolaMCP(pages={}, recent=[], raw_list="Weekly notes: routing sync with Andrew Wales, next steps agreed.")
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"participants": ["Andrew"]})
            with self.assertLogs("architectos.service", level="INFO") as logs:
                result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        excluded = [line for line in logs.output if "excluded meeting" in line]
        self.assertTrue(any("participant rule in unparsed listing" in line for line in excluded))
        self.assertFalse(any("Andrew" in line for line in excluded))

    def test_unparsed_listing_text_without_rule_match_is_kept(self) -> None:
        fake = FakeGranolaMCP(pages={}, recent=[], raw_list="Weekly notes: routing sync with Igor, next steps agreed.")
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"participants": ["Andrew"], "keywords": ["A2A"]})
            result = self._ingest(service)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["candidates"][0]["metadata"]["template"], "granola_text")

    def test_empty_listing_with_access_notice_creates_no_candidate(self) -> None:
        raw = (
            "<access_notice>The free Granola plan only includes the last 30 days of meeting history.</access_notice>"
            '<meetings_data from="Oct 9, 2026" count="0"></meetings_data><pagination has_more="false" total_count="0" />'
        )
        fake = FakeGranolaMCP(pages={}, recent=[], raw_list=raw)
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            with self.assertLogs("architectos.service", level="WARNING") as logs:
                result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        self.assertTrue(any("access_notice" in line for line in logs.output))

    def test_later_page_failure_keeps_earlier_pages_as_partial(self) -> None:
        fake = FakeGranolaMCP(
            pages={"": [_meeting_xml("m1", "One"), _meeting_xml("m2", "Two")], "c2": [_meeting_xml("m3", "Three")]},
            recent=[],
            list_errors={"c2": MCPError("Remote MCP connection failed: reset by peer")},
        )
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            result = self._ingest(service)
        self.assertEqual({item["metadata"]["meeting_id"] for item in result["candidates"]}, {"m1", "m2"})
        self.assertTrue(any("page 2" in warning and "connection failed" in warning for warning in result["warnings"]))

    def test_first_page_failure_is_a_source_warning(self) -> None:
        fake = FakeGranolaMCP(pages={"": [_meeting_xml("m1", "One")]}, recent=[], list_errors={"": MCPError("Remote MCP connection failed: reset by peer")})
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        self.assertTrue(any("connection failed" in warning for warning in result["warnings"]))
        self.assertEqual(len(fake.list_calls), 1)

    def test_rejected_history_arguments_fall_back_to_default_listing(self) -> None:
        rejections = (
            MCPError("MCP error -32602: Invalid params: unknown argument 'from_date'"),
            {"isError": True, "content": [{"type": "text", "text": "Input validation error: Unrecognized key(s) in object: 'from_date', 'to_date'"}]},
        )
        for rejection in rejections:
            with self.subTest(rejection=type(rejection).__name__):
                fake = FakeGranolaMCP(pages={}, recent=[_meeting_xml("m1", "Recent sync")], reject_arguments=rejection)
                with tempfile.TemporaryDirectory() as tmp:
                    service = self._service(tmp, fake)
                    with self.assertLogs("architectos.service", level="WARNING") as logs:
                        result = self._ingest(service)
                self.assertEqual([item["metadata"]["meeting_id"] for item in result["candidates"]], ["m1"])
                self.assertEqual(fake.list_calls[-1], {})
                self.assertEqual(len(fake.list_calls), 2)
                self.assertTrue(any("rejected history arguments" in line for line in logs.output))

    def test_auth_failure_with_history_arguments_is_not_retried(self) -> None:
        fake = FakeGranolaMCP(pages={}, recent=[_meeting_xml("m1", "Recent sync")], reject_arguments=MCPError("Remote MCP HTTP 401: unauthorized"))
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        self.assertEqual(len(fake.list_calls), 1)
        self.assertTrue(any("401" in warning for warning in result["warnings"]))

    def test_xml_entities_are_decoded_before_rules_and_labels(self) -> None:
        fake = FakeGranolaMCP(
            pages={"": [
                _meeting_xml("rd", "R&amp;D budget review"),
                _meeting_xml("obrien", "Weekly sync", participants="Pat O&#39;Brien (pat@example.com)"),
                _meeting_xml("keep", "Q&amp;A with Igor"),
            ]},
            recent=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"keywords": ["R&D"], "participants": ["O'Brien"]})
            result = self._ingest(service)
        self.assertEqual([item["metadata"]["meeting_id"] for item in result["candidates"]], ["keep"])
        self.assertEqual(result["candidates"][0]["label"], "Granola: Q&A with Igor")
        self.assertEqual(set(fake.detail_ids), {"keep"})


    def test_source_timeout_keeps_candidates_of_meetings_already_detailed(self) -> None:
        class SlowDetails(FakeGranolaMCP):
            def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
                if tool == "get_meetings":
                    time.sleep(0.25)
                return super().call_tool(server_id, tool, arguments, timeout)

        fake = SlowDetails(pages={"": [_meeting_xml(f"m{index}", f"Meeting {index}") for index in range(100)]}, recent=[])
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            result = service.ingest_memory({
                "ingest_mode": "candidates", "project_id": "architectos", "sources": ["granola"], "limit": 0,
                "timeouts": {"granola": {"source": 2}},
            })
            time.sleep(0.6)  # let the abandoned worker finish its last chunk before the temp dir goes away

        detailed = set(fake.detail_ids)
        self.assertGreater(result["count"], 0)
        self.assertTrue({item["metadata"]["meeting_id"] for item in result["candidates"]} <= detailed)
        self.assertTrue(any("granola source timeout" in warning for warning in result["warnings"]))

    def test_exclusion_log_names_the_meeting_by_id_not_title(self) -> None:
        fake = FakeGranolaMCP(pages={"": [_meeting_xml("m7", "Salary review with Andrew Wales"), _meeting_xml("m8", "Budget call")]}, recent=[])
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"participants": ["Andrew"], "keywords": ["Budget"]})
            with self.assertLogs("architectos.service", level="INFO") as logs:
                self._ingest(service)
            ingest_log = [entry["message"] for entry in service._memory_ingest_state.get("logs") or []]
        for sink, lines in (("service log", logs.output), ("ingest log", ingest_log)):
            excluded = [line for line in lines if "excluded meeting" in line]
            with self.subTest(sink=sink):
                self.assertTrue(any("m7" in line and "participant rule in title" in line for line in excluded))
                self.assertTrue(any("m8" in line and "keyword rule in title" in line for line in excluded))
                # The matched term is a person's name or a sensitive word: only the rule kind is logged.
                self.assertFalse(any(term in line for line in excluded for term in ("Salary", "Andrew", "Wales", "Budget")))

    def test_meetings_data_without_parsed_meetings_is_a_warning(self) -> None:
        raw = '<meetings_data count="2"><meeting_v2 ref="x1">Sync</meeting_v2><meeting_v2 ref="x2">Plan</meeting_v2></meetings_data>'
        fake = FakeGranolaMCP(pages={}, recent=[], raw_list=raw)
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            with self.assertLogs("architectos.service", level="WARNING") as logs:
                result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        self.assertTrue(any("meetings_data" in line and "parsed" in line for line in logs.output))

    def test_underscore_is_a_word_boundary_for_exclusion_terms(self) -> None:
        fake = FakeGranolaMCP(
            pages={"": [_meeting_xml("u1", "proj_A2A sync"), _meeting_xml("u2", "Weekly", participants="andrew_wales (aw@example.com)"), _meeting_xml("k", "Release MA2A planning")]},
            recent=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"keywords": ["A2A"], "participants": ["Andrew"]})
            result = self._ingest(service)
        self.assertEqual([item["metadata"]["meeting_id"] for item in result["candidates"]], ["k"])


    def test_keyword_rules_defer_meetings_whose_details_failed(self) -> None:
        class DetailsDown(FakeGranolaMCP):
            def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
                if tool == "get_meetings":
                    raise MCPError("get_meetings: 503 Service Unavailable")
                return super().call_tool(server_id, tool, arguments, timeout)

        fake = DetailsDown(pages={"": [_meeting_xml("notes", "Platform review")]}, recent=[])
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"keywords": ["A2A"]})
            with self.assertLogs("architectos.service", level="WARNING") as logs:
                result = self._ingest(service)
        self.assertEqual(result["count"], 0)
        self.assertEqual(fake.transcript_ids, [])
        deferred = [line for line in logs.output if "deferred" in line]
        self.assertTrue(deferred and all("notes" in line and "Platform review" not in line for line in deferred))

    def test_keyword_found_only_in_transcript_excludes_the_meeting(self) -> None:
        class TranscriptMentions(FakeGranolaMCP):
            def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
                if tool == "get_meeting_transcript":
                    self.transcript_ids.append(str(arguments.get("meeting_id") or ""))
                    return {"result": {"content": [{"type": "text", "text": "Transcript: we agreed the A2A lookup rollout with the partner."}]}}
                return super().call_tool(server_id, tool, arguments, timeout)

        fake = TranscriptMentions(pages={"": [_meeting_xml("t1", "Platform review"), _meeting_xml("k", "Planning")]}, recent=[],
                                  details={"k": "Short note."})
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake, exclude={"keywords": ["A2A"]})
            with self.assertLogs("architectos.service", level="INFO") as logs:
                result = self._ingest(service)
        self.assertEqual(result["count"], 0)  # both transcripts mention A2A
        self.assertTrue(any("id=t1" in line and "keyword rule in transcript" in line for line in logs.output))
        self.assertFalse(any("excluded meeting" in line and "A2A" in line for line in logs.output))

    def test_hanging_transcripts_stay_within_the_source_budget(self) -> None:
        class HangingTranscripts(FakeGranolaMCP):
            def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
                if tool == "get_meeting_transcript":
                    self.transcript_ids.append(str(arguments.get("meeting_id") or arguments.get("id") or ""))
                    time.sleep(min(float(timeout or 60.0), 10.0))  # a real MCP call gives up at its timeout
                    raise MCPError("get_meeting_transcript timed out")
                return super().call_tool(server_id, tool, arguments, timeout)

        fake = HangingTranscripts(pages={"": [_meeting_xml(f"m{index}", f"Meeting {index}") for index in range(12)]}, recent=[])
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            started = time.monotonic()
            result = service.ingest_memory({
                "ingest_mode": "candidates", "project_id": "architectos", "sources": ["granola"], "limit": 0,
                "timeouts": {"granola": {"item": 5, "source": 8}},
            })
            elapsed = time.monotonic() - started
            time.sleep(1.0)
        self.assertLess(elapsed, 10.0)
        self.assertGreaterEqual(result["count"], 10)  # the first chunk is kept, not lost to the transcript calls

    WEEKLY_DETAILS = {
        "m1": "Payments team agreed to migrate the ledger service to Postgres next quarter.",
        "m2": "Frontend review: the dashboard charts move to a shared palette and dark mode.",
        "m3": "Hiring update: two backend engineers join in January, onboarding owned by Kate.",
    }

    @staticmethod
    def _meeting_nodes(service: ArchitectOSService) -> list[tuple[str, str, str]]:
        """``(meeting id, node id, text)`` of every meeting node, so a second copy of a meeting shows as its own row."""
        return sorted((node.metadata["meeting_id"], node.id, node.text) for node in service.repository.list_nodes() if node.metadata.get("meeting_id"))

    def test_direct_ingest_keeps_same_title_meetings_apart(self) -> None:
        fake = FakeGranolaMCP(pages={"": [_meeting_xml(mid, "Weekly sync") for mid in self.WEEKLY_DETAILS]}, recent=[], details=self.WEEKLY_DETAILS)
        payload = {"project_id": "architectos", "sources": ["granola"], "limit": 0}
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            first = service.ingest_memory(payload)
            nodes = self._meeting_nodes(service)
            again = service.ingest_memory(payload)
            after = self._meeting_nodes(service)
        self.assertEqual(first["ingest_mode"], "memory")
        self.assertEqual([meeting_id for meeting_id, _, _ in nodes], sorted(self.WEEKLY_DETAILS))
        for meeting_id, _, text in nodes:
            self.assertIn(self.WEEKLY_DETAILS[meeting_id], text)
        # A re-run is a no-op: every meeting keeps its one node and its content.
        self.assertEqual(again["direct_count"], 0)
        self.assertEqual(after, nodes)

    def test_direct_ingest_restores_meetings_a_shared_title_node_had_overwritten(self) -> None:
        fake = FakeGranolaMCP(pages={"": [_meeting_xml(mid, "Weekly sync") for mid in self.WEEKLY_DETAILS]}, recent=[], details=self.WEEKLY_DETAILS)
        payload = {"project_id": "architectos", "sources": ["granola"], "limit": 0}
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            # The writer before the fix stored every meeting on the plain label id: the one written last held it.
            with mock.patch.object(ArchitectOSService, "_source_item_id_salt", return_value=""):
                service.ingest_memory(payload)
            collapsed = self._meeting_nodes(service)
            service.ingest_memory(payload)
            nodes = self._meeting_nodes(service)
        self.assertEqual(len(collapsed), 1)
        self.assertEqual([meeting_id for meeting_id, _, _ in nodes], sorted(self.WEEKLY_DETAILS))
        self.assertIn(collapsed[0], nodes)  # the meeting it held keeps its node, id and content

    def test_direct_ingest_of_meetings_without_ids_keeps_one_node_per_title(self) -> None:
        def meeting(title: str, note: str) -> str:
            return f'<meeting title="{title}" date="Oct 1, 2026"><known_participants>Kate</known_participants><summary>{note}</summary></meeting>'

        ledger = meeting("Ledger migration", self.WEEKLY_DETAILS["m1"])
        palette = meeting("Dashboard palette", self.WEEKLY_DETAILS["m2"])
        fake = FakeGranolaMCP(pages={"": [ledger, palette]}, recent=[])
        payload = {"project_id": "architectos", "sources": ["granola"], "limit": 0}
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            service.ingest_memory(payload)
            # A meeting listed on top shifts every position; a position is not the meeting's id.
            fake.pages = {"": [meeting("Hiring plan", self.WEEKLY_DETAILS["m3"]), ledger, palette]}
            service.ingest_memory(payload)
            labels = sorted(node.label for node in service.repository.list_nodes() if node.label.startswith("Granola: ") and node.status == "active")
        self.assertEqual(labels, ["Granola: Dashboard palette", "Granola: Hiring plan", "Granola: Ledger migration"])

    def test_queued_meetings_with_a_url_but_no_id_each_keep_their_own_card(self) -> None:
        def meeting(slug: str, title: str, note: str) -> str:
            return (
                f'<meeting title="{title}" url="https://notes.granola.ai/d/{slug}" date="Oct 1, 2026">'
                f"<known_participants>Kate</known_participants><summary>{note}</summary></meeting>"
            )

        ledger = meeting("ledger", "Ledger migration", self.WEEKLY_DETAILS["m1"])
        palette = meeting("palette", "Dashboard palette", self.WEEKLY_DETAILS["m2"])
        fake = FakeGranolaMCP(pages={"": [ledger, palette]}, recent=[])
        payload = {"project_id": "architectos", "sources": ["granola"], "limit": 0, "ingest_mode": "candidates"}
        with tempfile.TemporaryDirectory() as tmp:
            service = self._service(tmp, fake)
            service.ingest_memory(payload)
            # The url identifies the meeting, so a meeting listed on top must not take another meeting's card.
            fake.pages = {"": [meeting("hiring", "Hiring plan", self.WEEKLY_DETAILS["m3"]), ledger, palette]}
            for _ in range(2):
                service.ingest_memory(payload)
            cards = sorted(
                str(card.get("label") or "")
                for card in service.repository.list_memory_candidates("architectos", status=None, limit=None)
                if str(card.get("label") or "").startswith("Granola: ")
            )
        self.assertEqual(cards, ["Granola: Dashboard palette", "Granola: Hiring plan", "Granola: Ledger migration"])


if __name__ == "__main__":
    unittest.main()
