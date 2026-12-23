"""REST endpoints for Instant PDF Intelligence (/api/v1/instant-pdf)."""

import io
import json
import logging
from typing import List, Optional
import uuid
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.database import get_db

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


def _validate_uuid_identity(
    raw: object,
    detail: str,
    *,
    status_code: int = status.HTTP_400_BAD_REQUEST,
) -> str:
    """Validate a required non-sentinel UUID identifier without fallback defaults."""
    from .context.context_manager import _FORBIDDEN_EPHEMERAL_IDENTITIES

    if not isinstance(raw, str):
        raise HTTPException(status_code=status_code, detail=detail)
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _FORBIDDEN_EPHEMERAL_IDENTITIES:
        raise HTTPException(status_code=status_code, detail=detail)
    try:
        parsed = uuid.UUID(cleaned)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=status_code, detail=detail) from None
    if parsed == uuid.UUID(int=0):
        raise HTTPException(status_code=status_code, detail=detail)
    return str(parsed)


def _get_tenant_and_user(request: Request) -> tuple[str, str]:
    from .context.context_manager import _FORBIDDEN_EPHEMERAL_IDENTITIES

    tenant_id = getattr(request.state, "tenant_id", None)
    user_id = getattr(request.state, "user_id", None)
    if not tenant_id or not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    clean_tenant = str(tenant_id).strip()
    clean_user = str(user_id).strip()
    if (
        not clean_tenant
        or not clean_user
        or clean_tenant.lower() in _FORBIDDEN_EPHEMERAL_IDENTITIES
        or clean_user.lower() in _FORBIDDEN_EPHEMERAL_IDENTITIES
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    return clean_tenant, clean_user


@router.post("/upload", response_model=UploadPDFResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_instant_pdf(
    request: Request,
    file: UploadFile = File(...),
    session_id: Optional[str] = Form(None),
    agent_id: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Upload a PDF for instant ephemeral analysis scoped to verified (tenant, user, agent)."""
    raw_tenant_id, raw_user_id = _get_tenant_and_user(request)
    tenant_id = _validate_uuid_identity(
        raw_tenant_id,
        "Unauthorized",
        status_code=status.HTTP_401_UNAUTHORIZED,
    )
    user_id = _validate_uuid_identity(
        raw_user_id,
        "Unauthorized",
        status_code=status.HTTP_401_UNAUTHORIZED,
    )

    state_agent_id = getattr(request.state, "agent_id", None)
    resolved_agent_id: Optional[str] = None
    if agent_id is not None:
        clean_form_agent = _validate_uuid_identity(
            agent_id,
            "Invalid agent_id for Instant PDF upload.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
        if state_agent_id is not None:
            clean_state_agent = _validate_uuid_identity(
                str(state_agent_id),
                "Unauthorized: Invalid agent context.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
            if clean_form_agent != clean_state_agent:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Unauthorized: agent_id does not match authenticated request context.",
                )
        resolved_agent_id = clean_form_agent
    elif state_agent_id is not None:
        resolved_agent_id = _validate_uuid_identity(
            str(state_agent_id),
            "Unauthorized: Invalid agent context.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid agent_id or authenticated agent context is required for Instant PDF upload.",
        )

    from ..agents.repository import AgentRepository
    from ..auth.models import User
    from ..chats.repository import ChatRepository

    caller_user = await db.get(User, uuid.UUID(user_id))
    is_admin = False
    if caller_user is not None:
        if str(getattr(caller_user, "tenant_id", "")) != str(tenant_id) or not getattr(
            caller_user, "is_active", True
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Unauthorized user context for tenant.",
            )
        is_admin = bool(
            getattr(caller_user, "is_admin", False)
            or getattr(caller_user, "role", "") == "admin"
        )

    agent_repo = AgentRepository(db, tenant_id)
    agent = await agent_repo.get_by_id(resolved_agent_id)
    if not agent or str(agent.tenant_id) != str(tenant_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found or unauthorized access.",
        )
    if not is_admin and str(agent.user_id) != str(user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized: Caller does not own target agent.",
        )

    clean_session_id: Optional[str] = None
    if session_id is not None:
        clean_session_id = _validate_uuid_identity(
            session_id,
            "Invalid session_id for Instant PDF upload.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
        chat_repo = ChatRepository(db, tenant_id)
        existing_session = await chat_repo.get_session_by_id(clean_session_id)
        if not existing_session:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Session not found.",
            )
        if (
            str(existing_session.tenant_id) != str(tenant_id)
            or str(existing_session.user_id) != str(user_id)
            or str(existing_session.agent_id) != str(resolved_agent_id)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Unauthorized session access for Instant PDF upload.",
            )

    orchestrator = get_instant_pdf_orchestrator()
    try:
        return await orchestrator.upload_and_process(
            upload_file=file,
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=clean_session_id,
            agent_id=resolved_agent_id,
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
