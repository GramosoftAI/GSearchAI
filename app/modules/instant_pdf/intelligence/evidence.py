"""Evidence preparation, prompt-injection sandboxing, and page-citation validation."""

import re
from typing import Dict, List, Sequence, Tuple

from ..schemas import EphemeralCitation
from .retriever import RetrievedCandidate


_PAGE_REF_RE = re.compile(r"\[(?:Page|P\.?)\s*(\d+)\]", re.IGNORECASE)


class EvidenceBuilder:
    """Formats retrieved PDF chunks with strict untrusted-data delimiters and validates citations."""

    @staticmethod
    def build_context_and_citations(
        candidates: Sequence[RetrievedCandidate],
        max_chunks: int = 8,
    ) -> Tuple[str, List[EphemeralCitation], Dict[str, int]]:
        selected = list(candidates[:max_chunks])
        blocks: List[str] = []
        citations: List[EphemeralCitation] = []
        doc_max_pages: Dict[str, int] = {}

        for cand in selected:
            c = cand.chunk
            doc_max_pages[c.filename] = max(doc_max_pages.get(c.filename, 1), cand.doc_page_count)
            section_label = f" | Section: {c.section}" if c.section else ""
            blocks.append(
                f"[Document: {c.filename} | Page {c.page_number}{section_label}]\n"
                f"{c.content}"
            )
            snippet = c.content[:320].strip()
            citations.append(
                EphemeralCitation(
                    doc_id=c.doc_id,
                    filename=c.filename,
                    page=c.page_number,
                    snippet=snippet,
                    score=cand.final_score,
                    chunk_id=c.chunk_id,
                    section=c.section,
                    ephemeral=True,
                )
            )

        context_str = (
            "<untrusted_document_evidence>\n"
            + "\n\n---\n\n".join(blocks)
            + "\n</untrusted_document_evidence>"
        )
        return context_str, citations, doc_max_pages

    @staticmethod
    def validate_page_citations(answer_text: str, max_page_across_docs: int) -> str:
        """Remove or flag any fabricated [Page X] reference outside 1..max_page_across_docs."""
        if not answer_text or max_page_across_docs <= 0:
            return answer_text

        def _check(match: re.Match) -> str:
            page_num = int(match.group(1))
            if 1 <= page_num <= max_page_across_docs:
                return match.group(0)
            return ""

        return _PAGE_REF_RE.sub(_check, answer_text).strip()
