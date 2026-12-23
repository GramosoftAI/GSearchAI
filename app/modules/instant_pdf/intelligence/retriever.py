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
        *,
        request_id: Optional[str] = None,
        privacy_context=None,
    ) -> List[RetrievedCandidate]:
        from ..observability.sanitization import (
            sanitize_text_for_trace,
            summarize_candidates,
            summarize_documents,
        )
        from ..observability.tracing import get_active_instant_pdf_trace

        trace = get_active_instant_pdf_trace()
        k = top_k or self.config.retrieval_top_k
        all_chunks: List[EphemeralChunk] = []
        page_counts: Dict[str, int] = {}

        for doc in docs:
            page_counts[doc.doc_id] = doc.page_count
            all_chunks.extend(doc.chunks)

        if trace is not None:
            ret_span = trace.start_span(
                "pdf_retrieval",
                as_type="retriever",
                input={
                    "query": sanitize_text_for_trace(query, trace.config, kind="input"),
                    "doc_count": len(docs),
                    "total_chunks": len(all_chunks),
                    "top_k": k,
                },
                metadata={"documents": summarize_documents(docs)},
            )
        else:
            ret_span = None

        try:
            if not all_chunks:
                if ret_span is not None:
                    ret_span.update(
                        level="WARNING",
                        status_message="No chunks available in acquired PDF documents.",
                        output={"returned_count": 0, "candidates": []},
                        metadata={"empty_evidence": True},
                    )
                return []

            with trace.span(
                "keyword_search",
                parent=ret_span,
                input={"chunk_count": len(all_chunks)},
            ) if trace is not None else _NullContext() as kw_span:
                q_tokens = tokenize_for_bm25(query)
                bm25 = _bm25_scores(q_tokens, all_chunks)
                if kw_span is not None:
                    kw_hits = sum(1 for s in bm25 if s > 0.0)
                    kw_span.update(
                        output={
                            "token_count": len(q_tokens),
                            "matched_chunks": kw_hits,
                            "top_bm25_score": round(max(bm25, default=0.0), 4),
                        }
                    )

            # Optional semantic similarity
            vec_scores = [0.0] * len(all_chunks)
            any_embeddings = any(c.embedding is not None for c in all_chunks)
            external_emb_allowed = self.config.privacy.can_use_external_embeddings()
            with trace.span(
                "vector_search",
                parent=ret_span,
                input={
                    "any_embeddings": any_embeddings,
                    "external_embeddings_allowed": external_emb_allowed,
                    "chunk_count": len(all_chunks),
                },
            ) if trace is not None else _NullContext() as vec_span:
                if any_embeddings and external_emb_allowed:
                    self._last_embed_error = None
                    embed_ctx = privacy_context
                    if embed_ctx is None:
                        from app.core.llm.deepinfra_runtime import build_trusted_privacy_context
                        from app.core.llm.gateway import EgressContextValidationError
                        owners = {(d.tenant_id, d.user_id, d.session_id, d.agent_id) for d in docs}
                        if len(owners) != 1:
                            raise EgressContextValidationError(
                                "Mixed document ownership detected; refusing to share privacy context for query embedding.",
                                operation="instant_pdf_query_embedding",
                            )
                        t_id, u_id, s_id, a_id = next(iter(owners))
                        embed_ctx = build_trusted_privacy_context(
                            request_id=request_id,
                            tenant_id=t_id,
                            user_id=u_id,
                            session_id=s_id,
                            agent_id=a_id,
                            source_module="instant_pdf",
                            purpose="instant_pdf_query_embedding",
                        )
                    q_vec = await self._embed_query(query, privacy_context=embed_ctx)
                    if q_vec:
                        vec_scores = [
                            _cosine_similarity(q_vec, c.embedding) if c.embedding else 0.0
                            for c in all_chunks
                        ]
                        if vec_span is not None:
                            vec_span.update(
                                output={
                                    "status": "success",
                                    "vector_dim": len(q_vec),
                                    "matched_chunks": sum(1 for s in vec_scores if s > 0.0),
                                    "top_cosine_score": round(max(vec_scores, default=0.0), 4),
                                }
                            )
                    elif vec_span is not None:
                        err_msg = getattr(self, "_last_embed_error", None)
                        if err_msg:
                            vec_span.set_error(
                                err_msg,
                                metadata={"fallback": "bm25_only", "degraded": True},
                            )
                        else:
                            vec_span.update(
                                level="WARNING",
                                status_message="Empty query embedding; using BM25 only.",
                                output={"status": "fallback_bm25_only"},
                            )
                elif vec_span is not None:
                    reason = (
                        "privacy_policy_local_only"
                        if not external_emb_allowed
                        else "no_chunk_embeddings"
                    )
                    vec_span.update(
                        output={"status": "skipped", "reason": reason},
                        metadata={"vector_enabled": False},
                    )

            with trace.span(
                "hybrid_result_merging",
                parent=ret_span,
                input={"k_rrf": 60.0, "top_k": k},
            ) if trace is not None else _NullContext() as merge_span:
                # Build rank orders for RRF (k_rrf = 60)
                bm25_ranked = sorted(range(len(all_chunks)), key=lambda i: bm25[i], reverse=True)
                vec_ranked = sorted(range(len(all_chunks)), key=lambda i: vec_scores[i], reverse=True)

                bm25_rank_pos = {idx: rank + 1 for rank, idx in enumerate(bm25_ranked)}
                vec_rank_pos = {idx: rank + 1 for rank, idx in enumerate(vec_ranked)}

                candidates: List[RetrievedCandidate] = []
                k_rrf = 60.0
                table_boosted = 0
                for idx, chunk in enumerate(all_chunks):
                    rrf = 1.0 / (k_rrf + bm25_rank_pos[idx])
                    if any_embeddings and vec_scores[idx] > 0.0:
                        rrf += 1.0 / (k_rrf + vec_rank_pos[idx])
                    # Slight boost for table chunks when query mentions numerical/table concepts
                    if chunk.is_table and any(
                        w in q_tokens for w in ("table", "total", "sum", "amount", "price", "rate", "row", "column", "percent")
                    ):
                        rrf *= 1.15
                        table_boosted += 1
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
                top_candidates = candidates[:k]

                if merge_span is not None:
                    cand_pairs = [(c.chunk, c.final_score) for c in top_candidates]
                    nonzero_hits = sum(
                        1 for c in top_candidates if c.bm25_score > 0.0 or c.vector_score > 0.0
                    )
                    merge_kwargs: Dict[str, Any] = {
                        "output": {
                            "returned_count": len(top_candidates),
                            "nonzero_hits": nonzero_hits,
                            "table_boosted": table_boosted,
                            "candidates": summarize_candidates(cand_pairs),
                        }
                    }
                    if not top_candidates or nonzero_hits == 0:
                        merge_kwargs["level"] = "WARNING"
                        merge_kwargs["metadata"] = {"empty_evidence": True}
                    merge_span.update(**merge_kwargs)

            if ret_span is not None:
                cand_pairs = [(c.chunk, c.final_score) for c in top_candidates]
                nonzero_hits = sum(
                    1 for c in top_candidates if c.bm25_score > 0.0 or c.vector_score > 0.0
                )
                ret_kwargs: Dict[str, Any] = {
                    "output": {
                        "returned_count": len(top_candidates),
                        "nonzero_hits": nonzero_hits,
                        "candidates": summarize_candidates(cand_pairs),
                    }
                }
                if not top_candidates or nonzero_hits == 0:
                    ret_kwargs["level"] = "WARNING"
                    ret_kwargs["metadata"] = {"empty_evidence": True}
                ret_span.update(**ret_kwargs)

            return top_candidates
        except Exception as exc:
            if ret_span is not None:
                ret_span.set_error(exc)
            raise
        finally:
            if ret_span is not None:
                ret_span.end()

    async def _embed_query(self, query: str, *, privacy_context=None) -> Optional[List[float]]:
        try:
            from app.core.llm.deepinfra import DeepInfraEmbeddingClient

            client = DeepInfraEmbeddingClient()
            return await client.generate_embedding(query, privacy_context=privacy_context)
        except Exception as exc:
            from app.core.llm.gateway.exceptions import AIGatewayError
            if isinstance(exc, AIGatewayError):
                raise
            from ..observability.sanitization import sanitize_error

            self._last_embed_error = sanitize_error(exc)
            logger.debug(f"[INSTANT_PDF_RETRIEVER] Query embedding failed; using BM25 only: {exc}")
            return None


class _NullContext:
    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False
