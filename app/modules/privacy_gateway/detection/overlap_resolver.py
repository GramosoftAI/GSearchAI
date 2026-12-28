"""Protected document-marker spans, duplicate removal, and deterministic overlap resolution."""

from __future__ import annotations

from bisect import bisect_left
import re
from typing import Dict, List, Sequence, Tuple

from ..schemas import EntityDetection


def _merge_sorted_intervals(spans: Sequence[Tuple[int, int]]) -> Tuple[List[int], List[int]]:
    if not spans:
        return [], []
    ordered = sorted((s, e) for s, e in spans if 0 <= s < e)
    merged_starts: List[int] = []
    merged_ends: List[int] = []
    for s, e in ordered:
        if not merged_starts or s > merged_ends[-1]:
            merged_starts.append(s)
            merged_ends.append(e)
        elif e > merged_ends[-1]:
            merged_ends[-1] = e
    return merged_starts, merged_ends


def _overlaps_sorted(s: int, e: int, starts: List[int], ends: List[int]) -> bool:
    if not starts:
        return False
    idx = bisect_left(ends, s + 1)
    return idx < len(starts) and starts[idx] < e

# Existing document/citation/image markers and gateway tokens that MUST never be overwritten.
_PROTECTED_PATTERNS: Tuple[re.Pattern[str], ...] = (
    # Image base64 placeholders produced by PDFExtractor
    re.compile(r"__IMG_BASE64_PLACEHOLDER_\d+__"),
    # Standard GSearchAI citation tags & page/chunk markers
    re.compile(r"\[Source:[^\]\n]{1,160}\]"),
    re.compile(r"\[Page\s+\d+(?:[-–]\d+)?\]", re.IGNORECASE),
    re.compile(r"\[Chunk\s+\d+\]", re.IGNORECASE),
    # Already-masked Privacy Gateway opaque placeholders, literal placeholder-like tokens, or redacted markers
    re.compile(r"<[A-Z][A-Z0-9_]{1,40}_(?:gw_[0-9a-f]{12}|\d{3,})>"),
    re.compile(r"\[REDACTED(?:_[A-Z0-9_]{1,40})?\]"),
)


def find_protected_spans(text: str) -> List[Tuple[int, int]]:
    """Return sorted character intervals that must remain untouched during transformation."""
    spans: List[Tuple[int, int]] = []
    for pat in _PROTECTED_PATTERNS:
        for m in pat.finditer(text):
            spans.append((m.start(), m.end()))
    spans.sort()
    return spans


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def resolve_overlaps(
    detections: Sequence[EntityDetection],
    *,
    protected_spans: Sequence[Tuple[int, int]] = (),
) -> List[EntityDetection]:
    """Remove protected-span collisions, deduplicate, and deterministically resolve overlaps.

    Winner ranking on overlapping spans:
    1. Higher entity priority (Secrets > Checksum IDs > Structured Validators > Custom > NER/Context)
    2. Higher normalized confidence score
    3. Longer character span (prevents inner substring fragments from beating full IDs/addresses)
    4. Earlier start offset (tie-breaker for full reproducibility)
    """
    if not detections:
        return []

    prot_starts, prot_ends = _merge_sorted_intervals(protected_spans) if protected_spans else ([], [])

    # 1. Exclude detections overlapping existing document markers, citations, or placeholders
    filtered: List[EntityDetection] = []
    for det in detections:
        if det.start < 0 or det.start >= det.end:
            continue
        if prot_starts and _overlaps_sorted(det.start, det.end, prot_starts, prot_ends):
            continue
        filtered.append(det)

    if not filtered:
        return []

    # 2. Deduplicate identical `(start, end, entity_type)` detections deterministically
    dedup_map: Dict[Tuple[int, int, str], EntityDetection] = {}
    for det in filtered:
        key = (det.start, det.end, det.entity_type)
        existing = dedup_map.get(key)
        if existing is None:
            dedup_map[key] = det
        else:
            if det.confidence > existing.confidence:
                merged_meta = dict(existing.metadata)
                merged_meta.update(det.metadata)
                sources = {existing.source, det.source}
                merged_meta["merged_sources"] = sorted(sources)
                dedup_map[key] = det.model_copy(
                    update={"metadata": merged_meta}
                )
            elif det.source != existing.source:
                merged_meta = dict(existing.metadata)
                sources = set(merged_meta.get("merged_sources", [existing.source]))
                sources.add(det.source)
                merged_meta["merged_sources"] = sorted(sources)
                dedup_map[key] = existing.model_copy(update={"metadata": merged_meta})

    candidates = list(dedup_map.values())

    # 3. Sort by descending precedence, confidence, span_length; ascending start/entity_type
    candidates.sort(
        key=lambda d: (
            -d.priority,
            -round(d.confidence, 6),
            -d.span_length,
            d.start,
            d.entity_type,
        )
    )

    accepted: List[EntityDetection] = []
    acc_starts: List[int] = []
    acc_ends: List[int] = []
    for cand in candidates:
        if _overlaps_sorted(cand.start, cand.end, acc_starts, acc_ends):
            continue
        accepted.append(cand)
        pos = bisect_left(acc_starts, cand.start)
        acc_starts.insert(pos, cand.start)
        acc_ends.insert(pos, cand.end)

    # 4. Return in strictly increasing text order
    accepted.sort(key=lambda d: (d.start, d.end, d.entity_type))
    return accepted
