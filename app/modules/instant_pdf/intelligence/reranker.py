"""Optional external reranker respecting PrivacyPolicyConfig."""

import asyncio
import logging
from typing import List, Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from .retriever import RetrievedCandidate

logger = logging.getLogger(__name__)


class EphemeralReranker:
    """Reranks hybrid candidates via DeepInfra reranker when enabled, with graceful fallback."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()

    async def rerank(
        self,
        query: str,
        candidates: List[RetrievedCandidate],
        top_n: Optional[int] = None,
        *,
        privacy_context=None,
    ) -> List[RetrievedCandidate]:
        from ..observability.sanitization import summarize_candidates
        from ..observability.tracing import get_active_instant_pdf_trace

        trace = get_active_instant_pdf_trace()
        limit = top_n or self.config.rerank_top_n
        external_allowed = self.config.privacy.can_use_external_reranking()

        rerank_span = (
            trace.start_span(
                "reranking",
                input={
                    "candidate_count": len(candidates),
                    "top_n": limit,
                    "external_reranking_allowed": external_allowed,
                },
            )
            if trace is not None
            else None
        )

        try:
            if len(candidates) <= 1 or not external_allowed:
                result = candidates[:limit]
                if rerank_span is not None:
                    rerank_span.update(
                        output={
                            "status": "skipped",
                            "reason": "single_or_empty" if len(candidates) <= 1 else "privacy_policy_local_only",
                            "returned_count": len(result),
                            "candidates": summarize_candidates([(c.chunk, c.final_score) for c in result]),
                        }
                    )
                return result

            try:
                from app.core.config import get_settings
                from app.core.llm.deepinfra_llm import DeepInfraLLMClient

                settings = get_settings()
                model_reranker = getattr(settings, "model_reranker", None)
                if not model_reranker:
                    result = candidates[:limit]
                    if rerank_span is not None:
                        rerank_span.update(
                            output={
                                "status": "skipped",
                                "reason": "no_reranker_model_configured",
                                "returned_count": len(result),
                            }
                        )
                    return result

                llm = DeepInfraLLMClient.get_instance()
                docs_text = [c.chunk.content for c in candidates]
                reranked = await asyncio.wait_for(
                    llm.rerank_documents(
                        query=query,
                        documents=docs_text,
                        model=model_reranker,
                        top_n=limit,
                        privacy_context=privacy_context,
                    ),
                    timeout=10.0,
                )
                if not reranked:
                    result = candidates[:limit]
                    if rerank_span is not None:
                        rerank_span.update(
                            level="WARNING",
                            status_message="Empty reranker response; fell back to RRF ordering.",
                            metadata={"model": model_reranker, "fallback": "rrf_order"},
                            output={"returned_count": len(result)},
                        )
                    return result

                reordered: List[RetrievedCandidate] = []
                for item in reranked:
                    idx = item.get("index")
                    score = float(item.get("relevance_score", 0.0))
                    if isinstance(idx, int) and 0 <= idx < len(candidates):
                        cand = candidates[idx]
                        cand.rerank_score = max(0.0, min(1.0, score))
                        reordered.append(cand)
                result = reordered[:limit] if reordered else candidates[:limit]
                if rerank_span is not None:
                    rerank_span.update(
                        metadata={
                            "model": model_reranker,
                            "fallback": "none" if reordered else "rrf_order",
                        },
                        output={
                            "status": "reranked" if reordered else "fallback_rrf_order",
                            "returned_count": len(result),
                            "candidates": summarize_candidates([(c.chunk, c.final_score) for c in result]),
                        },
                    )
                return result
            except Exception as exc:
                from app.core.llm.gateway.exceptions import AIGatewayError
                if isinstance(exc, AIGatewayError):
                    if rerank_span is not None:
                        rerank_span.set_error(exc, metadata={"fallback": "none", "degraded": False})
                    raise
                logger.debug(f"[INSTANT_PDF_RERANK] Reranker fallback to RRF: {exc}")
                result = candidates[:limit]
                if rerank_span is not None:
                    rerank_span.set_error(
                        exc,
                        metadata={"fallback": "rrf_order", "degraded": True},
                    )
                    rerank_span.update(
                        output={
                            "status": "fallback_rrf_order",
                            "returned_count": len(result),
                        }
                    )
                return result
        finally:
            if rerank_span is not None:
                rerank_span.end()
