"""
Reusable Query-Intent & Resource-Identification Detector.

Classifies incoming conversation queries into:
- GREETING: Casual greeting / acknowledgement (skip retrieval & disambiguation)
- CONVERSATION_UPLOAD: Explicitly refers to a newly uploaded conversation attachment
- COMBINED_EXPLICIT: Explicitly requests combining/comparing attachment and Knowledge Base
- SPECIFIC_KB: Identifies one or more specific Knowledge Base resources via name, alias, topic, or chunk evidence
- SINGLE_RESOURCE_DIRECT: Only one KB resource exists -> proceed directly without selection prompt
- AMBIGUOUS_GENERAL: Generalized/underspecified query across multiple KB resources -> prompt user to choose
"""

from dataclasses import dataclass, field
from enum import Enum
import logging
import re
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)


class QueryScope(str, Enum):
    GREETING = "greeting"
    CONVERSATION_UPLOAD = "conversation_upload"
    COMBINED_EXPLICIT = "combined_explicit"
    SPECIFIC_KB = "specific_kb"
    SINGLE_RESOURCE_DIRECT = "single_resource_direct"
    AMBIGUOUS_GENERAL = "ambiguous_general"


_GREETING_RE = re.compile(
    r"^\s*(hello|hi|hey|good\s+morning|good\s+afternoon|good\s+evening|howdy|greetings|thanks|thank\s+you|how\s+are\s+you)(\s+(there|everyone|all|friend))?[!.,?]*\s*$",
    re.IGNORECASE,
)

_UPLOAD_REF_RE = re.compile(
    r"\b("
    r"(?:the\s+|this\s+|my\s+)?(?:uploaded|attached)\s+(?:pdf|doc|document|file|attachment)s?"
    r"|this\s+(?:pdf|attachment|uploaded\s+file)"
    r"|(?:pdf|file|document)\s+(?:i\s+)?(?:just\s+)?(?:uploaded|attached|sent|shared)"
    r")\b",
    re.IGNORECASE,
)

_COMBINE_RE = re.compile(
    r"\b(compare|comparison|both|alongside|together\s+with|knowledge\s*base|existing\s+kb|original\s+doc)\b",
    re.IGNORECASE,
)

_GENERIC_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "can", "could",
    "describe", "detail", "details", "do", "does", "doc", "docs", "document", "documents",
    "explain", "file", "files", "for", "from", "give", "how", "i", "in", "info",
    "information", "is", "it", "its", "just", "list", "me", "my", "of", "on", "or",
    "overview", "pdf", "please", "policy", "provide", "report", "resource", "resources",
    "show", "summarize", "summary", "tell", "that", "the", "their", "them", "these",
    "this", "those", "to", "what", "when", "where", "which", "who", "why", "with", "would",
    "you", "your", "about", "all", "any", "content", "contents", "data", "key", "main",
    "points", "highlights", "limit", "limits", "rule", "rules", "criteria",
}


@dataclass
class ResourceDescriptor:
    kb_id: str
    filename: str
    resource_type: str  # pdf, docx, excel, csv, url, database, document
    canonical_name: Optional[str] = None
    aliases: List[str] = field(default_factory=list)
    description: Optional[str] = None
    source_url: Optional[str] = None
    metadata_text: str = ""

    def to_candidate_dict(self) -> Dict[str, Any]:
        return {
            "kb_id": self.kb_id,
            "filename": self.filename,
            "resource_type": self.resource_type,
            "description": self.description or "",
        }


@dataclass
class IntentDecision:
    scope: QueryScope
    matched_kb_ids: List[str] = field(default_factory=list)
    candidates: List[Dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    confidence: float = 0.0


def _infer_resource_type(kb: Any, is_excel: bool = False, is_db: bool = False) -> str:
    if is_db:
        return "database"
    if is_excel:
        name_low = (getattr(kb, "name", "") or "").lower()
        return "csv" if name_low.endswith(".csv") else "excel"
    src = str(getattr(kb, "source", "") or "").lower()
    name = str(getattr(kb, "name", "") or "").lower()
    if src.startswith("http://") or src.startswith("https://") or "website" in src or "url" in src:
        return "url"
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith(".docx") or name.endswith(".doc"):
        return "docx"
    if name.endswith(".csv"):
        return "csv"
    if name.endswith(".xlsx") or name.endswith(".xls"):
        return "excel"
    return "document"


def _tokenize_substantive(text: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [t for t in tokens if len(t) >= 3 and t not in _GENERIC_STOPWORDS]


class QueryIntentDetector:
    """Identifies whether a query targets an uploaded PDF, a specific KB resource, or is ambiguous."""

    @staticmethod
    def build_descriptors(
        doc_kbs: Sequence[Any],
        excel_kbs: Sequence[Any],
        db_kbs: Sequence[Any] = (),
    ) -> List[ResourceDescriptor]:
        descriptors: List[ResourceDescriptor] = []
        seen_ids = set()

        for kb in doc_kbs:
            kid = str(getattr(kb, "id", ""))
            if not kid or kid in seen_ids:
                continue
            seen_ids.add(kid)
            name = getattr(kb, "name", None) or getattr(kb, "canonical_name", None) or f"Document_{kid[:8]}"
            meta = getattr(kb, "metadata_json", None) or {}
            meta_str = " ".join(str(v) for v in meta.values()) if isinstance(meta, dict) else ""
            descriptors.append(
                ResourceDescriptor(
                    kb_id=kid,
                    filename=str(name),
                    resource_type=_infer_resource_type(kb),
                    canonical_name=getattr(kb, "canonical_name", None),
                    aliases=list(getattr(kb, "aliases", None) or []),
                    description=getattr(kb, "description", None),
                    source_url=str(getattr(kb, "source", "") or ""),
                    metadata_text=meta_str,
                )
            )

        for kb in excel_kbs:
            kid = str(getattr(kb, "id", ""))
            if not kid or kid in seen_ids:
                continue
            seen_ids.add(kid)
            name = getattr(kb, "name", None) or getattr(kb, "canonical_name", None) or f"Dataset_{kid[:8]}"
            descriptors.append(
                ResourceDescriptor(
                    kb_id=kid,
                    filename=str(name),
                    resource_type=_infer_resource_type(kb, is_excel=True),
                    canonical_name=getattr(kb, "canonical_name", None),
                    aliases=list(getattr(kb, "aliases", None) or []),
                    description=getattr(kb, "description", None),
                )
            )

        for db_kb in db_kbs:
            kid = str(getattr(db_kb, "id", ""))
            if not kid or kid in seen_ids:
                continue
            seen_ids.add(kid)
            name = getattr(db_kb, "name", None) or getattr(db_kb, "database_name", None) or f"Database_{kid[:8]}"
            descriptors.append(
                ResourceDescriptor(
                    kb_id=kid,
                    filename=str(name),
                    resource_type="database",
                    description=getattr(db_kb, "description", None),
                )
            )

        return descriptors

    @staticmethod
    def detect_intent(
        query: str,
        resources: Sequence[ResourceDescriptor],
        ephemeral_doc_names: Sequence[str] = (),
        active_target_kb_id: Optional[str] = None,
        chunk_probe_kb_ids: Optional[Sequence[str]] = None,
        just_attached_ephemeral: bool = False,
        ephemeral_doc_items: Sequence[Dict[str, Any]] = (),
        ephemeral_strong_match: bool = False,
    ) -> IntentDecision:
        if _GREETING_RE.match(query or ""):
            return IntentDecision(scope=QueryScope.GREETING, reason="greeting", confidence=1.0)

        q_lower = (query or "").lower()
        has_ephemeral = len(ephemeral_doc_names) > 0 or len(ephemeral_doc_items) > 0

        # 1. Explicit reference to attached temporary PDF (filename or deictic reference)
        matched_ephem_items = []
        for item in ephemeral_doc_items:
            fn = str(item.get("filename") or "")
            stem = re.sub(r"\.pdf$", "", fn.lower()).strip()
            stem_spaced = stem.replace("_", " ").replace("-", " ")
            if len(stem) > 3 and (stem in q_lower or stem_spaced in q_lower):
                matched_ephem_items.append(item)

        mentions_ephem_name = bool(matched_ephem_items) or any(
            len(re.sub(r"\.pdf$", "", fn.lower()).strip()) > 3
            and (
                re.sub(r"\.pdf$", "", fn.lower()).strip() in q_lower
                or re.sub(r"\.pdf$", "", fn.lower()).replace("_", " ").replace("-", " ").strip() in q_lower
            )
            for fn in ephemeral_doc_names
        )
        explicit_upload_ref = bool(_UPLOAD_REF_RE.search(q_lower)) or mentions_ephem_name
        explicit_combine = bool(_COMBINE_RE.search(q_lower))

        if has_ephemeral and explicit_upload_ref:
            if explicit_combine and resources:
                return IntentDecision(
                    scope=QueryScope.COMBINED_EXPLICIT,
                    matched_kb_ids=[r.kb_id for r in resources],
                    reason="explicit_upload_and_kb_combine",
                    confidence=0.95,
                )
            # If user said "uploaded pdf" ambiguously when MULTIPLE temporary PDFs exist for this agent
            if not mentions_ephem_name and not just_attached_ephemeral and len(ephemeral_doc_items) > 1:
                return IntentDecision(
                    scope=QueryScope.AMBIGUOUS_GENERAL,
                    candidates=list(ephemeral_doc_items),
                    reason="ambiguous_multiple_attached_pdfs",
                    confidence=0.88,
                )
            return IntentDecision(
                scope=QueryScope.CONVERSATION_UPLOAD,
                matched_kb_ids=[str(i.get("kb_id")) for i in matched_ephem_items if i.get("kb_id")],
                reason="explicit_upload_reference",
                confidence=0.95,
            )

        # If no KB resources exist at all, use upload if present
        if not resources:
            if has_ephemeral:
                return IntentDecision(
                    scope=QueryScope.CONVERSATION_UPLOAD,
                    reason="no_kb_resources_only_upload",
                    confidence=0.9,
                )
            return IntentDecision(scope=QueryScope.SINGLE_RESOURCE_DIRECT, reason="empty_kb", confidence=0.5)

        # 2. Check explicit filename / canonical name / alias match against KB resources
        exact_matches: List[str] = []
        for r in resources:
            candidates_str = [r.filename]
            if r.canonical_name:
                candidates_str.append(r.canonical_name)
            candidates_str.extend(r.aliases or [])

            matched = False
            for raw in candidates_str:
                clean = re.sub(r"\.(pdf|docx?|xlsx?|csv|txt)$", "", str(raw).lower()).strip()
                clean_spaced = clean.replace("_", " ").replace("-", " ")
                if len(clean) >= 4 and (
                    re.search(rf"\b{re.escape(clean)}\b", q_lower)
                    or re.search(rf"\b{re.escape(clean_spaced)}\b", q_lower)
                ):
                    matched = True
                    break
            if matched:
                exact_matches.append(r.kb_id)

        if exact_matches:
            return IntentDecision(
                scope=QueryScope.SPECIFIC_KB,
                matched_kb_ids=exact_matches,
                reason="explicit_resource_name_match",
                confidence=0.95,
            )

        # 3. Substantive topic/keyword scoring (metadata + optional chunk probe)
        topic_tokens = _tokenize_substantive(query)

        # If the user JUST attached a PDF in this turn (and didn't name a KB resource above),
        # treat the question as targeting the newly attached PDF unless they asked to combine with KB.
        if just_attached_ephemeral and has_ephemeral:
            if explicit_combine and resources:
                return IntentDecision(
                    scope=QueryScope.COMBINED_EXPLICIT,
                    matched_kb_ids=[r.kb_id for r in resources],
                    reason="just_attached_and_kb_combine",
                    confidence=0.95,
                )
            return IntentDecision(
                scope=QueryScope.CONVERSATION_UPLOAD,
                reason="just_attached_ephemeral_priority",
                confidence=0.95,
            )

        # If a follow-up target_kb_id is already active in this session and user did not switch docs
        if active_target_kb_id and any(r.kb_id == active_target_kb_id for r in resources):
            if not explicit_combine:
                return IntentDecision(
                    scope=QueryScope.SPECIFIC_KB,
                    matched_kb_ids=[active_target_kb_id],
                    reason="session_retained_target_kb",
                    confidence=0.9,
                )

        # Cross-conversation temporary PDF intelligence:
        # If an agent-scoped temporary PDF matches the query strongly and KB probe did not isolate a KB,
        # prioritize the temporary PDF without polluting it with unrelated KB chunks.
        if has_ephemeral and ephemeral_strong_match and not chunk_probe_kb_ids and not explicit_combine:
            return IntentDecision(
                scope=QueryScope.CONVERSATION_UPLOAD,
                reason="agent_temp_pdf_content_match",
                confidence=0.88,
            )

        # Only 1 KB resource exists (and no ephemeral PDFs) -> proceed directly without asking
        if len(resources) == 1 and not has_ephemeral:
            return IntentDecision(
                scope=QueryScope.SINGLE_RESOURCE_DIRECT,
                matched_kb_ids=[resources[0].kb_id],
                reason="single_kb_resource",
                confidence=0.9,
            )

        # No substantive topic tokens -> generalized/ambiguous query ("summarize this", "explain the policy")
        if not topic_tokens:
            all_cands = list(ephemeral_doc_items) + [r.to_candidate_dict() for r in resources]
            if len(all_cands) > 1:
                return IntentDecision(
                    scope=QueryScope.AMBIGUOUS_GENERAL,
                    candidates=all_cands,
                    reason="general_underspecified_query",
                    confidence=0.9,
                )
            return IntentDecision(
                scope=QueryScope.SINGLE_RESOURCE_DIRECT,
                matched_kb_ids=[resources[0].kb_id] if resources else [],
                reason="single_resource_fallback",
                confidence=0.85,
            )

        # Score resource metadata against topic tokens
        meta_scores: Dict[str, int] = {}
        for r in resources:
            haystack = " ".join(
                filter(None, [r.filename, r.canonical_name or "", " ".join(r.aliases), r.description or "", r.metadata_text])
            ).lower()
            haystack_tokens = set(re.findall(r"[a-z0-9]+", haystack))
            hits = sum(1 for tok in topic_tokens if tok in haystack_tokens)
            if hits > 0:
                meta_scores[r.kb_id] = hits

        if meta_scores:
            max_hits = max(meta_scores.values())
            top_meta = [kid for kid, sc in meta_scores.items() if sc == max_hits]
            # Strong metadata match: >=2 topic tokens OR single clear metadata hit when query is specific
            if max_hits >= 2 or (len(top_meta) == 1 and len(topic_tokens) <= 3):
                return IntentDecision(
                    scope=QueryScope.SPECIFIC_KB,
                    matched_kb_ids=top_meta,
                    reason="metadata_topic_match",
                    confidence=0.82,
                )

        # 4. Chunk-content probe evidence (e.g. "What is Hikers PA?" inside doc chunks)
        if chunk_probe_kb_ids:
            valid_probe_ids = [kid for kid in chunk_probe_kb_ids if any(r.kb_id == kid for r in resources)]
            if valid_probe_ids and len(valid_probe_ids) < len(resources):
                return IntentDecision(
                    scope=QueryScope.SPECIFIC_KB,
                    matched_kb_ids=valid_probe_ids,
                    reason="chunk_content_probe_match",
                    confidence=0.85,
                )

        # 5. If multiple resources exist and neither metadata nor chunk probe isolated a clear resource
        if len(topic_tokens) <= 2 and not chunk_probe_kb_ids:
            return IntentDecision(
                scope=QueryScope.AMBIGUOUS_GENERAL,
                candidates=[r.to_candidate_dict() for r in resources],
                reason="ambiguous_low_specificity_query",
                confidence=0.75,
            )

        # Specific multi-token query with broad/multi-doc relevance -> allow hybrid search across resources
        return IntentDecision(
            scope=QueryScope.SPECIFIC_KB,
            matched_kb_ids=[r.kb_id for r in resources],
            reason="multi_token_broad_search",
            confidence=0.7,
        )
