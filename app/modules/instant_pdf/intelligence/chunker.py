"""Structure-aware, page-preserving chunker for ephemeral PDF documents."""

import re
from typing import TYPE_CHECKING, List, Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..context.lifecycle import EphemeralChunk

if TYPE_CHECKING:
    from ..processing.analyzer import AnalyzedDocument


_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._\-/][a-z0-9]+)*")


def tokenize_for_bm25(text: str) -> List[str]:
    """Lowercase alphanumeric + technical code/number tokenization for BM25."""
    return _TOKEN_RE.findall(text.lower())


class StructureAwareChunker:
    """Chunks analyzed sections while preserving page numbers, headings, and atomic tables."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()

    def chunk(self, doc_id: str, analyzed: "AnalyzedDocument") -> List[EphemeralChunk]:
        chunks: List[EphemeralChunk] = []
        max_words = max(120, int(self.config.chunk_max_tokens * 0.75))
        overlap_words = max(20, int(self.config.chunk_overlap_tokens * 0.75))
        chunk_idx = 0

        for sec in analyzed.sections:
            text = sec.content.strip()
            if not text:
                continue

            if sec.is_table:
                # Keep tables atomic unless extremely large
                lines = text.splitlines()
                if len(text.split()) <= max_words * 2:
                    chunks.append(
                        self._build_chunk(
                            doc_id=doc_id,
                            filename=analyzed.filename,
                            page_number=sec.page_number,
                            chunk_index=chunk_idx,
                            content=text,
                            section=sec.heading,
                            is_table=True,
                        )
                    )
                    chunk_idx += 1
                else:
                    # Split huge tables by row groups while repeating header
                    header_lines = lines[:2] if len(lines) >= 2 else []
                    row_lines = lines[2:] if len(lines) >= 2 else lines
                    step = 20
                    for i in range(0, len(row_lines), step):
                        sub_table = "\n".join(header_lines + row_lines[i : i + step])
                        chunks.append(
                            self._build_chunk(
                                doc_id=doc_id,
                                filename=analyzed.filename,
                                page_number=sec.page_number,
                                chunk_index=chunk_idx,
                                content=sub_table,
                                section=sec.heading,
                                is_table=True,
                            )
                        )
                        chunk_idx += 1
                continue

            words = text.split()
            if len(words) <= max_words:
                chunks.append(
                    self._build_chunk(
                        doc_id=doc_id,
                        filename=analyzed.filename,
                        page_number=sec.page_number,
                        chunk_index=chunk_idx,
                        content=text,
                        section=sec.heading,
                        is_table=False,
                    )
                )
                chunk_idx += 1
            else:
                start = 0
                while start < len(words):
                    end = min(len(words), start + max_words)
                    piece = " ".join(words[start:end])
                    if sec.heading and start > 0:
                        piece = f"[{sec.heading}]\n{piece}"
                    chunks.append(
                        self._build_chunk(
                            doc_id=doc_id,
                            filename=analyzed.filename,
                            page_number=sec.page_number,
                            chunk_index=chunk_idx,
                            content=piece,
                            section=sec.heading,
                            is_table=False,
                        )
                    )
                    chunk_idx += 1
                    if end >= len(words):
                        break
                    start = max(start + 1, end - overlap_words)

        return chunks

    @staticmethod
    def _build_chunk(
        doc_id: str,
        filename: str,
        page_number: int,
        chunk_index: int,
        content: str,
        section: Optional[str],
        is_table: bool,
    ) -> EphemeralChunk:
        return EphemeralChunk(
            chunk_id=f"{doc_id}_p{page_number}_c{chunk_index}",
            doc_id=doc_id,
            filename=filename,
            page_number=page_number,
            chunk_index=chunk_index,
            content=content,
            section=section,
            is_table=is_table,
            tokens=tokenize_for_bm25(f"{section or ''} {content}"),
        )
