"""
Decoupled Conversation Integration Adapter.

Translates InstantPDFOrchestrator outputs into callback events matching GSearch's
LoopEvent contract (token, sources, done, error) without importing websocket_core or rag.
"""

from dataclasses import dataclass, field
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..exceptions import InstantPDFError
from ..intelligence.evidence import EvidenceBuilder
from ..orchestrator import get_instant_pdf_orchestrator

logger = logging.getLogger(__name__)


@dataclass
class EphemeralRetrievalResult:
    context_text: str = ""
    sources: List[Dict[str, Any]] = field(default_factory=list)
    max_page: int = 0
    doc_names: List[str] = field(default_factory=list)
    doc_items: List[Dict[str, Any]] = field(default_factory=list)
    top_score: float = 0.0
    has_strong_match: bool = False
    error: Optional[str] = None


@dataclass
class AdapterStreamResult:
    full_text: str
    sources: List[Dict[str, Any]] = field(default_factory=list)
    handled: bool = True
    error: Optional[str] = None


class ConversationPDFAdapter:
    """Bridges GSearch's conversation loop to InstantPDFOrchestrator."""

    @staticmethod
    async def should_handle(
        tenant_id: str,
        user_id: str,
        session_id: Optional[str],
        ephemeral_doc_ids: Optional[List[str]] = None,
        target_kb_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        orchestrator = get_instant_pdf_orchestrator()
        return await orchestrator.has_session_documents(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            doc_ids=ephemeral_doc_ids,
            agent_id=agent_id,
        )

    @staticmethod
    async def retrieve_evidence(
        query: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str],
        ephemeral_doc_ids: Optional[List[str]],
        agent_id: Optional[str] = None,
    ) -> EphemeralRetrievalResult:
        """Retrieve ranked ephemeral PDF evidence to merge with Knowledge Base RAG."""
        orchestrator = get_instant_pdf_orchestrator()
        try:
            agent_items: List[Dict[str, Any]] = []
            if agent_id:
                agent_resp = await orchestrator.list_agent_documents(tenant_id, user_id, agent_id)
                agent_items = [
                    {
                        "kb_id": d.doc_id,
                        "filename": d.filename,
                        "resource_type": "attached_pdf",
                        "description": f"Temporary attached PDF ({d.page_count}p)",
                    }
                    for d in agent_resp.documents
                ]

            context_str, citations, max_page, doc_names = await orchestrator.retrieve_evidence(
                query=query,
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                doc_ids=ephemeral_doc_ids,
                agent_id=agent_id,
            )
            ws_sources = [c.to_ws_source() for c in citations]
            top_score = max((c.score for c in citations), default=0.0)
            # Check substantive overlap between query and retrieved snippets/filenames
            import re
            q_toks = {
                t for t in re.findall(r"[a-z0-9]+", (query or "").lower())
                if len(t) >= 2 and t not in {"what", "is", "the", "this", "that", "tell", "me", "about", "summarize", "explain", "of", "in", "for", "and", "or", "to", "a", "an", "overall", "point", "mean", "by"}
            }
            ev_text = " ".join(
                [*(doc_names or []), *(c.snippet for c in citations)]
            ).lower()
            ev_toks = set(re.findall(r"[a-z0-9]+", ev_text))
            has_strong_match = bool(q_toks and len(q_toks & ev_toks) >= 1 and citations)

            return EphemeralRetrievalResult(
                context_text=context_str,
                sources=ws_sources,
                max_page=max_page,
                doc_names=doc_names,
                doc_items=agent_items or [
                    {"kb_id": s["doc_id"], "filename": s["filename"], "resource_type": "attached_pdf", "description": "Temporary attached PDF"}
                    for s in ws_sources
                ],
                top_score=top_score,
                has_strong_match=has_strong_match,
            )
        except InstantPDFError as exc:
            return EphemeralRetrievalResult(error=exc.message)
        except Exception as exc:
            logger.error(f"[INSTANT_PDF_ADAPTER] Evidence retrieval failed: {exc}", exc_info=True)
            return EphemeralRetrievalResult(error="Failed to retrieve evidence from attached PDF.")

    @staticmethod
    async def stream_turn(
        query: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str],
        ephemeral_doc_ids: Optional[List[str]],
        chat_history: Optional[str],
        on_token: Callable[[str], Awaitable[None]],
        on_sources: Callable[[List[Dict[str, Any]]], Awaitable[None]],
        on_error: Callable[[str], Awaitable[None]],
    ) -> AdapterStreamResult:
        orchestrator = get_instant_pdf_orchestrator()
        tokens: List[str] = []
        try:
            token_stream, citations, max_page = await orchestrator.stream_qa(
                query=query,
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                doc_ids=ephemeral_doc_ids,
                chat_history=chat_history,
            )
            async for tok in token_stream:
                tokens.append(tok)
                await on_token(tok)

            raw_answer = "".join(tokens)
            validated_answer = EvidenceBuilder.validate_page_citations(raw_answer, max_page)
            ws_sources = [c.to_ws_source() for c in citations]
            if ws_sources:
                await on_sources(ws_sources)

            return AdapterStreamResult(full_text=validated_answer, sources=ws_sources, handled=True)
        except InstantPDFError as exc:
            await on_error(exc.message)
            return AdapterStreamResult(full_text="", sources=[], handled=True, error=exc.message)
        except Exception as exc:
            logger.error(f"[INSTANT_PDF_ADAPTER] Streaming failed: {exc}", exc_info=True)
            await on_error("Failed to analyze the attached PDF.")
            return AdapterStreamResult(full_text="", sources=[], handled=True, error=str(exc))
