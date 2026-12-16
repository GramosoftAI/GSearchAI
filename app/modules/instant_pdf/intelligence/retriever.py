"""Ephemeral hybrid retriever (BM25 + in-memory cosine similarity + Reciprocal Rank Fusion)."""

from dataclasses import dataclass
import logging
import math
from typing import Dict, List, Optional, Sequence

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..context.lifecycle import EphemeralChunk, EphemeralDocumentContext
from .chunker import tokenize_for_bm25

logger = logging.getLogger(__name__)


@dataclass
class RetrievedCandidate:
    chunk: EphemeralChunk
    doc_page_count: int
    bm25_score: float = 0.0
    vector_score: float = 0.0
    rrf_score: float = 0.0
    rerank_score: Optional[float] = None

    @property
    def final_score(self) -> float:
        if self.rerank_score is not None:
            return self.rerank_score
        return self.rrf_score


def _bm25_scores(query_tokens: List[str], chunks: Sequence[EphemeralChunk], k1: float = 1.5, b: float = 0.75) -> List[float]:
    n_docs = len(chunks)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs

    avg_dl = sum(len(c.tokens) for c in chunks) / max(1, n_docs)
    avg_dl = max(1.0, avg_dl)

    # Document frequency for query terms
    unique_q = set(query_tokens)
    df: Dict[str, int] = {t: 0 for t in unique_q}
    for c in chunks:
        c_set = set(c.tokens)
        for t in unique_q:
            if t in c_set:
                df[t] += 1

    scores: List[float] = []
    for c in chunks:
        dl = max(1, len(c.tokens))
        tf_map: Dict[str, int] = {}
        for tok in c.tokens:
            if tok in unique_q:
                tf_map[tok] = tf_map.get(tok, 0) + 1

        score = 0.0
        for q_tok in query_tokens:
            tf = tf_map.get(q_tok, 0)
            if tf == 0:
                continue
            n_q = df.get(q_tok, 0)
            idf = math.log(1.0 + (n_docs - n_q + 0.5) / (n_q + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / avg_dl))
            score += idf * ((tf * (k1 + 1.0)) / max(1e-9, denom))
        scores.append(score)
    return scores


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


class EphemeralHybridRetriever:
    """Retrieves relevant chunks across one or more ephemeral PDFs using BM25 + semantic RRF."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()

    async def retrieve(
        self,
        query: str,
        docs: Sequence[EphemeralDocumentContext],
        top_k: Optional[int] = None,
    ) -> List[RetrievedCandidate]:
        k = top_k or self.config.retrieval_top_k
        all_chunks: List[EphemeralChunk] = []
        page_counts: Dict[str, int] = {}

        for doc in docs:
            page_counts[doc.doc_id] = doc.page_count
            all_chunks.extend(doc.chunks)

        if not all_chunks:
            return []

        q_tokens = tokenize_for_bm25(query)
        bm25 = _bm25_scores(q_tokens, all_chunks)

        # Optional semantic similarity
        vec_scores = [0.0] * len(all_chunks)
        any_embeddings = any(c.embedding is not None for c in all_chunks)
        if any_embeddings and self.config.privacy.can_use_external_embeddings():
            q_vec = await self._embed_query(query)
            if q_vec:
                vec_scores = [
                    _cosine_similarity(q_vec, c.embedding) if c.embedding else 0.0
                    for c in all_chunks
                ]

        # Build rank orders for RRF (k_rrf = 60)
        bm25_ranked = sorted(range(len(all_chunks)), key=lambda i: bm25[i], reverse=True)
        vec_ranked = sorted(range(len(all_chunks)), key=lambda i: vec_scores[i], reverse=True)

        bm25_rank_pos = {idx: rank + 1 for rank, idx in enumerate(bm25_ranked)}
        vec_rank_pos = {idx: rank + 1 for rank, idx in enumerate(vec_ranked)}

        candidates: List[RetrievedCandidate] = []
        k_rrf = 60.0
        for idx, chunk in enumerate(all_chunks):
            rrf = 1.0 / (k_rrf + bm25_rank_pos[idx])
            if any_embeddings and vec_scores[idx] > 0.0:
                rrf += 1.0 / (k_rrf + vec_rank_pos[idx])
            # Slight boost for table chunks when query mentions numerical/table concepts
            if chunk.is_table and any(
                w in q_tokens for w in ("table", "total", "sum", "amount", "price", "rate", "row", "column", "percent")
            ):
                rrf *= 1.15
            candidates.append(
                RetrievedCandidate(
                    chunk=chunk,
                    doc_page_count=page_counts.get(chunk.doc_id, 1),
                    bm25_score=bm25[idx],
                    vector_score=vec_scores[idx],
                    rrf_score=rrf,
                )
            )

        candidates.sort(key=lambda c: c.rrf_score, reverse=True)
        return candidates[:k]

    @staticmethod
    async def _embed_query(query: str) -> Optional[List[float]]:
        try:
            from app.core.llm.deepinfra import DeepInfraEmbeddingClient

            client = DeepInfraEmbeddingClient()
            return await client.generate_embedding(query)
        except Exception as exc:
            logger.debug(f"[INSTANT_PDF_RETRIEVER] Query embedding failed; using BM25 only: {exc}")
            return None
