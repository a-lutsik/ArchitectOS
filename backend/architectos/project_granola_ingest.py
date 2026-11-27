"""Granola meeting candidate ingest for project memory.

Split out of ``project_scan_service``. Composed into ``ProjectScanServiceMixin``.
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import date, timedelta
from re import Pattern
from typing import Any

from .mcp import MCPError
from .models import stable_id

_LOG = logging.getLogger("architectos.service")

# Official Granola MCP list_meetings returns only the last 7 days unless a range is given;
# an open-ended start asks for the whole history the Granola plan exposes.
GRANOLA_HISTORY_START = "2000-01-01"
# list_meetings page cap on the free plan (paid plans allow 200).
GRANOLA_LIST_PAGE_SIZE = 100
# Official Granola MCP: get_meetings.meeting_ids maxItems = 10.
GRANOLA_DETAIL_CHUNK = 10
# Seconds kept free at the end of the source budget to build the chunk's candidates.
GRANOLA_BUILD_RESERVE = 1.0
# Schema/argument rejections (JSON-RPC invalid params, tool input validation) — not network or auth failures.
GRANOLA_ARGUMENT_REJECTION = re.compile(
    r"-32602|invalid (?:params|arguments?)|input validation|unrecognized key|unknown (?:argument|parameter|property|key)"
    r"|additional propert|unexpected (?:argument|keyword|property)",
    re.IGNORECASE,
)


class ProjectGranolaIngestMixin:
    """Granola MCP meeting listing, detail fetch, and candidate building."""

    def _ingest_granola_candidates(
        self,
        project_id: str,
        limit: int,
        payload: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        payload = payload or {}
        config = config or {}
        if "_ingest_source_deadline" not in payload:
            payload = self._with_ingest_timeouts("granola", payload)
        item_timeout = self._ingest_item_timeout(payload, 30)
        since = self._granola_since(config)
        rules = self._granola_exclusion_rules(config.get("exclude"))
        _LOG.info(
            "Granola: listing meetings since %s (limit=%d, exclusion rules: keywords=%s participants=%s)",
            since, limit, bool(rules.get("keywords")), bool(rules.get("participants")),
        )
        meetings, fallback, excluded = self._granola_list_meetings(
            since, limit, rules, item_timeout=item_timeout, payload=payload
        )
        if not meetings:
            self._granola_log_excluded_total(excluded)
            if not fallback:
                return []
            # Unparsed text has no attendee/title structure: apply every rule to the whole text.
            fallback_meeting = {"title": "Recent Granola meetings"}
            rule = ""
            for kind, key in (("participant", "participants"), ("keyword", "keywords")):
                if key in rules and rules[key].search(fallback):
                    rule = f"{kind} rule in unparsed listing"
                    break
            if rule:
                self._granola_log_exclusion(fallback_meeting, rule)
                self._granola_log_excluded_total(excluded + 1)
                return []
            return [self._granola_text_candidate(project_id, "recent-meetings", "Recent Granola meetings", fallback)]
        candidates: list[dict[str, Any]] = []
        # Shared list: a source timeout salvages the candidates built so far.
        self._set_ingest_partial(payload, candidates)
        thin = 0
        processed = 0
        position = 0
        deferred: list[str] = []
        # Build candidates per detail chunk, so a source timeout keeps every meeting already detailed.
        for offset in range(0, len(meetings), GRANOLA_DETAIL_CHUNK):
            if self._ingest_deadline_expired(payload, "granola"):
                break
            chunk = meetings[offset : offset + GRANOLA_DETAIL_CHUNK]
            detailed = self._granola_meeting_details(chunk, item_timeout=item_timeout, payload=payload)
            by_id = {self._granola_meeting_id(item): item for item in detailed if self._granola_meeting_id(item)}
            merged = [self._merge_granola_meeting(item, by_id.get(self._granola_meeting_id(item))) for item in chunk]
            if rules.get("keywords"):
                # Keyword rules need the notes: a meeting whose details failed waits for the next run.
                missing = [self._granola_meeting_id(item) or "-" for item in merged if self._granola_meeting_id(item) not in by_id]
                deferred.extend(missing)
                merged = [item for item in merged if self._granola_meeting_id(item) in by_id]
            # Summary/notes arrive only with details: re-check before transcripts and candidates.
            merged, dropped = self._granola_drop_excluded(merged, rules)
            excluded += dropped
            if self._granola_attach_transcripts(merged, item_timeout=item_timeout, payload=payload):
                # A transcript can carry an excluded keyword too.
                merged, dropped = self._granola_drop_excluded(merged, rules)
                excluded += dropped
            for meeting in merged:
                candidate = self._granola_meeting_candidate(project_id, meeting, position)
                position += 1
                if candidate:
                    if len(str(candidate.get("text") or "")) < 220:
                        thin += 1
                    candidates.append(candidate)
            processed = offset + len(chunk)
        self._granola_log_excluded_total(excluded)
        if deferred:
            message = f"Granola: details unavailable for {len(deferred)} meeting(s), deferred to the next run because keyword rules need their notes: ids={', '.join(deferred[:20])}"
            _LOG.warning(message)
            self._log_ingest(message, level="warn", source="granola")
        if processed < len(meetings):
            message = f"Granola: source budget reached after {processed}/{len(meetings)} meeting(s); {len(candidates)} candidate(s) kept"
            _LOG.warning(message)
            self._log_ingest(message, level="warn", source="granola")
        if thin and candidates:
            self._log_ingest(
                f"Granola: {thin}/{len(candidates)} meeting(s) still thin after get_meetings — notes/summary may be empty in Granola MCP",
                level="warn",
                source="granola",
            )
        return candidates

    def _granola_list_meetings(
        self,
        since: str,
        limit: int,
        rules: dict[str, Pattern[str]],
        *,
        item_timeout: float,
        payload: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], str, int]:
        """Page through list_meetings over [since, tomorrow]; returns (kept, unparsed text fallback, excluded)."""
        # Tomorrow absorbs the host/Granola timezone skew; future meeting notes do not exist.
        arguments: dict[str, Any] = {
            "from_date": since,
            "to_date": (date.today() + timedelta(days=1)).isoformat(),
            "limit": min(GRANOLA_LIST_PAGE_SIZE, limit),
        }
        kept: list[dict[str, Any]] = []
        seen: set[str] = set()
        excluded = 0
        pages = 0
        cursor = ""
        while len(kept) < limit and not self._ingest_deadline_expired(payload, "granola"):
            page_arguments = {**arguments, "cursor": cursor} if cursor else arguments
            try:
                result = self._granola_list_page(page_arguments, item_timeout)
            except MCPError as exc:
                if pages:
                    # Keep what earlier pages delivered; the source is reported as partial.
                    message = f"Granola: list_meetings page {pages + 1} failed ({exc}) — continuing with {len(kept)} meeting(s) from earlier pages"
                    _LOG.warning(message)
                    self._log_ingest(message, level="warn", source="granola")
                    warnings = payload.get("_ingest_warnings")
                    if isinstance(warnings, list):
                        warnings.append(message)
                    break
                if pages or not arguments or not GRANOLA_ARGUMENT_REJECTION.search(str(exc)):
                    raise
                # Another Granola MCP without range/paging support: fall back to its default listing once.
                _LOG.warning("Granola MCP rejected history arguments, falling back to last-7-days listing: %s", exc)
                self._log_ingest(
                    f"Granola MCP rejected history arguments, falling back to last-7-days listing ({exc})",
                    level="warn",
                    source="granola",
                )
                arguments = {}
                continue
            page = self._granola_meetings_from_tool_result(result)
            pages += 1
            if pages == 1:
                text = self._granola_text_from_tool_result(result)
                if "<access_notice" in text:
                    _LOG.warning("Granola: list_meetings returned an access_notice — the Granola plan limits the history available over MCP")
                    self._log_ingest(
                        "Granola: the Granola plan limits meeting history over MCP (access_notice) — older meetings are not returned",
                        level="warn",
                        source="granola",
                    )
                if not page:
                    # An empty <meetings_data> (or a bare plan notice) is a valid empty listing, not text to import.
                    rest = re.sub(r"<access_notice\b.*?</access_notice>", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
                    data = re.search(r"<meetings_data\b([^>]*)>(.*?)</meetings_data>", rest, re.IGNORECASE | re.DOTALL)
                    declared = re.search(r'\bcount="(\d+)"', data.group(1)) if data else None
                    if data and (data.group(2).strip() or (declared and int(declared.group(1)) > 0)):
                        _LOG.warning(
                            "Granola: list_meetings returned <meetings_data> (count=%s, %d chars) but no meeting could be parsed",
                            declared.group(1) if declared else "?", len(data.group(2)),
                        )
                        self._log_ingest("Granola: <meetings_data> had content but no meeting could be parsed", level="warn", source="granola")
                    return [], "" if not rest or "<meetings_data" in rest else text, 0
            fresh: list[dict[str, Any]] = []
            for meeting in page:
                key = self._granola_meeting_id(meeting) or str(meeting.get("title") or "")
                if key and key not in seen:
                    seen.add(key)
                    fresh.append(meeting)
            page_kept, dropped = self._granola_drop_excluded(fresh, rules)
            kept.extend(page_kept)
            excluded += dropped
            next_cursor = self._granola_next_cursor(result)
            _LOG.debug("Granola: list page %d · %d new · %d kept · next_cursor=%s", pages, len(fresh), len(page_kept), bool(next_cursor))
            if not fresh or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        self._log_ingest(
            f"Granola: listed {len(seen)} meeting(s) since {since} in {pages} page(s), {len(kept[:limit])} kept",
            source="granola",
        )
        return kept[:limit], "", excluded

    def _granola_list_page(self, arguments: dict[str, Any], item_timeout: float) -> Any:
        listed = self.mcp_manager.call_tool("granola", "list_meetings", arguments, timeout=item_timeout)
        result = listed.get("result") or listed
        if isinstance(result, dict) and result.get("isError"):
            raise MCPError(self._granola_text_from_tool_result(result) or "list_meetings returned an error")
        return result

    def _granola_next_cursor(self, result: Any) -> str:
        for payload in self._granola_payloads(result):
            if not isinstance(payload, dict):
                continue
            pagination = payload.get("pagination")
            for holder in (payload, pagination if isinstance(pagination, dict) else {}):
                cursor = str(holder.get("next_cursor") or holder.get("nextCursor") or "").strip()
                if cursor:
                    return cursor
        match = re.search(r'<pagination\b[^>]*\bnext_cursor="([^"]*)"', self._granola_text_from_tool_result(result), re.IGNORECASE)
        return html.unescape(match.group(1)).strip() if match else ""

    @staticmethod
    def _granola_since(config: dict[str, Any]) -> str:
        since = str(config.get("since") or "").strip()
        if not since:
            return GRANOLA_HISTORY_START
        try:
            date.fromisoformat(since[:10])
        except ValueError:
            raise ValueError(f"Granola source config 'since' must be an ISO date (YYYY-MM-DD), got {since!r}") from None
        return since

    @staticmethod
    def _granola_exclusion_rules(raw: Any) -> dict[str, Pattern[str]]:
        """Compile ``config.exclude`` {"keywords": [...], "participants": [...]} into word-start, case-insensitive patterns."""
        if raw in (None, "", {}):
            return {}
        if not isinstance(raw, dict):
            raise ValueError("Granola source config 'exclude' must be an object with 'keywords' and/or 'participants' lists")
        rules: dict[str, Pattern[str]] = {}
        for key in ("keywords", "participants"):
            values = raw.get(key) or []
            terms = [str(value).strip() for value in ([values] if isinstance(values, str) else values) if str(value).strip()]
            if terms:
                # Word-start match: "Татьян" also covers "Татьяной", "A2A" does not hit "MA2A" but hits "proj_A2A".
                rules[key] = re.compile(r"(?<![^\W_])(?:" + "|".join(re.escape(term) for term in terms) + ")", re.IGNORECASE)
        return rules

    def _granola_exclusion_match(self, meeting: dict[str, Any], rules: dict[str, Pattern[str]]) -> str:
        if not rules:
            return ""
        title = self._first_granola_value(meeting, ["title", "name", "summary_title"], max_len=300)
        participants = rules.get("participants")
        if participants:
            people = meeting.get("attendees") or meeting.get("participants") or meeting.get("people") or meeting.get("known_participants") or []
            attendees = "; ".join(
                " ".join(str(person.get(key) or "") for key in ("name", "email")) if isinstance(person, dict) else str(person)
                for person in (people if isinstance(people, list) else [people])
            )
            for field, text in (("attendees", attendees), ("title", title)):
                found = participants.search(text)
                if found:
                    # The matched term is a person's name: callers log the rule kind and field, never the term.
                    return f"participant rule in {field}"
        keywords = rules.get("keywords")
        if keywords:
            fields = (
                ("title", title),
                ("note headers", self._granola_joined_value(meeting.get("note_headers"))),
                ("summary", self._first_granola_value(meeting, ["summary", "ai_summary", "overview", "description", "summarized_notes", "enhanced_notes", "meeting_summary", "notes_markdown"], max_len=0)),
                ("notes", self._first_granola_value(meeting, ["private_notes", "notes", "note", "content", "text", "body"], max_len=0)),
                ("decisions", self._granola_joined_value(meeting.get("decisions") or meeting.get("decision"))),
                ("action items", self._granola_joined_value(meeting.get("action_items") or meeting.get("actions") or meeting.get("next_steps") or meeting.get("todos"))),
                ("transcript", self._first_granola_value(meeting, ["transcript", "raw_transcript"], max_len=0)),
            )
            for field, text in fields:
                found = keywords.search(text)
                if found:
                    return f"keyword rule in {field}"
        return ""

    def _granola_drop_excluded(self, meetings: list[dict[str, Any]], rules: dict[str, Pattern[str]]) -> tuple[list[dict[str, Any]], int]:
        if not rules:
            return meetings, 0
        kept: list[dict[str, Any]] = []
        for meeting in meetings:
            rule = self._granola_exclusion_match(meeting, rules)
            if rule:
                self._granola_log_exclusion(meeting, rule)
            else:
                kept.append(meeting)
        return kept, len(meetings) - len(kept)

    def _granola_log_exclusion(self, meeting: dict[str, Any], rule: str) -> None:
        # Titles often carry people's full names: name the meeting by id and date only.
        meeting_id = self._granola_meeting_id(meeting) or "-"
        started_at = self._first_granola_value(meeting, ["start_time", "started_at", "created_at", "date", "updated_at"], max_len=60) or "-"
        _LOG.info("Granola: excluded meeting id=%s date=%s rule=%s", meeting_id, started_at, rule)
        self._log_ingest(f"Granola: excluded meeting id={meeting_id} ({started_at}) — {rule}", source="granola")

    def _granola_log_excluded_total(self, excluded: int) -> None:
        if excluded:
            _LOG.info("Granola: %d meeting(s) excluded by rules", excluded)
            self._log_ingest(f"Granola: {excluded} meeting(s) excluded by rules", source="granola")

    def _merge_granola_meeting(self, base: dict[str, Any], detailed: dict[str, Any] | None) -> dict[str, Any]:
        if not detailed:
            return dict(base)
        merged = dict(base)
        for key, value in detailed.items():
            if value in (None, "", [], {}):
                continue
            if key in merged and merged.get(key) not in (None, "", [], {}) and key in {"id", "title", "date", "start_time"}:
                continue
            merged[key] = value
        return merged

    def _granola_meeting_details(
        self,
        meetings: list[dict[str, Any]],
        *,
        item_timeout: float = 30.0,
        payload: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        ids = [meeting_id for meeting_id in (self._granola_meeting_id(item) for item in meetings) if meeting_id]
        if not ids:
            return []
        detailed: list[dict[str, Any]] = []
        for offset in range(0, len(ids), GRANOLA_DETAIL_CHUNK):
            if self._ingest_deadline_expired(payload, "granola"):
                break
            chunk = ids[offset : offset + GRANOLA_DETAIL_CHUNK]
            page = self._granola_fetch_meeting_details_chunk(chunk, item_timeout=item_timeout)
            if page:
                detailed.extend(page)
            else:
                # Fall back to one-by-one when batch chunk fails.
                for meeting_id in chunk:
                    if self._ingest_deadline_expired(payload, "granola"):
                        break
                    page = self._granola_fetch_meeting_details_chunk([meeting_id], item_timeout=item_timeout)
                    if page:
                        detailed.extend(page)
        return detailed

    def _granola_fetch_meeting_details_chunk(
        self,
        meeting_ids: list[str],
        *,
        item_timeout: float = 30.0,
    ) -> list[dict[str, Any]]:
        for arguments in (
            {"meeting_ids": meeting_ids},
            {"ids": meeting_ids},
            {"meeting_id": meeting_ids[0]} if len(meeting_ids) == 1 else None,
            {"id": meeting_ids[0]} if len(meeting_ids) == 1 else None,
        ):
            if not arguments:
                continue
            try:
                result = self.mcp_manager.call_tool("granola", "get_meetings", arguments, timeout=item_timeout)
            except MCPError:
                continue
            detailed = self._granola_meetings_from_tool_result(result.get("result") or result)
            if detailed:
                return detailed
        return []

    def _granola_attach_transcripts(
        self,
        meetings: list[dict[str, Any]],
        *,
        item_timeout: float = 30.0,
        payload: dict[str, Any] | None = None,
    ) -> int:
        """Paid-plan enrichment: pull transcripts when notes/summary are still thin; returns how many were attached.

        Optional work: it stops while the source budget still leaves time to build the candidates.
        """
        attached = 0
        for meeting in meetings:
            remaining = self._ingest_deadline_remaining(payload)
            if remaining is not None and remaining <= GRANOLA_BUILD_RESERVE:
                _LOG.debug("Granola: source budget nearly spent, skipping remaining transcripts")
                return attached
            meeting_id = self._granola_meeting_id(meeting)
            if not meeting_id:
                continue
            if self._granola_meeting_body_richness(meeting) >= 280:
                continue
            if str(meeting.get("transcript") or "").strip():
                continue
            for arguments in ({"meeting_id": meeting_id}, {"id": meeting_id}, {"meeting_ids": [meeting_id]}):
                remaining = self._ingest_deadline_remaining(payload)
                if remaining is not None and remaining <= GRANOLA_BUILD_RESERVE:
                    break
                try:
                    result = self.mcp_manager.call_tool(
                        "granola",
                        "get_meeting_transcript",
                        arguments,
                        # Capped by the source budget: a hung call must not run past the deadline.
                        timeout=self._ingest_call_timeout(payload, item_timeout),
                    )
                except MCPError:
                    continue
                text = self._granola_text_from_tool_result(result.get("result") or result)
                transcript = self._first_granola_value(
                    {"transcript": text, **(result.get("result") if isinstance(result.get("result"), dict) else {})},
                    ["transcript", "text", "content"],
                ) or text
                if transcript.strip():
                    meeting["transcript"] = transcript.strip()
                    attached += 1
                    break
        return attached

    def _granola_meeting_body_richness(self, meeting: dict[str, Any]) -> int:
        chunks = [
            self._first_granola_value(meeting, ["summary", "ai_summary", "overview", "description", "summarized_notes", "enhanced_notes", "notes_markdown"]),
            self._first_granola_value(meeting, ["private_notes", "notes", "note", "content", "text"]),
            self._granola_joined_value(meeting.get("decisions") or meeting.get("decision")),
            self._granola_joined_value(meeting.get("action_items") or meeting.get("actions") or meeting.get("next_steps") or meeting.get("todos")),
        ]
        return sum(len(chunk) for chunk in chunks if chunk)

    def _granola_meeting_candidate(self, project_id: str, meeting: dict[str, Any], index: int) -> dict[str, Any] | None:
        # A meeting without an id has none: its listing position only keys its review card.
        meeting_id = self._granola_meeting_id(meeting)
        title = self._first_granola_value(meeting, ["title", "name", "summary_title"], max_len=300) or f"Granola meeting {index + 1}"
        started_at = self._first_granola_value(meeting, ["start_time", "started_at", "created_at", "date", "updated_at"], max_len=120)
        attendees = self._granola_joined_value(meeting.get("attendees") or meeting.get("participants") or meeting.get("people") or meeting.get("known_participants"))
        summary = self._first_granola_value(
            meeting,
            ["summary", "ai_summary", "overview", "description", "summarized_notes", "enhanced_notes", "meeting_summary", "notes_markdown"],
            max_len=10000,
        )
        private_notes = self._first_granola_value(meeting, ["private_notes", "notes", "note", "content", "text", "body"], max_len=8000)
        decisions = self._granola_joined_value(meeting.get("decisions") or meeting.get("decision"))
        actions = self._granola_joined_value(meeting.get("action_items") or meeting.get("actions") or meeting.get("next_steps") or meeting.get("todos"))
        transcript = self._first_granola_value(meeting, ["transcript", "raw_transcript"], max_len=12000)
        parts = [f"Granola meeting: {title}"]
        if started_at:
            parts.append(f"Date: {started_at}")
        if attendees:
            parts.append(f"Attendees: {attendees}")
        if summary:
            parts.append(f"Summary:\n{summary}")
        if private_notes and private_notes.strip() != summary.strip():
            parts.append(f"Notes:\n{private_notes}")
        if decisions:
            parts.append(f"Decisions:\n{decisions}")
        if actions:
            parts.append(f"Action Items:\n{actions}")
        if transcript:
            # Keep a useful excerpt even when summary exists — often more concrete than the AI stub.
            excerpt_limit = 3500 if self._granola_meeting_body_richness(meeting) < 280 else 1600
            parts.append(f"Transcript excerpt:\n{transcript[:excerpt_limit]}")
        text = "\n\n".join(parts).strip()
        if len(text) < 4:
            return None
        source_ref = str(meeting.get("url") or meeting.get("href") or meeting_id)
        richness = self._granola_meeting_body_richness(meeting) + min(len(transcript), 800)
        confidence = 0.86 if richness >= 400 else 0.74 if richness >= 180 else 0.58
        # The card is keyed like the meeting's origin: its id, else its url; only a meeting with neither falls back to its position.
        card_key = meeting_id or source_ref or f"meeting-{index}"
        return {
            "id": stable_id("candidate", project_id, "granola", card_key),
            "project_id": project_id,
            "source_type": "granola",
            "source_ref": source_ref,
            "label": f"Granola: {title}"[:180],
            "type": "Meeting",
            "scope": "project",
            "text": text[:12000],
            "confidence": confidence,
            "metadata": {
                "template": "granola_meeting",
                "meeting_id": meeting_id,
                "meeting_title": title,
                "meeting_date": started_at,
                "granola_url": str(meeting.get("url") or meeting.get("href") or ""),
                "attendees": attendees,
                "has_summary": bool(summary),
                "has_notes": bool(private_notes),
                "has_transcript": bool(transcript),
                "richness": richness,
                "source": "granola_mcp",
            },
        }

    def _granola_text_candidate(self, project_id: str, source_ref: str, title: str, text: str) -> dict[str, Any]:
        body = f"Granola meeting import: {title}\n\n{text}"
        return {
            "id": stable_id("candidate", project_id, "granola", source_ref),
            "project_id": project_id,
            "source_type": "granola",
            "source_ref": source_ref,
            "label": f"Granola: {title}"[:180],
            "type": "Meeting",
            "scope": "project",
            "text": body[:3000],
            "confidence": 0.58,
            "metadata": {"template": "granola_text", "source": "granola_mcp"},
        }

    def _granola_meetings_from_tool_result(self, result: Any) -> list[dict[str, Any]]:
        meetings: list[dict[str, Any]] = []
        for payload in self._granola_payloads(result):
            meetings.extend(self._granola_meetings_from_payload(payload))
        return meetings

    def _granola_meetings_from_payload(self, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [dict(item) for item in payload if isinstance(item, dict)]
        if not isinstance(payload, dict):
            return []
        for key in ("meetings", "items", "results", "data", "notes"):
            value = payload.get(key)
            if isinstance(value, list):
                return [dict(item) for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                nested = self._granola_meetings_from_payload(value)
                if nested:
                    return nested
        if any(key in payload for key in ("id", "meeting_id", "title", "name", "summary", "notes")):
            return [payload]
        return []

    def _granola_payloads(self, result: Any) -> list[Any]:
        payloads: list[Any] = []
        if isinstance(result, dict):
            if "structuredContent" in result:
                payloads.append(result["structuredContent"])
            content = result.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        payloads.extend(self._granola_payloads_from_text(str(item.get("text") or "")))
                    elif isinstance(item, dict):
                        payloads.append(item)
            payloads.append(result)
        elif isinstance(result, list):
            payloads.extend(result)
        elif isinstance(result, str):
            payloads.extend(self._granola_payloads_from_text(result))
        return payloads

    def _granola_payloads_from_text(self, text: str) -> list[Any]:
        stripped = text.strip()
        if not stripped:
            return []
        xml_meetings = self._granola_meetings_from_xml(stripped)
        if xml_meetings:
            return [{"meetings": xml_meetings}]
        try:
            return [json.loads(stripped)]
        except json.JSONDecodeError:
            return [{"text": stripped}]

    def _granola_meetings_from_xml(self, text: str) -> list[dict[str, Any]]:
        """Parse Granola MCP list/get_meetings XML payload into meeting dicts."""
        if "<meeting" not in text:
            return []
        meetings: list[dict[str, Any]] = []
        pattern = re.compile(
            r'<meeting\b([^>]*)>(.*?)</meeting>',
            re.IGNORECASE | re.DOTALL,
        )
        attr_pattern = re.compile(r'([A-Za-z_:][\w:.-]*)\s*=\s*"([^"]*)"')
        for match in pattern.finditer(text):
            attrs = {key.lower(): html.unescape(value) for key, value in attr_pattern.findall(match.group(1) or "")}
            body = match.group(2) or ""
            meeting: dict[str, Any] = {
                "id": attrs.get("id") or "",
                "title": attrs.get("title") or attrs.get("name") or "",
                "date": attrs.get("date") or attrs.get("start_time") or "",
                "start_time": attrs.get("date") or attrs.get("start_time") or "",
                "url": attrs.get("url") or attrs.get("href") or "",
            }
            participants = self._granola_xml_tag_text(body, "known_participants") or self._granola_xml_tag_text(body, "participants")
            if participants:
                meeting["attendees"] = [line.strip(" -•\t") for line in participants.splitlines() if line.strip()]
            headers = self._granola_xml_tag_text(body, "note_headers")
            if headers:
                meeting["note_headers"] = [line.strip(" -•\t") for line in headers.splitlines() if line.strip()]
            summary = self._granola_xml_tag_text(body, "summary") or self._granola_xml_tag_text(body, "summarized_notes") or self._granola_xml_tag_text(body, "enhanced_notes")
            if summary:
                meeting["summary"] = summary
            notes = (
                self._granola_xml_tag_text(body, "private_notes")
                or self._granola_xml_tag_text(body, "notes")
                or self._granola_xml_tag_text(body, "notes_markdown")
            )
            if notes:
                meeting["private_notes"] = notes
            decisions = self._granola_xml_tag_text(body, "decisions")
            if decisions:
                meeting["decisions"] = [line.strip(" -•\t") for line in decisions.splitlines() if line.strip()]
            actions = self._granola_xml_tag_text(body, "action_items") or self._granola_xml_tag_text(body, "actions")
            if actions:
                meeting["action_items"] = [line.strip(" -•\t") for line in actions.splitlines() if line.strip()]
            transcript = self._granola_xml_tag_text(body, "transcript") or self._granola_xml_tag_text(body, "raw_transcript")
            if transcript:
                meeting["transcript"] = transcript
            if meeting["id"] or meeting["title"]:
                meetings.append(meeting)
        return meetings

    def _granola_xml_tag_text(self, body: str, tag: str) -> str:
        match = re.search(
            rf"<{tag}\b[^>]*>(.*?)</{tag}>",
            body,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return ""
        return html.unescape(re.sub(r"\s+\n", "\n", match.group(1))).strip()

    def _granola_text_from_tool_result(self, result: Any) -> str:
        chunks: list[str] = []
        if isinstance(result, dict):
            for item in result.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text" and str(item.get("text") or "").strip():
                    chunks.append(str(item.get("text")).strip())
            for key in ("text", "summary", "notes"):
                if str(result.get(key) or "").strip():
                    chunks.append(str(result.get(key)).strip())
        elif isinstance(result, str):
            chunks.append(result.strip())
        return "\n\n".join(dict.fromkeys(chunk for chunk in chunks if chunk))

    def _granola_meeting_id(self, meeting: dict[str, Any]) -> str:
        return str(meeting.get("id") or meeting.get("meeting_id") or meeting.get("note_id") or meeting.get("document_id") or "").strip()

    def _first_granola_value(self, payload: dict[str, Any], keys: list[str], *, max_len: int = 12000) -> str:
        # Keep body fields (summary/notes/transcript) usable for memory; callers may pass a smaller max_len for titles.
        for key in keys:
            value = payload.get(key)
            if isinstance(value, (dict, list)):
                value = self._granola_joined_value(value)
            if str(value or "").strip():
                text = str(value).strip()
                return text[:max_len] if max_len > 0 else text
        return ""

    def _granola_joined_value(self, value: Any) -> str:
        if isinstance(value, list):
            parts = []
            for item in value:
                if isinstance(item, dict):
                    parts.append(str(item.get("name") or item.get("email") or item.get("text") or item.get("title") or item))
                else:
                    parts.append(str(item))
            return "; ".join(part.strip() for part in parts if part.strip())[:1400]
        if isinstance(value, dict):
            return "; ".join(f"{key}: {item}" for key, item in value.items() if str(item).strip())[:1400]
        return str(value or "").strip()[:1400]
