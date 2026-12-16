"""REST endpoints for Instant PDF Intelligence (/api/v1/instant-pdf)."""

import io
import json
import logging
from typing import List, Optional
from fastapi import APIRouter, Body, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import StreamingResponse

from .exceptions import InstantPDFError
from .highlighter import highlight_pdf_lines
from .orchestrator import get_instant_pdf_orchestrator
from .schemas import (
    AgentDocumentsResponse,
    DeleteDocumentResponse,
    DocumentStatusResponse,
    SessionDocumentsResponse,
    UploadPDFResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/instant-pdf", tags=["Instant PDF Intelligence"])


def _get_tenant_and_user(request: Request) -> tuple[str, str]:
    tenant_id = getattr(request.state, "tenant_id", None)
    user_id = getattr(request.state, "user_id", None)
    if not tenant_id or not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    return str(tenant_id), str(user_id)


@router.post("/upload", response_model=UploadPDFResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_instant_pdf(
    request: Request,
    file: UploadFile = File(...),
    session_id: Optional[str] = Form(None),
    agent_id: Optional[str] = Form(None),
):
    """Upload a PDF for instant ephemeral analysis scoped to (tenant, user, agent)."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    try:
        return await orchestrator.upload_and_process(
            upload_file=file,
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
        )
    except InstantPDFError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/status/{doc_id}", response_model=DocumentStatusResponse)
async def get_instant_pdf_status(request: Request, doc_id: str):
    """Check processing status of an ephemeral PDF."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    try:
        return await orchestrator.get_status(doc_id=doc_id, tenant_id=tenant_id, user_id=user_id)
    except InstantPDFError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/agent/{agent_id}/documents", response_model=AgentDocumentsResponse)
async def list_agent_instant_pdfs(request: Request, agent_id: str):
    """List all active temporary PDFs accessible across conversations for this agent."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    return await orchestrator.list_agent_documents(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
    )


@router.delete("/agent/{agent_id}")
async def purge_agent_instant_pdfs(request: Request, agent_id: str):
    """Explicitly purge all temporary PDFs associated with an agent for the current user."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    removed = await orchestrator.context_manager.delete_agent_documents(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
    )
    return {"agent_id": agent_id, "purged_count": removed}


@router.post("/{doc_id}/highlighted-preview")
async def highlight_stored_ephemeral_pdf(
    request: Request,
    doc_id: str,
    snippets: List[str] = Body(default=[]),
    pages: List[int] = Body(default=[]),
):
    """Return a highlighted copy of a stored temporary PDF without needing re-upload."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    try:
        raw_bytes = await orchestrator.context_manager.load_original_pdf_bytes(
            doc_id=doc_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )
    except InstantPDFError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    if not raw_bytes:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Temporary PDF bytes not available.")

    highlighted = highlight_pdf_lines(
        raw_bytes,
        snippets=[str(s) for s in snippets if s],
        target_pages=[int(p) for p in pages if int(p) > 0] or None,
    )
    return StreamingResponse(
        io.BytesIO(highlighted),
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="highlighted.pdf"'},
    )


@router.get("/session/{session_id}/documents", response_model=SessionDocumentsResponse)
async def list_session_instant_pdfs(request: Request, session_id: str):
    """List active ephemeral PDFs bound to the given conversation session."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    return await orchestrator.list_session_documents(
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
    )


@router.delete("/{doc_id}", response_model=DeleteDocumentResponse)
async def delete_instant_pdf(request: Request, doc_id: str):
    """Immediately purge an ephemeral PDF and all derived chunks/embeddings."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    return await orchestrator.delete_document(doc_id=doc_id, tenant_id=tenant_id, user_id=user_id)


@router.delete("/session/{session_id}")
async def purge_session_instant_pdfs(request: Request, session_id: str):
    """Purge all ephemeral PDFs associated with a conversation session."""
    tenant_id, user_id = _get_tenant_and_user(request)
    orchestrator = get_instant_pdf_orchestrator()
    removed = await orchestrator.context_manager.delete_session(
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
    )
    return {"session_id": session_id, "purged_count": removed}


@router.post("/highlight")
async def highlight_ephemeral_pdf(
    request: Request,
    file: UploadFile = File(...),
    snippets: str = Form("[]"),
    pages: str = Form("[]"),
):
    """Statelessly highlight matching lines on a copy of an uploaded PDF in memory."""
    _get_tenant_and_user(request)
    raw_bytes = await file.read()
    try:
        snippet_list = json.loads(snippets) if snippets else []
        page_list = json.loads(pages) if pages else []
    except Exception:
        snippet_list = [snippets] if snippets else []
        page_list = []

    highlighted = highlight_pdf_lines(
        raw_bytes,
        snippets=[str(s) for s in snippet_list if s],
        target_pages=[int(p) for p in page_list if str(p).isdigit()] or None,
    )
    return StreamingResponse(
        io.BytesIO(highlighted),
        media_type="application/pdf",
        headers={"Content-Disposition": "inline; filename=\"highlighted.pdf\""},
    )
