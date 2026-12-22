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
        from ..observability.sanitization import summarize_citations
        from ..observability.tracing import get_active_instant_pdf_trace

        trace = get_active_instant_pdf_trace()
        span = (
            trace.start_span(
                "evidence_context_preparation",
                input={"candidate_count": len(candidates), "max_chunks": max_chunks},
            )
            if trace is not None
            else None
        )
        try:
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
            if span is not None:
                kwargs: Dict[str, object] = {
                    "output": {
                        "selected_chunks": len(selected),
                        "citation_count": len(citations),
                        "doc_max_pages": doc_max_pages,
                        "context_char_length": len(context_str),
                        "citations": summarize_citations(citations),
                    }
                }
                if not citations:
                    kwargs["level"] = "WARNING"
                    kwargs["metadata"] = {"empty_evidence": True}
                span.update(**kwargs)
            return context_str, citations, doc_max_pages
        except Exception as exc:
            if span is not None:
                span.set_error(exc)
            raise
        finally:
            if span is not None:
                span.end()

    @staticmethod
    def validate_page_citations(answer_text: str, max_page_across_docs: int) -> str:
        """Remove or flag any fabricated [Page X] reference outside 1..max_page_across_docs."""
        from ..observability.tracing import get_active_instant_pdf_trace

        trace = get_active_instant_pdf_trace()
        span = (
            trace.start_span(
                "citation_validation",
                input={
                    "max_page_across_docs": max_page_across_docs,
                    "answer_char_length": len(answer_text or ""),
                },
            )
            if trace is not None
            else None
        )
        try:
            if not answer_text or max_page_across_docs <= 0:
                if span is not None:
                    span.update(
                        output={"status": "skipped", "valid_pages": [], "invalid_pages": []}
                    )
                return answer_text

            valid_pages: List[int] = []
            invalid_pages: List[int] = []

            def _check(match: re.Match) -> str:
                page_num = int(match.group(1))
                if 1 <= page_num <= max_page_across_docs:
                    valid_pages.append(page_num)
                    return match.group(0)
                invalid_pages.append(page_num)
                return ""

            validated = _PAGE_REF_RE.sub(_check, answer_text).strip()
            if span is not None:
                kwargs: Dict[str, object] = {
                    "output": {
                        "validation_passed": len(invalid_pages) == 0,
                        "valid_pages": valid_pages,
                        "invalid_pages": invalid_pages,
                    }
                }
                if invalid_pages:
                    kwargs["level"] = "WARNING"
                    kwargs["status_message"] = (
                        f"Removed out-of-range page citation(s): {invalid_pages}"
                    )
                span.update(**kwargs)
            return validated
        except Exception as exc:
            if span is not None:
                span.set_error(exc)
            raise
        finally:
            if span is not None:
                span.end()
