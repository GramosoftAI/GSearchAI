"""Admin Router - Endpoints for Admin Overview, System Health, and Diagnostics"""

import logging
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text

from app.core.database import get_db
from app.core.disposable_email import purge_disposable_and_duplicate_emails
from app.modules.auth.models import User
from app.modules.Embed.plugin_service_manager import (
    ACTIVE_SESSION_WINDOW_MINUTES,
    AgentNotFoundInTenantError,
    DEFAULT_UNAVAILABLE_MESSAGE,
    PLUGIN_STATUS_ACTIVE,
    PLUGIN_STATUS_STOPPED,
    ServiceVersionConflictError,
    WebsitePluginServiceManager,
)
from .schemas import (
    AdminOverviewResponse,
    SystemHealthDetails,
    EndpointItem,
    AnnouncementCreate,
    AnnouncementUpdate,
    AnnouncementResponse,
    DisposableEmailCleanupResponse,
    WebsitePluginActionResponse,
    WebsitePluginAttachmentSettingRequest,
    WebsitePluginAttachmentSettingResponse,
    WebsitePluginAuditListResponse,
    WebsitePluginListResponse,
    WebsitePluginServiceActionRequest,
    WebsitePluginUsageResponse,
)
from .services import (
    get_admin_overview_metrics,
    get_system_health,
    _extract_app_endpoints,
    list_announcements,
    create_announcement,
    update_announcement,
    delete_announcement,
    invalidate_overview_cache,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["Admin"])


def _get_caller_tenant_id(request: Request) -> Optional[UUID]:
    """Extract tenant_id safely from request state."""
    tid = getattr(request.state, "tenant_id", None)
    if not tid and hasattr(request, "state"):
        user = getattr(request.state, "user", None)
        if isinstance(user, dict):
            tid = user.get("tenant_id")
    if tid:
        try:
            return UUID(str(tid))
        except (ValueError, TypeError):
            pass
    return None


async def _verify_admin_access(request: Request, db: AsyncSession) -> User:
    """Ensure the calling user is authenticated and has administrative privileges."""
    user_id = getattr(request.state, "user_id", None)
    if not user_id:
        # Check fallback user dictionary if present
        user_dict = getattr(request.state, "user", None)
        if isinstance(user_dict, dict):
            user_id = user_dict.get("id") or user_dict.get("user_id")

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    try:
        user_uuid = UUID(str(user_id))
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user identity",
        )

    user_query = select(User).where(User.id == user_uuid)
    result = await db.execute(user_query)
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    is_admin = bool(user.is_admin or getattr(user, "role", "") == "admin")
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )

    return user


async def _verify_tenant_admin_access(
    request: Request, db: AsyncSession
) -> tuple[User, UUID]:
    """Enforce admin privilege AND strict same-tenant isolation for plugin management."""
    user = await _verify_admin_access(request, db)
    if not getattr(user, "is_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator account is inactive",
        )

    caller_tenant_id = _get_caller_tenant_id(request)
    if not caller_tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context is required for administrator actions",
        )

    if str(user.tenant_id) != str(caller_tenant_id):
        logger.warning(
            "Blocked cross-tenant admin action attempt: user=%s user_tenant=%s request_tenant=%s",
            user.id,
            user.tenant_id,
            caller_tenant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant administrative access denied",
        )

    try:
        bind = db.get_bind()
        is_sqlite = bind is not None and getattr(bind.dialect, "name", "") == "sqlite"
    except Exception:
        is_sqlite = False
    if not is_sqlite:
        await db.execute(
            text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
            {"tenant_id": str(caller_tenant_id)},
        )
    return user, caller_tenant_id


# ============================================================================
# OVERVIEW & DIAGNOSTICS ENDPOINTS
# ============================================================================


@router.get(
    "/overview",
    response_model=AdminOverviewResponse,
    summary="Get aggregated Overview statistics for the Admin Overview dashboard",
)
async def get_overview(
    request: Request,
    tenant_id: Optional[UUID] = Query(None, description="Optional tenant_id to scope metrics to a single workspace"),
    refresh: bool = Query(False, description="Force real-time recalculation of overview metrics"),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns aggregated metrics for the modernized Admin Overview dashboard:
    - total_users (count): Total registered users platform-wide (excl. widget & visitors)
    - total_agents (count): Total registered AI agents across all workspaces
    - active_endpoints (count): Total active API and agent endpoints
    - system_health: System health score in percentage (e.g. 99.4%)
    - total_knowledgebases: Total document and database knowledgebases
    - Detailed breakdowns, subsystem health statuses, and announcements
    """
    await _verify_admin_access(request, db)
    return await get_admin_overview_metrics(
        db=db,
        tenant_id=tenant_id,
        fastapi_app=request.app,
        force_refresh=refresh,
    )


@router.get(
    "/overview/health",
    response_model=SystemHealthDetails,
    summary="Get detailed real-time health diagnostics for platform subsystems",
)
async def get_health_diagnostics(
    request: Request,
    tenant_id: Optional[UUID] = Query(None, description="Optional tenant_id to scope diagnostics"),
    db: AsyncSession = Depends(get_db),
):
    """Probe PostgreSQL, Neo4j, Redis, LLM gateway and error logs for detailed health status."""
    await _verify_admin_access(request, db)
    return await get_system_health(db, tenant_id=tenant_id)


@router.get(
    "/overview/endpoints",
    response_model=List[EndpointItem],
    summary="List and search all active endpoints across the platform",
)
async def list_endpoints(
    request: Request,
    q: Optional[str] = Query(None, description="Search term for endpoint path or name"),
    tag: Optional[str] = Query(None, description="Filter endpoints by tag/category"),
    db: AsyncSession = Depends(get_db),
):
    """List active endpoints available in the system with optional search and tag filters."""
    await _verify_admin_access(request, db)
    endpoints = _extract_app_endpoints(request.app)

    results = endpoints
    if tag:
        tag_lower = tag.lower()
        results = [ep for ep in results if ep.tag.lower() == tag_lower]
    if q:
        q_lower = q.lower()
        results = [
            ep for ep in results
            if q_lower in ep.path.lower() or q_lower in ep.name.lower() or q_lower in ep.tag.lower()
        ]

    return results


# ============================================================================
# ANNOUNCEMENTS & BULLETINS CRUD
# ============================================================================


@router.get(
    "/announcements",
    response_model=List[AnnouncementResponse],
    summary="List all announcements and admin bulletins",
)
async def get_announcements(
    request: Request,
    tenant_id: Optional[UUID] = Query(None, description="Optional tenant_id filter"),
    db: AsyncSession = Depends(get_db),
):
    """List all active announcements for the platform or specific workspace."""
    await _verify_admin_access(request, db)
    records = await list_announcements(db, tenant_id)
    return [
        AnnouncementResponse(
            id=str(r.id),
            title=r.title,
            message=r.message,
            priority=r.priority,
            is_active=r.is_active,
            created_at=r.created_at.isoformat() if r.created_at else "",
            updated_at=r.updated_at.isoformat() if r.updated_at else "",
        )
        for r in records
    ]


@router.post(
    "/announcements",
    response_model=AnnouncementResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new admin announcement or bulletin",
)
async def post_announcement(
    data: AnnouncementCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Create a new announcement."""
    await _verify_admin_access(request, db)
    tenant_id = _get_caller_tenant_id(request)
    record = await create_announcement(db, tenant_id, data)
    return AnnouncementResponse(
        id=str(record.id),
        title=record.title,
        message=record.message,
        priority=record.priority,
        is_active=record.is_active,
        created_at=record.created_at.isoformat() if record.created_at else "",
        updated_at=record.updated_at.isoformat() if record.updated_at else "",
    )


@router.put(
    "/announcements/{announcement_id}",
    response_model=AnnouncementResponse,
    summary="Update an existing admin announcement",
)
async def put_announcement(
    announcement_id: UUID,
    data: AnnouncementUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Update an announcement by ID."""
    await _verify_admin_access(request, db)
    tenant_id = _get_caller_tenant_id(request)
    record = await update_announcement(db, tenant_id, announcement_id, data)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Announcement not found",
        )
    return AnnouncementResponse(
        id=str(record.id),
        title=record.title,
        message=record.message,
        priority=record.priority,
        is_active=record.is_active,
        created_at=record.created_at.isoformat() if record.created_at else "",
        updated_at=record.updated_at.isoformat() if record.updated_at else "",
    )


@router.delete(
    "/announcements/{announcement_id}",
    summary="Delete an admin announcement",
)
async def remove_announcement(
    announcement_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Delete an announcement by ID."""
    await _verify_admin_access(request, db)
    tenant_id = _get_caller_tenant_id(request)
    deleted = await delete_announcement(db, tenant_id, announcement_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Announcement not found",
        )
    return {"success": True, "message": "Announcement deleted successfully"}


@router.post(
    "/disposable-emails/cleanup",
    response_model=DisposableEmailCleanupResponse,
    summary="Audit or remove disposable/bot and duplicate email records from the database",
)
async def cleanup_disposable_emails(
    request: Request,
    dry_run: bool = Query(False, description="If true, report matching records without deleting them"),
    db: AsyncSession = Depends(get_db),
):
    """
    Scan users and registration_otps tables for disposable/bot email domains and
    case-duplicate accounts, removing them when dry_run=False and refreshing
    Admin Overview metrics.
    """
    await _verify_admin_access(request, db)
    summary = await purge_disposable_and_duplicate_emails(db, dry_run=dry_run)
    if not dry_run:
        invalidate_overview_cache()
    return DisposableEmailCleanupResponse(**summary)


# ============================================================================
# WEBSITE PLUGIN SERVICE MANAGEMENT ENDPOINTS
# ============================================================================


@router.get(
    "/website-plugins",
    response_model=WebsitePluginListResponse,
    summary="List website plugins and visitor usage for the admin's tenant",
)
async def list_website_plugins(
    request: Request,
    search: Optional[str] = Query(None, description="Filter by plugin name, agent name, or URL"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by ACTIVE or STOPPED"),
    db: AsyncSession = Depends(get_db),
):
    """List website plugins belonging strictly to the authenticated admin's tenant."""
    _, tenant_id = await _verify_tenant_admin_access(request, db)
    plugins = await WebsitePluginServiceManager.list_tenant_website_plugins(
        db=db,
        tenant_id=tenant_id,
        search=search,
        status_filter=status_filter,
    )
    active_count = sum(1 for p in plugins if p["service_status"] == PLUGIN_STATUS_ACTIVE)
    stopped_count = sum(1 for p in plugins if p["service_status"] == PLUGIN_STATUS_STOPPED)
    return WebsitePluginListResponse(
        success=True,
        plugins=plugins,
        total=len(plugins),
        active_count=active_count,
        stopped_count=stopped_count,
    )


@router.get(
    "/website-plugins/{agent_id}/usage",
    response_model=WebsitePluginUsageResponse,
    summary="Inspect live visitor sessions and ongoing requests before disabling",
)
async def get_website_plugin_usage(
    agent_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Return pre-shutdown visitor usage separately from assigned agent users."""
    _, tenant_id = await _verify_tenant_admin_access(request, db)
    try:
        usage = await WebsitePluginServiceManager.get_plugin_usage_stats(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
        )
    except AgentNotFoundInTenantError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website plugin agent not found in your authorized tenant",
        )
    return WebsitePluginUsageResponse(
        success=True,
        usage=usage,
        default_unavailable_message=DEFAULT_UNAVAILABLE_MESSAGE,
    )


@router.post(
    "/website-plugins/{agent_id}/stop",
    response_model=WebsitePluginActionResponse,
    summary="Immediately stop serving a website plugin while letting in-flight turns finish safely",
)
async def stop_website_plugin_service(
    agent_id: UUID,
    request: Request,
    body: Optional[WebsitePluginServiceActionRequest] = Body(None),
    db: AsyncSession = Depends(get_db),
):
    """Persist STOPPED state under row-level lock and record audit entry."""
    user, tenant_id = await _verify_tenant_admin_access(request, db)
    try:
        result = await WebsitePluginServiceManager.stop_service(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            actor_user=user,
            reason=body.reason if body else None,
            expected_version=body.expected_version if body else None,
        )
    except AgentNotFoundInTenantError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website plugin agent not found in your authorized tenant",
        )
    except ServiceVersionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    changed = bool(result.pop("changed", False))
    previous_status = result.pop("previous_status", PLUGIN_STATUS_ACTIVE)
    return WebsitePluginActionResponse(
        success=True,
        changed=changed,
        previous_status=previous_status,
        plugin=result,
        message=(
            "Website plugin service stopped successfully."
            if changed
            else "Website plugin service is already stopped."
        ),
    )


@router.post(
    "/website-plugins/{agent_id}/start",
    response_model=WebsitePluginActionResponse,
    summary="Restart a stopped website plugin service",
)
async def start_website_plugin_service(
    agent_id: UUID,
    request: Request,
    body: Optional[WebsitePluginServiceActionRequest] = Body(None),
    db: AsyncSession = Depends(get_db),
):
    """Persist ACTIVE state under row-level lock and restore request serving."""
    user, tenant_id = await _verify_tenant_admin_access(request, db)
    try:
        result = await WebsitePluginServiceManager.start_service(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            actor_user=user,
            reason=body.reason if body else None,
            expected_version=body.expected_version if body else None,
        )
    except AgentNotFoundInTenantError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website plugin agent not found in your authorized tenant",
        )
    except ServiceVersionConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    changed = bool(result.pop("changed", False))
    previous_status = result.pop("previous_status", PLUGIN_STATUS_STOPPED)
    return WebsitePluginActionResponse(
        success=True,
        changed=changed,
        previous_status=previous_status,
        plugin=result,
        message=(
            "Website plugin service started successfully."
            if changed
            else "Website plugin service is already active."
        ),
    )


@router.get(
    "/website-plugins/{agent_id}/audit-logs",
    response_model=WebsitePluginAuditListResponse,
    summary="View administrator Start/Stop audit log history for a website plugin",
)
async def list_website_plugin_audit_logs(
    agent_id: UUID,
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """Return audit history strictly scoped to the admin's tenant."""
    _, tenant_id = await _verify_tenant_admin_access(request, db)
    try:
        logs = await WebsitePluginServiceManager.list_audit_logs(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            limit=limit,
        )
    except AgentNotFoundInTenantError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website plugin agent not found in your authorized tenant",
        )
    return WebsitePluginAuditListResponse(
        success=True,
        logs=logs,
        total=len(logs),
    )


@router.patch(
    "/website-plugins/{agent_id}/attachments",
    response_model=WebsitePluginAttachmentSettingResponse,
    summary="Enable or disable file attachments for an embedded agent (Admin only)",
)
async def update_website_plugin_file_attachments(
    agent_id: UUID,
    request: Request,
    body: WebsitePluginAttachmentSettingRequest,
    db: AsyncSession = Depends(get_db),
):
    """Persist per-agent embedded file attachment setting for authorized tenant admins."""
    user, tenant_id = await _verify_tenant_admin_access(request, db)
    try:
        result = await WebsitePluginServiceManager.update_file_attachments_setting(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            enabled=body.enable_file_attachments,
            actor_user=user,
        )
    except AgentNotFoundInTenantError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website plugin agent not found in your authorized tenant",
        )

    enabled_state = bool(result["enable_file_attachments"])
    return WebsitePluginAttachmentSettingResponse(
        success=True,
        agent_id=result["agent_id"],
        enable_file_attachments=enabled_state,
        message=(
            "File attachments enabled for embedded agent."
            if enabled_state
            else "File attachments disabled for embedded agent."
        ),
    )

