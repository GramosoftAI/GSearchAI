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
    ) -> List[RetrievedCandidate]:
        limit = top_n or self.config.rerank_top_n
        if len(candidates) <= 1 or not self.config.privacy.can_use_external_reranking():
            return candidates[:limit]

        try:
            from app.core.config import get_settings
            from app.core.llm.deepinfra_llm import DeepInfraLLMClient

            settings = get_settings()
            model_reranker = getattr(settings, "model_reranker", None)
            if not model_reranker:
                return candidates[:limit]

            llm = DeepInfraLLMClient.get_instance()
            docs_text = [c.chunk.content for c in candidates]
            reranked = await asyncio.wait_for(
                llm.rerank_documents(query=query, documents=docs_text, model=model_reranker, top_n=limit),
                timeout=10.0,
            )
            if not reranked:
                return candidates[:limit]

            reordered: List[RetrievedCandidate] = []
            for item in reranked:
                idx = item.get("index")
                score = float(item.get("relevance_score", 0.0))
                if isinstance(idx, int) and 0 <= idx < len(candidates):
                    cand = candidates[idx]
                    cand.rerank_score = max(0.0, min(1.0, score))
                    reordered.append(cand)
            return reordered[:limit] if reordered else candidates[:limit]
        except Exception as exc:
            logger.debug(f"[INSTANT_PDF_RERANK] Reranker fallback to RRF: {exc}")
            return candidates[:limit]
