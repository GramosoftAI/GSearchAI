"""Clean facade orchestrating Instant PDF uploads, lifecycle, and conversational QA."""

from contextlib import AsyncExitStack
import logging
from typing import AsyncIterator, List, Optional, Tuple
import uuid
from fastapi import UploadFile

from .config import InstantPDFConfig, get_instant_pdf_config
from .context.context_manager import ContextManager, _require_non_sentinel_id, get_context_manager
from .context.lifecycle import EphemeralDocumentContext
from .exceptions import DocumentNotFoundError, DocumentNotReadyError
from .intelligence.qa_engine import EphemeralQAEngine
from .processing.manager import ProcessingManager, get_processing_manager
from .schemas import (
    AgentDocumentsResponse,
    DeleteDocumentResponse,
    DocumentStatus,
    DocumentStatusResponse,
    EphemeralCitation,
    SessionDocumentItem,
    SessionDocumentsResponse,
    UploadPDFResponse,
)
from .upload.handler import EphemeralUploadHandler

logger = logging.getLogger(__name__)


class InstantPDFOrchestrator:
    """Single clean entrypoint for REST routes and the Conversation Integration Adapter."""

    def __init__(
        self,
        config: Optional[InstantPDFConfig] = None,
        context_manager: Optional[ContextManager] = None,
        processing_manager: Optional[ProcessingManager] = None,
    ):
        self.config = config or get_instant_pdf_config()
        self.context_manager = context_manager or get_context_manager()
        self.processing_manager = processing_manager or get_processing_manager()
        self.upload_handler = EphemeralUploadHandler(self.config)
        self.qa_engine = EphemeralQAEngine(self.config)

    async def upload_and_process(
        self,
        upload_file: UploadFile,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        *,
        request_id: Optional[str] = None,
    ) -> UploadPDFResponse:
        from app.core.observability import get_active_trace, start_trace, trace_scope

        clean_tenant = _require_non_sentinel_id(tenant_id, "tenant_id")
        clean_user = _require_non_sentinel_id(user_id, "user_id")
        target_agent = _require_non_sentinel_id(agent_id, "agent_id")
        target_session = (
            _require_non_sentinel_id(session_id, "session_id")
            if session_id is not None
            else f"ephem_sess_{uuid.uuid4().hex}"
        )

        active_trace = get_active_trace()
        owns_upload_trace = False
        trace_enabled_flag: Optional[bool] = None
        trace_user_override: Optional[str] = None
        if active_trace is not None and not active_trace.closed:
            upload_trace = active_trace
            if active_trace.is_noop:
                trace_enabled_flag = False
            else:
                trace_user_override = active_trace.user_id
        else:
            owns_upload_trace = True
            upload_trace = start_trace(
                name="instant_pdf_upload",
                module="instant_pdf",
                tenant_id=clean_tenant,
                user_id=clean_user,
                agent_id=target_agent,
                session_id=target_session,
                request_id=request_id,
                entry_point="instant_pdf_upload",
                input={"filename": getattr(upload_file, "filename", None)},
                tags=["instant_pdf", "upload"],
            )

        try:
            with trace_scope(upload_trace):
                with upload_trace.span(
                    "upload_validation",
                    input={"filename": getattr(upload_file, "filename", None)},
                ) as val_span:
                    payload = await self.upload_handler.receive_and_validate(upload_file)

                    # Deduplicate identical PDF already uploaded for this (tenant, user, agent)
                    existing = await self.context_manager.find_by_hash(
                        tenant_id=clean_tenant,
                        user_id=clean_user,
                        agent_id=target_agent,
                        file_hash=payload.file_hash,
                    )
                    if existing is not None:
                        val_span.update(
                            output={
                                "doc_id": existing.doc_id,
                                "page_count": existing.page_count,
                                "file_size_bytes": existing.file_size_bytes,
                                "deduplicated": True,
                            }
                        )
                        payload.discard_raw_bytes()
                        logger.info(
                            f"[INSTANT_PDF] Deduplicated upload doc_id={existing.doc_id} agent={target_agent} filename={existing.filename}"
                        )
                        resp = UploadPDFResponse(
                            doc_id=existing.doc_id,
                            session_id=existing.session_id,
                            agent_id=existing.agent_id,
                            filename=existing.filename,
                            status=existing.status,
                            page_count=existing.page_count,
                            file_size_bytes=existing.file_size_bytes,
                            deduplicated=True,
                            message="Reusing previously processed temporary PDF for this agent.",
                        )
                        if owns_upload_trace:
                            upload_trace.finish(
                                status="deduplicated",
                                output={
                                    "doc_id": existing.doc_id,
                                    "page_count": existing.page_count,
                                    "deduplicated": True,
                                },
                            )
                        return resp

                    doc_id = f"ephem_{uuid.uuid4().hex[:16]}"
                    val_span.update(
                        output={
                            "doc_id": doc_id,
                            "page_count": payload.page_count,
                            "file_size_bytes": payload.file_size_bytes,
                            "deduplicated": False,
                        }
                    )

                with upload_trace.span(
                    "queue_submission",
                    input={"doc_id": doc_id, "page_count": payload.page_count},
                ) as queue_span:
                    try:
                        await self.context_manager.create_context(
                            doc_id=doc_id,
                            tenant_id=clean_tenant,
                            user_id=clean_user,
                            session_id=target_session,
                            agent_id=target_agent,
                            file_hash=payload.file_hash,
                            filename=payload.filename,
                            file_size_bytes=payload.file_size_bytes,
                            page_count=payload.page_count,
                        )
                        corr = upload_trace.get_correlation_context() if not upload_trace.is_noop else None
                        try:
                            await self.processing_manager.submit(
                                doc_id,
                                payload,
                                correlation=corr,
                                trace_enabled=trace_enabled_flag,
                                trace_user_id=trace_user_override,
                            )
                        except TypeError:
                            await self.processing_manager.submit(doc_id, payload)
                        queue_span.update(output={"doc_id": doc_id, "status": "queued"})
                    except Exception:
                        payload.discard_raw_bytes()
                        await self.context_manager.delete_document(
                            doc_id, clean_tenant, clean_user, agent_id=target_agent
                        )
                        raise

            logger.info(
                f"[INSTANT_PDF] Queued doc_id={doc_id} agent={target_agent} session={target_session} "
                f"pages={payload.page_count} size={payload.file_size_bytes}"
            )
            if owns_upload_trace:
                upload_trace.finish(
                    status="queued",
                    output={
                        "doc_id": doc_id,
                        "page_count": payload.page_count,
                        "file_size_bytes": payload.file_size_bytes,
                    },
                )
            return UploadPDFResponse(
                doc_id=doc_id,
                session_id=target_session,
                agent_id=target_agent,
                filename=payload.filename,
                status=DocumentStatus.QUEUED,
                page_count=payload.page_count,
                file_size_bytes=payload.file_size_bytes,
            )
        except Exception as exc:
            if owns_upload_trace:
                upload_trace.finish(error=exc)
            raise

    async def get_status(
        self, doc_id: str, tenant_id: str, user_id: str
    ) -> DocumentStatusResponse:
        ctx = await self.context_manager.get_context(doc_id=doc_id, tenant_id=tenant_id, user_id=user_id)
        return DocumentStatusResponse(**ctx.to_status_dict())

    async def list_agent_documents(
        self, tenant_id: str, user_id: str, agent_id: str
    ) -> AgentDocumentsResponse:
        docs = await self.context_manager.list_agent_documents(tenant_id, user_id, agent_id)
        items = [
            SessionDocumentItem(
                doc_id=d.doc_id,
                agent_id=d.agent_id,
                filename=d.filename,
                status=d.status,
                progress_pct=d.progress_pct,
                page_count=d.page_count,
                file_size_bytes=d.file_size_bytes,
                expires_at=d.expires_at,
            )
            for d in docs
        ]
        return AgentDocumentsResponse(agent_id=agent_id, documents=items)

    async def list_session_documents(
        self, tenant_id: str, user_id: str, session_id: str
    ) -> SessionDocumentsResponse:
        docs = await self.context_manager.list_session_documents(tenant_id, user_id, session_id)
        items = [
            SessionDocumentItem(
                doc_id=d.doc_id,
                agent_id=d.agent_id,
                filename=d.filename,
                status=d.status,
                progress_pct=d.progress_pct,
                page_count=d.page_count,
                file_size_bytes=d.file_size_bytes,
                expires_at=d.expires_at,
            )
            for d in docs
        ]
        return SessionDocumentsResponse(session_id=session_id, documents=items)

    async def delete_document(
        self, doc_id: str, tenant_id: str, user_id: str
    ) -> DeleteDocumentResponse:
        await self.processing_manager.cancel(doc_id)
        deleted = await self.context_manager.delete_document(doc_id, tenant_id, user_id)
        return DeleteDocumentResponse(
            doc_id=doc_id,
            deleted=deleted,
            message="Ephemeral document purged." if deleted else "Document not found.",
        )

    async def has_session_documents(
        self,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str],
        doc_ids: Optional[List[str]] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        if doc_ids:
            for did in doc_ids:
                try:
                    await self.context_manager.get_context(did, tenant_id, user_id)
                    return True
                except DocumentNotFoundError:
                    continue
        if agent_id:
            agent_docs = await self.context_manager.list_agent_documents(tenant_id, user_id, agent_id)
            if len(agent_docs) > 0:
                return True
        if session_id:
            docs = await self.context_manager.list_session_documents(tenant_id, user_id, session_id)
            return len(docs) > 0
        return False

    async def retrieve_evidence(
        self,
        query: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str],
        doc_ids: Optional[List[str]] = None,
        agent_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Tuple[str, List[EphemeralCitation], int, List[str]]:
        """Acquire ready ephemeral documents (session or agent-scoped), retrieve & rerank evidence."""
        from .observability.sanitization import summarize_documents
        from .observability.tracing import (
            get_active_instant_pdf_trace,
            reset_active_instant_pdf_trace,
            set_active_instant_pdf_trace,
            start_instant_pdf_trace,
        )

        existing_trace = get_active_instant_pdf_trace()
        owns_trace = existing_trace is None
        trace = (
            start_instant_pdf_trace(
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id or "default",
                session_id=session_id or f"agent:{agent_id or 'default'}",
                query=query,
                requested_doc_ids=doc_ids,
                entry_point="orchestrator_retrieve",
            )
            if owns_trace
            else existing_trace
        )
        token = set_active_instant_pdf_trace(trace) if owns_trace else None

        target_ids = list(doc_ids or [])
        stack = AsyncExitStack()
        acquired_docs: List[EphemeralDocumentContext] = []
        trace_error: Optional[BaseException] = None
        citations: List[EphemeralCitation] = []
        try:
            doc_span = trace.start_span(
                "document_resolution",
                input={
                    "requested_doc_ids": list(doc_ids or []),
                    "session_id": session_id,
                    "agent_id": agent_id,
                },
            )
            resolution_source = "explicit" if target_ids else "none"
            try:
                if not target_ids and agent_id:
                    resolution_source = "agent"
                    agent_docs = await self.context_manager.list_agent_documents(tenant_id, user_id, agent_id)
                    ready_docs = [d for d in agent_docs if d.status == DocumentStatus.READY]
                    if not ready_docs and agent_docs:
                        # Raise readiness error on the processing doc if none are ready yet
                        target_ids = [agent_docs[0].doc_id]
                    else:
                        target_ids = [d.doc_id for d in ready_docs]
                if not target_ids and session_id:
                    resolution_source = "session"
                    session_docs = await self.context_manager.list_session_documents(tenant_id, user_id, session_id)
                    target_ids = [d.doc_id for d in session_docs]

                if not target_ids:
                    doc_span.update(
                        output={"resolved_doc_ids": [], "doc_count": 0, "source": resolution_source}
                    )
                    return "", [], 0, []

                for did in target_ids:
                    try:
                        ctx = await stack.enter_async_context(
                            self.context_manager.acquire_for_query(
                                doc_id=did,
                                tenant_id=tenant_id,
                                user_id=user_id,
                                agent_id=agent_id,
                            )
                        )
                        acquired_docs.append(ctx)
                    except DocumentNotFoundError:
                        if doc_ids:
                            continue
                        raise

                doc_span.update(
                    output={
                        "source": resolution_source,
                        "resolved_doc_ids": [d.doc_id for d in acquired_docs],
                        "doc_count": len(acquired_docs),
                        "documents": summarize_documents(acquired_docs),
                    }
                )
            except Exception as exc:
                doc_span.set_error(exc)
                trace.record_stage_error("document_resolution", exc)
                raise
            finally:
                doc_span.end()

            if not acquired_docs:
                return "", [], 0, []

            context_str, citations, max_page = await self.qa_engine.prepare_evidence(
                query=query,
                docs=acquired_docs,
                request_id=request_id,
            )
            doc_names = [d.filename for d in acquired_docs]
            return context_str, citations, max_page, doc_names
        except Exception as exc:
            trace_error = exc
            raise
        finally:
            await stack.aclose()
            if owns_trace:
                if trace_error is not None:
                    trace.finish(error=trace_error)
                else:
                    trace.finish(
                        status="empty_evidence" if not citations else "success",
                        output={"citation_count": len(citations)},
                    )
                if token is not None:
                    reset_active_instant_pdf_trace(token)

    async def stream_qa(
        self,
        query: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str],
        doc_ids: Optional[List[str]] = None,
        chat_history: Optional[str] = None,
        agent_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> Tuple[AsyncIterator[str], List[EphemeralCitation], int]:
        """Acquire all target ready documents with ref-count protection and stream grounded answer."""
        from .observability.sanitization import summarize_documents
        from .observability.tracing import (
            get_active_instant_pdf_trace,
            reset_active_instant_pdf_trace,
            set_active_instant_pdf_trace,
            start_instant_pdf_trace,
        )

        existing_trace = get_active_instant_pdf_trace()
        owns_trace = existing_trace is None
        trace = (
            start_instant_pdf_trace(
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id="default",
                session_id=session_id or "ephemeral",
                query=query,
                requested_doc_ids=doc_ids,
                entry_point="orchestrator_stream_qa",
            )
            if owns_trace
            else existing_trace
        )
        token = set_active_instant_pdf_trace(trace)

        stack = AsyncExitStack()
        acquired_docs: List[EphemeralDocumentContext] = []
        handed_off_stream = False
        try:
            doc_span = trace.start_span(
                "document_resolution",
                input={"requested_doc_ids": list(doc_ids or []), "session_id": session_id},
            )
            try:
                target_ids = list(doc_ids or [])
                resolution_source = "explicit" if target_ids else "session"
                if not target_ids and session_id:
                    session_docs = await self.context_manager.list_session_documents(tenant_id, user_id, session_id)
                    target_ids = [d.doc_id for d in session_docs]

                if not target_ids:
                    raise DocumentNotFoundError("No active ephemeral PDF documents found for this conversation.")

                for did in target_ids:
                    ctx = await stack.enter_async_context(
                        self.context_manager.acquire_for_query(
                            doc_id=did,
                            tenant_id=tenant_id,
                            user_id=user_id,
                        )
                    )
                    acquired_docs.append(ctx)

                doc_span.update(
                    output={
                        "source": resolution_source,
                        "resolved_doc_ids": [d.doc_id for d in acquired_docs],
                        "doc_count": len(acquired_docs),
                        "documents": summarize_documents(acquired_docs),
                    }
                )
            except Exception as exc:
                doc_span.set_error(exc)
                trace.record_stage_error("document_resolution", exc)
                raise
            finally:
                doc_span.end()

            token_iter, citations, max_page = await self.qa_engine.stream_answer(
                query=query,
                docs=acquired_docs,
                chat_history=chat_history,
                request_id=request_id,
            )

            async def _managed_stream() -> AsyncIterator[str]:
                inner_token = set_active_instant_pdf_trace(trace)
                stream_error: Optional[BaseException] = None
                collected: List[str] = []
                try:
                    async for tok in token_iter:
                        collected.append(tok)
                        yield tok
                except Exception as exc:
                    stream_error = exc
                    trace.record_stage_error("llm_answer_generation", exc)
                    raise
                finally:
                    await stack.aclose()
                    if owns_trace:
                        answer_len = sum(len(t) for t in collected)
                        with trace.span(
                            "final_response",
                            output={
                                "answer_char_length": answer_len,
                                "citation_count": len(citations),
                                "max_page": max_page,
                                "status": "error" if stream_error is not None else "success",
                            },
                        ) as final_span:
                            if stream_error is not None:
                                final_span.set_error(stream_error)
                        if stream_error is not None:
                            trace.finish(error=stream_error)
                        else:
                            trace.finish(
                                status="empty_evidence" if not citations else "success",
                                output={
                                    "answer_char_length": answer_len,
                                    "citation_count": len(citations),
                                },
                            )
                    reset_active_instant_pdf_trace(inner_token)

            handed_off_stream = True
            return _managed_stream(), citations, max_page
        except Exception as exc:
            await stack.aclose()
            if owns_trace:
                trace.finish(error=exc)
            raise
        finally:
            reset_active_instant_pdf_trace(token)


_ORCHESTRATOR: Optional[InstantPDFOrchestrator] = None


def get_instant_pdf_orchestrator() -> InstantPDFOrchestrator:
    global _ORCHESTRATOR
    if _ORCHESTRATOR is None:
        _ORCHESTRATOR = InstantPDFOrchestrator()
    return _ORCHESTRATOR
