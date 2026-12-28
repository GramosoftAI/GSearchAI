import logging
from typing import Optional, Union
from uuid import UUID

from app.core.database import AsyncSessionLocal
from app.modules.analytics.models import AppErrorLog
from app.modules.chats.repository import safe_uuid

logger = logging.getLogger("app.core.error_logger")

async def log_error_to_db(
    module: str,
    message: str,
    error_type: str,
    stack_trace: Optional[str] = None,
    tenant_id: Optional[Union[str, UUID]] = None,
    user_id: Optional[Union[str, UUID]] = None,
    endpoint: Optional[str] = None,
    request_metadata: Optional[dict] = None,
) -> None:
    """
    Log an application or pipeline error to the app_error_logs database table asynchronously.
    Does not raise exceptions if the database write fails to prevent secondary crashes.
    """
    try:
        from app.modules.privacy_gateway.observability import (
            sanitize_telemetry_payload,
            sanitize_telemetry_text,
        )

        safe_message = sanitize_telemetry_text(message, scrub_secrets=True, scrub_pii=True)
        safe_trace = sanitize_telemetry_text(stack_trace, scrub_secrets=True, scrub_pii=True) if stack_trace else None
        safe_meta = sanitize_telemetry_payload(request_metadata) if request_metadata is not None else None
        async with AsyncSessionLocal() as db:
            error_log = AppErrorLog(
                tenant_id=safe_uuid(tenant_id) if tenant_id else None,
                user_id=safe_uuid(user_id) if user_id else None,
                module=module,
                endpoint=endpoint,
                error_type=error_type,
                message=safe_message,
                stack_trace=safe_trace,
                request_metadata=safe_meta,
            )
            db.add(error_log)
            await db.commit()
    except Exception as db_err:
        logger.error(
            "Failed to write error log to database (%s) for %s [%s]",
            type(db_err).__name__,
            module,
            error_type,
        )
