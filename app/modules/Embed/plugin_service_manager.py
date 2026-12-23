"""Website Plugin Service Management & Usage Tracking

Manages the runtime availability (ACTIVE / STOPPED), pre-shutdown visitor
usage telemetry, concurrency-safe state transitions, and audit logging for
website-serving embed plugins associated with tenant agents.

Design guarantees:
  - Availability is stored in PostgreSQL (`website_plugin_services`) so state
    persists across restarts and stays consistent across multiple workers.
  - Row-level locking (`SELECT ... FOR UPDATE`) + version increments prevent
    race conditions during simultaneous start/stop requests.
  - Website plugin visitor usage (`website_plugin_sessions`) is tracked
    strictly separately from registered users assigned to an agent.
  - Stopping a plugin disables ONLY website-serving availability without
    deleting configs, agents, Knowledge Bases, or historical chat data.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import status
from fastapi.responses import JSONResponse
from sqlalchemy import and_, case, desc, func, not_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.database import get_db_with_tenant
from ..agents.models import Agent
from ..auth.models import User
from ..chats.models import ChatSession
from ..users.services import is_anonymous_or_widget_user
from .models import (
    WebsitePluginAuditLog,
    WebsitePluginService,
    WebsitePluginSession,
    WidgetEmbedConfig,
)

logger = logging.getLogger(__name__)

PLUGIN_STATUS_ACTIVE = "ACTIVE"
PLUGIN_STATUS_STOPPED = "STOPPED"
ACTIVE_SESSION_WINDOW_MINUTES = 5

DEFAULT_UNAVAILABLE_MESSAGE = (
    "The website application is temporarily unavailable. "
    "The administrator has currently disabled this service. "
    "Please try again later."
)


class PluginServiceError(Exception):
    """Base exception for website plugin service management."""


class AgentNotFoundInTenantError(PluginServiceError):
    """Raised when the target agent does not exist or belongs to another tenant."""


class ServiceVersionConflictError(PluginServiceError):
    """Raised when a start/stop request encounters a stale service version."""

    def __init__(self, current_version: int, current_status: str):
        self.current_version = current_version
        self.current_status = current_status
        super().__init__(
            f"Service state was modified concurrently (version={current_version}, status={current_status})."
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_uuid(value: Union[str, uuid.UUID]) -> uuid.UUID:
    """Convert string or UUID value to uuid.UUID, raising ValueError if invalid."""
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _is_postgres(db: Optional[AsyncSession]) -> bool:
    """Return True unless the bound SQLAlchemy engine uses SQLite (unit tests)."""
    if db is None:
        return True
    try:
        bind = db.get_bind()
        if bind is not None and getattr(bind.dialect, "name", "") == "sqlite":
            return False
    except Exception:
        pass
    return True


def _dialect_insert(db: Optional[AsyncSession], model: Any):
    """Build dialect-compatible upsert insert (PostgreSQL in prod, SQLite in unit tests)."""
    if not _is_postgres(db):
        return sqlite_insert(model)
    return pg_insert(model)


def build_unavailable_payload(message: str = DEFAULT_UNAVAILABLE_MESSAGE) -> Dict[str, Any]:
    """Return a consistent JSON payload for stopped website plugin responses."""
    resolved = (message or "").strip() or DEFAULT_UNAVAILABLE_MESSAGE
    return {
        "success": False,
        "data": None,
        "error": "WEBSITE_PLUGIN_STOPPED",
        "service_status": PLUGIN_STATUS_STOPPED,
        "message": resolved,
        "detail": resolved,
        "unavailable_message": resolved,
        "meta": {
            "code": "WEBSITE_PLUGIN_STOPPED",
            "service_status": PLUGIN_STATUS_STOPPED,
        },
    }


def build_unavailable_response(message: str = DEFAULT_UNAVAILABLE_MESSAGE) -> JSONResponse:
    """Build an uncacheable HTTP 503 response for a stopped website plugin."""
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=build_unavailable_payload(message),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


def build_ws_unavailable_event(message: str = DEFAULT_UNAVAILABLE_MESSAGE) -> Dict[str, Any]:
    """Build a structured WebSocket event when a website plugin is stopped."""
    resolved = (message or "").strip() or DEFAULT_UNAVAILABLE_MESSAGE
    return {
        "type": "service_unavailable",
        "error": "WEBSITE_PLUGIN_STOPPED",
        "service_status": PLUGIN_STATUS_STOPPED,
        "message": resolved,
        "detail": resolved,
        "unavailable_message": resolved,
    }


def resolve_plugin_display_name(
    agent: Optional[Agent],
    embed_config: Optional[WidgetEmbedConfig] = None,
    service: Optional[WebsitePluginService] = None,
) -> str:
    """Resolve a human-friendly website plugin name for the given agent."""
    if embed_config is not None:
        header = (embed_config.header_name or "").strip()
        label = (embed_config.agent_label or "").strip()
        if header and header not in ("Gsearch AI", "AI Assistant"):
            return header
        if label and label not in ("Agent", "AI Assistant"):
            return label
    if service is not None and (service.plugin_name or "").strip():
        return service.plugin_name.strip()
    if agent is not None and (agent.name or "").strip():
        return f"{agent.name.strip()} Website Plugin"
    return "Website Chat Plugin"


class WebsitePluginServiceManager:
    """Service layer for managing website plugin availability and usage telemetry."""

    @staticmethod
    def _active_session_filter(cutoff: datetime):
        return and_(
            WebsitePluginSession.status == "active",
            or_(
                WebsitePluginSession.active_requests > 0,
                WebsitePluginSession.last_seen_at >= cutoff,
            ),
        )

    @staticmethod
    async def _get_agent_in_tenant(
        db: AsyncSession, tenant_id: Union[str, uuid.UUID], agent_id: Union[str, uuid.UUID]
    ) -> Agent:
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        stmt = select(Agent).where(
            Agent.id == a_uuid,
            Agent.tenant_id == t_uuid,
            Agent.deleted_at.is_(None),
        )
        res = await db.execute(stmt)
        agent = res.scalar_one_or_none()
        if agent is None:
            raise AgentNotFoundInTenantError(
                f"Agent {a_uuid} not found in tenant {t_uuid}"
            )
        return agent

    @staticmethod
    async def get_plugin_status(
        db: AsyncSession, tenant_id: Union[str, uuid.UUID], agent_id: Union[str, uuid.UUID]
    ) -> Dict[str, Any]:
        """Read current persisted service status directly from PostgreSQL."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        stmt = select(WebsitePluginService).where(
            WebsitePluginService.tenant_id == t_uuid,
            WebsitePluginService.agent_id == a_uuid,
        )
        res = await db.execute(stmt)
        svc = res.scalar_one_or_none()
        current_status = svc.status if svc else PLUGIN_STATUS_ACTIVE
        is_active = current_status == PLUGIN_STATUS_ACTIVE
        custom_reason = (svc.status_reason or "").strip() if svc else ""
        effective_unavailable_message = custom_reason or DEFAULT_UNAVAILABLE_MESSAGE
        return {
            "agent_id": str(a_uuid),
            "tenant_id": str(t_uuid),
            "service_status": current_status,
            "is_active": is_active,
            "version": svc.version if svc else 1,
            "status_reason": svc.status_reason if svc else None,
            "status_changed_at": (
                svc.status_changed_at.isoformat() if (svc and svc.status_changed_at) else None
            ),
            "unavailable_message": None if is_active else effective_unavailable_message,
        }

    @classmethod
    async def check_plugin_active_fresh(
        cls,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Fetch latest status cleanly, opening a short-lived DB read when needed.

        Used inside long-lived WebSocket loops so a multi-worker admin stop
        takes effect before the next turn without reading stale snapshots.
        """
        if db is not None:
            return await cls.get_plugin_status(db, tenant_id, agent_id)
        async with get_db_with_tenant(str(tenant_id)) as fresh_db:
            return await cls.get_plugin_status(fresh_db, tenant_id, agent_id)

    @classmethod
    async def check_file_attachments_enabled_fresh(
        cls,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
    ) -> bool:
        """Read latest Agent.enable_file_attachments directly from DB without stale session caching."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        async with get_db_with_tenant(str(t_uuid)) as fresh_db:
            res = await fresh_db.execute(
                select(Agent.enable_file_attachments).where(
                    Agent.id == a_uuid,
                    Agent.tenant_id == t_uuid,
                    Agent.deleted_at.is_(None),
                )
            )
            val = res.scalar_one_or_none()
            return bool(val) if val is not None else False

    @staticmethod
    async def ensure_service_record(
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        plugin_name: Optional[str] = None,
        for_update: bool = False,
    ) -> WebsitePluginService:
        """Atomically create-if-missing and fetch the WebsitePluginService row."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        now = _utc_now()
        insert_stmt = (
            _dialect_insert(db, WebsitePluginService)
            .values(
                id=uuid.uuid4(),
                tenant_id=t_uuid,
                agent_id=a_uuid,
                plugin_name=plugin_name,
                status=PLUGIN_STATUS_ACTIVE,
                version=1,
                started_at=now,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "agent_id"]
            )
        )
        await db.execute(insert_stmt)

        select_stmt = select(WebsitePluginService).where(
            WebsitePluginService.tenant_id == t_uuid,
            WebsitePluginService.agent_id == a_uuid,
        )
        if for_update and _is_postgres(db):
            select_stmt = select_stmt.with_for_update()
        res = await db.execute(select_stmt)
        return res.scalar_one()

    @classmethod
    async def _count_agent_assigned_users_map(
        cls,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        agents: List[Agent],
    ) -> Dict[uuid.UUID, int]:
        """Count distinct registered non-widget users assigned to each agent.

        Explicitly excludes website widget sessions (`title == 'Website Chat'`,
        `metadata['channel'] == 'embed'`, or `chat_session_id` referenced in
        `website_plugin_sessions`) and widget/anonymous user accounts so website
        visitors are never conflated with assigned agent users.
        """
        if not agents:
            return {}

        agent_ids = [agent.id for agent in agents]

        # Collect chat_session_ids known to belong to website plugin telemetry
        wps_cs_stmt = select(WebsitePluginSession.chat_session_id).where(
            WebsitePluginSession.tenant_id == tenant_id,
            WebsitePluginSession.agent_id.in_(agent_ids),
            WebsitePluginSession.chat_session_id.isnot(None),
        )
        wps_cs_res = await db.execute(wps_cs_stmt)
        widget_chat_session_ids: Set[uuid.UUID] = {
            row[0] for row in wps_cs_res.all() if row[0] is not None
        }

        # Fetch non-widget ChatSessions for tenant's agents
        cs_stmt = select(
            ChatSession.id,
            ChatSession.agent_id,
            ChatSession.user_id,
            ChatSession.title,
        ).where(
            ChatSession.tenant_id == tenant_id,
            ChatSession.agent_id.in_(agent_ids),
        )
        cs_res = await db.execute(cs_stmt)

        candidate_user_ids_by_agent: Dict[uuid.UUID, Set[uuid.UUID]] = {
            agent.id: ({agent.user_id} if agent.user_id else set())
            for agent in agents
        }
        all_candidate_user_ids: Set[uuid.UUID] = {
            agent.user_id for agent in agents if agent.user_id is not None
        }

        for cs_id, cs_agent_id, cs_user_id, cs_title in cs_res.all():
            if not cs_agent_id or not cs_user_id:
                continue
            if cs_id in widget_chat_session_ids:
                continue
            if (cs_title or "").strip() == "Website Chat":
                continue
            candidate_user_ids_by_agent.setdefault(cs_agent_id, set()).add(cs_user_id)
            all_candidate_user_ids.add(cs_user_id)

        if not all_candidate_user_ids:
            return {aid: 0 for aid in agent_ids}

        users_stmt = select(User.id).where(
            User.tenant_id == tenant_id,
            User.id.in_(list(all_candidate_user_ids)),
            User.is_active.is_(True),
            not_(is_anonymous_or_widget_user()),
        )
        users_res = await db.execute(users_stmt)
        valid_user_ids: Set[uuid.UUID] = {row[0] for row in users_res.all()}

        return {
            aid: len(candidate_user_ids_by_agent.get(aid, set()) & valid_user_ids)
            for aid in agent_ids
        }

    @classmethod
    async def _fetch_embed_config_labels_map(
        cls,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        agent_ids: List[uuid.UUID],
    ) -> Dict[uuid.UUID, Any]:
        """Fetch lightweight label columns from widget_embed_configs for the given agents."""
        if not agent_ids:
            return {}
        cfg_res = await db.execute(
            select(
                WidgetEmbedConfig.agent_id,
                WidgetEmbedConfig.header_name,
                WidgetEmbedConfig.agent_label,
            ).where(
                WidgetEmbedConfig.tenant_id == tenant_id,
                WidgetEmbedConfig.agent_id.in_(agent_ids),
            )
        )
        return {row.agent_id: row for row in cfg_res.all()}

    @classmethod
    async def get_plugin_usage_stats(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
    ) -> Dict[str, Any]:
        """Return pre-shutdown usage statistics for a single website plugin."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        agent = await cls._get_agent_in_tenant(db, t_uuid, a_uuid)

        cfg_map = await cls._fetch_embed_config_labels_map(db, t_uuid, [a_uuid])
        embed_config = cfg_map.get(a_uuid)

        svc_res = await db.execute(
            select(WebsitePluginService).where(
                WebsitePluginService.tenant_id == t_uuid,
                WebsitePluginService.agent_id == a_uuid,
            )
        )
        svc = svc_res.scalar_one_or_none()

        cutoff = _utc_now() - timedelta(minutes=ACTIVE_SESSION_WINDOW_MINUTES)
        active_cond = cls._active_session_filter(cutoff)

        agg_stmt = select(
            func.count(func.distinct(WebsitePluginSession.visitor_id)).label("total_plugin_users"),
            func.count(
                func.distinct(case((active_cond, WebsitePluginSession.visitor_id), else_=None))
            ).label("active_plugin_users"),
            func.count(case((active_cond, WebsitePluginSession.id), else_=None)).label(
                "active_sessions"
            ),
            func.coalesce(
                func.sum(
                    case(
                        (WebsitePluginSession.active_requests > 0, WebsitePluginSession.active_requests),
                        else_=0,
                    )
                ),
                0,
            ).label("ongoing_requests"),
            func.coalesce(func.sum(WebsitePluginSession.total_requests), 0).label("total_requests"),
            func.count(WebsitePluginSession.id).label("total_sessions"),
            func.max(WebsitePluginSession.last_seen_at).label("last_activity_at"),
        ).where(
            WebsitePluginSession.tenant_id == t_uuid,
            WebsitePluginSession.agent_id == a_uuid,
        )
        agg_row = (await db.execute(agg_stmt)).one()

        assigned_map = await cls._count_agent_assigned_users_map(db, t_uuid, [agent])
        ongoing = int(agg_row.ongoing_requests or 0)
        current_status = svc.status if svc else PLUGIN_STATUS_ACTIVE

        return {
            "agent_id": str(agent.id),
            "agent_name": agent.name,
            "plugin_name": resolve_plugin_display_name(agent, embed_config, svc),
            "service_status": current_status,
            "version": svc.version if svc else 1,
            "has_custom_config": embed_config is not None,
            "enable_file_attachments": bool(getattr(agent, "enable_file_attachments", False)),
            "is_registered": svc is not None,
            "embed_source": svc.embed_source if svc else None,
            "registered_website_url": svc.registered_website_url if svc else None,
            "total_plugin_users": int(agg_row.total_plugin_users or 0),
            "active_plugin_users": int(agg_row.active_plugin_users or 0),
            "active_sessions": int(agg_row.active_sessions or 0),
            "ongoing_requests": ongoing,
            "has_ongoing_requests": ongoing > 0,
            "total_requests": int(agg_row.total_requests or 0),
            "total_sessions": int(agg_row.total_sessions or 0),
            "agent_assigned_users_count": assigned_map.get(agent.id, 0),
            "last_activity_at": (
                agg_row.last_activity_at.isoformat() if agg_row.last_activity_at else None
            ),
            "status_changed_at": (
                svc.status_changed_at.isoformat() if (svc and svc.status_changed_at) else None
            ),
            "status_reason": svc.status_reason if svc else None,
        }

    @staticmethod
    async def _get_embedded_agent_ids(
        db: AsyncSession, tenant_id: uuid.UUID
    ) -> Set[uuid.UUID]:
        """Return agent IDs confirmed on Integrations or detected via website embed traffic."""
        embedded_ids: Set[uuid.UUID] = set()

        svc_ids_res = await db.execute(
            select(WebsitePluginService.agent_id).where(
                WebsitePluginService.tenant_id == tenant_id
            )
        )
        embedded_ids.update(row[0] for row in svc_ids_res.all() if row[0] is not None)

        sess_ids_res = await db.execute(
            select(func.distinct(WebsitePluginSession.agent_id)).where(
                WebsitePluginSession.tenant_id == tenant_id
            )
        )
        embedded_ids.update(row[0] for row in sess_ids_res.all() if row[0] is not None)

        chat_ids_res = await db.execute(
            select(func.distinct(ChatSession.agent_id)).where(
                ChatSession.tenant_id == tenant_id,
                ChatSession.title == "Website Chat",
            )
        )
        embedded_ids.update(row[0] for row in chat_ids_res.all() if row[0] is not None)
        return embedded_ids

    @classmethod
    async def is_agent_registered_for_embed(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
    ) -> bool:
        """Return True if this specific agent is registered or active as a website embed."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        embedded_ids = await cls._get_embedded_agent_ids(db, t_uuid)
        return a_uuid in embedded_ids

    @classmethod
    async def register_embedded_plugin(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        embed_source: str = "integrations_copy",
        website_url: Optional[str] = None,
        plugin_name: Optional[str] = None,
        actor_user_id: Optional[Union[str, uuid.UUID]] = None,
    ) -> Dict[str, Any]:
        """Register an agent as an embedded Website Plugin without altering ACTIVE/STOPPED state."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        agent = await cls._get_agent_in_tenant(db, t_uuid, a_uuid)

        cfg_map = await cls._fetch_embed_config_labels_map(db, t_uuid, [a_uuid])
        embed_config = cfg_map.get(a_uuid)
        resolved_name = (plugin_name or "").strip() or resolve_plugin_display_name(agent, embed_config)

        service = await cls.ensure_service_record(
            db, t_uuid, a_uuid, plugin_name=resolved_name, for_update=True
        )
        if not service.embed_source:
            service.embed_source = embed_source[:64]
        elif embed_source == "live_embed" and service.embed_source == "integrations_copy":
            service.embed_source = "confirmed_and_live"

        clean_url = (website_url or "").strip()[:500] or None
        if clean_url and not service.registered_website_url:
            service.registered_website_url = clean_url
        if not service.plugin_name:
            service.plugin_name = resolved_name
        if actor_user_id and not service.status_changed_by:
            service.status_changed_by = normalize_uuid(actor_user_id)

        await db.commit()
        await db.refresh(service)

        return {
            "agent_id": str(agent.id),
            "agent_name": agent.name,
            "plugin_name": resolve_plugin_display_name(agent, embed_config, service),
            "service_status": service.status,
            "is_registered": True,
            "embed_source": service.embed_source,
            "registered_website_url": service.registered_website_url,
            "version": service.version,
        }

    @classmethod
    async def update_file_attachments_setting(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        enabled: bool,
        actor_user: User,
    ) -> Dict[str, Any]:
        """Atomically persist Admin-controlled enable_file_attachments setting for an agent."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        agent = await cls._get_agent_in_tenant(db, t_uuid, a_uuid)

        agent.enable_file_attachments = bool(enabled)
        await db.commit()
        await db.refresh(agent)

        logger.info(
            "Admin %s set enable_file_attachments=%s on agent=%s tenant=%s",
            getattr(actor_user, "id", "unknown"),
            agent.enable_file_attachments,
            a_uuid,
            t_uuid,
        )
        return {
            "agent_id": str(agent.id),
            "enable_file_attachments": bool(agent.enable_file_attachments),
        }

    @classmethod
    async def auto_register_from_embed_traffic(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        origin: Optional[str] = None,
    ) -> None:
        """Ensure an agent receiving public /embed traffic is listed as a Website Plugin."""
        try:
            t_uuid = normalize_uuid(tenant_id)
            a_uuid = normalize_uuid(agent_id)
            clean_origin = (origin or "").strip()[:500] or None
            if clean_origin == "*":
                clean_origin = None
            now = _utc_now()
            stmt = (
                _dialect_insert(db, WebsitePluginService)
                .values(
                    id=uuid.uuid4(),
                    tenant_id=t_uuid,
                    agent_id=a_uuid,
                    status=PLUGIN_STATUS_ACTIVE,
                    version=1,
                    embed_source="live_embed",
                    registered_website_url=clean_origin,
                    started_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "agent_id"])
            )
            await db.execute(stmt)
            await db.commit()
        except Exception as exc:
            logger.debug(f"Auto-register from embed traffic skipped: {exc}")

    @classmethod
    async def list_tenant_website_plugins(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        search: Optional[str] = None,
        status_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List ONLY embedded/confirmed website plugins and separated usage metrics for one tenant."""
        t_uuid = normalize_uuid(tenant_id)
        embedded_ids = await cls._get_embedded_agent_ids(db, t_uuid)
        if not embedded_ids:
            return []

        agents_res = await db.execute(
            select(Agent)
            .where(
                Agent.tenant_id == t_uuid,
                Agent.deleted_at.is_(None),
                Agent.id.in_(list(embedded_ids)),
            )
            .order_by(Agent.name.asc())
        )
        agents = list(agents_res.scalars().all())
        if not agents:
            return []

        agent_ids = [a.id for a in agents]

        cfg_by_agent = await cls._fetch_embed_config_labels_map(db, t_uuid, agent_ids)

        svc_res = await db.execute(
            select(WebsitePluginService).where(
                WebsitePluginService.tenant_id == t_uuid,
                WebsitePluginService.agent_id.in_(agent_ids),
            )
        )
        svc_by_agent = {s.agent_id: s for s in svc_res.scalars().all()}

        cutoff = _utc_now() - timedelta(minutes=ACTIVE_SESSION_WINDOW_MINUTES)
        active_cond = cls._active_session_filter(cutoff)

        agg_stmt = (
            select(
                WebsitePluginSession.agent_id,
                func.count(func.distinct(WebsitePluginSession.visitor_id)).label(
                    "total_plugin_users"
                ),
                func.count(
                    func.distinct(case((active_cond, WebsitePluginSession.visitor_id), else_=None))
                ).label("active_plugin_users"),
                func.count(case((active_cond, WebsitePluginSession.id), else_=None)).label(
                    "active_sessions"
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                WebsitePluginSession.active_requests > 0,
                                WebsitePluginSession.active_requests,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("ongoing_requests"),
                func.coalesce(func.sum(WebsitePluginSession.total_requests), 0).label(
                    "total_requests"
                ),
                func.count(WebsitePluginSession.id).label("total_sessions"),
                func.max(WebsitePluginSession.last_seen_at).label("last_activity_at"),
            )
            .where(
                WebsitePluginSession.tenant_id == t_uuid,
                WebsitePluginSession.agent_id.in_(agent_ids),
            )
            .group_by(WebsitePluginSession.agent_id)
        )
        agg_res = await db.execute(agg_stmt)
        agg_by_agent = {row.agent_id: row for row in agg_res.all()}

        assigned_map = await cls._count_agent_assigned_users_map(db, t_uuid, agents)

        search_term = (search or "").strip().lower()
        normalized_status = (status_filter or "").strip().upper()

        items: List[Dict[str, Any]] = []
        for agent in agents:
            cfg = cfg_by_agent.get(agent.id)
            svc = svc_by_agent.get(agent.id)
            agg = agg_by_agent.get(agent.id)

            plugin_name = resolve_plugin_display_name(agent, cfg, svc)
            current_status = svc.status if svc else PLUGIN_STATUS_ACTIVE
            ongoing = int(agg.ongoing_requests or 0) if agg else 0
            total_users = int(agg.total_plugin_users or 0) if agg else 0
            active_users = int(agg.active_plugin_users or 0) if agg else 0
            active_sessions = int(agg.active_sessions or 0) if agg else 0
            total_requests = int(agg.total_requests or 0) if agg else 0
            total_sessions = int(agg.total_sessions or 0) if agg else 0

            if normalized_status in (PLUGIN_STATUS_ACTIVE, PLUGIN_STATUS_STOPPED):
                if current_status != normalized_status:
                    continue

            effective_website_url = (
                (svc.registered_website_url if svc else None) or agent.website_url
            )

            if search_term:
                haystack = " ".join(
                    [
                        plugin_name or "",
                        agent.name or "",
                        effective_website_url or "",
                    ]
                ).lower()
                if search_term not in haystack:
                    continue

            items.append(
                {
                    "agent_id": str(agent.id),
                    "agent_name": agent.name,
                    "agent_is_active": bool(agent.is_active),
                    "website_url": effective_website_url,
                    "plugin_name": plugin_name,
                    "has_custom_config": cfg is not None,
                    "enable_file_attachments": bool(getattr(agent, "enable_file_attachments", False)),
                    "is_registered": svc is not None,
                    "embed_source": svc.embed_source if svc else "live_embed",
                    "registered_website_url": svc.registered_website_url if svc else None,
                    "service_status": current_status,
                    "version": svc.version if svc else 1,
                    "status_reason": svc.status_reason if svc else None,
                    "status_changed_at": (
                        svc.status_changed_at.isoformat()
                        if (svc and svc.status_changed_at)
                        else None
                    ),
                    "stopped_at": svc.stopped_at.isoformat() if (svc and svc.stopped_at) else None,
                    "started_at": svc.started_at.isoformat() if (svc and svc.started_at) else None,
                    "total_plugin_users": total_users,
                    "active_plugin_users": active_users,
                    "active_sessions": active_sessions,
                    "ongoing_requests": ongoing,
                    "has_ongoing_requests": ongoing > 0,
                    "total_requests": total_requests,
                    "total_sessions": total_sessions,
                    "agent_assigned_users_count": assigned_map.get(agent.id, 0),
                    "last_activity_at": (
                        agg.last_activity_at.isoformat()
                        if (agg and agg.last_activity_at)
                        else None
                    ),
                }
            )

        items.sort(
            key=lambda x: (
                -x["active_sessions"],
                -x["ongoing_requests"],
                -x["total_plugin_users"],
                (x["agent_name"] or "").lower(),
            )
        )
        return items

    @classmethod
    async def transition_service_status(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        target_status: str,
        actor_user: User,
        reason: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically transition plugin status under PostgreSQL row lock & record audit."""
        if target_status not in (PLUGIN_STATUS_ACTIVE, PLUGIN_STATUS_STOPPED):
            raise ValueError(f"Unsupported target status: {target_status}")

        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        agent = await cls._get_agent_in_tenant(db, t_uuid, a_uuid)

        cfg_map = await cls._fetch_embed_config_labels_map(db, t_uuid, [a_uuid])
        embed_config = cfg_map.get(a_uuid)
        resolved_name = resolve_plugin_display_name(agent, embed_config)

        # Acquire row lock via SELECT ... FOR UPDATE to serialize concurrent calls
        service = await cls.ensure_service_record(
            db, t_uuid, a_uuid, plugin_name=resolved_name, for_update=True
        )

        if expected_version is not None and service.version != expected_version:
            raise ServiceVersionConflictError(
                current_version=service.version,
                current_status=service.status,
            )

        usage_snapshot = await cls.get_plugin_usage_stats(db, t_uuid, a_uuid)
        previous_status = service.status
        clean_reason = (reason or "").strip() or None
        now = _utc_now()
        changed = previous_status != target_status

        if changed:
            service.plugin_name = resolved_name
            service.status = target_status
            service.version = (service.version or 1) + 1
            service.status_reason = clean_reason
            service.status_changed_by = actor_user.id
            service.status_changed_at = now
            if target_status == PLUGIN_STATUS_STOPPED:
                service.stopped_at = now
            else:
                service.started_at = now

            audit_action = (
                "STOP_SERVICE" if target_status == PLUGIN_STATUS_STOPPED else "START_SERVICE"
            )
            audit_entry = WebsitePluginAuditLog(
                id=uuid.uuid4(),
                tenant_id=t_uuid,
                service_id=service.id,
                agent_id=a_uuid,
                action=audit_action,
                previous_status=previous_status,
                new_status=target_status,
                actor_user_id=actor_user.id,
                actor_email=getattr(actor_user, "email", None),
                reason=clean_reason,
                usage_snapshot={
                    "total_plugin_users": usage_snapshot["total_plugin_users"],
                    "active_plugin_users": usage_snapshot["active_plugin_users"],
                    "active_sessions": usage_snapshot["active_sessions"],
                    "ongoing_requests": usage_snapshot["ongoing_requests"],
                    "agent_assigned_users_count": usage_snapshot["agent_assigned_users_count"],
                },
                version_after=service.version,
                occurred_at=now,
            )
            db.add(audit_entry)
            await db.commit()
            await db.refresh(service)

            logger.info(
                "Website plugin %s for agent=%s tenant=%s by admin=%s (%s -> %s, active_sessions=%s, ongoing_requests=%s)",
                audit_action,
                a_uuid,
                t_uuid,
                actor_user.id,
                previous_status,
                target_status,
                usage_snapshot["active_sessions"],
                usage_snapshot["ongoing_requests"],
            )
        else:
            await db.commit()

        usage_snapshot["service_status"] = service.status
        usage_snapshot["version"] = service.version
        usage_snapshot["status_changed_at"] = (
            service.status_changed_at.isoformat() if service.status_changed_at else None
        )
        usage_snapshot["status_reason"] = service.status_reason
        usage_snapshot["changed"] = changed
        usage_snapshot["previous_status"] = previous_status
        return usage_snapshot

    @classmethod
    async def stop_service(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        actor_user: User,
        reason: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Stop a website plugin service immediately under row-level lock."""
        return await cls.transition_service_status(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            target_status=PLUGIN_STATUS_STOPPED,
            actor_user=actor_user,
            reason=reason,
            expected_version=expected_version,
        )

    @classmethod
    async def start_service(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        actor_user: User,
        reason: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Restart a stopped website plugin service under row-level lock."""
        return await cls.transition_service_status(
            db=db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            target_status=PLUGIN_STATUS_ACTIVE,
            actor_user=actor_user,
            reason=reason,
            expected_version=expected_version,
        )

    @classmethod
    async def list_audit_logs(
        cls,
        db: AsyncSession,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Optional[Union[str, uuid.UUID]] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Fetch audit log entries strictly scoped to tenant_id (and optional agent_id)."""
        t_uuid = normalize_uuid(tenant_id)
        stmt = select(WebsitePluginAuditLog).where(WebsitePluginAuditLog.tenant_id == t_uuid)
        if agent_id is not None:
            a_uuid = normalize_uuid(agent_id)
            await cls._get_agent_in_tenant(db, t_uuid, a_uuid)
            stmt = stmt.where(WebsitePluginAuditLog.agent_id == a_uuid)
        stmt = stmt.order_by(desc(WebsitePluginAuditLog.occurred_at)).limit(limit)
        res = await db.execute(stmt)
        logs = res.scalars().all()
        return [
            {
                "id": str(log.id),
                "agent_id": str(log.agent_id),
                "action": log.action,
                "previous_status": log.previous_status,
                "new_status": log.new_status,
                "actor_user_id": str(log.actor_user_id),
                "actor_email": log.actor_email,
                "reason": log.reason,
                "usage_snapshot": log.usage_snapshot or {},
                "version_after": log.version_after,
                "occurred_at": log.occurred_at.isoformat() if log.occurred_at else None,
            }
            for log in logs
        ]

    # -----------------------------------------------------------------------
    # LIVE VISITOR SESSION & IN-FLIGHT REQUEST TRACKING
    # -----------------------------------------------------------------------

    @staticmethod
    async def _run_telemetry_write(
        tenant_id: Union[str, uuid.UUID],
        stmt_or_builder,
        db: Optional[AsyncSession] = None,
    ) -> None:
        """Execute a session telemetry write in a dedicated transaction when db is omitted."""
        try:
            if db is not None:
                stmt = stmt_or_builder(db) if callable(stmt_or_builder) else stmt_or_builder
                await db.execute(stmt)
                await db.flush()
                return
            async with get_db_with_tenant(str(tenant_id)) as telemetry_db:
                stmt = stmt_or_builder(telemetry_db) if callable(stmt_or_builder) else stmt_or_builder
                await telemetry_db.execute(stmt)
                await telemetry_db.commit()
        except Exception as exc:
            logger.warning(f"Website plugin telemetry write warning: {exc}")

    @classmethod
    async def track_session_activity(
        cls,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        visitor_id: str,
        session_key: str,
        transport: str = "websocket",
        chat_session_id: Optional[Union[str, uuid.UUID]] = None,
        user_agent: Optional[str] = None,
        client_ip: Optional[str] = None,
        origin: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> None:
        """Register or refresh an active website plugin visitor session."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        cs_uuid = normalize_uuid(chat_session_id) if chat_session_id else None
        now = _utc_now()
        clean_visitor = str(visitor_id)[:128]
        clean_key = str(session_key)[:128]

        set_cols: Dict[str, Any] = {
            "visitor_id": clean_visitor,
            "transport": transport[:20],
            "status": "active",
            "last_seen_at": now,
            "disconnected_at": None,
            "updated_at": now,
        }
        if cs_uuid is not None:
            set_cols["chat_session_id"] = cs_uuid
        if user_agent:
            set_cols["user_agent"] = user_agent[:500]
        if client_ip:
            set_cols["client_ip"] = client_ip[:64]
        if origin:
            set_cols["origin"] = origin[:500]

        def _build_stmt(target_db: AsyncSession):
            return _dialect_insert(target_db, WebsitePluginSession).values(
                id=uuid.uuid4(),
                tenant_id=t_uuid,
                agent_id=a_uuid,
                visitor_id=clean_visitor,
                session_key=clean_key,
                chat_session_id=cs_uuid,
                transport=transport[:20],
                status="active",
                active_requests=0,
                total_requests=0,
                user_agent=user_agent[:500] if user_agent else None,
                client_ip=client_ip[:64] if client_ip else None,
                origin=origin[:500] if origin else None,
                last_seen_at=now,
                disconnected_at=None,
                created_at=now,
                updated_at=now,
            ).on_conflict_do_update(
                index_elements=["tenant_id", "agent_id", "session_key"],
                set_=set_cols,
            )

        await cls._run_telemetry_write(t_uuid, _build_stmt, db=db)

    @classmethod
    async def begin_request(
        cls,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        visitor_id: str,
        session_key: str,
        transport: str = "http",
        chat_session_id: Optional[Union[str, uuid.UUID]] = None,
        db: Optional[AsyncSession] = None,
    ) -> None:
        """Increment in-flight active_requests and total_requests for a session."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        cs_uuid = normalize_uuid(chat_session_id) if chat_session_id else None
        now = _utc_now()
        clean_visitor = str(visitor_id)[:128]
        clean_key = str(session_key)[:128]

        set_cols: Dict[str, Any] = {
            "status": "active",
            "active_requests": WebsitePluginSession.active_requests + 1,
            "total_requests": WebsitePluginSession.total_requests + 1,
            "last_seen_at": now,
            "disconnected_at": None,
            "updated_at": now,
        }
        if cs_uuid is not None:
            set_cols["chat_session_id"] = cs_uuid

        def _build_stmt(target_db: AsyncSession):
            return _dialect_insert(target_db, WebsitePluginSession).values(
                id=uuid.uuid4(),
                tenant_id=t_uuid,
                agent_id=a_uuid,
                visitor_id=clean_visitor,
                session_key=clean_key,
                chat_session_id=cs_uuid,
                transport=transport[:20],
                status="active",
                active_requests=1,
                total_requests=1,
                last_seen_at=now,
                disconnected_at=None,
                created_at=now,
                updated_at=now,
            ).on_conflict_do_update(
                index_elements=["tenant_id", "agent_id", "session_key"],
                set_=set_cols,
            )

        await cls._run_telemetry_write(t_uuid, _build_stmt, db=db)

    @classmethod
    async def end_request(
        cls,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        session_key: str,
        chat_session_id: Optional[Union[str, uuid.UUID]] = None,
        db: Optional[AsyncSession] = None,
    ) -> None:
        """Safely decrement in-flight active_requests after a turn completes."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        cs_uuid = normalize_uuid(chat_session_id) if chat_session_id else None
        now = _utc_now()
        values: Dict[str, Any] = {
            "active_requests": case(
                (WebsitePluginSession.active_requests > 0, WebsitePluginSession.active_requests - 1),
                else_=0,
            ),
            "last_seen_at": now,
            "updated_at": now,
        }
        if cs_uuid is not None:
            values["chat_session_id"] = cs_uuid

        stmt = (
            update(WebsitePluginSession)
            .where(
                WebsitePluginSession.tenant_id == t_uuid,
                WebsitePluginSession.agent_id == a_uuid,
                WebsitePluginSession.session_key == str(session_key)[:128],
            )
            .values(**values)
        )
        await cls._run_telemetry_write(t_uuid, stmt, db=db)

    @classmethod
    async def close_session(
        cls,
        tenant_id: Union[str, uuid.UUID],
        agent_id: Union[str, uuid.UUID],
        session_key: str,
        db: Optional[AsyncSession] = None,
    ) -> None:
        """Mark a WebSocket session closed cleanly on disconnect."""
        t_uuid = normalize_uuid(tenant_id)
        a_uuid = normalize_uuid(agent_id)
        now = _utc_now()
        stmt = (
            update(WebsitePluginSession)
            .where(
                WebsitePluginSession.tenant_id == t_uuid,
                WebsitePluginSession.agent_id == a_uuid,
                WebsitePluginSession.session_key == str(session_key)[:128],
            )
            .values(
                status="closed",
                active_requests=0,
                disconnected_at=now,
                last_seen_at=now,
                updated_at=now,
            )
        )
        await cls._run_telemetry_write(t_uuid, stmt, db=db)
