"""Admin Module Pydantic Schemas"""

from pydantic import BaseModel, Field
from typing import Dict, List, Optional, Any
from datetime import datetime


class ServiceHealthItem(BaseModel):
    name: str
    status: str  # "healthy", "operational", "degraded", "standby", "offline"
    latency_ms: Optional[float] = None
    message: Optional[str] = None


class SystemHealthDetails(BaseModel):
    score: float = Field(..., description="System health score percentage (e.g. 99.4)")
    status: str = Field(..., description="Overall status: healthy, optimal, or degraded")
    uptime_seconds: int = Field(default=86400)
    last_checked: str
    services: Dict[str, ServiceHealthItem]


class OverviewMetrics(BaseModel):
    total_users: int = Field(..., description="Total valid registered users in tenant")
    total_agents: int = Field(default=0, description="Total active AI agents")
    total_tenants: int = Field(default=0, description="Total active organizations/tenants")
    files_processed: int = Field(default=0, description="Total files and documents processed")
    active_endpoints: int = Field(..., description="Total active API & service endpoints")
    system_health: float = Field(..., description="System health score in percentage")
    total_knowledgebases: int = Field(..., description="Total document & database knowledgebases")


class OverviewBreakdown(BaseModel):
    document_knowledgebases: int = 0
    database_knowledgebases: int = 0
    active_agents: int = 0
    total_tenants: int = 0
    files_processed: int = 0
    total_conversations: int = 0
    total_chunks: int = 0
    total_users_active: int = 0
    api_routes_count: int = 0
    agent_endpoints_count: int = 0
    system_health_details: SystemHealthDetails


class EndpointItem(BaseModel):
    path: str
    method: str
    name: str
    tag: str
    status: str = "active"


class AnnouncementCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    message: str = Field(..., min_length=1)
    priority: str = Field(default="info", description="info, warning, critical, success")
    is_active: bool = True


class AnnouncementUpdate(BaseModel):
    title: Optional[str] = None
    message: Optional[str] = None
    priority: Optional[str] = None
    is_active: Optional[bool] = None


class AnnouncementResponse(BaseModel):
    id: str
    title: str
    message: str
    priority: str
    is_active: bool
    created_at: str
    updated_at: str


class AdminOverviewResponse(BaseModel):
    success: bool = True
    metrics: OverviewMetrics
    breakdown: OverviewBreakdown
    announcements: List[AnnouncementResponse] = []
    last_updated: str


class DisposableEmailCleanupResponse(BaseModel):
    success: bool = True
    dry_run: bool = False
    disposable_users_count: int = 0
    duplicate_users_count: int = 0
    removed_users_count: int = 0
    removed_otps_count: int = 0
    removed_tenants_count: int = 0
    disposable_emails: List[str] = []
    duplicate_emails: List[str] = []


class WebsitePluginServiceActionRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=500, description="Optional administrator reason")
    expected_version: Optional[int] = Field(None, ge=1, description="Optional optimistic lock version")


class WebsitePluginUsageStats(BaseModel):
    agent_id: str
    agent_name: str
    plugin_name: str
    service_status: str
    version: int
    has_custom_config: bool
    enable_file_attachments: bool = False
    is_registered: bool = True
    embed_source: Optional[str] = None
    registered_website_url: Optional[str] = None
    total_plugin_users: int
    active_plugin_users: int
    active_sessions: int
    ongoing_requests: int
    has_ongoing_requests: bool
    total_requests: int
    total_sessions: int
    agent_assigned_users_count: int
    last_activity_at: Optional[str] = None
    status_changed_at: Optional[str] = None
    status_reason: Optional[str] = None


class WebsitePluginSummaryItem(WebsitePluginUsageStats):
    agent_is_active: bool = True
    website_url: Optional[str] = None
    stopped_at: Optional[str] = None
    started_at: Optional[str] = None


class WebsitePluginListResponse(BaseModel):
    success: bool = True
    plugins: List[WebsitePluginSummaryItem]
    total: int
    active_count: int
    stopped_count: int


class WebsitePluginUsageResponse(BaseModel):
    success: bool = True
    usage: WebsitePluginUsageStats
    default_unavailable_message: str


class WebsitePluginActionResponse(BaseModel):
    success: bool = True
    changed: bool
    previous_status: str
    plugin: WebsitePluginUsageStats
    message: str


class WebsitePluginAuditLogItem(BaseModel):
    id: str
    agent_id: str
    action: str
    previous_status: str
    new_status: str
    actor_user_id: str
    actor_email: Optional[str] = None
    reason: Optional[str] = None
    usage_snapshot: Dict[str, Any] = {}
    version_after: int
    occurred_at: Optional[str] = None


class WebsitePluginAuditListResponse(BaseModel):
    success: bool = True
    logs: List[WebsitePluginAuditLogItem]
    total: int


class WebsitePluginAttachmentSettingRequest(BaseModel):
    enable_file_attachments: bool = Field(
        ...,
        description="Whether file attachments are enabled for this embedded agent",
    )


class WebsitePluginAttachmentSettingResponse(BaseModel):
    success: bool = True
    agent_id: str
    enable_file_attachments: bool
    message: str

