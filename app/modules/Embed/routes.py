"""REST routes for Embeddable Chat Widget



This module handles public requests from the external chat widget.

It bypasses standard JWT authorization but enforces strict Multi-Tenancy

by validating agent ownership against tenant_id and setting PostgreSQL RLS.

"""



import hashlib
import os
import io
import uuid
import logging
import json
import asyncio
from typing import Optional
from fastapi import APIRouter, Body, File, Form, Request, HTTPException, status, BackgroundTasks, Query, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from pydantic import BaseModel, Field

from ...core.observability import get_langfuse_config, sanitize_error, start_trace, trace_scope



from ..chats.service import ChatService

from ..chats.knowledge_service import ChatKnowledgeService

from ..agents.repository import AgentRepository

from ..auth.models import User

from ...core.database import AsyncSessionLocal, get_db_public, get_db_with_tenant

from ...utils.formatters import format_success, format_error

from sqlalchemy import select, text

from .plugin_service_manager import (
    AgentNotFoundInTenantError,
    DEFAULT_UNAVAILABLE_MESSAGE,
    PLUGIN_STATUS_ACTIVE,
    PLUGIN_STATUS_STOPPED,
    WebsitePluginServiceManager,
    build_unavailable_response,
    build_ws_unavailable_event,
)
from ..agents.models import Agent



logger = logging.getLogger(__name__)



router = APIRouter(prefix="/api/v1/embed", tags=["Embed"])



# ============================================================================

# PYDANTIC SCHEMAS

# ============================================================================



class EmbedMessageRequest(BaseModel):

    tenant_id: str = Field(..., description="Tenant UUID")

    message: str = Field(..., min_length=1, max_length=5000, description="User message text")

    session_id: Optional[str] = Field(None, description="Existing session UUID")

    visitor_id: Optional[str] = Field(None, max_length=128, description="Optional website visitor identifier")

    session_key: Optional[str] = Field(None, max_length=128, description="Optional client session key")

    vtoken: Optional[str] = Field(None, description="Signed visitor token issued by embed server")

    ephemeral_doc_ids: Optional[list[str]] = Field(None, description="Optional attached temporary PDF doc IDs")

    just_attached_ephemeral: Optional[bool] = Field(False, description="Whether temporary PDFs were just attached in this turn")

    top_k: Optional[int] = Field(10, ge=5, le=50, description="RAG retrieve top K chunks")

    max_depth: Optional[int] = Field(2, ge=1, le=3, description="Graph expansion depth")


class EmbedPluginRegisterRequest(BaseModel):

    website_url: Optional[str] = Field(None, max_length=500, description="Target website URL or label")

    plugin_name: Optional[str] = Field(None, max_length=200, description="Optional plugin display name")





# ============================================================================

# HELPER FOR TENANT/AGENT SECURITY

# ============================================================================



async def verify_agent_belongs_to_tenant(db, tenant_id: str, agent_id: str) -> bool:

    """

    Securely verify that the agent exists and belongs to the given tenant.

    Enforces active PostgreSQL RLS.

    """

    try:

        # Step 1: Set PostgreSQL session variable for RLS (skip on SQLite unit tests)
        try:
            bind = db.get_bind()
            is_sqlite = bind is not None and getattr(bind.dialect, "name", "") == "sqlite"
        except Exception:
            is_sqlite = False
        if not is_sqlite:
            await db.execute(
                text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                {"tenant_id": str(tenant_id)}
            )



        # Step 2: Initialize repo (which queries under active RLS)

        agent_repo = AgentRepository(db, tenant_id=tenant_id)

        agent = await agent_repo.get_by_id(agent_id)

        

        return agent is not None

    except Exception as e:

        logger.error(f"Error validating agent-tenant mapping: {e}", exc_info=True)

        return False





async def resolve_or_issue_visitor_id(websocket: WebSocket, tenant_id: str) -> str:
    """
    Widget JS sends back a previously-issued visitor token (from cookie or
    localStorage) if it has one. If absent, invalid, or not signed by us,
    issue a fresh one server-side. Never trust a bare client-supplied ID.
    """
    from ...core.security import verify_visitor_token_signature, issue_signed_visitor_token
    
    candidate = websocket.query_params.get("vtoken")
    if candidate:
        visitor_id = verify_visitor_token_signature(candidate, tenant_id)
        if visitor_id:
            return visitor_id

    # If no valid token, issue a new one
    new_token = issue_signed_visitor_token(tenant_id)
    # The client must receive this, but since we are handling this before entering the main loop,
    await websocket.send_json({"type": "session", "vtoken": new_token})
    return verify_visitor_token_signature(new_token, tenant_id)


async def get_or_create_widget_user(db, tenant_id: str, visitor_id: str = None) -> User:
    """
    Retrieve the primary tenant admin/owner account for widget requests so that ALL token
    telemetry (Dashboard + Embed Widget) rolls up under a single unified user account.
    """
    tenant_uuid = uuid.UUID(tenant_id) if isinstance(tenant_id, str) else tenant_id

    # 1. First attempt: Find the primary tenant admin/owner account
    result = await db.execute(
        select(User)
        .where(User.tenant_id == tenant_uuid, User.is_admin == True)
        .order_by(User.created_at.asc())
    )
    admin_user = result.scalars().first()
    if admin_user:
        return admin_user

    # 2. Fallback: Any existing tenant user
    result = await db.execute(
        select(User)
        .where(User.tenant_id == tenant_uuid)
        .order_by(User.created_at.asc())
    )
    tenant_user = result.scalars().first()
    if tenant_user:
        return tenant_user

    # 3. Fallback: Create shared widget user if tenant has no user records yet
    widget_email = f"widget_user_{str(tenant_id)[:8]}@graphmind.local"
    result = await db.execute(
        select(User).where(User.email == widget_email)
    )
    widget_user = result.scalar_one_or_none()

    if not widget_user:
        logger.info(f"Creating shared anonymous widget user for tenant {tenant_id}")
        widget_user = User(
            id=uuid.uuid4(),
            tenant_id=tenant_uuid,
            email=widget_email,
            first_name="Anonymous",
            last_name="Visitor",
            hashed_password="WIDGET_DUMMY_PASSWORD_NOT_AUTHENTICATABLE",
            is_active=True,
            is_admin=False
        )
        db.add(widget_user)
        await db.flush()

    return widget_user


def _resolve_http_visitor_identity(
    tenant_id: str,
    vtoken: Optional[str] = None,
    visitor_id: Optional[str] = None,
    session_id: Optional[str] = None,
    session_key: Optional[str] = None,
) -> tuple[str, str]:
    """Resolve visitor_id and session_key safely for public HTTP widget tracking."""
    resolved_visitor: Optional[str] = None
    if vtoken:
        try:
            from ...core.security import verify_visitor_token_signature
            resolved_visitor = verify_visitor_token_signature(vtoken, tenant_id)
        except Exception:
            resolved_visitor = None

    if not resolved_visitor and visitor_id:
        resolved_visitor = str(visitor_id).strip()[:128]
    if not resolved_visitor and session_id:
        resolved_visitor = f"session_{str(session_id).strip()[:96]}"
    if not resolved_visitor:
        resolved_visitor = f"http_{uuid.uuid4().hex[:16]}"

    resolved_session_key = (
        str(session_key).strip()[:128]
        if session_key
        else (f"http_{session_id}" if session_id else f"http_{resolved_visitor}")
    )
    return resolved_visitor, resolved_session_key


async def _assert_plugin_active_or_503(
    db,
    tenant_id: str,
    agent_id: str,
    origin: Optional[str] = None,
) -> Optional[JSONResponse]:
    """Check persistent plugin service status and return HTTP 503 if STOPPED."""
    status_info = await WebsitePluginServiceManager.get_plugin_status(db, tenant_id, agent_id)
    if not status_info["is_active"]:
        resp = build_unavailable_response(
            status_info.get("unavailable_message") or DEFAULT_UNAVAILABLE_MESSAGE
        )
        if origin:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
        else:
            resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp
    return None


def _anonymize_embed_visitor(tenant_id: str, visitor_key: str) -> str:
    """Create a tenant-salted pseudonymous embed user identifier (no PII/cross-tenant correlation)."""
    digest = hashlib.sha256(f"{tenant_id}:{visitor_key}".encode("utf-8")).hexdigest()[:20]
    return f"embed:{digest}"


def _build_embed_ephemeral_user_id(visitor_id: str) -> str:
    """Scope ephemeral attachments to a specific signed embed visitor, separate from tenant admin analytics user."""
    return f"embed_visitor:{visitor_id}"


async def _validate_embed_attachment_access(
    db,
    tenant_id: str,
    agent_id: str,
    vtoken: Optional[str],
    allow_issue_vtoken: bool = False,
) -> tuple[Optional[JSONResponse], Optional[str], Optional[str]]:
    """
    Validate tenant/agent ownership, active plugin status, Admin enable_file_attachments
    setting, and cryptographically signed visitor token for public embed attachment APIs.
    Returns (blocked_503_response_or_None, ephem_user_id, issued_or_verified_vtoken).
    """
    from ...core.security import issue_signed_visitor_token, verify_visitor_token_signature

    try:
        uuid.UUID(str(agent_id))
        uuid.UUID(str(tenant_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent_id or tenant_id UUID format")

    valid = await verify_agent_belongs_to_tenant(db, tenant_id, agent_id)
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found or unauthorized access",
        )

    blocked = await _assert_plugin_active_or_503(db, tenant_id, agent_id)
    if blocked is not None:
        return blocked, None, None

    agent_repo = AgentRepository(db, tenant_id=tenant_id)
    agent = await agent_repo.get_by_id(agent_id)
    if not agent or not bool(getattr(agent, "enable_file_attachments", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="File attachments are disabled for this embedded agent.",
        )

    resolved_vtoken = (vtoken or "").strip() or None
    if resolved_vtoken:
        visitor_id = verify_visitor_token_signature(resolved_vtoken, tenant_id)
        if not visitor_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or expired visitor token.",
            )
    elif allow_issue_vtoken:
        resolved_vtoken = issue_signed_visitor_token(tenant_id)
        visitor_id = verify_visitor_token_signature(resolved_vtoken, tenant_id)
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing visitor token.",
        )

    return None, _build_embed_ephemeral_user_id(visitor_id), resolved_vtoken




# ============================================================================
# PUBLIC ENDPOINTS
# ============================================================================

@router.get("/status/{agent_id}")
async def get_website_plugin_public_status(
    agent_id: str,
    request: Request,
    tenant_id: str = Query(..., description="Tenant UUID"),
    visitor_id: Optional[str] = Query(None, description="Optional website visitor identifier"),
    session_key: Optional[str] = Query(None, description="Optional widget session key"),
    vtoken: Optional[str] = Query(None, description="Optional signed visitor token"),
):
    """Public uncacheable availability probe for hosted /widget & embed clients."""
    try:
        uuid.UUID(agent_id)
        uuid.UUID(tenant_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent_id or tenant_id UUID format")

    origin = request.headers.get("origin") or "*"
    async with AsyncSessionLocal() as db:
        valid = await verify_agent_belongs_to_tenant(db, tenant_id, agent_id)
        if not valid:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Agent not found or unauthorized access",
            )
        status_info = await WebsitePluginServiceManager.get_plugin_status(db, tenant_id, agent_id)
        agent_repo = AgentRepository(db, tenant_id=tenant_id)
        agent = await agent_repo.get_by_id(agent_id)
        status_info["enable_file_attachments"] = (
            bool(getattr(agent, "enable_file_attachments", False)) if agent else False
        )
        from ...core.security import issue_signed_visitor_token, verify_visitor_token_signature

        resolved_vtoken = (vtoken or "").strip() or None
        if resolved_vtoken and verify_visitor_token_signature(resolved_vtoken, tenant_id):
            status_info["vtoken"] = resolved_vtoken
        else:
            status_info["vtoken"] = issue_signed_visitor_token(tenant_id)

        await WebsitePluginServiceManager.auto_register_from_embed_traffic(
            db,
            tenant_id,
            agent_id,
            origin=request.headers.get("origin") or request.headers.get("referer"),
        )
        if status_info["is_active"] and (visitor_id or session_key or vtoken):
            v_id, s_key = _resolve_http_visitor_identity(
                tenant_id=tenant_id,
                vtoken=vtoken,
                visitor_id=visitor_id,
                session_key=session_key,
            )
            await WebsitePluginServiceManager.track_session_activity(
                tenant_id=tenant_id,
                agent_id=agent_id,
                visitor_id=v_id,
                session_key=s_key,
                transport="http",
                user_agent=request.headers.get("user-agent"),
                client_ip=request.client.host if request.client else None,
                origin=request.headers.get("origin"),
            )

    return JSONResponse(
        content=format_success(status_info),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
        },
    )

@router.get("/chats/script")
async def serve_widget_script(request: Request):
    """
    Dynamically serve the float chat widget script (chat.js).
    Auto-injects the current server's base URL to ensure zero-config installation.
    """
    try:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(current_dir, "chat.js")
        
        if not os.path.exists(script_path):
            raise HTTPException(status_code=404, detail="Widget script not found")
            
        with open(script_path, "r", encoding="utf-8") as f:
            js_code = f.read()
            
        # Dynamically determine the backend host (protocol + host name)
        backend_url = f"{request.url.scheme}://{request.url.netloc}"
        
        # Inject host into script placeholder
        js_code = js_code.replace("{{BACKEND_URL}}", backend_url)
        
        return Response(
            content=js_code,
            media_type="application/javascript",
            headers={"Access-Control-Allow-Origin": "*"}
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to serve widget script: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal script loader error")


@router.get("/chats/{agent_id}/details")
async def get_agent_public_details(
    agent_id: str,
    tenant_id: str = Query(..., description="Tenant UUID")
):
    """
    Retrieve agent name and greeting context for the widget header.
    """
    async with AsyncSessionLocal() as db:
        valid = await verify_agent_belongs_to_tenant(db, tenant_id, agent_id)
        if not valid:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Agent not found or unauthorized access"
            )

        blocked = await _assert_plugin_active_or_503(db, tenant_id, agent_id)
        if blocked is not None:
            return blocked

        # Get details
        agent_repo = AgentRepository(db, tenant_id=tenant_id)
        agent = await agent_repo.get_by_id(agent_id)
        
        return format_success({
            "name": agent.name,
            "personality": agent.personality or "Friendly",
            "system_prompt": agent.system_prompt,
            "enable_file_attachments": bool(getattr(agent, "enable_file_attachments", False)),
        })


@router.get("/chats/{agent_id}/sessions/{session_id}")
async def get_widget_session_history(
    agent_id: str,
    session_id: str,
    tenant_id: str = Query(..., description="Tenant UUID")
):
    """
    Load previous conversation turn histories for the visitor.
    """
    async with AsyncSessionLocal() as db:
        valid = await verify_agent_belongs_to_tenant(db, tenant_id, agent_id)
        if not valid:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Agent not found or unauthorized access"
            )

        blocked = await _assert_plugin_active_or_503(db, tenant_id, agent_id)
        if blocked is not None:
            return blocked

        chat_service = ChatService(db=db, tenant_id=tenant_id)
        result = await chat_service.get_session_with_messages(session_id)
        
        if not result:
            raise HTTPException(status_code=404, detail="Session not found")
            
        session = result["session"]
        
        # Verify ownership
        if str(session.agent_id) != str(agent_id):
            raise HTTPException(status_code=403, detail="Unauthorized session access")
            
        # Formatted details
        formatted_messages = []
        for msg in result["messages"]:
            formatted_messages.append({
                "role": msg.role,
                "content": msg.content,
                "timestamp": msg.created_at.isoformat() if msg.created_at else None,
                "metadata": msg.message_metadata
            })
            
        return format_success({
            "session_id": str(session.id),
            "title": session.title,
            "messages": formatted_messages
        })


@router.post("/chats/{agent_id}/message")
async def send_widget_message(
    agent_id: str,
    body: EmbedMessageRequest,
    background_tasks: BackgroundTasks
):
    """
    Process message turn sent from the embedded widget.
    Runs completely inside RAG pipeline with proper tenant RLS active.
    """
    tenant_id = body.tenant_id
    message_text = body.message.strip()
    
    async with AsyncSessionLocal() as db:
        try:
            # 1. Enforce security (Verifies tenant/agent mapping & sets RLS)
            valid = await verify_agent_belongs_to_tenant(db, tenant_id, agent_id)
            if not valid:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Agent not found or unauthorized access"
                )

            # 1.5 Enforce persistent website plugin availability before serving requests
            blocked = await _assert_plugin_active_or_503(db, tenant_id, agent_id)
            if blocked is not None:
                return blocked

            # 1.6 Enforce Admin-controlled attachment setting if attachment IDs are passed
            if body.ephemeral_doc_ids:
                agent = await AgentRepository(db, tenant_id=tenant_id).get_by_id(agent_id)
                if not agent or not bool(getattr(agent, "enable_file_attachments", False)):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="File attachments are disabled for this embedded agent.",
                    )

            # 2. Get the tenant-designated anonymous visitor user
            widget_user = await get_or_create_widget_user(db, tenant_id)
            
            # 3. Create or load the session under this widget user
            chat_service = ChatService(db=db, tenant_id=tenant_id)
            session_id = body.session_id
            
            if session_id:
                session = await chat_service.chat_repo.get_session_by_id(session_id)
                if not session or str(session.agent_id) != str(agent_id):
                    session = await chat_service.create_session(
                        agent_id=agent_id,
                        user_id=str(widget_user.id),
                        title="Website Chat"
                    )
                    session_id = str(session.id)
            else:
                session = await chat_service.create_session(
                    agent_id=agent_id,
                    user_id=str(widget_user.id),
                    title="Website Chat"
                )
                session_id = str(session.id)

            visitor_key, plugin_session_key = _resolve_http_visitor_identity(
                tenant_id=tenant_id,
                vtoken=body.vtoken,
                visitor_id=body.visitor_id,
                session_id=session_id,
                session_key=body.session_key,
            )

            # Track active in-flight HTTP turn so pre-shutdown usage & safe completion are accurate
            await WebsitePluginServiceManager.auto_register_from_embed_traffic(
                db, tenant_id, agent_id
            )
            await WebsitePluginServiceManager.begin_request(
                tenant_id=tenant_id,
                agent_id=agent_id,
                visitor_id=visitor_key,
                session_key=plugin_session_key,
                transport="http",
                chat_session_id=session_id,
            )
            obs_cfg = get_langfuse_config()
            embed_obs_enabled = bool(obs_cfg.is_active and obs_cfg.trace_embed)
            anon_visitor = _anonymize_embed_visitor(str(tenant_id), visitor_key)
            embed_req_id = f"embed-http-{uuid.uuid4().hex[:16]}"
            embed_trace = start_trace(
                name="embed_http_message",
                module="embed",
                tenant_id=str(tenant_id),
                user_id=anon_visitor,
                agent_id=str(agent_id),
                session_id=str(session_id),
                request_id=embed_req_id,
                input=message_text,
                entry_point="http:/api/v1/embed/message",
                tags=["embed", "http", "public_widget"],
                enabled_override=embed_obs_enabled,
                metadata={
                    "transport": "http",
                    "has_ephemeral_docs": bool(body.ephemeral_doc_ids),
                    "session_key_hash": hashlib.sha256(plugin_session_key.encode("utf-8")).hexdigest()[:12],
                },
            )
            try:
                # 4. Generate RAG-grounded response inside explicit trace_scope (suppressed when LANGFUSE_TRACE_EMBED=false)
                with trace_scope(embed_trace):
                    result = await chat_service.send_message(
                        agent_id=agent_id,
                        user_id=str(widget_user.id),
                        message=message_text,
                        session_id=session_id,
                        top_k=body.top_k or 10,
                        max_depth=body.max_depth or 2,
                        request_id=embed_req_id,
                    )
            except Exception as send_exc:
                embed_trace.finish(status="error", error=sanitize_error(send_exc))
                raise
            finally:
                await WebsitePluginServiceManager.end_request(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    session_key=plugin_session_key,
                    chat_session_id=session_id,
                )
            
            # 5. Extract knowledge flywheel (sync turn back to graph)
            if result.get("answer") and result.get("sources"):
                top_chunk_id = result["sources"][0]["chunk_id"]
                kb_id = result.get("context", {}).get("kb_id")
                
                if top_chunk_id and kb_id:
                    parent_corr = embed_trace.get_correlation_context() if embed_obs_enabled else None
                    background_tasks.add_task(
                        ChatKnowledgeService.run_sync_background,
                        tenant_id=tenant_id,
                        session_id=result["session_id"],
                        kb_id=kb_id,
                        chunk_id=top_chunk_id,
                        user_message=message_text,
                        assistant_message=result["answer"],
                        user_id=anon_visitor,
                        agent_id=str(agent_id),
                        request_id=embed_req_id,
                        parent_correlation=parent_corr,
                        trace_enabled=embed_obs_enabled,
                    )

            from ..rag.escalation import detect_escalation_intent
            result["escalation_detected"] = detect_escalation_intent(
                query=message_text,
                sources=result.get("sources"),
                response_text=result.get("answer")
            )
            embed_trace.finish(
                status="success",
                output=result.get("answer"),
                metadata={
                    "source_count": len(result.get("sources") or []),
                    "escalation_detected": bool(result.get("escalation_detected")),
                },
            )
            return format_success(result)
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Embed message failed: {e}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail=f"Failed to process chatbot interaction: {str(e)}"
            )


# ============================================================================
# EMBEDDED AGENT EPHEMERAL FILE ATTACHMENTS (REUSES INSTANT PDF PIPELINE)
# ============================================================================


@router.post("/chats/{agent_id}/attachments/upload", status_code=status.HTTP_202_ACCEPTED)
async def upload_embed_attachment(
    agent_id: str,
    file: UploadFile = File(...),
    tenant_id: str = Form(...),
    session_id: Optional[str] = Form(None),
    vtoken: Optional[str] = Form(None),
):
    """Upload a PDF file attachment for an embedded agent using the existing Instant PDF pipeline."""
    from ..instant_pdf.exceptions import InstantPDFError
    from ..instant_pdf.orchestrator import get_instant_pdf_orchestrator

    async with AsyncSessionLocal() as db:
        blocked, ephem_user_id, issued_vtoken = await _validate_embed_attachment_access(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            vtoken=vtoken,
            allow_issue_vtoken=True,
        )
        if blocked is not None:
            return blocked

    orchestrator = get_instant_pdf_orchestrator()
    obs_cfg = get_langfuse_config()
    embed_obs_enabled = bool(obs_cfg.is_active and obs_cfg.trace_embed)
    anon_visitor = _anonymize_embed_visitor(str(tenant_id), str(ephem_user_id or session_id or "anon"))
    upload_req_id = f"embed-upload-{uuid.uuid4().hex[:16]}"
    embed_upload_trace = start_trace(
        name="embed_attachment_upload",
        module="embed",
        tenant_id=str(tenant_id),
        user_id=anon_visitor,
        agent_id=str(agent_id),
        session_id=str(session_id or "ephem_pending"),
        request_id=upload_req_id,
        entry_point="http:/api/v1/embed/attachments/upload",
        input={"filename": getattr(file, "filename", None)},
        tags=["embed", "upload", "public_widget"],
        enabled_override=embed_obs_enabled,
    )
    try:
        with trace_scope(embed_upload_trace):
            upload_res = await orchestrator.upload_and_process(
                upload_file=file,
                tenant_id=str(tenant_id),
                user_id=ephem_user_id,
                session_id=session_id,
                agent_id=str(agent_id),
                request_id=upload_req_id,
            )
        embed_upload_trace.finish(
            status=str(getattr(upload_res, "status", "queued")),
            output={"doc_id": getattr(upload_res, "doc_id", None)},
        )
    except InstantPDFError as exc:
        embed_upload_trace.finish(status="error", error=sanitize_error(exc.message))
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except Exception as exc:
        embed_upload_trace.finish(status="error", error=sanitize_error(exc))
        raise

    payload = upload_res.model_dump()
    payload["vtoken"] = issued_vtoken
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=payload)


@router.get("/chats/{agent_id}/attachments/{doc_id}/status")
async def get_embed_attachment_status(
    agent_id: str,
    doc_id: str,
    tenant_id: str = Query(..., description="Tenant UUID"),
    vtoken: Optional[str] = Query(None, description="Signed visitor token"),
):
    """Poll processing status of a visitor's uploaded embed attachment."""
    from ..instant_pdf.exceptions import InstantPDFError
    from ..instant_pdf.orchestrator import get_instant_pdf_orchestrator

    async with AsyncSessionLocal() as db:
        blocked, ephem_user_id, _ = await _validate_embed_attachment_access(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            vtoken=vtoken,
            allow_issue_vtoken=False,
        )
        if blocked is not None:
            return blocked

    orchestrator = get_instant_pdf_orchestrator()
    try:
        await orchestrator.context_manager.get_context(
            doc_id=doc_id,
            tenant_id=str(tenant_id),
            user_id=ephem_user_id,
            agent_id=str(agent_id),
        )
        return await orchestrator.get_status(
            doc_id=doc_id,
            tenant_id=str(tenant_id),
            user_id=ephem_user_id,
        )
    except InstantPDFError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.delete("/chats/{agent_id}/attachments/{doc_id}")
async def delete_embed_attachment(
    agent_id: str,
    doc_id: str,
    tenant_id: str = Query(..., description="Tenant UUID"),
    vtoken: Optional[str] = Query(None, description="Signed visitor token"),
):
    """Remove and purge a visitor's uploaded embed attachment."""
    from ..instant_pdf.exceptions import InstantPDFError
    from ..instant_pdf.orchestrator import get_instant_pdf_orchestrator

    async with AsyncSessionLocal() as db:
        blocked, ephem_user_id, _ = await _validate_embed_attachment_access(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            vtoken=vtoken,
            allow_issue_vtoken=False,
        )
        if blocked is not None:
            return blocked

    orchestrator = get_instant_pdf_orchestrator()
    try:
        await orchestrator.context_manager.get_context(
            doc_id=doc_id,
            tenant_id=str(tenant_id),
            user_id=ephem_user_id,
            agent_id=str(agent_id),
        )
    except InstantPDFError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    return await orchestrator.delete_document(
        doc_id=doc_id,
        tenant_id=str(tenant_id),
        user_id=ephem_user_id,
    )


@router.post("/chats/{agent_id}/attachments/{doc_id}/highlighted-preview")
async def preview_highlighted_embed_attachment(
    agent_id: str,
    doc_id: str,
    tenant_id: str = Query(..., description="Tenant UUID"),
    vtoken: Optional[str] = Query(None, description="Signed visitor token"),
    payload: dict = Body(...),
):
    """Stream an inline highlighted PDF preview for a visitor's attached document."""
    from ..instant_pdf.exceptions import InstantPDFError
    from ..instant_pdf.highlighter import highlight_pdf_lines
    from ..instant_pdf.orchestrator import get_instant_pdf_orchestrator

    async with AsyncSessionLocal() as db:
        blocked, ephem_user_id, _ = await _validate_embed_attachment_access(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            vtoken=vtoken,
            allow_issue_vtoken=False,
        )
        if blocked is not None:
            return blocked

    snippets = payload.get("snippets") or []
    if not snippets and payload.get("snippet"):
        snippets = [payload["snippet"]]
    pages = payload.get("pages") or []
    if not pages and payload.get("page"):
        pages = [payload["page"]]

    orchestrator = get_instant_pdf_orchestrator()
    try:
        raw_bytes = await orchestrator.context_manager.load_original_pdf_bytes(
            doc_id=doc_id,
            tenant_id=str(tenant_id),
            user_id=ephem_user_id,
            agent_id=str(agent_id),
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


# ============================================================================
# WEBSOCKET STREAMING ENDPOINT
# ============================================================================

@router.websocket("/chats/{agent_id}/ws")
async def websocket_chat_endpoint(
    websocket: WebSocket,
    agent_id: str
):
    """
    WebSocket endpoint for real-time streaming RAG chatbot interaction.
    Requires tenant_id in query parameters, e.g. /chats/{agent_id}/ws?tenant_id=UUID
    """
    tenant_id = websocket.query_params.get("tenant_id")
    if not tenant_id:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Missing tenant_id query parameter")
        return
        
    await websocket.accept()
    logger.info(f" WebSocket connection accepted: agent={agent_id}, tenant={tenant_id}")

    ws_session_key: Optional[str] = None
    try:
        async with get_db_with_tenant(tenant_id) as db:
            valid = await verify_agent_belongs_to_tenant(db, tenant_id, agent_id)
            if not valid:
                await websocket.send_json({"type": "error", "detail": "Agent unauthorized or not found"})
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Agent unauthorized or not found")
                return

            status_info = await WebsitePluginServiceManager.check_plugin_active_fresh(
                tenant_id, agent_id
            )
            if not status_info["is_active"]:
                await websocket.send_json(
                    build_ws_unavailable_event(
                        status_info.get("unavailable_message") or DEFAULT_UNAVAILABLE_MESSAGE
                    )
                )
                await websocket.close(code=4003, reason="Website plugin service stopped")
                return

            visitor_id = await resolve_or_issue_visitor_id(websocket, tenant_id)
            raw_sk = websocket.query_params.get("session_key")
            ws_session_key = f"ws_{raw_sk}" if raw_sk else f"ws_{uuid.uuid4().hex[:16]}"
            await WebsitePluginServiceManager.auto_register_from_embed_traffic(
                db,
                tenant_id,
                agent_id,
                origin=websocket.headers.get("origin"),
            )
            await WebsitePluginServiceManager.track_session_activity(
                tenant_id=tenant_id,
                agent_id=agent_id,
                visitor_id=visitor_id,
                session_key=ws_session_key,
                transport="websocket",
                user_agent=websocket.headers.get("user-agent"),
                client_ip=websocket.client.host if websocket.client else None,
                origin=websocket.headers.get("origin"),
            )

            widget_user = await get_or_create_widget_user(db, tenant_id, visitor_id)

            chat_service = ChatService(db=db, tenant_id=tenant_id)
            kbs, _ = await chat_service.kb_repo.list_by_agent(agent_id, limit=10)
            kb_ids = [str(kb.id) for kb in kbs] if kbs else []

            from ..rag.websocket_core import run_unified_rag_websocket_loop
            from ..rag.adapters import EmbedAdapter
            from ..rag.service import RAGService

            rag_service = RAGService(db=db, tenant_id=tenant_id)

            async def _pre_turn_check() -> bool:
                latest_status = await WebsitePluginServiceManager.check_plugin_active_fresh(
                    tenant_id, agent_id
                )
                if not latest_status["is_active"]:
                    await websocket.send_json(
                        build_ws_unavailable_event(
                            latest_status.get("unavailable_message") or DEFAULT_UNAVAILABLE_MESSAGE
                        )
                    )
                    return False
                await WebsitePluginServiceManager.track_session_activity(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    visitor_id=visitor_id,
                    session_key=ws_session_key,
                    transport="websocket",
                )
                return True

            async def _on_turn_start(active_chat_session_id: Optional[str]) -> None:
                await WebsitePluginServiceManager.begin_request(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    visitor_id=visitor_id,
                    session_key=ws_session_key,
                    transport="websocket",
                    chat_session_id=active_chat_session_id,
                )

            async def _on_turn_end(active_chat_session_id: Optional[str]) -> None:
                await WebsitePluginServiceManager.end_request(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    session_key=ws_session_key,
                    chat_session_id=active_chat_session_id,
                )

            async def _attachment_enabled_check() -> bool:
                return await WebsitePluginServiceManager.check_file_attachments_enabled_fresh(
                    tenant_id, agent_id
                )

            await run_unified_rag_websocket_loop(
                websocket=websocket,
                db=db,
                agent_id=agent_id,
                tenant_id=tenant_id,
                user_id=str(widget_user.id),
                kb_ids=kb_ids,
                adapter=EmbedAdapter(),
                chat_service=chat_service,
                rag_service=rag_service,
                enable_memory=False,
                pre_turn_check=_pre_turn_check,
                on_turn_start=_on_turn_start,
                on_turn_end=_on_turn_end,
                attachment_user_id=_build_embed_ephemeral_user_id(visitor_id),
                attachment_enabled_check=_attachment_enabled_check,
            )

    except Exception as e:
        logger.error(f"WebSocket uncaught exception: {e}", exc_info=True)
    finally:
        if ws_session_key:
            await WebsitePluginServiceManager.close_session(
                tenant_id=tenant_id,
                agent_id=agent_id,
                session_key=ws_session_key,
            )


# ============================================================================
# PUBLIC AGENT KNOWLEDGE BASE SOURCES ENDPOINT FOR WIDGET
# ============================================================================

from fastapi.responses import StreamingResponse
import urllib.parse
from ..knowledge_bases.models import KnowledgeBase
from ...core.s3 import S3StorageService
from ...core.config import get_settings

CONTENT_TYPE_MAP = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".txt": "text/plain",
    ".html": "text/html",
    ".md": "text/markdown",
    ".json": "application/json"
}


@router.get("/agents/{agent_id}/sources")
async def get_agent_embed_sources(
    agent_id: str,
    tenant_id: Optional[str] = Query(None, description="Optional tenant UUID")
):
    """
    Public endpoint for embedded chat widgets to fetch knowledge base sources
    attached to an agent. Requires no JWT authentication.
    """
    try:
        agent_uuid = uuid.UUID(agent_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent_id UUID format")

    async with AsyncSessionLocal() as db:
        resolved_source_tenant = tenant_id
        if resolved_source_tenant:
            valid = await verify_agent_belongs_to_tenant(db, resolved_source_tenant, agent_id)
            if not valid:
                raise HTTPException(status_code=404, detail="Agent not found or unauthorized access")
        else:
            agent_row = (
                await db.execute(
                    select(Agent).where(Agent.id == agent_uuid, Agent.deleted_at.is_(None))
                )
            ).scalar_one_or_none()
            if agent_row:
                resolved_source_tenant = str(agent_row.tenant_id)

        if resolved_source_tenant:
            blocked = await _assert_plugin_active_or_503(db, resolved_source_tenant, agent_id)
            if blocked is not None:
                return blocked

        query = select(KnowledgeBase).where(
            KnowledgeBase.agent_id == agent_uuid,
            KnowledgeBase.is_active == True
        )
        result = await db.execute(query)
        kbs = result.scalars().all()

        sources = []
        for kb in kbs:
            kb_id_str = str(kb.id)
            preview_url = f"/api/v1/embed/files/{kb_id_str}/preview"
            sources.append({
                "id": kb_id_str,
                "kb_id": kb_id_str,
                "name": kb.name,
                "source": kb.source or kb.name,
                "s3_path": kb.s3_path,
                "url": preview_url
            })

        return format_success(sources)


# ============================================================================
# PUBLIC FILE PREVIEW ENDPOINT FOR EMBEDDABLE WIDGET
# ============================================================================

@router.get("/files/{kb_id}/preview")
async def preview_embed_file(kb_id: str):
    """
    Public endpoint to stream file preview for embedded chat widget users.
    Bypasses JWT authentication and streams binary file content directly from S3.
    """
    try:
        file_uuid = uuid.UUID(kb_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid kb_id UUID format")

    async with AsyncSessionLocal() as db:
        query = select(KnowledgeBase).where(
            KnowledgeBase.id == file_uuid,
            KnowledgeBase.is_active == True
        )
        result = await db.execute(query)
        kb = result.scalar_one_or_none()

        if not kb:
            raise HTTPException(status_code=404, detail="Knowledge base file not found")

        if kb.agent_id:
            blocked = await _assert_plugin_active_or_503(db, str(kb.tenant_id), str(kb.agent_id))
            if blocked is not None:
                return blocked

        filename = kb.name
        file_ext = os.path.splitext(filename.lower())[1]
        content_type = CONTENT_TYPE_MAP.get(file_ext, "application/octet-stream")

        s3_service = S3StorageService()
        
        # Resolve S3 Key
        s3_key = None
        if kb.s3_path:
            s3_key = s3_service._parse_s3_key_from_url(kb.s3_path)
            if not s3_key and kb.s3_path.startswith("s3://"):
                parts = kb.s3_path.split("/", 3)
                if len(parts) >= 4:
                    s3_key = parts[3]
        
        if not s3_key:
            settings_cfg = get_settings()
            bucket_parts = (settings_cfg.aws_s3_bucket or "").split('/', 1)
            base_prefix = bucket_parts[1] + '/' if len(bucket_parts) > 1 else ''
            s3_key = f"{base_prefix}uploads/{kb.tenant_id}/{filename}"

        try:
            stream_body = s3_service.get_file_stream(s3_key)
        except Exception as s3_err:
            logger.error(f"S3 fetch failed for key {s3_key}: {s3_err}", exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to fetch file from S3 storage")

        encoded_filename = urllib.parse.quote(filename)
        headers = {
            "Content-Disposition": f'inline; filename="{filename}"; filename*=UTF-8\'\'{encoded_filename}'
        }

        return StreamingResponse(
            stream_body,
            media_type=content_type,
            headers=headers
        )


# ============================================================================
# WIDGET CUSTOMIZATION ENDPOINTS
# ============================================================================


from fastapi import UploadFile, File
from .schemas import (
    WidgetCustomizationUpdate, WidgetCustomizationResponse,
    LogoUploadResponse, CustomizationSaveResponse,
    WidgetEmbedConfigCreate,
)
from .service import WidgetCustomizationService, WidgetEmbedConfigService
from .repository import OptimisticLockError



from ...core.security import verify_access_token


async def get_tenant_and_user_embed(request: Request) -> tuple[str, str]:
    """Helper to extract tenant_id and user_id from request state or Authorization header"""
    tenant_id = getattr(request.state, "tenant_id", None)
    user_id = getattr(request.state, "user_id", None)

    if tenant_id and user_id:
        return str(tenant_id), str(user_id)

    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        payload = await verify_access_token(token)
        if payload:
            return str(payload.tenant_id), str(payload.user_id)

    raise HTTPException(status_code=401, detail="Unauthorized")


# ============================================================================
# NEW CRUD: Full Widget Embed Configuration Endpoints
# ============================================================================

@router.get("/configs", status_code=status.HTTP_200_OK)
async def list_embed_configs(request: Request):
    """
    List all widget embed configurations for the authenticated tenant.
    Requires JWT authentication.
    Returns newest-first list of all saved configs.
    """
    try:
        tenant_id, user_id = await get_tenant_and_user_embed(request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")

    async with AsyncSessionLocal() as db:
        service = WidgetEmbedConfigService(db, tenant_id)
        result = await service.list_configs()
        logger.info(
            "Embed configs listed",
            extra={"tenant_id": tenant_id, "user_id": user_id, "total": result.get("total", 0)},
        )
        return format_success(result)


@router.get("/configs/{agent_id}", status_code=status.HTTP_200_OK)
async def get_embed_config(
    agent_id: str,
    request: Request,
    tenant_id: Optional[str] = Query(None, description="Tenant UUID - required for public widget access (no JWT)"),
    device: Optional[str] = Query(None, description="Device type (lap or mobile)"),
    visitor_id: Optional[str] = Query(None, description="Optional website visitor identifier"),
    session_key: Optional[str] = Query(None, description="Optional widget session key"),
    vtoken: Optional[str] = Query(None, description="Optional signed visitor token"),
):
    """
    Get widget embed configuration for a specific agent.

    Dual access mode:
    - Authenticated (JWT): returns full config including metadata (id, version, user_id)
      plus live website plugin service_status.
    - Public (tenant_id query param, no JWT): enforces website plugin availability
      (returns HTTP 503 with default unavailable message when STOPPED) and returns
      sanitized config when ACTIVE.
    """
    # Try JWT first; fall back to query-param tenant_id for public widget use
    resolved_tenant_id = tenant_id
    is_public_access = False

    if not resolved_tenant_id:
        try:
            resolved_tenant_id, _ = await get_tenant_and_user_embed(request)
        except HTTPException:
            raise HTTPException(
                status_code=400,
                detail="Either a valid JWT or 'tenant_id' query parameter is required."
            )
    else:
        is_public_access = True

    # Validate agent_id format
    try:
        uuid.UUID(agent_id)
        uuid.UUID(str(resolved_tenant_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent_id or tenant_id UUID format")

    origin = request.headers.get("origin") or "*"
    async with AsyncSessionLocal() as db:
        is_embedded_registered = False
        if is_public_access:
            valid = await verify_agent_belongs_to_tenant(db, str(resolved_tenant_id), agent_id)
            if valid:
                await WebsitePluginServiceManager.auto_register_from_embed_traffic(
                    db,
                    str(resolved_tenant_id),
                    agent_id,
                    origin=request.headers.get("origin") or request.headers.get("referer"),
                )
            blocked = await _assert_plugin_active_or_503(
                db, str(resolved_tenant_id), agent_id, origin=origin
            )
            if blocked is not None:
                return blocked
            if visitor_id or session_key or vtoken:
                v_id, s_key = _resolve_http_visitor_identity(
                    tenant_id=str(resolved_tenant_id),
                    vtoken=vtoken,
                    visitor_id=visitor_id,
                    session_key=session_key,
                )
                await WebsitePluginServiceManager.track_session_activity(
                    tenant_id=str(resolved_tenant_id),
                    agent_id=agent_id,
                    visitor_id=v_id,
                    session_key=s_key,
                    transport="script",
                    user_agent=request.headers.get("user-agent"),
                    client_ip=request.client.host if request.client else None,
                    origin=request.headers.get("origin"),
                )
        else:
            is_embedded_registered = await WebsitePluginServiceManager.is_agent_registered_for_embed(
                db, str(resolved_tenant_id), agent_id
            )

        service = WidgetEmbedConfigService(db, str(resolved_tenant_id))
        config = await service.get_config(agent_id)
        agent_repo = AgentRepository(db, tenant_id=str(resolved_tenant_id))
        agent = await agent_repo.get_by_id(agent_id)
        config["enable_file_attachments"] = (
            bool(getattr(agent, "enable_file_attachments", False)) if agent else False
        )
        status_info = await WebsitePluginServiceManager.get_plugin_status(
            db, str(resolved_tenant_id), agent_id
        )

    config["service_status"] = status_info["service_status"]
    config["is_service_active"] = status_info["is_active"]
    config["unavailable_message"] = status_info["unavailable_message"]
    if not is_public_access:
        config["is_embedded_registered"] = is_embedded_registered

    if config.get("search_mobile_icon"):
        if device == "mobile":
            config["chat_type"] = "icon"
        elif device == "lap":
            config["chat_type"] = "search"

    if is_public_access:
        # Return sanitized public response - excludes internal metadata
        PUBLIC_FIELDS = {
            "agent_id", "theme_color", "theme_text_color", "btn_bg_color", "btn_border_color",
            "header_logo", "header_align", "header_name", "header_subtext",
            "agent_label", "bot_avatar", "chat_type", "position", "placeholder_text",
            "button_icon", "button_align", "show_button_text", "button_text",
            "search_mobile_icon", "initial_message", "display_sources", "allow_downloads", "display_copy",
            "display_feedback", "link_safety", "enable_file_attachments", "lead_collection", "lead_fields",
            "lead_timing", "escalation_enabled", "escalation_link", "service_status",
        }
        sanitized = {k: v for k, v in config.items() if k in PUBLIC_FIELDS}
        return JSONResponse(
            content=format_success(sanitized),
            headers={
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Credentials": "true",
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            },
        )

    return JSONResponse(
        content=format_success(config),
        headers={
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
        },
    )


@router.post("/configs/{agent_id}/register", status_code=status.HTTP_200_OK)
async def register_embedded_website_plugin(
    agent_id: str,
    request: Request,
    body: Optional[EmbedPluginRegisterRequest] = Body(None),
):
    """Confirm and register a specific agent as an embedded Website Plugin."""
    try:
        tenant_id, user_id = await get_tenant_and_user_embed(request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        uuid.UUID(agent_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent_id UUID format")

    async with AsyncSessionLocal() as db:
        try:
            result = await WebsitePluginServiceManager.register_embedded_plugin(
                db=db,
                tenant_id=tenant_id,
                agent_id=agent_id,
                embed_source="integrations_copy",
                website_url=body.website_url if body else None,
                plugin_name=body.plugin_name if body else None,
                actor_user_id=user_id,
            )
        except AgentNotFoundInTenantError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Agent not found in your authorized tenant",
            )
    return format_success(result)


@router.post("/configs", status_code=status.HTTP_200_OK)
async def save_embed_config(
    request: Request,
    body: WidgetEmbedConfigCreate,
):
    """
    Create or update widget embed configuration for an agent (UPSERT).

    - First save creates the config (version=1).
    - Subsequent saves increment the version atomically.
    - Pass 'expected_version' in the body to enable Optimistic Concurrency Control.
      If the DB version doesn't match, HTTP 409 Conflict is returned.
    - Appends an immutable history record on every save.

    Requires JWT authentication.
    """
    try:
        tenant_id, user_id = await get_tenant_and_user_embed(request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")

    async with AsyncSessionLocal() as db:
        if body.enable_file_attachments is not None:
            caller_user = await db.get(User, uuid.UUID(user_id)) if user_id else None
            is_admin = bool(
                caller_user
                and (caller_user.is_admin or getattr(caller_user, "role", "") == "admin")
            )
            if not is_admin:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only administrators can configure embedded file attachments.",
                )

        service = WidgetEmbedConfigService(db, tenant_id)
        try:
            result = await service.save_config(user_id=user_id, data=body)
            if body.enable_file_attachments is not None:
                caller_user = await db.get(User, uuid.UUID(user_id))
                try:
                    await WebsitePluginServiceManager.update_file_attachments_setting(
                        db=db,
                        tenant_id=tenant_id,
                        agent_id=body.agent_id,
                        enabled=bool(body.enable_file_attachments),
                        actor_user=caller_user,
                    )
                except AgentNotFoundInTenantError:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Agent not found in your authorized tenant.",
                    )
            agent_repo = AgentRepository(db, tenant_id=tenant_id)
            agent = await agent_repo.get_by_id(body.agent_id)
            result.setdefault("config", {})["enable_file_attachments"] = (
                bool(getattr(agent, "enable_file_attachments", False)) if agent else False
            )
        except HTTPException:
            raise
        except OptimisticLockError as e:
            logger.warning(
                "Embed config OCC conflict",
                extra={
                    "tenant_id": tenant_id,
                    "agent_id": body.agent_id,
                    "expected_version": body.expected_version,
                    "detail": str(e),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )
        except Exception as e:
            logger.error(
                "Embed config save failed",
                extra={"tenant_id": tenant_id, "agent_id": body.agent_id, "error": str(e)},
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail="Failed to save embed configuration.")

    return format_success(result)


@router.delete("/configs/{agent_id}", status_code=status.HTTP_200_OK)
async def delete_embed_config(
    agent_id: str,
    request: Request,
    change_reason: Optional[str] = Query(None, description="Optional reason for deletion (audit log)"),
):
    """
    Delete widget embed configuration for a specific agent.

    - Appends a 'delete' history record before deletion (audit preserved).
    - Returns HTTP 200 with success=False if no config exists (idempotent).
    - Requires JWT authentication.
    """
    try:
        tenant_id, user_id = await get_tenant_and_user_embed(request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Validate agent_id format
    try:
        uuid.UUID(agent_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent_id UUID format")

    async with AsyncSessionLocal() as db:
        service = WidgetEmbedConfigService(db, tenant_id)
        result = await service.delete_config(
            agent_id=agent_id,
            user_id=user_id,
            change_reason=change_reason,
        )

    return format_success(result)


# ============================================================================
# LEGACY: Logo Upload & Customization (kept for backward compatibility)
# ============================================================================

@router.post("/logo", response_model=LogoUploadResponse, status_code=status.HTTP_200_OK)
async def upload_widget_logo(
    request: Request,
    logo: UploadFile = File(..., description="Logo image file (PNG, JPG, JPEG, SVG, WEBP up to 2MB)")
):
    """
    Upload a logo image for widget customization.
    Validates file format and max size (2MB). Returns public logo URL.
    """
    try:
        tenant_id, user_id = await get_tenant_and_user_embed(request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")

    file_bytes = await logo.read()
    async with AsyncSessionLocal() as db:
        service = WidgetCustomizationService(db, tenant_id)
        result = await service.upload_logo(
            filename=logo.filename or "logo.png",
            content_type=logo.content_type or "image/png",
            file_bytes=file_bytes
        )

        if not result.get("success"):
            status_code = result.get("status_code", 400)
            error_msg = result.get("error", "Upload failed")
            raise HTTPException(status_code=status_code, detail=error_msg)

        return result


@router.put("/customization", response_model=CustomizationSaveResponse, status_code=status.HTTP_200_OK)
async def update_widget_customization(
    request: Request,
    body: WidgetCustomizationUpdate
):
    """
    Create or update widget customization settings for the authenticated tenant.
    """
    try:
        tenant_id, user_id = await get_tenant_and_user_embed(request)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized")

    async with AsyncSessionLocal() as db:
        service = WidgetCustomizationService(db, tenant_id)
        result = await service.save_customization(user_id, body)
        return result


@router.get("/customization", response_model=WidgetCustomizationResponse, status_code=status.HTTP_200_OK)
async def get_widget_customization(
    request: Request,
    tenant_id: Optional[str] = Query(None, description="Optional tenant UUID for public widget callers")
):
    """
    Get widget customization settings for the authenticated tenant or query parameter tenant_id.
    Returns default settings if no customization record exists.
    """
    resolved_tenant_id = tenant_id
    if not resolved_tenant_id:
        try:
            resolved_tenant_id, _ = await get_tenant_and_user_embed(request)
        except Exception:
            resolved_tenant_id = None

    if not resolved_tenant_id:
        return {
            "logo_url": None,
            "show_in_header": True,
            "show_in_chat": True,
            "show_in_embed": True
        }

    async with AsyncSessionLocal() as db:
        service = WidgetCustomizationService(db, str(resolved_tenant_id))
        return await service.get_customization()


@router.get("/logo/render/{tenant_id}/{filename}")
async def render_widget_logo(tenant_id: str, filename: str):
    """
    Public proxy endpoint to stream logo image for embedded chat widgets.
    Bypasses AWS S3 bucket 403 Forbidden restrictions by fetching via backend IAM credentials.
    """
    s3_service = S3StorageService()
    settings_cfg = get_settings()
    bucket_parts = (settings_cfg.aws_s3_bucket or "").split('/', 1)
    base_prefix = bucket_parts[1] + '/' if len(bucket_parts) > 1 else ''
    s3_key = f"{base_prefix}logos/{tenant_id}/{filename}"

    try:
        stream_body = s3_service.get_file_stream(s3_key)
    except Exception as s3_err:
        logger.error(f"S3 fetch failed for logo key {s3_key}: {s3_err}", exc_info=True)
        raise HTTPException(status_code=404, detail="Logo image not found in storage")

    file_ext = os.path.splitext(filename.lower())[1]
    content_type = CONTENT_TYPE_MAP.get(file_ext, "image/png")

    return StreamingResponse(
        stream_body,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"}
    )



