"""HTML Normalization, Canonical SHA-256 Checksum, and 3-Hash Versioning.

Handles Microsoft Word / Outlook / Gmail HTML bodies, extracts table contents
cleanly, blocks PII columns from hashing/serialization, and computes independent
semantic, FTS, metadata, and canonical source-row hashes.
"""

import base64
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import html as html_lib
import json
import re
from typing import Any, Dict, List, Optional
import uuid

from bs4 import BeautifulSoup, Comment

from .profile import StructuredEntityProfile

_NULL_STRINGS = {"", "null", "none", "nan", "n/a"}
_CID_IMAGE_RE = re.compile(r"\[?cid:[^\s\]>]+\]?", re.IGNORECASE)
_VML_TAG_PREFIXES = ("o:", "v:", "w:", "m:")


@dataclass(frozen=True)
class RecordHashes:
    """Independent hashes separating issue semantics from operational state."""

    semantic_hash: str
    fts_hash: str
    metadata_hash: str
    source_row_checksum: str


def _is_empty_sentinel(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip().lower() in _NULL_STRINGS:
        return True
    return False


def normalize_for_json(value: Any) -> Any:
    """Normalize arbitrary Python/DB scalar types into deterministic JSON primitives."""
    if _is_empty_sentinel(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Decimal):
        normalized = value.normalize()
        return format(normalized, "f")
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value).lower()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {str(k): normalize_for_json(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [normalize_for_json(v) for v in value]
    return re.sub(r"\s+", " ", str(value)).strip()


def calculate_source_checksum(
    row: Dict[str, Any],
    profile: StructuredEntityProfile,
) -> str:
    """Compute canonical 64-char SHA-256 checksum over allowlisted non-PII source fields."""
    allowed_cols = profile.allowed_non_pii_columns()
    payload = {col: normalize_for_json(row.get(col)) for col in allowed_cols}
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class HTMLNormalizer:
    """Extracts clean, meaningful text from HTML-formatted ticket descriptions."""

    @staticmethod
    def clean_html(raw_html: Optional[str]) -> str:
        """Strip Word/Outlook/Gmail markup while preserving readable prose and tables."""
        if _is_empty_sentinel(raw_html):
            return ""
        text_raw = str(raw_html)
        if "<" not in text_raw and ">" not in text_raw:
            return HTMLNormalizer._clean_plain_text(text_raw)

        soup = BeautifulSoup(text_raw, "html.parser")

        # Remove comments (including Word conditional comments <!--[if gte mso 9]>...<![endif]-->)
        for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
            comment.extract()

        # Remove non-content / style / script / head / xml blocks
        for tag in soup.find_all(["style", "script", "head", "xml", "meta", "link", "noscript"]):
            tag.decompose()

        # Remove Microsoft Word / Office VML tags
        for tag in list(soup.find_all(True)):
            tag_name = (tag.name or "").lower()
            if tag_name.startswith(_VML_TAG_PREFIXES):
                tag.decompose()

        # Strip purely decorative/image figures (keep alt text if meaningful)
        for img in soup.find_all("img"):
            alt = (img.get("alt") or "").strip()
            img.replace_with(f" {alt} " if alt else " ")

        # Convert HTML tables into readable pipe-delimited rows
        for table in soup.find_all("table"):
            row_lines: List[str] = []
            for tr in table.find_all("tr"):
                cells = [
                    re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
                    for cell in tr.find_all(["th", "td"])
                ]
                cells = [c for c in cells if c]
                if cells:
                    row_lines.append(" | ".join(cells))
            table.replace_with("\n" + "\n".join(row_lines) + "\n" if row_lines else "\n")

        # Preserve line breaks cleanly
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for block in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "tr"]):
            block.insert_before("\n")
            block.insert_after("\n")

        extracted = soup.get_text(" ")
        return HTMLNormalizer._clean_plain_text(extracted)

    @staticmethod
    def _clean_plain_text(text: str) -> str:
        unescaped = html_lib.unescape(text)
        unescaped = unescaped.replace("\xa0", " ").replace("\u200b", " ")
        unescaped = _CID_IMAGE_RE.sub("", unescaped)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in unescaped.splitlines()]
        lines = [ln for ln in lines if ln]
        return "\n".join(lines).strip()

    @classmethod
    def coalesce_description(
        cls,
        row: Dict[str, Any],
        profile: StructuredEntityProfile,
    ) -> str:
        """Coalesce supplementary text and HTML description columns cleanly without duplication."""
        html_col_set = {c.lower() for c in profile.html_columns}
        parts: List[str] = []
        seen_normalized = set()
        for col in profile.description_columns:
            raw_val = row.get(col)
            if _is_empty_sentinel(raw_val):
                continue
            cleaned = (
                cls.clean_html(str(raw_val))
                if col.lower() in html_col_set
                else cls._clean_plain_text(str(raw_val))
            )
            if cleaned and cleaned.lower() not in seen_normalized:
                seen_normalized.add(cleaned.lower())
                parts.append(cleaned)
        return "\n\n".join(parts).strip()

    @staticmethod
    def extract_attachment_filenames(raw_paths: Optional[str]) -> List[str]:
        """Extract attachment filenames only (never fetches or indexes binary contents)."""
        if _is_empty_sentinel(raw_paths):
            return []
        items = [p.strip() for p in str(raw_paths).split(",") if p.strip()]
        return [item.replace("\\", "/").split("/")[-1] for item in items if item]


def _sha256_json(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_record_hashes(
    *,
    raw_row: Dict[str, Any],
    profile: StructuredEntityProfile,
    normalized_subject: str,
    normalized_description: str,
    normalized_resolution: str,
    mapped_status: str,
    effective_state: str,
    resolution_quality: str,
    structured_metadata: Dict[str, Any],
    embedding_model: str,
) -> RecordHashes:
    """Compute independent semantic, FTS, metadata, and canonical source checksums.

    - semantic_hash covers ONLY issue-defining fields + normalizer/model versions.
      Operational state changes (status_code, resolution, resolve_date) do NOT mutate it.
    - fts_hash covers searchable text across issue, resolution, branch, and categories.
    - metadata_hash explicitly includes normalized_resolution, resolution_quality,
      effective_state, and status_mapping_version so resolution/mapping changes are tracked.
    """
    record_type = normalize_for_json(raw_row.get(profile.record_type_column)) if profile.record_type_column else None
    cats = {c: normalize_for_json(raw_row.get(c)) for c in profile.category_columns}
    business_key = normalize_for_json(raw_row.get(profile.business_key))
    branch_vals = {c: normalize_for_json(raw_row.get(c)) for c in profile.branch_columns}
    status_code = normalize_for_json(raw_row.get(profile.status_column))

    semantic_hash = _sha256_json(
        {
            "subject": normalized_subject,
            "record_type": record_type,
            "categories": cats,
            "description": normalized_description,
            "normalization_version": profile.normalization_version,
            "embedding_model": embedding_model,
        }
    )

    fts_hash = _sha256_json(
        {
            "business_key": business_key,
            "subject": normalized_subject,
            "description": normalized_description,
            "resolution": normalized_resolution,
            "branch": branch_vals,
            "categories": cats,
        }
    )

    lifecycle = profile.lifecycle_date_columns
    lifecycle_vals = {
        "created_at": normalize_for_json(raw_row.get(lifecycle.created_at)),
        "modified_at": normalize_for_json(raw_row.get(lifecycle.modified_at)),
        "resolved_at": normalize_for_json(raw_row.get(lifecycle.resolved_at)) if lifecycle.resolved_at else None,
        "closed_at": normalize_for_json(raw_row.get(lifecycle.closed_at)) if lifecycle.closed_at else None,
        "reopened_at": normalize_for_json(raw_row.get(lifecycle.reopened_at)) if lifecycle.reopened_at else None,
        "second_resolved_at": (
            normalize_for_json(raw_row.get(lifecycle.second_resolved_at))
            if lifecycle.second_resolved_at
            else None
        ),
    }

    metadata_hash = _sha256_json(
        {
            "status_code": status_code,
            "mapped_status": mapped_status,
            "effective_state": effective_state,
            "resolution_quality": resolution_quality,
            "normalized_resolution": normalized_resolution,
            "lifecycle": lifecycle_vals,
            "priority": normalize_for_json(raw_row.get(profile.priority_column)) if profile.priority_column else None,
            "group": normalize_for_json(raw_row.get(profile.group_column)) if profile.group_column else None,
            "status_mapping_version": profile.status_mapping_version,
            "structured_metadata": normalize_for_json(structured_metadata),
        }
    )

    source_row_checksum = calculate_source_checksum(raw_row, profile)

    return RecordHashes(
        semantic_hash=semantic_hash,
        fts_hash=fts_hash,
        metadata_hash=metadata_hash,
        source_row_checksum=source_row_checksum,
    )
