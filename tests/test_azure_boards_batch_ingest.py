from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from backend.architectos.mcp import MCPError
from backend.architectos.service import ArchitectOSService
from tests.test_azure_boards_wiql_windows import _fence, _make_service
from tests.test_azure_sync_service import _FakeAzureBoardsMCP, _work_item

_LINK_IDS_RE = re.compile(r"\[Source\]\.\[System\.Id\]\s+IN\s+\(([^)]*)\)")


def _text(payload: Any) -> dict[str, Any]:
    return {"result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}


class _BatchBoardsMCP(_FakeAzureBoardsMCP):
    """Adds the real server's ``get_batch`` (fields only, no relations) and WIQL link queries."""

    def __init__(self, *args: Any, fenced: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fenced = fenced

    def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        wiql = str(args.get("wiql") or "")
        if tool == "wit_work_item" and args.get("action") == "get_batch":
            self.calls.append((server_id, tool, args))
            wanted = set(args.get("fields") or [])
            by_id = {int(item["id"]): item for item in self.work_items}
            if any(int(value) not in by_id for value in args["ids"]):
                return self._wrap(_text(None), "AZURE DEVOPS WORK-ITEMS")  # the real server answers null for a missing id
            items = [
                {
                    "id": by_id[int(value)]["id"],
                    "rev": by_id[int(value)].get("rev"),
                    "url": by_id[int(value)]["url"],
                    "fields": {key: field for key, field in by_id[int(value)]["fields"].items() if key in wanted},
                }
                for value in args["ids"]
            ]
            return self._wrap(_text(items), "AZURE DEVOPS WORK-ITEMS")
        if tool == "wit_query" and "WorkItemLinks" in wiql:
            self.calls.append((server_id, tool, args))
            sources = [int(value) for value in _LINK_IDS_RE.search(wiql).group(1).split(",")]
            relations: list[dict[str, Any]] = []
            for item in self.work_items:
                if int(item["id"]) not in sources:
                    continue
                relations.append({"rel": None, "source": None, "target": {"id": item["id"]}})
                for relation in reversed(item.get("relations") or []):  # link order differs from ``get``
                    target = int(str(relation["url"]).rsplit("/", 1)[-1])
                    relations.append({"rel": relation["rel"], "source": {"id": item["id"]}, "target": {"id": target, "url": relation["url"]}})
            return self._wrap(_text({"queryType": 3, "workItemRelations": relations[: int(args.get("top") or 50)]}), "WIQL QUERY RESULTS")
        return self._wrap(super().call_tool(server_id, tool, arguments, timeout), "AZURE DEVOPS WORK-ITEMS")

    def _wrap(self, result: dict[str, Any], label: str) -> dict[str, Any]:
        return _fence(result, label) if self.fenced and isinstance(result.get("result"), dict) and result["result"].get("content") else result


class _NoBatchBoardsMCP(_FakeAzureBoardsMCP):
    """An older server: no get_batch action, so details come one item at a time."""

    def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        if tool == "wit_work_item" and dict(arguments or {}).get("action") == "get_batch":
            self.calls.append((server_id, tool, dict(arguments or {})))
            return {"result": {"content": [{"type": "text", "text": "MCP error -32602: Invalid enum value 'get_batch'"}], "isError": True}}
        return super().call_tool(server_id, tool, arguments, timeout)


def _board_items() -> list[dict[str, Any]]:
    parent = {"rel": "System.LinkTypes.Hierarchy-Reverse", "url": "https://dev.azure.com/ExampleOrg/_apis/wit/workItems/300", "attributes": {"name": "Parent"}}
    related = {"rel": "System.LinkTypes.Related", "url": "https://dev.azure.com/ExampleOrg/_apis/wit/workItems/303", "attributes": {"name": "Related"}}
    items = [
        _work_item(300, "Feature", "Boards ingest", relations=[], **{"System.CommentCount": 0, "System.Description": "<p>Epic body</p>"}),
        _work_item(301, "Bug", "Crash", relations=[parent, related], **{"System.CommentCount": 1, "System.Tags": "crash", "Microsoft.VSTS.TCM.ReproSteps": "<p>Open it</p>"}),
        _work_item(302, "User Story", "Import", relations=[parent], **{"System.CommentCount": 0, "Microsoft.VSTS.Common.AcceptanceCriteria": "<p>Works</p>"}),
        _work_item(303, "Task", "Publish", relations=[], **{"System.CommentCount": 0, "System.AssignedTo": {"displayName": "Ada", "uniqueName": "ada@example.com"}}),
    ]
    for item in items:
        item["rev"] = 3
    return items


_COMMENTS = {301: [{"id": 9, "text": "Seen on staging.", "createdBy": {"displayName": "Grace"}, "createdDate": "2026-07-01T10:00:00Z"}]}


class AzureBoardsBatchFetchTests(unittest.TestCase):
    def test_batch_candidates_match_per_item_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_batch, tempfile.TemporaryDirectory() as tmp_item:
            batched = _make_service(tmp_batch)
            batch_mcp = _BatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True, fenced=True)
            batched.mcp_manager = batch_mcp  # type: ignore[assignment]
            per_item = _make_service(tmp_item)
            item_mcp = _NoBatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True)
            per_item.mcp_manager = item_mcp  # type: ignore[assignment]

            from_batch = batched._ingest_azure_boards_candidates("architectos", 10, {"ado_project": "E-AI"})
            from_items = per_item._ingest_azure_boards_candidates("architectos", 10, {"ado_project": "E-AI"})

            self.assertEqual(len(from_batch), 4)
            self.assertEqual(from_batch, from_items)
            batch_tools = [(tool, args.get("action")) for _, tool, args in batch_mcp.calls]
            self.assertEqual(batch_tools.count(("wit_work_item", "get_batch")), 1)
            self.assertEqual(batch_tools.count(("wit_work_item", "get")), 0)
            self.assertEqual(batch_tools.count(("wit_work_item", "list_comments")), 1)  # only #301 has comments
            link_queries = [args for _, tool, args in batch_mcp.calls if tool == "wit_query" and "WorkItemLinks" in str(args.get("wiql"))]
            self.assertEqual(len(link_queries), 1)
            self.assertGreaterEqual(int(link_queries[0].get("top") or 0), 1000)  # the MCP default top=50 would drop links

    def test_batch_with_missing_id_isolates_it_without_per_item_fetches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            fake = _BatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True)
            original_query = fake.call_tool

            def call_tool(server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
                args = dict(arguments or {})
                if tool == "wit_query" and "WorkItemLinks" not in str(args.get("wiql")):
                    return _text({"workItems": [{"id": value} for value in (303, 302, 999, 301, 300)]})  # 999 was deleted meanwhile
                return original_query(server_id, tool, arguments, timeout)

            fake.call_tool = call_tool  # type: ignore[method-assign]
            service.mcp_manager = fake  # type: ignore[assignment]

            candidates = service._ingest_azure_boards_candidates("architectos", 10, {"ado_project": "E-AI"})

            self.assertEqual([int(item["metadata"]["work_item_id"]) for item in candidates], [303, 302, 301, 300])
            actions = [args.get("action") for _, tool, args in fake.calls if tool == "wit_work_item"]
            self.assertEqual(actions.count("get"), 0)  # one bad id must not turn 200 items into 200 slow calls
            self.assertLessEqual(actions.count("get_batch"), 7)  # bisection: 5 ids -> about 2*log2(5) calls

    def test_transient_batch_error_is_retried_then_defers_chunk_instead_of_per_item_fetch(self) -> None:
        class _FlakyBatchMCP(_BatchBoardsMCP):
            def __init__(self, *args: Any, failing_calls: set[int], **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.failing_calls = failing_calls
                self.batch_calls = 0

            def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
                if tool == "wit_work_item" and dict(arguments or {}).get("action") == "get_batch":
                    self.batch_calls += 1
                    if self.batch_calls in self.failing_calls:
                        self.calls.append((server_id, tool, dict(arguments or {})))
                        return {"result": {"content": [{"type": "text", "text": "Error retrieving work items: Request timeout: /Fsight1/_apis/Location"}], "isError": True}}
                return super().call_tool(server_id, tool, arguments, timeout)

        # Batches of two: the first batch succeeds, so the server does support get_batch.
        for failing_calls, expected_count, expected_batch_calls in (({2}, 4, 3), ({2, 3}, 2, 3)):
            with tempfile.TemporaryDirectory() as tmp, mock.patch("backend.architectos.azure_boards_sync._ADO_BATCH_SIZE", 2):
                service = _make_service(tmp)
                fake = _FlakyBatchMCP(_board_items(), _COMMENTS, envelope_comments=True, failing_calls=failing_calls)
                service.mcp_manager = fake  # type: ignore[assignment]

                result = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})

                actions = [args.get("action") for _, tool, args in fake.calls if tool == "wit_work_item"]
                self.assertEqual(result["count"], expected_count)
                self.assertEqual(actions.count("get"), 0)  # a flaky batch must not degrade into slow per-item fetches
                self.assertEqual(actions.count("get_batch"), expected_batch_calls)
                if expected_count < 4:
                    logs = [entry for entry in service._memory_ingest_state.get("logs") or []]
                    self.assertTrue(any(entry["level"] == "warn" and "next run" in entry["message"] for entry in logs))

    def test_second_import_skips_unchanged_items_and_refreshes_changed_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            items = _board_items()
            fake = _BatchBoardsMCP(items, _COMMENTS, envelope_comments=True)
            service.mcp_manager = fake  # type: ignore[assignment]
            first = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})
            self.assertEqual(first["count"], 4)

            fake.calls.clear()
            items[1]["rev"] = 4  # #301 changed since the last run
            second = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})

            self.assertEqual([item["metadata"]["work_item_id"] for item in second["imported"]], ["301"])
            self.assertEqual(second["updated"], 1)
            self.assertEqual(second["skipped_unchanged"], 3)
            comment_calls = [args for _, tool, args in fake.calls if args.get("action") == "list_comments"]
            self.assertEqual([args["workItemId"] for args in comment_calls], [301])

    def test_comment_budget_defers_extra_commented_items_to_the_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            items = _board_items()
            items[3]["fields"]["System.CommentCount"] = 1  # #303 and #301 both have comments
            comments = {**_COMMENTS, 303: [{"id": 11, "text": "Done.", "createdBy": {"displayName": "Ada"}, "createdDate": "2026-07-03T10:00:00Z"}]}
            fake = _BatchBoardsMCP(items, comments, envelope_comments=True)
            service.mcp_manager = fake  # type: ignore[assignment]
            payload = {"ado_project": "E-AI", "comment_items": 1}

            first = service._import_azure_boards_to_memory("architectos", 10, dict(payload))
            fake.calls.clear()
            second = service._import_azure_boards_to_memory("architectos", 10, dict(payload))

            # The fake WIQL lists 300..303 in that order, so #301 takes the single comment slot and #303 waits.
            self.assertEqual(sorted(item["metadata"]["work_item_id"] for item in first["imported"]), ["300", "301", "302"])
            self.assertEqual([item["metadata"]["work_item_id"] for item in second["imported"]], ["303"])
            self.assertEqual(second["chunk_nodes"], 1)
            self.assertEqual([args["workItemId"] for _, _, args in fake.calls if args.get("action") == "list_comments"], [303])

    def test_failed_comment_fetch_keeps_comment_chunks_and_retries_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            items = _board_items()
            fake = _BatchBoardsMCP(items, _COMMENTS, envelope_comments=True)
            service.mcp_manager = fake  # type: ignore[assignment]
            service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})
            healthy = fake.call_tool

            def flaky(server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
                if dict(arguments or {}).get("action") == "list_comments":
                    raise MCPError("Request timeout: /_apis/wit/workItems/301/comments")
                return healthy(server_id, tool, arguments, timeout)

            items[1]["rev"] = 4  # #301 edited
            fake.call_tool = flaky  # type: ignore[method-assign]
            service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})
            self.assertEqual(len(self._active_comment_chunks(service)), 1)  # not archived by a failed fetch

            fake.call_tool = healthy  # type: ignore[method-assign]
            third = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})
            self.assertEqual([item["metadata"]["work_item_id"] for item in third["imported"]], ["301"])  # retried
            self.assertEqual(len(self._active_comment_chunks(service)), 1)

    @staticmethod
    def _active_comment_chunks(service: ArchitectOSService) -> list[str]:
        return [
            node.id for node in service.repository.list_nodes()
            if node.status == "active" and dict(node.metadata or {}).get("chunk_role") == "comment"
        ]

    @staticmethod
    def _work_item_edges(service: ArchitectOSService) -> set[tuple[str, str, str]]:
        by_id = {node.id: str(dict(node.metadata or {}).get("work_item_id") or "") for node in service.repository.list_nodes()}
        return {
            (by_id.get(edge.source, ""), by_id.get(edge.target, ""), edge.type)
            for edge in service.repository.list_edges()
            if by_id.get(edge.source) and by_id.get(edge.target) and edge.type in {"parent", "child", "related"}
        }

    def test_relations_between_imported_work_items_become_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            service.mcp_manager = _BatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True)  # type: ignore[assignment]

            service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})

            self.assertEqual(
                self._work_item_edges(service),
                {("301", "300", "parent"), ("301", "303", "related"), ("302", "300", "parent")},
            )

    def test_child_written_before_its_parent_gets_the_parent_edge_later(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            items = _board_items()
            items[0]["fields"]["System.CommentCount"] = 1  # #300 takes the single comment slot
            items[1]["relations"] = []  # #301 (commented) is deferred to the second run
            items[2]["relations"] = [{"rel": "System.LinkTypes.Hierarchy-Reverse", "url": "https://dev.azure.com/ExampleOrg/_apis/wit/workItems/301", "attributes": {"name": "Parent"}}]
            comments = {**_COMMENTS, 300: [{"id": 7, "text": "x", "createdBy": {"displayName": "A"}, "createdDate": "2026-07-01T10:00:00Z"}]}
            service.mcp_manager = _BatchBoardsMCP(items, comments, envelope_comments=True)  # type: ignore[assignment]
            payload = {"ado_project": "E-AI", "comment_items": 1}

            first = service._import_azure_boards_to_memory("architectos", 10, dict(payload))
            second = service._import_azure_boards_to_memory("architectos", 10, dict(payload))

            self.assertNotIn("301", [item["metadata"]["work_item_id"] for item in first["imported"]])
            self.assertEqual([item["metadata"]["work_item_id"] for item in second["imported"]], ["301"])
            self.assertIn(("302", "301", "parent"), self._work_item_edges(service))  # #302 was skipped as unchanged in run 2

    def test_unchanged_rerun_makes_no_link_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            fake = _BatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True)
            service.mcp_manager = fake  # type: ignore[assignment]
            service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})
            fake.calls.clear()

            again = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})

            self.assertEqual(again["skipped_unchanged"], 4)
            self.assertEqual([args for _, tool, args in fake.calls if tool == "wit_query" and "WorkItemLinks" in str(args.get("wiql"))], [])

    def test_transient_error_mentioning_get_batch_is_retried_not_treated_as_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            fake = _BatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True)
            healthy = fake.call_tool
            failures = [1]

            def once(server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
                if dict(arguments or {}).get("action") == "get_batch" and failures:
                    failures.pop()
                    fake.calls.append((server_id, tool, dict(arguments or {})))
                    return {"result": {"content": [{"type": "text", "text": "Request timeout while running get_batch"}], "isError": True}}
                return healthy(server_id, tool, arguments, timeout)

            fake.call_tool = once  # type: ignore[method-assign]
            service.mcp_manager = fake  # type: ignore[assignment]

            result = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})

            actions = [args.get("action") for _, tool, args in fake.calls if tool == "wit_work_item"]
            self.assertEqual(result["count"], 4)
            self.assertEqual((actions.count("get_batch"), actions.count("get")), (2, 0))

    def test_import_reads_full_node_table_a_constant_number_of_times(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            service.mcp_manager = _BatchBoardsMCP(_board_items(), _COMMENTS, envelope_comments=True)  # type: ignore[assignment]
            with mock.patch.object(service.repository, "list_nodes", wraps=service.repository.list_nodes) as list_nodes:
                result = service._import_azure_boards_to_memory("architectos", 10, {"ado_project": "E-AI"})
            self.assertEqual(result["count"], 4)
            full_reads = [call for call in list_nodes.call_args_list if not call.args and not call.kwargs]
            self.assertLessEqual(len(full_reads), 2)  # one snapshot + the relation-linking pass, not per item


def _boards_source(**config: Any) -> dict[str, Any]:
    return {
        "id": "source_boards_test",
        "project_id": "architectos",
        "name": "Azure Boards",
        "kind": "issues",
        "config": {"driver": "mcp", "adapter": "azure-boards", "mcp_server_id": "azure-devops", "ingest_mode": "memory", "enabled": True, **config},
    }


class _SlowSecondItemMCP(_FakeAzureBoardsMCP):
    """Item #302 hangs past the source budget; everything else answers at once."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.released = threading.Event()

    def call_tool(self, server_id: str, tool: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        if tool == "wit_work_item" and args.get("action") == "get" and int(args.get("id") or 0) == 302:
            self.released.wait(5.0)
        return super().call_tool(server_id, tool, arguments, timeout)


class IngestSourceBindingTests(unittest.TestCase):
    def test_source_timeout_salvage_keeps_dict_contract_in_memory_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            fake = _SlowSecondItemMCP(_board_items())
            service.mcp_manager = fake  # type: ignore[assignment]
            warnings: list[str] = []
            upsert = service._upsert_azure_boards_memory_node

            def slow_upsert(*args: Any, **kwargs: Any) -> Any:
                time.sleep(1.0)  # writes outlast the 0.4s grace, so the timeout must salvage
                return upsert(*args, **kwargs)

            try:
                with mock.patch.object(service, "_upsert_azure_boards_memory_node", side_effect=slow_upsert):
                    result = service.ingest_source_binding(
                        _boards_source(), "architectos",
                        {"ado_project": "E-AI", "ingest_mode": "memory", "timeouts": {"azure-boards": {"item": 5, "source": 1}}}, warnings,
                    )
            finally:
                fake.released.set()
                time.sleep(3.0)  # let the abandoned worker finish before the temp dir goes away

            self.assertIsInstance(result, dict)
            self.assertIsInstance(result["imported"], list)
            self.assertTrue(any("source timeout" in warning for warning in warnings))

    def test_unexpected_source_error_becomes_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            service.mcp_manager = _FakeAzureBoardsMCP(_board_items())  # type: ignore[assignment]
            warnings: list[str] = []
            with mock.patch.object(service, "_import_azure_boards_to_memory", side_effect=AttributeError("'list' object has no attribute 'get'")), \
                    self.assertLogs("architectos", level="ERROR") as logs:
                result = service.ingest_source_binding(_boards_source(), "architectos", {"ingest_mode": "memory"}, warnings)

            self.assertEqual(result["imported"], [])
            self.assertTrue(any("Azure Boards" in warning and "has no attribute" in warning for warning in warnings))
            self.assertTrue(any("source_boards_test" in line and "architectos" in line for line in logs.output))

    def test_source_config_timeouts_override_adapter_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            service.mcp_manager = _FakeAzureBoardsMCP(_board_items())  # type: ignore[assignment]
            seen: list[tuple[float, float]] = []

            def record(project_id: str, limit: int, payload: dict[str, Any]) -> dict[str, Any]:
                seen.append((payload["_ingest_item_timeout"], payload["_ingest_source_timeout"]))
                return {"imported": [], "updated": 0}

            with mock.patch.object(service, "_import_azure_boards_to_memory", side_effect=record):
                service.ingest_source_binding(_boards_source(timeouts={"item": 40, "source": 1234}), "architectos", {"ingest_mode": "memory"}, [])
                service.ingest_source_binding(_boards_source(timeouts={"item": 40, "total": 600}), "architectos", {"ingest_mode": "memory"}, [])

            self.assertEqual(seen, [(40.0, 1234.0), (40.0, 600.0)])


class SourceTimeoutDefaultsTests(unittest.TestCase):
    def test_seeded_sources_keep_adapter_default_timeouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            service.mcp_manager = _FakeAzureBoardsMCP(_board_items())  # type: ignore[assignment]
            sources = service.ensure_project_sources("architectos")
            self.assertEqual([source["name"] for source in sources if "timeouts" in dict(source.get("config") or {})], [])
            boards = next(source for source in sources if dict(source.get("config") or {}).get("adapter") == "azure-boards")
            seen: list[tuple[float, float]] = []

            def record(project_id: str, limit: int, payload: dict[str, Any]) -> dict[str, Any]:
                seen.append((payload["_ingest_item_timeout"], payload["_ingest_source_timeout"]))
                return {"imported": [], "updated": 0}

            with mock.patch.object(service, "_import_azure_boards_to_memory", side_effect=record):
                service.ingest_source_binding(boards, "architectos", {"ingest_mode": "memory"}, [])

            self.assertEqual(seen, [service._resolve_ingest_timeouts("azure-boards", {})])

    def test_template_timeouts_written_by_an_old_process_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            service.mcp_manager = _FakeAzureBoardsMCP(_board_items())  # type: ignore[assignment]
            seen: list[tuple[float, float]] = []

            def record(project_id: str, limit: int, payload: dict[str, Any]) -> dict[str, Any]:
                seen.append((payload["_ingest_item_timeout"], payload["_ingest_source_timeout"]))
                return {"imported": [], "updated": 0}

            with mock.patch.object(service, "_import_azure_boards_to_memory", side_effect=record):
                for template in ({"item": 25, "source": 180}, {"item": 25, "total": 180}):
                    service.ingest_source_binding(_boards_source(timeouts=template), "architectos", {"ingest_mode": "memory"}, [])

            default = service._resolve_ingest_timeouts("azure-boards", {})
            self.assertEqual(seen, [default, default])

    def test_request_timeouts_beat_source_config_for_non_mcp_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            source = {"id": "source_chat_test", "project_id": "architectos", "name": "Chat", "kind": "chat",
                      "config": {"driver": "chat", "enabled": True, "timeouts": {"item": 40, "source": 1234}}}
            resolved: list[tuple[float, float]] = []
            original = service._with_ingest_timeouts

            def spy(source_key: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
                timed = original(source_key, payload)
                resolved.append((timed["_ingest_item_timeout"], timed["_ingest_source_timeout"]))
                return timed

            with mock.patch.object(service, "_with_ingest_timeouts", side_effect=spy):
                service.ingest_source_binding(source, "architectos", {"ingest_mode": "candidates", "timeouts": {"chat": {"item": 7, "source": 70}}}, [])
                service.ingest_source_binding(source, "architectos", {"ingest_mode": "candidates"}, [])

            self.assertEqual(resolved, [(7.0, 70.0), (40.0, 1234.0)])

    def test_migration_drops_only_the_template_timeouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = _make_service(tmp)
            repository = service.repository
            template = {"id": "s_template", "project_id": "architectos", "kind": "chat", "config": {"driver": "chat", "timeouts": {"item": 25, "source": 180}}}
            custom = {"id": "s_custom", "project_id": "architectos", "kind": "chat", "config": {"driver": "chat", "timeouts": {"item": 25, "source": 1800}}}
            with repository._connect() as conn:
                for source in (template, custom):
                    conn.execute(
                        "INSERT OR REPLACE INTO sources(id, project_id, name, kind, created_at, updated_at, payload) VALUES (?,?,?,?,?,?,?)",
                        (source["id"], "architectos", source["id"], "chat", "2026-01-01", "2026-01-01", json.dumps(source)),
                    )
                conn.execute("PRAGMA user_version=9")

            repository._migrate()

            self.assertNotIn("timeouts", repository.get_source("s_template").config)
            self.assertEqual(repository.get_source("s_custom").config["timeouts"], {"item": 25, "source": 1800})
            with repository._connect() as conn:
                self.assertGreaterEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)


class RescanResilienceTests(unittest.TestCase):
    def test_failing_project_does_not_stop_rescan_of_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ArchitectOSService(Path(tmp))
            projects = [SimpleNamespace(id="p1", name="E-AI", root_path=""), SimpleNamespace(id="p2", name="Lexora", root_path="")]

            def ingest(payload: dict[str, Any]) -> dict[str, Any]:
                if payload["project_id"] == "p1":
                    raise AttributeError("'list' object has no attribute 'get'")
                return {"count": 2, "warnings": []}

            with mock.patch.object(service, "_projects_for_memory_rescan", return_value=projects), \
                    mock.patch.object(service, "_default_rescan_bindings", return_value=[]), \
                    mock.patch.object(service, "ingest_memory", side_effect=ingest), \
                    self.assertLogs("architectos.service", level="ERROR"):
                result = service.rescan_memory_sources({"all_projects": True})

            self.assertEqual([item["project_id"] for item in result["projects"]], ["p2"])
            self.assertEqual(result["count"], 2)
            self.assertTrue(any(warning.startswith("E-AI:") and "has no attribute" in warning for warning in result["warnings"]))


if __name__ == "__main__":
    unittest.main()
