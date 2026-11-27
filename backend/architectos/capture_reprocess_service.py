"""One pass of the ``auto`` capture rules over the atoms an earlier ``review`` mode left in the queue.

Every open capture atom (``CHAT_AUTO_ACCEPT_TEMPLATES``, not waiting for a retry) is
decided once, in ``(created_at, id)`` order, by the same ``_maybe_auto_accept_chat_candidate``
a live turn runs, under the candidate's own project. A dry run (the default) plays the
pass on a copy of the database and returns its plan; an apply backs the database up
first, holds a lease no second run can take, and re-checks the mode and renews the lease
before every row. The duplicate flags of open cards are refreshed once per project at the
end of an apply, not after every write (one refresh reads every node).
Repository access and the auto-capture path are reached through ``self`` via the MRO
on :class:`ArchitectOSService`.
"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

from .candidate_identity import AUTO_CAPTURE_MODE

_LOG = logging.getLogger("architectos.service")
CAPTURE_REPROCESS_LEASE = "capture_reprocess_lock"
# Far longer than a batch with judge calls; a run that died without releasing its lease frees it after this.
CAPTURE_REPROCESS_LEASE_S = 15 * 60


def index_is_current(index: dict[str, int]) -> bool:
    """The dedup index pass finished: no batch hit the lock and no row is left outdated."""
    return not index["locked"] and not index["remaining"]


class CaptureReprocessMixin:
    """The one-time reprocessing of the old capture queue (``reprocess_capture_queue``)."""

    def reprocess_capture_queue(self, *, dry_run: bool = True, limit: int | None = None, batch: int = 100) -> dict[str, Any]:
        """Decide the open capture atoms by the ``auto`` rules; a dry run writes nothing and returns the plan.

        Returns ``status`` (``dry_run``, ``applied``, ``stopped`` when the mode changed or the
        lease was lost mid-run or the dedup index could not be brought up to date,
        ``mode_not_auto``, ``busy``), ``processed``, ``totals`` per outcome, ``items`` in
        processing order, ``dedup_index`` (the rows brought to the current version first)
        and, for an apply, the ``backup`` taken first. A locked database in the pass's own
        reads and writes (a row's decision handles its own) stops the run as ``stopped``
        with the ``error``; the lease is released.
        """
        run_id = uuid4().hex[:12]
        result: dict[str, Any] = {"status": "", "dry_run": dry_run, "processed": 0, "run_id": run_id, "totals": {}, "items": []}
        if self.memory_capture_settings()["mode"] != AUTO_CAPTURE_MODE:
            _LOG.info("capture queue reprocess run=%s refused: memory_capture.mode is not auto", run_id)
            return {**result, "status": "mode_not_auto"}
        if not dry_run:
            # Before the lease: bringing a large index up to date may outlast it, and a second run only finds it done.
            index = self._current_dedup_index(run_id)
            if not index_is_current(index):
                return {**result, "status": "stopped", "dedup_index": index}
            if not self.repository.acquire_setting_lease(CAPTURE_REPROCESS_LEASE, run_id, CAPTURE_REPROCESS_LEASE_S):
                _LOG.info("capture queue reprocess run=%s refused: another run holds the lease", run_id)
                return {**result, "status": "busy", "dedup_index": index}
        started = time.monotonic()
        try:
            candidates = self.repository.count_capture_queue(self.CHAT_AUTO_ACCEPT_TEMPLATES)
            _LOG.info("capture queue reprocess run=%s start: dry_run=%s candidates=%d limit=%s batch=%d", run_id, dry_run, candidates, limit, batch)
            if dry_run:
                done = self._plan_capture_reprocess(limit, batch, run_id)
            else:
                # Nothing to decide, nothing to back up: such a run must not rotate a real backup out.
                decides = candidates > 0 and (limit is None or limit > 0)
                backup = self.repository.create_backup(label=f"capture-reprocess-{run_id}") if decides else None
                if backup is not None:
                    _LOG.info("capture queue reprocess run=%s backup=%s", run_id, backup["path"])
                done = {
                    **self._reprocess_capture_rows(limit, batch, finished="applied", lease=run_id),
                    "backup": {"path": backup["path"]} if backup is not None else None,
                    "dedup_index": index,
                }
        except sqlite3.OperationalError as exc:
            _LOG.error("capture queue reprocess run=%s stopped before deciding a row: %s", run_id, exc)
            done = {"status": "stopped", "error": f"{type(exc).__name__}: {exc}"}
        finally:
            if not dry_run:
                self._release_capture_reprocess_lease(run_id)
        result.update(done)
        _LOG.info(
            "capture queue reprocess run=%s result: status=%s processed=%d totals=%s duration=%.2fs",
            run_id, result["status"], result["processed"], result["totals"], time.monotonic() - started,
        )
        return result

    def _release_capture_reprocess_lease(self, run_id: str) -> None:
        try:
            self.repository.release_setting_lease(CAPTURE_REPROCESS_LEASE, run_id)
        except sqlite3.OperationalError as exc:
            _LOG.error("capture queue reprocess run=%s could not release its lease, it expires in %ds: %s", run_id, CAPTURE_REPROCESS_LEASE_S, exc)

    def _plan_capture_reprocess(self, limit: int | None, batch: int, run_id: str) -> dict[str, Any]:
        """Run the pass on a temporary copy of the database: the plan is what an apply now does, chains included."""
        from .service import ArchitectOSService  # the composed service; a module import would be a cycle

        with tempfile.TemporaryDirectory(prefix="architectos-capture-reprocess-") as tmp:
            root = Path(tmp)
            self.repository.copy_database(root / "data" / "architectos.db")
            planner = ArchitectOSService(root)
            index = planner._current_dedup_index(run_id)
            if not index_is_current(index):
                return {"status": "stopped", "dedup_index": index}
            return {**planner._reprocess_capture_rows(limit, batch, finished="dry_run"), "dedup_index": index}

    def _current_dedup_index(self, run_id: str) -> dict[str, int]:
        """Bring the dedup index to the current version before any row is decided.

        The gate recomputes only ``MAX_STALE_RECOMPUTE`` outdated rows on the fly and the
        CLI runs no background refresh, so a plan made on an outdated index is not what
        an apply then does. ``locked`` 1 means a batch hit ``database is locked`` and the pass
        stopped there: rows may be outdated (``remaining`` above 0) or, when the batch adding
        rows for unindexed nodes was cut short, missing, which ``remaining`` does not count.
        Either way the run does not decide anything.
        """
        rebuilt = self.rebuild_memory_dedup_index()
        index = {key: int(rebuilt[key]) for key in ("recomputed", "stamped", "added", "locked", "remaining")}
        if not index_is_current(index):
            _LOG.warning(
                "capture queue reprocess run=%s stopped: dedup index not current, locked=%d outdated=%d",
                run_id, index["locked"], index["remaining"],
            )
        else:
            _LOG.info(
                "capture queue reprocess run=%s dedup index current: recomputed=%d stamped=%d added=%d",
                run_id, index["recomputed"], index["stamped"], index["added"],
            )
        return index

    def _reprocess_capture_rows(self, limit: int | None, batch: int, *, finished: str, lease: str = "") -> dict[str, Any]:
        """Decide the open capture atoms batch by batch along a ``(created_at, id)`` keyset.

        A row a retry now waits on, or one another path decided, leaves the queue, so
        the cursor never returns to it. The mode is re-checked and ``lease`` (an apply)
        renewed before every row: a row may outlast the rest of the lease, and a run that
        lost it stops at once. An apply then refreshes the duplicate flags of each project
        it decided rows of, once. A locked database in these steps stops the run with the
        rows decided so far.
        """
        items: list[dict[str, Any]] = []
        projects: set[str] = set()
        status = finished
        lost_lease = False
        after: tuple[str, str] | None = None
        number = 0
        error = ""
        try:
            while status == finished and (limit is None or len(items) < limit):
                size = batch if limit is None else min(batch, limit - len(items))
                rows = self.repository.list_capture_queue(self.CHAT_AUTO_ACCEPT_TEMPLATES, after, size)
                if not rows:
                    break
                number += 1
                _LOG.debug("capture queue reprocess batch=%d rows=%d after=%s", number, len(rows), after)
                for row in rows:
                    policy = self.memory_capture_settings()
                    if policy["mode"] != AUTO_CAPTURE_MODE:
                        _LOG.info("capture queue reprocess stopped after %d row(s): memory_capture.mode is %s", len(items), policy["mode"])
                        status = "stopped"
                        break
                    if lease and not self.repository.renew_setting_lease(CAPTURE_REPROCESS_LEASE, lease, CAPTURE_REPROCESS_LEASE_S):
                        _LOG.error("capture queue reprocess run=%s lost its lease after %d row(s); stopped", lease, len(items))
                        status = "stopped"
                        lost_lease = True
                        break
                    projects.add(str(row.get("project_id") or "architectos"))
                    items.append(self._reprocess_capture_row(row, policy))
                after = (str(rows[-1].get("created_at") or ""), str(rows[-1]["id"]))
            if lease and not lost_lease:
                self._refresh_reprocessed_projects(sorted(projects), lease)
        except sqlite3.OperationalError as exc:
            _LOG.error("capture queue reprocess run=%s stopped after %d row(s): %s", lease or "dry_run", len(items), exc)
            status = "stopped"
            error = f"{type(exc).__name__}: {exc}"
        done = {"status": status, "processed": len(items), "totals": dict(Counter(item["outcome"] for item in items)), "items": items}
        return {**done, "error": error} if error else done

    def _refresh_reprocessed_projects(self, projects: list[str], lease: str) -> None:
        """Recompute the duplicate flags of the open cards of ``projects`` (one full node read each), still under ``lease``."""
        for project_id in projects:
            if not self.repository.renew_setting_lease(CAPTURE_REPROCESS_LEASE, lease, CAPTURE_REPROCESS_LEASE_S):
                _LOG.error("capture queue reprocess run=%s lost its lease before refreshing the duplicate flags of project %s", lease, project_id)
                return
            self._schedule_candidate_duplicate_refresh(project_id=project_id)
        if projects:
            _LOG.info("capture queue reprocess run=%s refreshed the duplicate flags of %d project(s)", lease, len(projects))

    def _reprocess_capture_row(self, row: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
        """Decide one row under its own project, record a write as a live turn does, and return what it became."""
        candidate_id = str(row["id"])
        project_id = str(row.get("project_id") or "")
        promoted = self._maybe_auto_accept_chat_candidate(row, policy, caller_project_id=project_id or None, refresh_duplicates=False)
        if self._auto_saved(promoted):
            # Counted in the capture stats as a live turn's write is.
            self._record_keeper_event(
                project_id or "architectos",
                str(row.get("source_ref") or ""),
                "session_keeper",
                "auto_accepted",
                f"Auto-accepted queued session fact: {row.get('label')}",
                {
                    "candidate_id": candidate_id,
                    "node_id": (promoted.get("memory") or {}).get("id"),
                    "trigger": "queue_reprocess",
                    "template": str(dict(row.get("metadata") or {}).get("template") or ""),
                },
            )
        item = self._reprocessed_item(candidate_id)
        _LOG.debug("capture queue reprocess candidate=%s outcome=%s", candidate_id, item["outcome"])
        return item

    def _reprocessed_item(self, candidate_id: str) -> dict[str, Any]:
        """What the pass did to a row, read back from it: its auto-capture outcome (and its reason), or ``retry`` while one waits."""
        row = self.repository.get_memory_candidate(candidate_id) or {}
        state = dict(dict(row.get("metadata") or {}).get("auto_capture") or {})
        if row.get("status") == "candidate":
            outcome = str(state.get("state") or "open")
        else:
            outcome = str(state.get("outcome") or "decided_elsewhere")
        item = {"candidate_id": candidate_id, "outcome": outcome}
        if state.get("reason"):
            item["reason"] = str(state["reason"])
        if state.get("target_id"):
            item["target_id"] = str(state["target_id"])
        if row.get("promoted_node_id"):
            item["node_id"] = str(row["promoted_node_id"])
        return item
