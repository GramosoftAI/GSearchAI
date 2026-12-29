"""Short-lived tenant- and user-scoped Redis store for visualization results (Phase 3B).

Reuses the existing Redis configuration (`settings.redis_url` / `redis.asyncio`)
with opaque result IDs, strict tenant+user ownership checks, TTL expiration,
and payload-size caps.
"""

import logging
import secrets
import time
from typing import Any, Optional, Tuple

from app.core.config import get_settings

from .models import (
    ChartConfiguration,
    ChartRecommendation,
    DatasetProfile,
    NormalizedResult,
    RetainedVisualizationRecord,
)

logger = logging.getLogger(__name__)


class VisualizationResultNotFoundError(Exception):
    """Raised when a retained visualization result is missing or expired."""


class VisualizationAccessDeniedError(Exception):
    """Raised when tenant, user, or knowledgebase ownership fails."""


class VisualizationStoreUnavailableError(Exception):
    """Raised when the backing Redis retention store is unavailable."""


class UnsupportedChartSwitchError(Exception):
    """Raised when requested chart type is unsupported for the retained dataset."""


class VisualizationResultStore:
    """Short-lived Redis store scoped strictly by (tenant_id, user_id, result_id)."""

    KEY_PREFIX = "viz_result"
    DEFAULT_TTL_SECONDS = 900
    DEFAULT_MAX_PAYLOAD_BYTES = 2_097_152

    def __init__(
        self,
        redis_client: Optional[Any] = None,
        ttl_seconds: Optional[int] = None,
        max_payload_bytes: Optional[int] = None,
    ):
        self._redis_client = redis_client
        self._redis_initialized = redis_client is not None
        settings = get_settings()
        self.ttl_seconds = (
            ttl_seconds
            if ttl_seconds is not None
            else int(getattr(settings, "db_kb_visualization_ttl_seconds", self.DEFAULT_TTL_SECONDS))
        )
        self.max_payload_bytes = (
            max_payload_bytes
            if max_payload_bytes is not None
            else int(
                getattr(
                    settings,
                    "db_kb_visualization_max_payload_bytes",
                    self.DEFAULT_MAX_PAYLOAD_BYTES,
                )
            )
        )

    @staticmethod
    def normalize_scope_id(value: Optional[str], fallback: str = "anonymous") -> str:
        cleaned = str(value).strip() if value is not None else ""
        return cleaned if cleaned else fallback

    @classmethod
    def _make_key(cls, tenant_id: str, user_id: str, result_id: str) -> str:
        return f"{cls.KEY_PREFIX}:{tenant_id}:{user_id}:{result_id}"

    async def _get_redis(self) -> Optional[Any]:
        if self._redis_client is not None:
            return self._redis_client
        if self._redis_initialized:
            return None

        try:
            import redis.asyncio as aioredis

            settings = get_settings()
            redis_url = getattr(settings, "redis_url", None)
            if redis_url:
                client = aioredis.from_url(
                    redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_timeout=1.5,
                    socket_connect_timeout=1.5,
                )
                await client.ping()
                self._redis_client = client
        except Exception as exc:
            logger.debug(f"[VisualizationResultStore] Redis unavailable: {type(exc).__name__}")
            self._redis_client = None
        finally:
            self._redis_initialized = True
        return self._redis_client

    async def save(
        self,
        *,
        tenant_id: Optional[str],
        user_id: Optional[str],
        kb_id: Optional[str],
        query_id: Optional[str],
        user_question: str,
        normalized_result: NormalizedResult,
        profile: DatasetProfile,
        recommendation: ChartRecommendation,
        configuration: ChartConfiguration,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Persist a visualization record in Redis.

        Returns `(result_id, optional_warning)`. Never raises so SQL/initial chart
        responses remain unaffected by retention failures.
        """
        norm_tenant = self.normalize_scope_id(tenant_id, fallback="")
        if not norm_tenant:
            return None, None
        norm_user = self.normalize_scope_id(user_id)
        result_id = secrets.token_urlsafe(24)

        record = RetainedVisualizationRecord(
            result_id=result_id,
            tenant_id=norm_tenant,
            user_id=norm_user,
            kb_id=str(kb_id) if kb_id is not None else None,
            query_id=query_id,
            user_question=user_question,
            normalized_result=normalized_result,
            profile=profile,
            recommendation=recommendation,
            configuration=configuration,
            created_at_epoch=time.time(),
        )

        try:
            serialized = record.model_dump_json()
        except Exception as exc:
            logger.warning(
                f"[VisualizationResultStore] Failed to serialize record: {type(exc).__name__}"
            )
            return None, "Chart switching unavailable because result serialization failed."

        payload_bytes = len(serialized.encode("utf-8"))
        if payload_bytes > self.max_payload_bytes:
            logger.info(
                f"[VisualizationResultStore] Skipped retention: payload {payload_bytes}B "
                f"exceeds limit {self.max_payload_bytes}B"
            )
            return (
                None,
                "Result exceeds retention payload limit; backend chart switching is unavailable for this query.",
            )

        client = await self._get_redis()
        if client is None:
            return None, None

        key = self._make_key(norm_tenant, norm_user, result_id)
        try:
            await client.set(key, serialized, ex=self.ttl_seconds)
            return result_id, None
        except Exception as exc:
            logger.warning(
                f"[VisualizationResultStore] Redis set failed (tenant={norm_tenant}): "
                f"{type(exc).__name__}"
            )
            return None, None

    async def load(
        self,
        *,
        result_id: str,
        tenant_id: Optional[str],
        user_id: Optional[str],
    ) -> RetainedVisualizationRecord:
        """Load and validate tenant+user ownership of a retained visualization record."""
        norm_tenant = self.normalize_scope_id(tenant_id, fallback="")
        if not norm_tenant:
            raise VisualizationAccessDeniedError("Missing tenant context.")
        norm_user = self.normalize_scope_id(user_id)

        client = await self._get_redis()
        if client is None:
            raise VisualizationStoreUnavailableError(
                "Visualization result store is currently unavailable."
            )

        key = self._make_key(norm_tenant, norm_user, result_id)
        try:
            raw = await client.get(key)
        except Exception as exc:
            logger.warning(
                f"[VisualizationResultStore] Redis get failed (tenant={norm_tenant}): "
                f"{type(exc).__name__}"
            )
            raise VisualizationStoreUnavailableError(
                "Visualization result store is currently unavailable."
            ) from exc

        if not raw:
            raise VisualizationResultNotFoundError(
                "Visualization result was not found or has expired."
            )

        try:
            record = RetainedVisualizationRecord.model_validate_json(raw)
        except Exception as exc:
            logger.warning(
                f"[VisualizationResultStore] Corrupted retained payload: {type(exc).__name__}"
            )
            raise VisualizationResultNotFoundError(
                "Visualization result is no longer valid; please re-run the query."
            ) from exc

        if record.tenant_id != norm_tenant or record.user_id != norm_user:
            raise VisualizationAccessDeniedError(
                "You do not have permission to access this visualization result."
            )

        return record
