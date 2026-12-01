"""Phase 0 Standalone Ticket Intelligence Engine (No Live PostgreSQL Required).

Proves the complete hybrid retrieval, routing, resolution quality verification,
and grounded dual-citation synthesis pipeline against ticket.csv and sample
document knowledge.
"""

from collections import Counter
import csv
from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple
from pydantic import BaseModel, Field

from .html_normalizer import HTMLNormalizer, RecordHashes, compute_record_hashes
from .profile import StructuredEntityProfile, default_ticket_profile
from .verifier import (
    DocumentEvidence,
    EffectiveTicketState,
    EvidenceSet,
    FreshnessStatus,
    ResolutionQuality,
    TicketEvidence,
    TicketEvidenceVerifier,
)

_TICKET_ID_RE = re.compile(r"\b((?:INC|SR|CHG|PRB)-\d+)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9@._/-]+")

_STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "then", "when", "at", "from", "by",
    "for", "with", "about", "into", "to", "of", "in", "on", "is", "are", "was", "were",
    "be", "been", "being", "have", "has", "had", "do", "does", "did", "can", "could",
    "should", "would", "will", "what", "which", "who", "how", "why", "where", "there",
    "this", "that", "these", "those", "my", "our", "your", "i", "we", "me", "us", "it",
    "its", "they", "them", "please", "kindly", "dear", "sir", "team", "regards", "hi",
    "hello", "fwd", "re", "any", "anyone", "faced", "facing", "issue", "problem",
    "system", "already", "still", "even", "though", "also", "need", "needs", "getting",
}

# Domain normalization & synonym bridge (normalizes typos and paraphrases cleanly)
_SYNONYM_MAP: Dict[str, List[str]] = {
    "win": ["windows"],
    "win11": ["windows", "11"],
    "windows11": ["windows", "11"],
    "thinclaint": ["thin", "client", "thinclient"],
    "thinclient": ["thin", "client"],
    "prblem": ["problem"],
    "turning": ["power", "turn"],
    "automatically": ["auto"],
    "keeps": ["keep", "time"],
    "screen": ["display", "monitor"],
    "display": ["screen", "monitor"],
    "showing": ["appear", "appearing", "display", "view"],
    "appearing": ["showing", "appear"],
    "unable": ["not", "error", "fail", "failed"],
    "generated": ["generate", "generation", "generating"],
    "generation": ["generate", "generated", "generating"],
    "generating": ["generate", "generated", "generation"],
    "processed": ["completed", "released"],
    "completed": ["processed", "upgraded"],
    "registration": ["portal", "log", "call"],
    "copy": ["transfer"],
    "transfer": ["copy"],
    "missing": ["without", "w/o", "not", "available"],
    "without": ["w/o", "missing"],
    "w/o": ["without", "missing"],
}


def tokenize_normalized(text: str) -> List[str]:
    """Tokenize and expand domain synonyms/typos for deterministic hybrid matching."""
    low = (text or "").lower()
    low = low.replace("win 11", "windows 11").replace("thin-client", "thin client")
    raw_tokens = _TOKEN_RE.findall(low)
    expanded: List[str] = []
    for tok in raw_tokens:
        clean_tok = tok.strip(".,:;!?()[]{}\"'")
        if len(clean_tok) < 2 or clean_tok in _STOPWORDS:
            continue
        expanded.append(clean_tok)
        for syn in _SYNONYM_MAP.get(clean_tok, []):
            if syn not in _STOPWORDS:
                expanded.append(syn)
    return expanded


def _char_ngrams(text: str, n: int = 3) -> Counter:
    cleaned = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if len(cleaned) < n:
        return Counter([cleaned]) if cleaned else Counter()
    return Counter(cleaned[i : i + n] for i in range(len(cleaned) - n + 1))


def _cosine_counter(c1: Counter, c2: Counter) -> float:
    if not c1 or not c2:
        return 0.0
    common = set(c1.keys()) & set(c2.keys())
    dot = sum(c1[k] * c2[k] for k in common)
    if dot == 0:
        return 0.0
    norm1 = math.sqrt(sum(v * v for v in c1.values()))
    norm2 = math.sqrt(sum(v * v for v in c2.values()))
    return dot / (norm1 * norm2) if norm1 > 0 and norm2 > 0 else 0.0


@dataclass
class NormalizedTicketRecord:
    """In-memory representation of a normalized, hashed, non-PII mirror record."""

    source_pk: str
    ticket_num: str
    subject: str
    cleaned_description: str
    action_taken_resolution: str
    status_code: str
    branch_name: str
    category: str
    sub_category: str
    attachment_filenames: List[str]
    sanitized_row: Dict[str, Any]
    hashes: RecordHashes
    semantic_text: str
    fts_text: str
    semantic_tokens: Counter = field(default_factory=Counter)
    semantic_ngrams: Counter = field(default_factory=Counter)
    fts_tokens: Counter = field(default_factory=Counter)


class ExtractedEntities(BaseModel):
    ticket_ids: List[str] = Field(default_factory=list)
    issue_summary: str = ""
    branch: Optional[str] = None
    category: Optional[str] = None


class RoutingPlan(BaseModel):
    resolved_query: str
    intent: Literal[
        "ISSUE_INVESTIGATION",
        "EXACT_TICKET_LOOKUP",
        "ANALYTICAL_SQL",
        "POLICY_OR_DOC_LOOKUP",
        "HYBRID_INVESTIGATION",
        "CHITCHAT",
    ]
    sources: List[Literal["DOCUMENT_KB", "STRUCTURED_DB"]]
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities)
    operations: List[str] = Field(default_factory=list)
    confidence: float = 0.9
    safety_override_applied: Optional[str] = None


class Phase0TicketStore:
    """Stage 1 + Stage 2 ticket retrieval store loaded from ticket.csv."""

    def __init__(self, profile: Optional[StructuredEntityProfile] = None):
        self.profile = profile or default_ticket_profile()
        self.records: List[NormalizedTicketRecord] = []
        self.by_ticket_num: Dict[str, NormalizedTicketRecord] = {}
        self._idf: Dict[str, float] = {}

    def load_csv(
        self,
        csv_path: str | Path,
        embedding_model: str = "phase0-lexical-semantic-v1",
    ) -> int:
        """Load and normalize all records from CSV using StructuredEntityProfile."""
        self.records.clear()
        self.by_ticket_num.clear()
        pii_blocked = {c.lower() for c in self.profile.pii_blocked_columns}

        with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                sanitized_row = {
                    k: v for k, v in row.items() if k and k.lower() not in pii_blocked
                }
                source_pk = str(sanitized_row.get(self.profile.primary_key, "")).strip()
                ticket_num = str(sanitized_row.get(self.profile.business_key, "")).strip().upper()
                subject = HTMLNormalizer._clean_plain_text(
                    str(sanitized_row.get(self.profile.subject_column) or "")
                )
                cleaned_desc = HTMLNormalizer.coalesce_description(sanitized_row, self.profile)
                res_col = self.profile.resolution_columns[0]
                raw_res = sanitized_row.get(res_col) or ""
                cleaned_res = (
                    "" if str(raw_res).strip().upper() == "NULL"
                    else HTMLNormalizer._clean_plain_text(str(raw_res))
                )
                status_code = str(sanitized_row.get(self.profile.status_column) or "").strip()
                branch_name = str(sanitized_row.get("branch_name") or "").strip()
                if branch_name.upper() == "NULL":
                    branch_name = ""
                category = str(sanitized_row.get("category") or "").strip()
                sub_category = str(sanitized_row.get("sub_category") or "").strip()
                attachments = HTMLNormalizer.extract_attachment_filenames(
                    sanitized_row.get("attachment_file_paths")
                )

                # Pre-verify to populate metadata_hash with resolution_quality & effective_state
                verified = TicketEvidenceVerifier.verify_record(
                    profile=self.profile,
                    source_pk=source_pk,
                    ticket_num=ticket_num,
                    subject=subject,
                    cleaned_description=cleaned_desc,
                    status_code=status_code,
                    resolution_text=cleaned_res,
                    raw_row=sanitized_row,
                    attachment_filenames=attachments,
                )

                structured_meta = {
                    col: sanitized_row.get(col)
                    for col in self.profile.filter_allowlist_columns
                    if col in sanitized_row and col.lower() not in {
                        self.profile.primary_key.lower(),
                        self.profile.business_key.lower(),
                        self.profile.status_column.lower(),
                    }
                }
                structured_meta["attachment_filenames_only"] = attachments

                hashes = compute_record_hashes(
                    raw_row=sanitized_row,
                    profile=self.profile,
                    normalized_subject=subject,
                    normalized_description=cleaned_desc,
                    normalized_resolution=cleaned_res,
                    mapped_status=verified.mapped_status,
                    effective_state=verified.effective_state.value,
                    resolution_quality=verified.resolution_quality.value,
                    structured_metadata=structured_meta,
                    embedding_model=embedding_model,
                )

                # Semantic text focuses purely on issue semantics (NOT operational state/resolution)
                semantic_text = "\n".join(
                    part for part in [
                        f"Subject: {subject}",
                        f"Type: {sanitized_row.get('ticket_type') or ''}",
                        f"Category: {category} {sub_category}",
                        f"Description: {cleaned_desc}",
                    ]
                    if part.strip()
                )
                fts_text = f"{ticket_num} {subject} {cleaned_desc} {cleaned_res} {branch_name} {category} {sub_category}"

                rec = NormalizedTicketRecord(
                    source_pk=source_pk,
                    ticket_num=ticket_num,
                    subject=subject,
                    cleaned_description=cleaned_desc,
                    action_taken_resolution=cleaned_res,
                    status_code=status_code,
                    branch_name=branch_name,
                    category=category,
                    sub_category=sub_category,
                    attachment_filenames=attachments,
                    sanitized_row=sanitized_row,
                    hashes=hashes,
                    semantic_text=semantic_text,
                    fts_text=fts_text,
                    semantic_tokens=Counter(tokenize_normalized(semantic_text)),
                    semantic_ngrams=_char_ngrams(f"{subject} {cleaned_desc}"),
                    fts_tokens=Counter(tokenize_normalized(fts_text)),
                )
                self.records.append(rec)
                if ticket_num:
                    self.by_ticket_num[ticket_num] = rec

        self._rebuild_idf()
        return len(self.records)

    def _rebuild_idf(self) -> None:
        doc_freq: Counter = Counter()
        total_docs = max(len(self.records), 1)
        for rec in self.records:
            for tok in set(rec.fts_tokens.keys()):
                doc_freq[tok] += 1
        self._idf = {
            tok: math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
            for tok, df in doc_freq.items()
        }

    def retrieve_and_verify(
        self,
        query: str,
        ticket_ids: Optional[Sequence[str]] = None,
        top_k: int = 3,
    ) -> List[TicketEvidence]:
        """Execute Stage 1 (Issue Identification) followed by Stage 2 (Verification)."""
        if not self.records:
            return []

        # 1. Exact ticket lookup fast-path
        explicit_ids = [tid.upper() for tid in (ticket_ids or [])]
        if not explicit_ids:
            explicit_ids = [m.upper() for m in _TICKET_ID_RE.findall(query)]

        if explicit_ids:
            exact_hits: List[TicketEvidence] = []
            for tid in explicit_ids:
                rec = self.by_ticket_num.get(tid)
                if rec:
                    exact_hits.append(self._verify_record(rec, score=1.0))
            if exact_hits:
                return exact_hits

        # 2. Stage 1 Hybrid Ranking: Semantic (TF-IDF weighted tokens + char-3gram) + FTS + RRF
        q_tokens = Counter(tokenize_normalized(query))
        q_ngrams = _char_ngrams(query)

        sem_scores: List[Tuple[NormalizedTicketRecord, float]] = []
        fts_scores: List[Tuple[NormalizedTicketRecord, float]] = []

        for rec in self.records:
            # Weighted token cosine (emphasizes subject & issue semantics)
            q_vec = Counter({t: c * self._idf.get(t, 1.0) for t, c in q_tokens.items()})
            r_vec = Counter({t: c * self._idf.get(t, 1.0) for t, c in rec.semantic_tokens.items()})
            tok_sim = _cosine_counter(q_vec, r_vec)
            ng_sim = _cosine_counter(q_ngrams, rec.semantic_ngrams)
            subj_vec = Counter({
                t: c * self._idf.get(t, 1.0)
                for t, c in Counter(tokenize_normalized(rec.subject)).items()
            })
            subj_sim = _cosine_counter(q_vec, subj_vec)

            semantic_score = 0.55 * tok_sim + 0.25 * subj_sim + 0.20 * ng_sim
            sem_scores.append((rec, semantic_score))

            # Lexical BM25-like score across full searchable text
            fts_score = sum(
                min(rec.fts_tokens[t], 3) * self._idf.get(t, 1.0)
                for t in q_tokens
                if t in rec.fts_tokens
            )
            # Soft metadata boost if query mentions branch name
            if rec.branch_name and rec.branch_name.lower() in query.lower():
                fts_score += 1.5
            fts_scores.append((rec, fts_score))

        sem_ranked = sorted(sem_scores, key=lambda x: x[1], reverse=True)
        fts_ranked = sorted(fts_scores, key=lambda x: x[1], reverse=True)

        rrf_k = 10.0
        rrf_map: Dict[str, float] = {}
        sem_map: Dict[str, float] = {r.ticket_num: s for r, s in sem_ranked}
        fts_map: Dict[str, float] = {r.ticket_num: s for r, s in fts_ranked}

        for rank, (rec, s) in enumerate(sem_ranked, start=1):
            if s > 0:
                rrf_map[rec.ticket_num] = rrf_map.get(rec.ticket_num, 0.0) + 1.0 / (rrf_k + rank)
        for rank, (rec, s) in enumerate(fts_ranked, start=1):
            if s > 0:
                rrf_map[rec.ticket_num] = rrf_map.get(rec.ticket_num, 0.0) + 1.0 / (rrf_k + rank)

        candidates = [
            rec for rec in self.records
            if rrf_map.get(rec.ticket_num, 0.0) > 0
            and (sem_map.get(rec.ticket_num, 0.0) >= 0.04 or fts_map.get(rec.ticket_num, 0.0) >= 0.5)
        ]
        if not candidates:
            return []

        # Stage 2 Verification + Contextual Ranking
        verified_items = [
            self._verify_record(
                rec,
                score=rrf_map[rec.ticket_num] + 0.35 * sem_map[rec.ticket_num],
            )
            for rec in candidates
        ]

        # Rank primarily by issue relevance, applying a small tie-breaker boost ONLY
        # for verified resolved tickets with usable outcomes when relevance is close.
        def _rank_key(ev: TicketEvidence) -> float:
            quality_bonus = 0.0
            if ev.effective_state == EffectiveTicketState.VERIFIED_RESOLVED:
                if ev.resolution_quality == ResolutionQuality.ACTIONABLE_SPECIFIC:
                    quality_bonus = 0.025
                elif ev.resolution_quality == ResolutionQuality.CONFIRMATION_ONLY:
                    quality_bonus = 0.015
            ev.combined_rank_score = round(ev.similarity_score + quality_bonus, 4)
            return ev.combined_rank_score

        verified_items.sort(key=_rank_key, reverse=True)
        return verified_items[:top_k]

    def _verify_record(self, rec: NormalizedTicketRecord, score: float) -> TicketEvidence:
        return TicketEvidenceVerifier.verify_record(
            profile=self.profile,
            source_pk=rec.source_pk,
            ticket_num=rec.ticket_num,
            subject=rec.subject,
            cleaned_description=rec.cleaned_description,
            status_code=rec.status_code,
            resolution_text=rec.action_taken_resolution,
            raw_row=rec.sanitized_row,
            freshness_status=FreshnessStatus.SNAPSHOT_SAMPLE,
            attachment_filenames=rec.attachment_filenames,
            similarity_score=score,
        )


class Phase0DocumentStore:
    """Lightweight in-memory unstructured document store representing existing PDF RAG."""

    def __init__(self) -> None:
        self.docs: List[DocumentEvidence] = []

    def add_document(
        self,
        *,
        source_name: str,
        text: str,
        kb_id: str = "pdf-kb-1",
        page: int = 1,
        section: str = "General",
    ) -> None:
        self.docs.append(
            DocumentEvidence(
                kb_id=kb_id,
                source_name=source_name,
                chunk_id=f"{kb_id}_p{page}_{len(self.docs) + 1}",
                page=page,
                section=section,
                text=text,
            )
        )

    def search(self, query: str, top_k: int = 3) -> List[DocumentEvidence]:
        q_tokens = set(tokenize_normalized(query))
        if not q_tokens:
            return []
        scored: List[DocumentEvidence] = []
        for doc in self.docs:
            d_tokens = Counter(tokenize_normalized(f"{doc.section} {doc.text}"))
            overlap = sum(1 for t in q_tokens if t in d_tokens)
            if overlap > 0:
                score = overlap / math.sqrt(len(q_tokens) * max(len(d_tokens), 1))
                scored.append(doc.model_copy(update={"score": round(score, 4)}))
        scored.sort(key=lambda d: d.score, reverse=True)
        return scored[:top_k]


class Phase0SourceRouter:
    """Context-aware router enforcing the 5 deterministic safety fallback rules."""

    _GREETING_RE = re.compile(
        r"^(hello|hi|hey|good\s+(?:morning|afternoon|evening)|thanks|thank\s+you)[!.,?]*$",
        re.IGNORECASE,
    )
    _POLICY_RE = re.compile(
        r"\b(policy|policies|procedure|guideline|guidelines|sop|manual|rule|rules|according\s+to\s+(?:the\s+)?(?:company|pdf|document))\b",
        re.IGNORECASE,
    )
    _HISTORICAL_ISSUE_RE = re.compile(
        r"\b(ticket|tickets|incident|happened\s+before|happened\s+again|previous(?:ly)?|last\s+time|anyone\s+faced|similar\s+issue|related\s+(?:to\s+)?(?:this|ticket)|status\s+of|facing\s+an?\s+issue|facing\s+issues|unable\s+to|not\s+(?:getting\s+)?generated|not\s+released|not\s+working|failing\s+to|keeps\s+turning\s+off|lines\s+are\s+appearing|is\s+missing|w/o\s+bin|need\s+to\s+copy|data\s+transfer|autovatex|olives\s+error|irn\s+error|pending\s+grn|download\s+issue|upgrade\s+stuck|role\s+access\s+change|restricted\s+state)\b",
        re.IGNORECASE,
    )
    _FOLLOWUP_REF_RE = re.compile(
        r"\b(same\s+(?:issue|error|problem)|that\s+(?:issue|ticket)|what\s+did\s+we\s+do|last\s+time|it\s+happened\s+again)\b",
        re.IGNORECASE,
    )

    @classmethod
    def resolve_conversation_context(
        cls,
        query: str,
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        """Resolve referential follow-ups against recent user/assistant history."""
        if not chat_history or not cls._FOLLOWUP_REF_RE.search(query):
            return query
        recent_context = " ".join(
            turn.get("content", "")
            for turn in chat_history[-4:]
            if turn.get("content")
        )
        # Extract key ticket IDs or domain nouns from recent context
        ref_tickets = _TICKET_ID_RE.findall(recent_context)
        context_tokens = tokenize_normalized(recent_context)[:8]
        hint = " ".join(dict.fromkeys(ref_tickets + context_tokens))
        return f"{query} [Context: {hint}]".strip() if hint else query

    @classmethod
    def route(
        cls,
        *,
        query: str,
        has_doc_kbs: bool,
        has_db_kbs: bool,
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> RoutingPlan:
        """Produce a structured RoutingPlan with deterministic safety guarantees."""
        resolved = cls.resolve_conversation_context(query, chat_history)
        if cls._GREETING_RE.match(query.strip()):
            return RoutingPlan(
                resolved_query=resolved,
                intent="CHITCHAT",
                sources=[],
                confidence=1.0,
            )

        ticket_ids = [m.upper() for m in _TICKET_ID_RE.findall(resolved)]
        wants_policy = bool(cls._POLICY_RE.search(resolved)) and has_doc_kbs
        wants_tickets = (bool(ticket_ids) or bool(cls._HISTORICAL_ISSUE_RE.search(resolved))) and has_db_kbs

        sources: List[Literal["DOCUMENT_KB", "STRUCTURED_DB"]] = []
        operations: List[str] = []
        override = None

        # Rule 2 & 3 & 4: Explicit Ticket ID, Historical Issue, or Dual-Source Guard
        if ticket_ids and has_db_kbs:
            sources.append("STRUCTURED_DB")
            operations.append("EXACT_TICKET_LOOKUP")
            override = "explicit_ticket_id_guard"

        if wants_policy:
            if "DOCUMENT_KB" not in sources:
                sources.append("DOCUMENT_KB")
            operations.append("RETRIEVE_COMPANY_PROCEDURE")

        if wants_tickets and "STRUCTURED_DB" not in sources:
            sources.append("STRUCTURED_DB")
            operations.extend(["SEARCH_SIMILAR_TICKETS", "CHECK_RESOLUTION"])
            if wants_policy:
                override = "dual_source_policy_and_ticket_guard"
            else:
                override = "historical_issue_guard"

        if not sources:
            if has_doc_kbs and not has_db_kbs:
                sources = ["DOCUMENT_KB"]
                operations = ["RETRIEVE_COMPANY_PROCEDURE"]
            elif has_db_kbs and not has_doc_kbs:
                sources = ["STRUCTURED_DB"]
                operations = ["SEARCH_SIMILAR_TICKETS", "CHECK_RESOLUTION"]
            else:
                # Ambiguous with both sources available -> primary doc + low-evidence rescue
                sources = ["DOCUMENT_KB"]
                operations = ["RETRIEVE_COMPANY_PROCEDURE"]

        if "DOCUMENT_KB" in sources and "STRUCTURED_DB" in sources:
            intent = "HYBRID_INVESTIGATION"
        elif ticket_ids:
            intent = "EXACT_TICKET_LOOKUP"
        elif "STRUCTURED_DB" in sources:
            intent = "ISSUE_INVESTIGATION"
        else:
            intent = "POLICY_OR_DOC_LOOKUP"

        return RoutingPlan(
            resolved_query=resolved,
            intent=intent,
            sources=sources,
            entities=ExtractedEntities(ticket_ids=ticket_ids, issue_summary=resolved),
            operations=list(dict.fromkeys(operations)),
            confidence=0.95 if (wants_policy or wants_tickets or ticket_ids) else 0.65,
            safety_override_applied=override,
        )


class Phase0HybridOrchestrator:
    """Coordinates routing, dual retrieval, verification, and grounded answer synthesis."""

    def __init__(
        self,
        ticket_store: Phase0TicketStore,
        doc_store: Optional[Phase0DocumentStore] = None,
    ) -> None:
        self.ticket_store = ticket_store
        self.doc_store = doc_store or Phase0DocumentStore()

    def answer_query(
        self,
        query: str,
        *,
        chat_history: Optional[List[Dict[str, str]]] = None,
        top_k: int = 3,
    ) -> Tuple[str, EvidenceSet, RoutingPlan]:
        """Run full Phase 0 retrieval + verification + grounded formatting."""
        has_docs = len(self.doc_store.docs) > 0
        has_db = len(self.ticket_store.records) > 0

        plan = Phase0SourceRouter.route(
            query=query,
            has_doc_kbs=has_docs,
            has_db_kbs=has_db,
            chat_history=chat_history,
        )

        doc_evidence: List[DocumentEvidence] = []
        ticket_evidence: List[TicketEvidence] = []

        if "DOCUMENT_KB" in plan.sources:
            doc_evidence = self.doc_store.search(plan.resolved_query, top_k=top_k)

        if "STRUCTURED_DB" in plan.sources:
            ticket_evidence = self.ticket_store.retrieve_and_verify(
                plan.resolved_query,
                ticket_ids=plan.entities.ticket_ids,
                top_k=top_k,
            )

        # Deterministic Rule 5: Low-evidence secondary rescue
        if has_db and "STRUCTURED_DB" not in plan.sources and not doc_evidence:
            ticket_evidence = self.ticket_store.retrieve_and_verify(plan.resolved_query, top_k=top_k)
            if ticket_evidence:
                plan.sources.append("STRUCTURED_DB")
                plan.safety_override_applied = "low_evidence_secondary_rescue"
        elif has_docs and "DOCUMENT_KB" not in plan.sources and not ticket_evidence:
            doc_evidence = self.doc_store.search(plan.resolved_query, top_k=top_k)
            if doc_evidence:
                plan.sources.append("DOCUMENT_KB")
                plan.safety_override_applied = "low_evidence_secondary_rescue"

        evidence_set = EvidenceSet(
            query=query,
            resolved_query=plan.resolved_query,
            document_evidence=doc_evidence,
            ticket_evidence=ticket_evidence,
            routing_summary=plan.model_dump(),
        )
        answer_text = self._synthesize_grounded_answer(evidence_set)
        return answer_text, evidence_set, plan

    @staticmethod
    def _synthesize_grounded_answer(evidence: EvidenceSet) -> str:
        """Render strictly grounded answer enforcing resolution quality & zero-fabrication."""
        if not evidence.document_evidence and not evidence.ticket_evidence:
            return "I could not find relevant documentation or historical tickets matching your query."

        sections: List[str] = []
        citations: List[str] = []

        if evidence.document_evidence:
            sections.append("### Company Procedure & Document Guidance")
            for doc in evidence.document_evidence[:2]:
                sections.append(f"- **{doc.source_name}** ({doc.section}): {doc.text}")
                if doc.source_name not in citations:
                    citations.append(doc.source_name)

        if evidence.ticket_evidence:
            primary = evidence.ticket_evidence[0]
            sections.append("### Related Historical Ticket Evidence")
            sections.append(f"- **Related Ticket:** {primary.ticket_num}")
            sections.append(f"- **Subject:** {primary.subject}")
            if primary.branch_name:
                sections.append(f"- **Branch:** {primary.branch_name}")
            sections.append(
                f"- **Status:** {primary.mapped_status} (Code: `{primary.status_code}`, provisional sample mapping)"
            )

            q = primary.resolution_quality
            if primary.effective_state == EffectiveTicketState.DISPUTED_PENDING or q == ResolutionQuality.CONTRADICTORY:
                sections.append(
                    f"- **Disputed / Contradictory Resolution:** Although the status code is `{primary.status_code}` ({primary.mapped_status}), "
                    f"the recorded resolution note states: *\"{primary.action_taken_resolution}\"*. "
                    "Treat this ticket as **pending / disputed**, not resolved."
                )
            elif q == ResolutionQuality.ACTIONABLE_SPECIFIC:
                sections.append(
                    f"- **Previous Recorded Action:** *\"{primary.action_taken_resolution}\"*"
                )
                sections.append(
                    "- **Recommended Action:** Verify with support or in your environment whether this prior step resolves your current issue."
                )
            elif q == ResolutionQuality.CONFIRMATION_ONLY:
                sections.append(
                    f"- **Recorded Outcome Confirmation:** *\"{primary.action_taken_resolution}\"*"
                )
                sections.append(
                    "- **Note:** The historical ticket confirms the issue was resolved, though the exact technical corrective action was not documented in the ticket record. "
                    f"Please verify whether the issue persists in your system; if it does, contact support referencing `{primary.ticket_num}`."
                )
            elif q == ResolutionQuality.GENERIC_NON_ACTIONABLE:
                sections.append(
                    f"- **Recorded Resolution:** *\"{primary.action_taken_resolution}\"* (generic closure note; no specific troubleshooting steps were recorded)."
                )
            elif q == ResolutionQuality.NON_RESOLUTION_NOTE:
                sections.append(
                    f"- **Recorded Note (Product Limitation / Future Scope):** *\"{primary.action_taken_resolution}\"*"
                )
            else:
                sections.append(
                    "- **Resolution Status:** No completed resolution is recorded in the available sample. "
                    "The issue may still be open or under investigation—do not assume an unverified fix; check the ticket with the support team."
                )

            for tev in evidence.ticket_evidence:
                tag = f"Ticket {tev.ticket_num}"
                if tag not in citations:
                    citations.append(tag)

        if citations:
            sections.append(f"\n[Source: {', '.join(citations)}]")

        return "\n".join(sections)
