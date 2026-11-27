"""Candidate dedup engine and shared token helpers for memory ingest.

Split out of ``ingestion_service`` so the scheduling/rescan mixin no longer
carries the fingerprint/similarity engine. ``graph_autolinker`` and
``ArchitectOSService`` import from here (with re-exports kept on
``ingestion_service`` for compatibility).
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from collections import Counter
from typing import Any

from .candidate_identity import (
    AUTO_CAPTURE_MODE,
    AUTO_CAPTURE_OPEN_OUTCOMES,
    CHAT_DUMP_TEMPLATE,
    CHAT_FACT_BOILERPLATE_PREFIXES,
    CHAT_KEEPER_TEMPLATES,
    FACT_ATOM_TEMPLATES,
    auto_capture_outcome,
    candidate_origin_key,
    origin_key_from_memory_node,
)
from .code_revision import (
    build_content_metadata,
    code_revision_delta,
    content_hash,
)
from .models import owned_by, stable_id
from .storage import SQLiteMemoryRepository
from .storage_candidates import CandidateStatusChanged

_LOG = logging.getLogger(__name__)

CANDIDATE_DUPLICATE_KEYS = (
    "duplicate",
    "duplicate_kind",
    "duplicate_of",
    "duplicate_label",
    "duplicate_score",
    "duplicate_reason",
)

CANDIDATE_REVISION_KEYS = (
    "revision",
    "revision_of",
    "revision_of_label",
    "change_kind",
    "change_summary",
)

# Path-sticky sources that re-open as a revision when content changes significantly.
REVISIONABLE_SOURCE_TYPES = frozenset({
    "code", "docs", "adr", "issue", "pr", "meeting", "inbox",
})

# Bumped when the stored fingerprint format changes, so metadata written by an
# older build can be recomputed instead of silently never matching. v2 is the
# first deterministic format; v1 values depended on PYTHONHASHSEED. v3 tokenizes
# any script (v2 saw only ASCII, so Cyrillic facts fingerprinted as "") and adds
# a digest of the full token set to long fingerprints. v4 drops the fixed
# wording of the scan/git templates ("Code: ", "Code file ... structure:").
# v5 stands NO_TEMPLATE_CONTENT in for a template that showed nothing of the
# file; early v4 builds used the content hash, which scan nodes do not carry.
FINGERPRINT_VERSION = 5

# Tokens shown in a fingerprint; longer sets also carry a digest of every token.
FINGERPRINT_VISIBLE_TOKENS = 18

# Near-duplicate similarity thresholds; short Granola stubs are mostly metadata
# and demand the stricter one.
DUPLICATE_THRESHOLD = 0.68
GRANOLA_STUB_DUPLICATE_THRESHOLD = 0.82

# Letters/digits of any script. ASCII-only ``[a-z0-9]`` made Russian text
# invisible to dedup: two unrelated Cyrillic facts shared the empty fingerprint.
TOKEN_RE = re.compile(r"[^\W_][\w\-/#.]{2,}")

# Russian function words, already in token form (lowercase, ё folded to е).
RU_STOPWORDS = {
    "для", "что", "как", "это", "эти", "этот", "эта", "этом", "этой", "этих",
    "при", "или", "все", "так", "его", "она", "они", "оно", "был", "была",
    "были", "было", "быть", "есть", "также", "тоже", "который", "которая",
    "которое", "которые", "если", "чтобы", "только", "через", "после", "перед",
    "между", "над", "под", "без", "про", "уже", "еще", "где", "когда", "чем",
    "том", "тем", "вот", "нам", "нас", "вас", "вам", "них", "ним", "себя",
    "свой", "своя", "свои", "можно", "нужно", "надо", "будет", "будут",
    "более", "менее", "очень", "проект", "проекта", "проекте", "память", "памяти",
}

DUPLICATE_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "into", "will", "shall",
    "should", "memory", "candidate", "architectos", "project", "file", "imported",
    # Granola / meeting template boilerplate — shared across unrelated meetings.
    "granola", "meeting", "meetings", "attendees", "attendee", "creator", "note",
    "notes", "date", "gmt", "utc", "gmail.com", "summary", "action", "items",
} | RU_STOPWORDS


# Fixed wording the project-scan and git templates (project_scan_service,
# project_git_ingest) wrap around every file. Shared by every item of a source,
# it is not content: two code stubs that differ only by path shared 4 of their
# 5 tokens, scored exactly DUPLICATE_THRESHOLD and made dedup compare all pairs.
# A captured group (path, cluster name) is content and stays.
TEMPLATE_LABEL_PREFIX_RE = re.compile(r"(?:Code|Doc|Inbox|ADR|Issue|PR|Meeting|Git cluster): ")
TEMPLATE_BODY_PREFIX_RE = re.compile(
    r"(?:Code file (.+) structure:"
    r"|File (.+) imported into ArchitectOS memory\."
    r"|Semantic commit cluster '(.+)' suggests durable project memory\.)$"
    r"|Dropped file: |ADR: |Issue tracker item: |Pull request memory candidate: |Meeting notes: ",
    re.MULTILINE,
)
# What the code template says instead of structure when a file has none.
NO_CODE_STRUCTURE = "No high-level code structure detected."
# Stands in for a template that showed nothing of the file. A path alone is
# "contained" in any text that mentions it; the marker keeps it a pair, and the
# same file still fingerprints the same with or without a content hash (scan
# nodes carry none). One token, not a stopword.
NO_TEMPLATE_CONTENT = "no-template-content"


def _strip_chat_fact_boilerplate(text: str) -> str:
    stripped = (text or "").strip()
    for prefix in CHAT_FACT_BOILERPLATE_PREFIXES:
        if stripped.startswith(prefix):
            return stripped[len(prefix):].strip()
    return stripped


def _strip_template_boilerplate(label: str, body: str) -> str:
    prefix = TEMPLATE_LABEL_PREFIX_RE.match(label)
    if prefix:
        label = label[prefix.end():]
    prefix = TEMPLATE_BODY_PREFIX_RE.match(body)
    if prefix:
        content = body[prefix.end():].removesuffix(NO_CODE_STRUCTURE)
        if not content.strip():
            content = NO_TEMPLATE_CONTENT
        body = f"{' '.join(group for group in prefix.groups() if group)} {content}"
    return f"{label} {body}".strip()


def _fingerprintable_text(label: str, body: str, metadata: dict[str, Any] | None = None) -> str:
    meta = dict(metadata or {})
    template = str(meta.get("template") or "").strip().lower()
    if template in FACT_ATOM_TEMPLATES:
        fact_key = str(meta.get("fact_key") or "").strip()
        if fact_key:
            return fact_key
    return _strip_template_boilerplate(label or "", _strip_chat_fact_boilerplate(body or ""))


def _token_set(text: str, stopwords: set[str], *, min_len: int = 1, strip_chars: str = "") -> set[str]:
    tokens: set[str] = set()
    for raw in TOKEN_RE.findall(text or ""):
        # Sentence punctuation is not part of the word: "SQLite." == "SQLite".
        token = raw.lower().replace("ё", "е").rstrip(".")
        if strip_chars:
            token = token.strip(strip_chars)
        if len(token) < min_len or token in stopwords:
            continue
        tokens.add(token)
    return tokens


def fingerprint_from_tokens(tokens: set[str]) -> str:
    """Deterministic top-token fingerprint.

    ``_token_set`` returns a set, so an earlier ``Counter.most_common`` here saw
    every tally as 1 and fell back to set iteration order — which Python
    randomises per process via PYTHONHASHSEED. Identical text then fingerprinted
    differently after each restart, so stored fingerprints never matched freshly
    computed ones. Sorting makes the value stable across processes.

    Only the alphabetically first tokens stay readable; when there are more, a
    digest of the whole set is appended. Without it two long texts that agree on
    their first 18 sorted tokens ("... uses postgres" / "... uses mysql") looked
    like an exact duplicate.
    """
    ordered = sorted(tokens)
    visible = "|".join(ordered[:FINGERPRINT_VISIBLE_TOKENS])
    if len(ordered) <= FINGERPRINT_VISIBLE_TOKENS:
        return visible
    digest = hashlib.sha1("|".join(ordered).encode("utf-8")).hexdigest()[:12]
    return f"{visible}#{digest}"


def candidate_fingerprint(label: str, body: str, metadata: dict[str, Any] | None = None) -> str:
    """Stored fingerprint of a candidate, including its identity prefixes.

    Meeting and work-item ids prefix the token fingerprint so two distinct
    Granola notes (or Azure Boards items) can never collide on wording alone.
    This is the single definition of that format: the ingest path and the
    stored-fingerprint migration must not drift apart.
    """
    meta = dict(metadata or {})
    fingerprint = fingerprint_from_tokens(
        _token_set(_fingerprintable_text(label, body, meta), DUPLICATE_STOPWORDS)
    )
    meeting_id = str(meta.get("meeting_id") or "").strip()
    work_item_id = str(meta.get("work_item_id") or "").strip()
    if meeting_id:
        fingerprint = f"meeting:{meeting_id}|{fingerprint}"
    if work_item_id:
        fingerprint = f"ado:{work_item_id}|{fingerprint}"
    return fingerprint


def candidate_tokens(label: str, body: str, metadata: dict[str, Any] | None = None) -> list[str]:
    """Token sample stored on a candidate next to its fingerprint (same input text)."""
    return sorted(
        _token_set(_fingerprintable_text(label, body, metadata), DUPLICATE_STOPWORDS)
    )[:24]


def shares_work_item(metadata: dict[str, Any], other: dict[str, Any]) -> bool:
    """Both carry the same Azure Boards work item id: a duplicate link that no token format decides."""
    work_item_id = str(metadata.get("work_item_id") or "").strip()
    return bool(work_item_id) and work_item_id == str(other.get("work_item_id") or "").strip()


def current_fingerprint_metadata(label: str, body: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """``metadata`` with a stored fingerprint and token sample from an older build recomputed.

    The migration re-stamps stored rows once, but a process still running the
    old module can write old values after it; comparing those with current ones
    mixes two token formats. Rows without a stored fingerprint are returned as is.
    """
    if not metadata.get("fingerprint") or int(metadata.get("fingerprint_version") or 0) >= FINGERPRINT_VERSION:
        return metadata
    return {
        **metadata,
        "fingerprint": candidate_fingerprint(label, body, metadata),
        "tokens": candidate_tokens(label, body, metadata),
        "fingerprint_version": FINGERPRINT_VERSION,
    }


def _token_similarity(left: set[str], right: set[str], *, containment_weight: float) -> float:
    if not left or not right:
        return 0.0
    overlap = len(left & right)
    jaccard = overlap / (len(left) + len(right) - overlap)
    containment = overlap / min(len(left), len(right))
    return max(jaccard, containment * containment_weight)


def _min_overlap(threshold: float, size: int) -> int:
    """Fewest shared tokens a pair whose smaller set has ``size`` tokens needs to reach ``threshold``.

    Jaccard never exceeds containment and the containment term is weighted by at
    most 1, so a qualifying pair shares at least ``threshold * size`` tokens. The
    epsilon keeps float noise in the product from rounding the bound past an integer.
    """
    return max(1, math.ceil(threshold * size - 1e-9))


class _ReferenceIndex:
    """References of one dedup run with the lookups ``_find_duplicate`` needs.

    ``matches`` is an exact prefix filter, not a sample: tokens are ranked
    rarest first by a frequency table fixed for the run, and two sets sharing
    ``k`` tokens share one within the first ``len - k + 1`` ranked tokens of
    each. A reference no larger than the probe is found through its own
    prefix (indexed for the lowest threshold); one at least as large is found
    through the probe's prefix in the full posting lists.
    """

    def __init__(self, references: list[dict[str, Any]], frequency: Counter[str]) -> None:
        self.references = references
        self.ref_tokens: list[set[str]] = []
        self.work_items: dict[str, list[int]] = {}
        self.by_id: dict[str, dict[str, Any]] = {}
        self.evaluations = 0
        self._frequency = frequency
        self._postings: dict[str, list[int]] = {}
        self._prefix_postings: dict[str, list[int]] = {}
        for position, reference in enumerate(references):
            self._index(position, reference)

    def append(self, reference: dict[str, Any]) -> None:
        self.references.append(reference)
        self._index(len(self.references) - 1, reference)

    def matches(self, tokens: set[str], threshold: float) -> list[int]:
        """Ascending positions of every reference that may score ``>= threshold`` against ``tokens``."""
        if not tokens:
            return []
        ranked = self._ranked(tokens)
        probe_prefix = len(ranked) - _min_overlap(threshold, len(ranked)) + 1
        found: set[int] = set()
        for rank, token in enumerate(ranked):
            # The full postings hold every prefix entry too.
            postings = self._postings if rank < probe_prefix else self._prefix_postings
            found.update(postings.get(token, ()))
        return sorted(found)

    def _ranked(self, tokens: set[str]) -> list[str]:
        frequency = self._frequency
        return sorted(tokens, key=lambda token: (frequency[token], token))

    def _index(self, position: int, reference: dict[str, Any]) -> None:
        tokens = reference.get("tokens")
        if not isinstance(tokens, set):
            tokens = set(tokens or ())
        self.ref_tokens.append(tokens)
        ranked = self._ranked(tokens)
        prefix = len(ranked) - _min_overlap(DUPLICATE_THRESHOLD, len(ranked)) + 1
        for rank, token in enumerate(ranked):
            self._postings.setdefault(token, []).append(position)
            if rank < prefix:
                self._prefix_postings.setdefault(token, []).append(position)
        work_item_id = str(reference.get("work_item_id") or "").strip()
        if work_item_id:
            self.work_items.setdefault(work_item_id, []).append(position)
        self.by_id.setdefault(str(reference.get("id") or ""), reference)


class MemoryIngestionEngine:
    def __init__(self, repository: SQLiteMemoryRepository) -> None:
        self.repository = repository
        self.skipped_reviewed = 0

    def prepare_candidates(self, project_id: str, candidates: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        run_started = time.monotonic()
        references = self._reference_items(project_id)
        _LOG.info(
            "prepare_candidates project=%s batch=%d limit=%d references=%d: start",
            project_id, len(candidates), limit, len(references),
        )
        by_fingerprint: dict[str, dict[str, Any]] = {}
        for reference in references:
            fingerprint = str(reference.get("fingerprint") or "")
            if not fingerprint:
                continue
            existing = by_fingerprint.get(fingerprint)
            if existing is None or (existing.get("kind") != "memory" and reference.get("kind") == "memory"):
                by_fingerprint[fingerprint] = reference
        # Enrichment depends only on the candidate, so doing it up front changes
        # nothing and gives the token frequencies the reference index ranks by.
        batch = [self._enrich_candidate(candidate) for candidate in candidates]
        # Built by the first candidate that reaches the dedup rules: auto capture
        # prepares one atom per call, and an auto atom skips them all.
        index: _ReferenceIndex | None = None
        decided_hashes: dict[str, tuple[str, str]] = {}
        started = time.monotonic()
        decided_origins, pending_by_origin, live_by_origin = self._origin_indexes(project_id, decided_hashes)
        _LOG.debug(
            "prepare_candidates project=%s batch=%d: origin indexes decided=%d decided_hashes=%d pending=%d live=%d references=%d in %.3fs",
            project_id, len(candidates), len(decided_origins), len(decided_hashes),
            len(pending_by_origin), len(live_by_origin), len(references), time.monotonic() - started,
        )
        prepared: list[dict[str, Any]] = []
        seen_fingerprints: set[str] = set()
        skipped_reviewed = 0
        for enriched in batch:
            metadata = dict(enriched.get("metadata") or {})
            template = str(metadata.get("template") or "").strip().lower()
            is_fact_atom = template in FACT_ATOM_TEMPLATES
            origin_key = candidate_origin_key(enriched)
            if origin_key:
                enriched["metadata"]["origin_key"] = origin_key
            if is_fact_atom and metadata.get("capture_mode") == AUTO_CAPTURE_MODE:
                # Auto capture judges every atom in the dedup gate: no origin, revision or
                # near-duplicate rule may drop or relabel it before.
                prepared.append(enriched)
                if limit > 0 and len(prepared) >= limit:
                    break
                continue
            if index is None:
                index = self._reference_index(references, batch)
            if origin_key:
                revision_hit = self._classify_origin_revision(enriched, origin_key, live_by_origin, decided_hashes)
                if revision_hit is False:
                    # Identical or noise-only change against a live/decided origin.
                    skipped_reviewed += 1
                    continue
                if isinstance(revision_hit, dict):
                    if revision_hit:
                        enriched["metadata"].update(revision_hit)
                        for key in CANDIDATE_DUPLICATE_KEYS:
                            enriched["metadata"].pop(key, None)
                        enriched["metadata"]["duplicate"] = False
                    # Empty dict = allow re-queue after reject with changed content.
                elif origin_key in decided_origins:
                    skipped_reviewed += 1
                    continue
                existing_pending = pending_by_origin.get(origin_key)
                if existing_pending and existing_pending.get("id"):
                    enriched["id"] = existing_pending["id"]
            fingerprint = str(enriched["metadata"]["fingerprint"])
            # An empty fingerprint means "no content tokens", not "same content":
            # it must never make one fact a batch duplicate of another.
            if fingerprint and fingerprint in seen_fingerprints:
                if is_fact_atom:
                    skipped_reviewed += 1
                    continue
                if not enriched["metadata"].get("revision"):
                    enriched["metadata"]["duplicate"] = True
                    enriched["metadata"]["duplicate_kind"] = "candidate"
                    enriched["metadata"]["duplicate_reason"] = "same ingestion batch fingerprint"
            if not enriched["metadata"].get("revision"):
                duplicate = self._find_duplicate(enriched, index, by_fingerprint)
                if duplicate:
                    subject_rev = self._fact_subject_revision(enriched, duplicate, index.by_id)
                    if subject_rev:
                        enriched["metadata"].update(subject_rev)
                        for key in CANDIDATE_DUPLICATE_KEYS:
                            enriched["metadata"].pop(key, None)
                        enriched["metadata"]["duplicate"] = False
                    else:
                        dup_kind = str(duplicate.get("duplicate_kind") or "")
                        if is_fact_atom and dup_kind in {"candidate", "memory"}:
                            skipped_reviewed += 1
                            continue
                        enriched["metadata"].update(duplicate)
                        enriched["confidence"] = min(float(enriched.get("confidence") or 0.62), 0.45)
            if (
                enriched["metadata"].get("duplicate")
                and str(enriched["metadata"].get("duplicate_kind") or "") == "candidate"
                and not enriched.get("id")
            ):
                # Keep extras visible without overwriting the unmarked original's stable id.
                extra_key = str(enriched["metadata"].get("duplicate_of") or fingerprint)
                enriched["id"] = stable_id("candidate-dup", extra_key, str(len(prepared)))
            prepared.append(enriched)
            if fingerprint:
                seen_fingerprints.add(fingerprint)
            if origin_key:
                pending_by_origin.setdefault(origin_key, enriched)
            reference = self._reference_from_candidate(enriched)
            index.append(reference)
            if fingerprint not in by_fingerprint:
                by_fingerprint[fingerprint] = reference
            if limit > 0 and len(prepared) >= limit:
                break
        self.skipped_reviewed = skipped_reviewed
        _LOG.info(
            "prepare_candidates project=%s batch=%d: prepared=%d duplicates=%d skipped_reviewed=%d references=%d similarity_evaluations=%d in %.3fs",
            project_id, len(candidates), len(prepared), sum(1 for item in prepared if item["metadata"].get("duplicate")),
            skipped_reviewed, len(references), index.evaluations if index else 0, time.monotonic() - run_started,
        )
        return prepared

    @staticmethod
    def _reference_index(references: list[dict[str, Any]], batch: list[dict[str, Any]]) -> _ReferenceIndex:
        """Index of ``references`` ranking tokens by their frequency over the references and the whole batch."""
        frequency: Counter[str] = Counter()
        for reference in references:
            frequency.update(set(reference.get("tokens") or ()))
        for enriched in batch:
            frequency.update(set(enriched["metadata"].get("tokens") or ()))
        return _ReferenceIndex(references, frequency)

    def chat_ids_with_keeper(self, project_id: str) -> set[str]:
        """Chat threads already owned by session-keeper (or promoted chat memory)."""
        owned: set[str] = set()
        for item in self.repository.list_memory_candidates(project_id, status=None, limit=None):
            meta = dict(item.get("metadata") or {})
            if str(meta.get("template") or "") not in CHAT_KEEPER_TEMPLATES:
                continue
            chat_id = str(meta.get("chat_id") or item.get("source_ref") or "").strip()
            if chat_id:
                owned.add(chat_id)
        for node in self.repository.list_nodes():
            if node.status != "active" or node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            template = str(meta.get("template") or "")
            chat_id = str(meta.get("chat_id") or "").strip()
            if template not in CHAT_KEEPER_TEMPLATES and not chat_id:
                continue
            if not chat_id:
                chat_id = str(meta.get("source_ref") or "").strip()
            if chat_id:
                owned.add(chat_id)
        return owned

    def retire_autoscan_chat_dumps(self, project_id: str, chat_id: str | None = None) -> list[str]:
        """Drop pending AutoScan transcript dumps once the session is finalized.

        Pass ``chat_id`` after Ask finalize (including when facts were already
        captured as MCP and no Ask keeper card was written). Without ``chat_id``,
        only dumps whose thread already has a session-keeper card are removed.
        """
        if chat_id:
            target = {str(chat_id).strip()}
            target.discard("")
        else:
            target = self.chat_ids_with_keeper(project_id)
        if not target:
            return []
        removed: list[str] = []
        for item in self.repository.list_memory_candidates(project_id, status="candidate", limit=None):
            meta = dict(item.get("metadata") or {})
            if str(meta.get("template") or "") != CHAT_DUMP_TEMPLATE:
                continue
            item_chat = str(meta.get("chat_id") or item.get("source_ref") or "").strip()
            if not item_chat or item_chat not in target:
                continue
            cid = str(item.get("id") or "")
            if cid and self.repository.delete_memory_candidate(cid):
                removed.append(cid)
        if removed:
            self.refresh_candidate_duplicate_flags(project_id)
        return removed

    def refresh_candidate_duplicate_flags(self, project_id: str) -> int:
        """Recompute duplicate badges and leave exactly one unmarked keeper per cluster."""
        started = time.monotonic()
        pending = self.repository.list_memory_candidates(project_id, status="candidate", limit=None)
        if not pending:
            return 0

        # Memory-only references for "already in memory" checks.
        memory_refs: list[dict[str, Any]] = []
        by_fingerprint: dict[str, dict[str, Any]] = {}
        for node in self.repository.list_nodes():
            if node.status != "active" or node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            fp_text = _fingerprintable_text(str(node.label or ""), str(node.text or ""), meta)
            tokens = self._tokens(fp_text)
            ref = {
                "id": node.id,
                "label": node.label,
                "kind": "memory",
                "tokens": tokens,
                "fingerprint": fingerprint_from_tokens(tokens),
                "meeting_id": str(meta.get("meeting_id") or ""),
                "work_item_id": str(meta.get("work_item_id") or ""),
                "source_type": str(meta.get("source") or meta.get("source_type") or ""),
                "source_ref": str(meta.get("source_ref") or meta.get("granola_url") or ""),
                "origin_key": origin_key_from_memory_node(node),
            }
            memory_refs.append(ref)
            fp = str(ref.get("fingerprint") or "")
            if fp and fp not in by_fingerprint:
                by_fingerprint[fp] = ref

        by_id = {str(item.get("id") or ""): item for item in pending if item.get("id")}
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        fingerprint_groups: dict[str, list[str]] = {}
        for item in pending:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            parent.setdefault(cid, cid)
            label = str(item.get("label") or "")
            text = str(item.get("text") or "")
            stored = dict(item.get("metadata") or {})
            meta = current_fingerprint_metadata(label, text, stored)
            dup_of = str(meta.get("duplicate_of") or "").strip()
            # A link an older build derived from its own tokens is not evidence;
            # one resting on a shared work item id still is.
            if dup_of in by_id and (
                meta is stored or shares_work_item(meta, dict(by_id[dup_of].get("metadata") or {}))
            ):
                union(cid, dup_of)
            # Also link via similarity against other pending (exact fingerprint).
            # The fallback must keep the meeting/work-item prefix: recomputing a
            # bare token fingerprint here would union two distinct meetings that
            # merely share wording.
            fp = str(meta.get("fingerprint") or candidate_fingerprint(label, text, meta)).strip()
            if fp:
                fingerprint_groups.setdefault(fp, []).append(cid)

        for ids in fingerprint_groups.values():
            if len(ids) < 2:
                continue
            root = ids[0]
            for other in ids[1:]:
                union(root, other)

        # Similarity linking for near-duplicates without shared fingerprint.
        pending_refs = [self._reference_from_candidate(item) for item in pending]
        frequency: Counter[str] = Counter()
        for ref in memory_refs + pending_refs:
            frequency.update(ref["tokens"])
        pending_index = _ReferenceIndex(pending_refs, frequency)
        memory_index = _ReferenceIndex(memory_refs, frequency)
        for left_id, right_id in self._similar_pending_pairs(pending, pending_index):
            union(left_id, right_id)

        clusters: dict[str, list[dict[str, Any]]] = {}
        for item in pending:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            clusters.setdefault(find(cid), []).append(item)

        # Score every cluster before writing: _cluster_memory_hits is the
        # expensive scan and must not run while the write lock is held.
        scored = [
            (members, self._cluster_memory_hits(members, memory_index, by_fingerprint))
            for members in clusters.values()
        ]
        updated = 0
        # One transaction for all tag writes. Each changed candidate used to
        # open its own connection and commit, so a refresh could append to the
        # WAL hundreds of times for what is logically a single update.
        with self.repository.transaction():
            for members, memory_hits in scored:
                updated += self._apply_cluster_duplicate_tags(members, memory_hits)
        _LOG.info(
            "refresh_candidate_duplicate_flags project=%s: pending=%d memory_refs=%d clusters=%d updated=%d similarity_evaluations=%d in %.3fs",
            project_id, len(pending), len(memory_refs), len(clusters), updated,
            pending_index.evaluations + memory_index.evaluations, time.monotonic() - started,
        )
        return updated

    def _similar_pending_pairs(
        self,
        pending: list[dict[str, Any]],
        pending_index: _ReferenceIndex,
    ) -> list[tuple[str, str]]:
        """Id pairs (earlier, later) of pending items whose tokens reach the earlier item's threshold."""
        pairs: list[tuple[str, str]] = []
        for i, left in enumerate(pending):
            left_id = str(left.get("id") or "")
            if not left_id:
                continue
            # Same set the pairwise scan built: the reference keeps metadata tokens when present.
            left_tokens = pending_index.ref_tokens[i]
            threshold = (
                GRANOLA_STUB_DUPLICATE_THRESHOLD
                if str(left.get("source_type") or "") == "granola" and len(left_tokens) < 16
                else DUPLICATE_THRESHOLD
            )
            for j in pending_index.matches(left_tokens, threshold):
                if j <= i:
                    continue
                right_id = str(pending[j].get("id") or "")
                if not right_id:
                    continue
                pending_index.evaluations += 1
                if self._similarity(left_tokens, pending_index.ref_tokens[j]) >= threshold:
                    pairs.append((left_id, right_id))
        return pairs

    def _cluster_memory_hits(
        self,
        members: list[dict[str, Any]],
        memory_index: _ReferenceIndex,
        by_fingerprint: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        memory_hits: dict[str, dict[str, Any]] = {}
        for item in members:
            probe = dict(item)
            item_label = str(item.get("label") or "")
            item_text = str(item.get("text") or "")
            item_meta = current_fingerprint_metadata(item_label, item_text, dict(item.get("metadata") or {}))
            probe_meta = {k: v for k, v in item_meta.items() if k not in CANDIDATE_DUPLICATE_KEYS}
            probe_meta["duplicate"] = False
            # Explicit checks rather than setdefault: its default argument is
            # evaluated even when the key is present, which would re-tokenise
            # every member of every cluster on each pass.
            if not probe_meta.get("fingerprint"):
                probe_meta["fingerprint"] = candidate_fingerprint(item_label, item_text, item_meta)
            if not probe_meta.get("tokens"):
                probe_meta["tokens"] = sorted(
                    self._tokens(_fingerprintable_text(item_label, item_text, item_meta))
                )
            probe["metadata"] = probe_meta
            hit = self._find_duplicate(probe, memory_index, by_fingerprint)
            if hit:
                memory_hits[str(item.get("id") or "")] = hit
        return memory_hits

    def _clear_duplicate_metadata(self, meta: dict[str, Any]) -> dict[str, Any]:
        new_meta = dict(meta)
        new_meta["duplicate"] = False
        for key in CANDIDATE_DUPLICATE_KEYS:
            if key != "duplicate":
                new_meta.pop(key, None)
        return new_meta

    def _apply_cluster_duplicate_tags(
        self,
        members: list[dict[str, Any]],
        memory_hits: dict[str, dict[str, Any]],
    ) -> int:
        if not members:
            return 0

        updated = 0
        if len(members) == 1:
            item = members[0]
            cid = str(item.get("id") or "")
            meta = dict(item.get("metadata") or {})
            mem_hit = memory_hits.get(cid)
            new_meta = dict(meta)
            if mem_hit:
                new_meta.update(mem_hit)
            else:
                new_meta = self._clear_duplicate_metadata(meta)
            if new_meta != meta:
                item["metadata"] = new_meta
                updated += self._write_duplicate_tags(item)
            return updated

        if memory_hits:
            hit_members = [item for item in members if str(item.get("id") or "") in memory_hits]
            representative = self._pick_cluster_keeper(hit_members, prefer_unmarked=False)
            if not representative:
                return 0
            rep_id = str(representative.get("id") or "")
            rep_label = str(representative.get("label") or "")
            rep_hit = dict(memory_hits.get(rep_id) or {})

            for item in members:
                cid = str(item.get("id") or "")
                meta = dict(item.get("metadata") or {})
                new_meta = dict(meta)
                if cid == rep_id:
                    new_meta.update(rep_hit)
                else:
                    new_meta.update({
                        "duplicate": True,
                        "duplicate_kind": "candidate",
                        "duplicate_of": rep_id,
                        "duplicate_label": rep_label,
                        "duplicate_score": rep_hit.get("duplicate_score", 1.0),
                        "duplicate_reason": "canonicalized pending cluster with memory match",
                    })
                if new_meta != meta:
                    item["metadata"] = new_meta
                    updated += self._write_duplicate_tags(item)
            return updated

        keeper = self._pick_cluster_keeper(members, prefer_unmarked=True)
        if not keeper:
            return 0
        keeper_id = str(keeper.get("id") or "")
        keeper_label = str(keeper.get("label") or "")

        for item in members:
            cid = str(item.get("id") or "")
            meta = dict(item.get("metadata") or {})
            new_meta = dict(meta)
            if cid == keeper_id:
                new_meta = self._clear_duplicate_metadata(meta)
            else:
                new_meta.update({
                    "duplicate": True,
                    "duplicate_kind": "candidate",
                    "duplicate_of": keeper_id,
                    "duplicate_label": keeper_label,
                    "duplicate_score": 1.0,
                    "duplicate_reason": "canonicalized pending cluster",
                })
            if new_meta != meta:
                item["metadata"] = new_meta
                updated += self._write_duplicate_tags(item)
        return updated

    def _write_duplicate_tags(self, item: dict[str, Any]) -> int:
        """Store a pending candidate's new duplicate tags; 0 when another path decided it since it was listed."""
        try:
            self.repository.transition_memory_candidate(item, expected="candidate")
        except CandidateStatusChanged:
            return 0
        return 1

    def _pick_cluster_keeper(
        self,
        members: list[dict[str, Any]],
        *,
        prefer_unmarked: bool = True,
    ) -> dict[str, Any] | None:
        if not members:
            return None

        def sort_key(item: dict[str, Any]) -> tuple:
            meta = dict(item.get("metadata") or {})
            is_dup = 1 if (prefer_unmarked and bool(meta.get("duplicate"))) else 0
            created = str(item.get("created_at") or "")
            cid = str(item.get("id") or "")
            return (is_dup, created, cid)

        return sorted(members, key=sort_key)[0]

    def _origin_indexes(
        self,
        project_id: str,
        decided_hashes: dict[str, tuple[str, str]] | None = None,
    ) -> tuple[set[str], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Origin indexes for one prepare run.

        ``decided_hashes``, when given, is filled in the same pass with
        origin → (content_hash, status) of the last promoted/rejected candidate
        that carries a hash, so revision checks need no per-candidate scan.
        """
        decided: set[str] = set()
        pending: dict[str, dict[str, Any]] = {}
        live_by_origin: dict[str, dict[str, Any]] = {}
        owned_origins: set[str] = set()
        # A row waiting for its auto-capture retry holds no origin yet.
        for item in self.repository.list_memory_candidates(project_id, status=None, limit=None, hide_retry=True):
            key = candidate_origin_key(item)
            if not key or auto_capture_outcome(item) in AUTO_CAPTURE_OPEN_OUTCOMES:
                # An auto-capture closure that settles nothing about the fact never keeps it out.
                continue
            status = str(item.get("status") or "")
            if status in {"promoted", "rejected"}:
                decided.add(key)
                if decided_hashes is not None:
                    item_hash = str(dict(item.get("metadata") or {}).get("content_hash") or "").strip()
                    if item_hash:
                        decided_hashes[key] = (item_hash, status)
            elif status in {"candidate", "duplicate"} and key not in pending:
                pending[key] = item
        for node in self.repository.list_nodes():
            if node.status != "active" or node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            if meta.get("invalid_at"):
                # Superseded facts stay in store for as_of but are not live origins.
                continue
            key = origin_key_from_memory_node(node)
            if not key:
                continue
            decided.add(key)
            # The project's own revision stays the live origin over a shared node it does
            # not own: a revision supersedes only nodes it owns, so a foreign one stays live.
            owned = owned_by(node, project_id)
            if not owned and key in owned_origins:
                _LOG.debug("origin %s of project=%s: own node preferred over %s (author=%s)", key, project_id, node.id, node.author_project_id)
                continue
            if owned:
                owned_origins.add(key)
            live_by_origin[key] = {
                "id": node.id,
                "label": node.label,
                "kind": "memory",
                "metadata": meta,
                "fingerprint": self._fingerprint(
                    _fingerprintable_text(str(node.label or ""), str(node.text or ""), meta)
                ),
                "created_at": str(getattr(node, "created_at", "") or ""),
            }
        return decided, pending, live_by_origin

    def _classify_origin_revision(
        self,
        candidate: dict[str, Any],
        origin_key: str,
        live_by_origin: dict[str, dict[str, Any]],
        decided_hashes: dict[str, tuple[str, str]],
    ) -> dict[str, Any] | bool | None:
        """Return revision metadata, False to skip, or None for default sticky skip.

        - False → skip (identical / noise)
        - dict (non-empty) → significant revision against live memory
        - dict (empty) → allow re-queue (e.g. rejected origin, content changed)
        - None → not revisionable; caller applies sticky decided skip
        """
        metadata = dict(candidate.get("metadata") or {})
        source_type = str(candidate.get("source_type") or metadata.get("source_type") or "").strip().lower()
        is_fact_subject = origin_key.startswith("fact_subject:")
        is_revisionable = source_type in REVISIONABLE_SOURCE_TYPES or is_fact_subject
        if not is_revisionable:
            return None

        live = live_by_origin.get(origin_key)
        if not live:
            return self._revision_vs_decided_candidate(candidate, origin_key, decided_hashes)

        old_meta = dict(live.get("metadata") or {})
        old_hash = str(old_meta.get("content_hash") or "").strip()
        new_hash = str(metadata.get("content_hash") or "").strip()
        extension = str(metadata.get("extension") or ".py")
        source_text = str(metadata.get("source_text") or candidate.get("text") or "")

        if is_fact_subject:
            old_claim = str(old_meta.get("fact_key") or live.get("fingerprint") or "").strip()
            new_claim = str(metadata.get("fact_key") or metadata.get("fingerprint") or "").strip()
            if old_claim and new_claim and old_claim == new_claim:
                return False
            if old_claim and new_claim and old_claim != new_claim:
                return {
                    "revision": True,
                    "revision_of": live.get("id"),
                    "revision_of_label": live.get("label"),
                    "change_kind": "logic",
                    "change_summary": {
                        "text": "claim updated for same subject",
                        "old_claim": old_claim[:200],
                        "new_claim": new_claim[:200],
                    },
                    "content_hash": new_hash or content_hash(new_claim),
                }
            return None

        if not new_hash and source_text:
            built = build_content_metadata(source_text, extension)
            metadata.update(built)
            candidate["metadata"] = metadata
            new_hash = str(built.get("content_hash") or "")

        if old_hash and new_hash and old_hash == new_hash:
            return False

        delta = code_revision_delta(old_meta, source_text, extension=extension, new_meta=metadata)
        if not delta.significant:
            return False
        payload = delta.to_metadata()
        payload["revision"] = True
        payload["revision_of"] = live.get("id")
        payload["revision_of_label"] = live.get("label")
        return payload

    def _revision_vs_decided_candidate(
        self,
        candidate: dict[str, Any],
        origin_key: str,
        decided_hashes: dict[str, tuple[str, str]],
    ) -> dict[str, Any] | bool | None:
        """When origin was rejected/promoted but no live node remains, compare hashes."""
        decided = decided_hashes.get(origin_key)
        if not decided:
            return None
        best_hash, best_status = decided
        new_hash = str(dict(candidate.get("metadata") or {}).get("content_hash") or "").strip()
        if new_hash and new_hash == best_hash:
            return False
        if new_hash and new_hash != best_hash:
            if best_status == "rejected":
                return {}
            return None
        return None

    def _fact_subject_revision(
        self,
        candidate: dict[str, Any],
        duplicate: dict[str, Any],
        references_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Promote a near-dup to revision when both share fact_subject and differ in claim.

        ``references_by_id`` maps each id to its first reference in scan order.
        """
        metadata = dict(candidate.get("metadata") or {})
        subject = str(metadata.get("fact_subject") or "").strip()
        if not subject:
            return None
        template = str(metadata.get("template") or "").strip().lower()
        if template not in FACT_ATOM_TEMPLATES:
            return None
        dup_id = str(duplicate.get("duplicate_of") or "")
        ref = references_by_id.get(dup_id)
        if not ref:
            return None
        ref_subject = ""
        old_claim = ""
        if ref.get("kind") == "memory":
            node = self.repository.get_node(dup_id)
            if node:
                node_meta = dict(node.metadata or {})
                ref_subject = str(node_meta.get("fact_subject") or "").strip()
                old_claim = str(node_meta.get("fact_key") or "").strip()
        else:
            pending = self.repository.get_memory_candidate(dup_id)
            if pending:
                pending_meta = dict(pending.get("metadata") or {})
                ref_subject = str(pending_meta.get("fact_subject") or "").strip()
                old_claim = str(pending_meta.get("fact_key") or "").strip()
        if not ref_subject or ref_subject.lower() != subject.lower():
            return None
        new_claim = str(metadata.get("fact_key") or "").strip()
        if new_claim and old_claim and new_claim == old_claim:
            return None
        if not new_claim or not old_claim:
            if str(metadata.get("fingerprint") or "") == str(ref.get("fingerprint") or ""):
                return None
        return {
            "revision": True,
            "revision_of": dup_id,
            "revision_of_label": duplicate.get("duplicate_label") or ref.get("label"),
            "change_kind": "logic",
            "change_summary": {
                "text": "claim updated for same subject",
                "old_claim": (old_claim or str(ref.get("fingerprint") or ""))[:200],
                "new_claim": (new_claim or str(metadata.get("fingerprint") or ""))[:200],
            },
        }

    def _reference_items(self, project_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for node in self.repository.list_nodes():
            if node.status != "active" or node.project_id not in {project_id, None}:
                continue
            meta = dict(node.metadata or {})
            if meta.get("invalid_at"):
                continue
            fp_text = _fingerprintable_text(str(node.label or ""), str(node.text or ""), meta)
            tokens = self._tokens(fp_text)
            items.append({
                "id": node.id,
                "label": node.label,
                "kind": "memory",
                "tokens": tokens,
                "fingerprint": fingerprint_from_tokens(tokens),
                "meeting_id": str(meta.get("meeting_id") or ""),
                "work_item_id": str(meta.get("work_item_id") or ""),
                "source_type": str(meta.get("source") or meta.get("source_type") or ""),
                "source_ref": str(meta.get("source_ref") or meta.get("granola_url") or ""),
                "origin_key": origin_key_from_memory_node(node),
                "content_hash": str(meta.get("content_hash") or ""),
                "fact_subject": str(meta.get("fact_subject") or ""),
            })
        for candidate in self.repository.list_memory_candidates(project_id, status=None, limit=500):
            if candidate.get("status") not in {"candidate", "duplicate"}:
                continue
            items.append(self._reference_from_candidate(candidate))
        return items

    def _reference_from_candidate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        label = str(candidate.get("label") or "")
        text = str(candidate.get("text") or "")
        metadata = current_fingerprint_metadata(label, text, dict(candidate.get("metadata") or {}))
        fp_text = _fingerprintable_text(label, text, metadata)
        return {
            "id": str(candidate.get("id") or ""),
            "label": str(candidate.get("label") or ""),
            "kind": "candidate",
            "tokens": set(metadata.get("tokens") or self._tokens(fp_text)),
            "fingerprint": str(
                metadata.get("fingerprint")
                or candidate_fingerprint(
                    str(candidate.get("label") or ""), str(candidate.get("text") or ""), metadata
                )
            ),
            "meeting_id": str(metadata.get("meeting_id") or ""),
            "work_item_id": str(metadata.get("work_item_id") or ""),
            "source_type": str(candidate.get("source_type") or metadata.get("source") or ""),
            "source_ref": str(candidate.get("source_ref") or metadata.get("granola_url") or ""),
            "origin_key": candidate_origin_key(candidate) or str(metadata.get("origin_key") or ""),
            "content_hash": str(metadata.get("content_hash") or ""),
            "fact_subject": str(metadata.get("fact_subject") or ""),
        }

    def _is_same_queue_item(self, candidate: dict[str, Any], reference: dict[str, Any]) -> bool:
        """True when `reference` is this card being refreshed, not a second copy."""
        if str(reference.get("kind") or "") == "memory":
            return False
        cand_id = str(candidate.get("id") or "")
        ref_id = str(reference.get("id") or "")
        if cand_id and ref_id and cand_id == ref_id:
            return True
        metadata = dict(candidate.get("metadata") or {})
        cand_origin = candidate_origin_key(candidate) or str(metadata.get("origin_key") or "")
        ref_origin = str(reference.get("origin_key") or "")
        if cand_origin and ref_origin and cand_origin == ref_origin:
            return True
        cand_ref = str(candidate.get("source_ref") or metadata.get("granola_url") or "").strip()
        ref_ref = str(reference.get("source_ref") or "").strip()
        cand_source = str(candidate.get("source_type") or metadata.get("source") or "").strip().lower()
        ref_source = str(reference.get("source_type") or "").strip().lower()
        cand_label = str(candidate.get("label") or "").strip()
        ref_label = str(reference.get("label") or "").strip()
        if cand_ref and ref_ref and cand_ref == ref_ref and cand_source == ref_source and cand_label == ref_label:
            return True
        return False

    def _duplicate_hit(self, reference: dict[str, Any], score: float, reason: str = "") -> dict[str, Any]:
        kind = str(reference.get("kind") or "memory")
        if kind not in {"memory", "candidate"}:
            kind = "memory"
        hit = {
            "duplicate": True,
            "duplicate_score": score if score == 1.0 else round(float(score), 3),
            "duplicate_of": reference.get("id"),
            "duplicate_label": reference.get("label"),
            "duplicate_kind": kind,
        }
        if reason:
            hit["duplicate_reason"] = reason
        return hit

    def _enrich_candidate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        enriched = dict(candidate)
        metadata = dict(enriched.get("metadata") or {})
        label = str(enriched.get("label") or "")
        text = str(enriched.get("text") or "")
        # Not setdefault: a fingerprint carried over from an older build is
        # stale rather than authoritative, so re-stamp anything below the
        # current version instead of trusting it. Its token sample came from
        # the same old tokenizer, so it is re-stamped with it.
        if not metadata.get("fingerprint") or int(metadata.get("fingerprint_version") or 0) < FINGERPRINT_VERSION:
            metadata["fingerprint"] = candidate_fingerprint(label, text, metadata)
            metadata["fingerprint_version"] = FINGERPRINT_VERSION
            metadata["tokens"] = candidate_tokens(label, text, metadata)
        elif not metadata.get("tokens"):
            metadata["tokens"] = candidate_tokens(label, text, metadata)
        metadata.setdefault("duplicate", False)
        enriched["metadata"] = metadata
        return enriched

    def _find_duplicate(
        self,
        candidate: dict[str, Any],
        index: _ReferenceIndex,
        by_fingerprint: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Best duplicate among ``index.references``, as a scan in list order would pick it."""
        metadata = dict(candidate.get("metadata") or {})
        candidate_tokens = set(metadata.get("tokens") or [])
        candidate_fp = str(metadata.get("fingerprint") or "")
        candidate_meeting_id = str(metadata.get("meeting_id") or "").strip()
        candidate_work_item_id = str(metadata.get("work_item_id") or "").strip()
        candidate_source = str(candidate.get("source_type") or metadata.get("source") or "")
        if candidate_fp:
            # Fast path: exact fingerprint match without scanning every reference.
            exact = by_fingerprint.get(candidate_fp)
            if exact and not self._is_same_queue_item(candidate, exact):
                return self._duplicate_hit(exact, 1.0)
        references = index.references
        if candidate_work_item_id:
            # The first eligible reference with the same work item id wins outright,
            # ahead of any similarity match.
            for position in index.work_items.get(candidate_work_item_id, ()):
                reference = references[position]
                if self._is_same_queue_item(candidate, reference) or self._other_meeting(candidate_meeting_id, reference):
                    continue
                return self._duplicate_hit(reference, 1.0, "same Azure Boards work item id")
        best: dict[str, Any] | None = None
        # Short Granola stubs are mostly metadata; demand a stricter match.
        threshold = (
            GRANOLA_STUB_DUPLICATE_THRESHOLD
            if candidate_source == "granola" and len(candidate_tokens) < 16
            else DUPLICATE_THRESHOLD
        )
        # Only references that can reach the threshold, still in list order, so the
        # first of equal scores keeps winning. The eligibility checks are pure and
        # cost more than the score, so they run only for a score that would win.
        for position in index.matches(candidate_tokens, threshold):
            index.evaluations += 1
            score = self._similarity(candidate_tokens, index.ref_tokens[position])
            if score < threshold or (best and score <= float(best["duplicate_score"])):
                continue
            reference = references[position]
            ref_work_item_id = str(reference.get("work_item_id") or "").strip()
            if candidate_work_item_id and ref_work_item_id and candidate_work_item_id != ref_work_item_id:
                continue
            if self._is_same_queue_item(candidate, reference) or self._other_meeting(candidate_meeting_id, reference):
                continue
            best = self._duplicate_hit(reference, score)
        if best is not None:
            _LOG.debug("candidate %s duplicates %s score=%s", candidate.get("id") or "<new>", best["duplicate_of"], best["duplicate_score"])
        return best

    def _other_meeting(self, candidate_meeting_id: str, reference: dict[str, Any]) -> bool:
        """Distinct Granola/meeting identities are never textual duplicates of each other."""
        ref_meeting_id = str(reference.get("meeting_id") or "").strip()
        return bool(candidate_meeting_id and ref_meeting_id and candidate_meeting_id != ref_meeting_id)

    def _tokens(self, text: str) -> set[str]:
        return _token_set(text, DUPLICATE_STOPWORDS)

    def _fingerprint(self, text: str) -> str:
        return fingerprint_from_tokens(self._tokens(text))

    def _similarity(self, left: set[str], right: set[str]) -> float:
        return _token_similarity(left, right, containment_weight=0.85)
