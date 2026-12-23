"""Concurrency-safe, agent-scoped ephemeral context manager with multi-worker & restart support."""

import asyncio
from contextlib import asynccontextmanager
import logging
import pickle
import time
from typing import AsyncIterator, Dict, List, Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..exceptions import DocumentNotFoundError, DocumentNotReadyError, InstantPDFError, LimitExceededError
from ..schemas import DocumentStatus
from .lifecycle import EphemeralDocumentContext
from .session_registry import SessionRegistry
from .temp_store import AgentTempStore

logger = logging.getLogger(__name__)


_FORBIDDEN_EPHEMERAL_IDENTITIES = frozenset(
    {
        "default",
        "ephemeral",
        "unknown",
        "anonymous",
        "system",
        "none",
        "null",
        "n/a",
        "00000000-0000-0000-0000-000000000000",
    }
)


def _require_non_sentinel_id(value: Optional[str], field_name: str) -> str:
    if not isinstance(value, str):
        raise InstantPDFError(
            f"Valid non-placeholder {field_name} is required.",
            status_code=400,
            code="invalid_identity_context",
        )
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in _FORBIDDEN_EPHEMERAL_IDENTITIES:
        raise InstantPDFError(
            f"Valid non-placeholder {field_name} is required.",
            status_code=400,
            code="invalid_identity_context",
        )
    return cleaned


class ContextManager:
    """
    Manages ephemeral PDF document contexts with:
    - Strict (tenant_id, user_id, agent_id) isolation across conversations
    - Reference-counted query locks (active_queries > 0 prevents eviction/cleanup races)
    - Global memory budget with LRU eviction of idle contexts
    - Restart- & multi-worker-safe OS ephemeral store (AgentTempStore) + optional Redis ephemeral backend
    """

    def __init__(self, config: Optional[InstantPDFConfig] = None, temp_store: Optional[AgentTempStore] = None):
        self.config = config or get_instant_pdf_config()
        self.registry = SessionRegistry()
        self._docs: Dict[str, EphemeralDocumentContext] = {}
        self._lock = asyncio.Lock()
        self._redis_client = None
        self.temp_store: Optional[AgentTempStore] = (
            temp_store
            if temp_store is not None
            else (AgentTempStore(self.config.agent_temp_dir_name) if self.config.enable_ephemeral_disk_cache else None)
        )

    async def _get_redis(self):
        if self.config.ephemeral_store_backend != "redis_ephemeral":
            return None
        if self._redis_client is None:
            try:
                import redis.asyncio as aioredis
                self._redis_client = aioredis.from_url(self.config.redis_url, decode_responses=False)
            except Exception as exc:
                logger.warning(f"[INSTANT_PDF_CTX] Redis ephemeral backend unavailable: {exc}")
                return None
        return self._redis_client

    async def _sync_backends(self, ctx: EphemeralDocumentContext) -> None:
        if self.temp_store is not None:
            try:
                self.temp_store.save_context(ctx)
            except Exception as exc:
                logger.warning(f"[INSTANT_PDF_CTX] TempStore sync warning: {exc}")

        redis_client = await self._get_redis()
        if redis_client is None:
            return
        try:
            key = f"ephem:doc:{ctx.doc_id}"
            payload = pickle.dumps(ctx)
            await redis_client.set(key, payload, ex=self.config.ttl_seconds)
            agent_key = f"ephem:agent:{ctx.tenant_id}:{ctx.user_id}:{ctx.agent_id}"
            await redis_client.sadd(agent_key, ctx.doc_id)
            await redis_client.expire(agent_key, self.config.ttl_seconds)
            sess_key = f"ephem:sess:{ctx.tenant_id}:{ctx.user_id}:{ctx.session_id}"
            await redis_client.sadd(sess_key, ctx.doc_id)
            await redis_client.expire(sess_key, self.config.ttl_seconds)
        except Exception as exc:
            logger.warning(f"[INSTANT_PDF_CTX] Failed to sync ephemeral context to Redis: {exc}")

    async def _load_from_backends(
        self,
        doc_id: str,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> Optional[EphemeralDocumentContext]:
        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(f"ephem:doc:{doc_id}")
                if raw:
                    ctx: EphemeralDocumentContext = pickle.loads(raw)
                    if not ctx.is_expired():
                        return ctx
            except Exception as exc:
                logger.warning(f"[INSTANT_PDF_CTX] Failed to load context from Redis: {exc}")

        if self.temp_store is not None and tenant_id and user_id:
            return self.temp_store.load_context_by_id(doc_id, tenant_id, user_id, agent_id=agent_id)
        return None

    async def save_original_pdf_bytes(
        self, tenant_id: str, user_id: str, agent_id: str, doc_id: str, pdf_bytes: bytes
    ) -> None:
        if self.temp_store is not None and pdf_bytes:
            self.temp_store.save_pdf_bytes(tenant_id, user_id, agent_id, doc_id, pdf_bytes)

    async def load_original_pdf_bytes(
        self, doc_id: str, tenant_id: str, user_id: str, agent_id: Optional[str] = None
    ) -> Optional[bytes]:
        ctx = await self.get_context(doc_id=doc_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
        if self.temp_store is None:
            return None
        return self.temp_store.load_pdf_bytes(ctx.tenant_id, ctx.user_id, ctx.agent_id, ctx.doc_id)

    async def find_by_hash(
        self, tenant_id: str, user_id: str, agent_id: str, file_hash: str
    ) -> Optional[EphemeralDocumentContext]:
        if not file_hash:
            return None
        docs = await self.list_agent_documents(tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
        for d in docs:
            if d.file_hash == file_hash and d.status in (
                DocumentStatus.READY,
                DocumentStatus.QUEUED,
                DocumentStatus.EXTRACTING,
                DocumentStatus.ANALYZING,
                DocumentStatus.INDEXING,
            ):
                async with self._lock:
                    d.touch(self.config.ttl_seconds)
                    await self._sync_backends(d)
                return d
        return None

    async def create_context(
        self,
        doc_id: str,
        tenant_id: str,
        user_id: str,
        session_id: str,
        filename: str,
        file_size_bytes: int,
        page_count: int,
        agent_id: str,
        file_hash: str = "",
    ) -> EphemeralDocumentContext:
        clean_tenant = _require_non_sentinel_id(tenant_id, "tenant_id")
        clean_user = _require_non_sentinel_id(user_id, "user_id")
        clean_session = _require_non_sentinel_id(session_id, "session_id")
        eff_agent = _require_non_sentinel_id(agent_id, "agent_id")
        # Hydrate any persisted agent docs from disk/Redis before checking limits
        existing_agent_docs = await self.list_agent_documents(clean_tenant, clean_user, eff_agent)

        async with self._lock:
            if len(existing_agent_docs) >= self.config.max_docs_per_agent:
                raise LimitExceededError(
                    f"Maximum of {self.config.max_docs_per_agent} temporary PDFs for this agent reached. "
                    "Remove an existing document first."
                )

            now = time.time()
            ctx = EphemeralDocumentContext(
                doc_id=doc_id,
                tenant_id=clean_tenant,
                user_id=clean_user,
                session_id=clean_session,
                agent_id=eff_agent,
                file_hash=file_hash,
                filename=filename,
                file_size_bytes=file_size_bytes,
                page_count=page_count,
                status=DocumentStatus.QUEUED,
                progress_pct=5,
                created_at=now,
                last_accessed_at=now,
                expires_at=now + self.config.ttl_seconds,
            )
            self._docs[doc_id] = ctx
            self.registry.register(clean_tenant, clean_user, clean_session, doc_id, agent_id=eff_agent)
            await self._sync_backends(ctx)
            return ctx

    async def update_context(self, doc_id: str, **updates) -> Optional[EphemeralDocumentContext]:
        async with self._lock:
            ctx = self._docs.get(doc_id)
            if ctx is None:
                return None
            for k, v in updates.items():
                if hasattr(ctx, k):
                    setattr(ctx, k, v)
            ctx.recompute_estimated_bytes()
            ctx.touch(self.config.ttl_seconds)
            self._evict_lru_if_needed_locked(protected_doc_id=doc_id)
            await self._sync_backends(ctx)
            return ctx

    def _evict_lru_if_needed_locked(self, protected_doc_id: Optional[str] = None) -> int:
        total_mem = sum(d.estimated_bytes for d in self._docs.values())
        if total_mem <= self.config.max_total_memory_bytes:
            return 0
        candidates = sorted(
            (
                d
                for d in self._docs.values()
                if d.doc_id != protected_doc_id and d.active_queries == 0
            ),
            key=lambda d: d.last_accessed_at,
        )
        evicted = 0
        for candidate in candidates:
            if total_mem <= self.config.max_total_memory_bytes:
                break
            total_mem -= candidate.estimated_bytes
            self._docs.pop(candidate.doc_id, None)
            self.registry.unregister(candidate.doc_id)
            evicted += 1
        if evicted:
            logger.info(f"[INSTANT_PDF_CTX] LRU evicted {evicted} idle ephemeral document(s) from RAM cache.")
        return evicted

    async def get_context(
        self,
        doc_id: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> EphemeralDocumentContext:
        async with self._lock:
            ctx = self._docs.get(doc_id)
            if ctx is None:
                ctx = await self._load_from_backends(doc_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
                if ctx is not None:
                    self._docs[doc_id] = ctx
                    self.registry.register(ctx.tenant_id, ctx.user_id, ctx.session_id, ctx.doc_id, agent_id=ctx.agent_id)

            if ctx is None:
                raise DocumentNotFoundError()
            if ctx.tenant_id != str(tenant_id) or ctx.user_id != str(user_id):
                raise DocumentNotFoundError()
            if agent_id is not None and ctx.agent_id != str(agent_id):
                raise DocumentNotFoundError()
            if session_id is not None and ctx.session_id != str(session_id):
                raise DocumentNotFoundError()
            if ctx.is_expired():
                if ctx.active_queries == 0:
                    self._docs.pop(doc_id, None)
                    self.registry.unregister(doc_id)
                    if self.temp_store is not None:
                        self.temp_store.delete_doc(ctx.tenant_id, ctx.user_id, ctx.agent_id, doc_id)
                raise DocumentNotFoundError("Ephemeral document has expired.")
            return ctx

    @asynccontextmanager
    async def acquire_for_query(
        self,
        doc_id: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> AsyncIterator[EphemeralDocumentContext]:
        """Acquire a ready document for querying with ref-counted protection against eviction."""
        async with self._lock:
            ctx = self._docs.get(doc_id)
            if ctx is None:
                ctx = await self._load_from_backends(doc_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
                if ctx is not None:
                    self._docs[doc_id] = ctx
                    self.registry.register(ctx.tenant_id, ctx.user_id, ctx.session_id, ctx.doc_id, agent_id=ctx.agent_id)
            if ctx is None or ctx.tenant_id != str(tenant_id) or ctx.user_id != str(user_id):
                raise DocumentNotFoundError()
            if agent_id is not None and ctx.agent_id != str(agent_id):
                raise DocumentNotFoundError()
            if session_id is not None and ctx.session_id != str(session_id):
                raise DocumentNotFoundError()
            if ctx.is_expired():
                raise DocumentNotFoundError("Ephemeral document has expired.")
            if ctx.status != DocumentStatus.READY:
                raise DocumentNotReadyError(
                    f"Document '{ctx.filename}' is currently {ctx.status.value}. Please wait until processing finishes."
                )
            ctx.active_queries += 1
            ctx.touch(self.config.ttl_seconds)

        try:
            yield ctx
        finally:
            async with self._lock:
                if doc_id in self._docs:
                    self._docs[doc_id].active_queries = max(0, self._docs[doc_id].active_queries - 1)

    async def list_agent_documents(
        self, tenant_id: str, user_id: str, agent_id: str
    ) -> List[EphemeralDocumentContext]:
        eff_agent = _require_non_sentinel_id(agent_id, "agent_id")
        async with self._lock:
            now = time.time()
            merged: Dict[str, EphemeralDocumentContext] = {}

            # 1. Hydrate from OS TempStore (survives restarts & shared across local workers)
            if self.temp_store is not None:
                for ctx in self.temp_store.list_agent_contexts(tenant_id, user_id, eff_agent):
                    if not ctx.is_expired(now):
                        merged[ctx.doc_id] = ctx
                        if ctx.doc_id not in self._docs:
                            self._docs[ctx.doc_id] = ctx
                            self.registry.register(ctx.tenant_id, ctx.user_id, ctx.session_id, ctx.doc_id, agent_id=ctx.agent_id)

            # 2. Hydrate from Redis ephemeral store if enabled
            redis_client = await self._get_redis()
            if redis_client is not None:
                try:
                    agent_key = f"ephem:agent:{tenant_id}:{user_id}:{eff_agent}"
                    raw_ids = await redis_client.smembers(agent_key)
                    for raw_id in raw_ids or []:
                        did = raw_id.decode("utf-8") if isinstance(raw_id, bytes) else str(raw_id)
                        if did not in merged:
                            r_ctx = await self._load_from_backends(did, tenant_id, user_id, eff_agent)
                            if r_ctx and not r_ctx.is_expired(now):
                                merged[did] = r_ctx
                                self._docs[did] = r_ctx
                                self.registry.register(r_ctx.tenant_id, r_ctx.user_id, r_ctx.session_id, did, agent_id=r_ctx.agent_id)
                except Exception as exc:
                    logger.debug(f"[INSTANT_PDF_CTX] Redis agent listing warning: {exc}")

            # 3. Overlay authoritative in-RAM states (active progress / ready)
            for did in self.registry.get_agent_doc_ids(tenant_id, user_id, eff_agent):
                ctx = self._docs.get(did)
                if ctx and not ctx.is_expired(now):
                    merged[did] = ctx

            return sorted(merged.values(), key=lambda c: c.created_at)

    async def list_session_documents(
        self, tenant_id: str, user_id: str, session_id: str
    ) -> List[EphemeralDocumentContext]:
        async with self._lock:
            doc_ids = self.registry.get_doc_ids(tenant_id, user_id, session_id)
            results: List[EphemeralDocumentContext] = []
            now = time.time()
            for did in doc_ids:
                ctx = self._docs.get(did)
                if ctx and not ctx.is_expired(now):
                    results.append(ctx)
            return results

    async def delete_document(
        self,
        doc_id: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        async with self._lock:
            ctx = self._docs.get(doc_id)
            if ctx is None:
                ctx = await self._load_from_backends(doc_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
            if ctx is None:
                return False
            if ctx.tenant_id != str(tenant_id) or ctx.user_id != str(user_id):
                return False
            if agent_id is not None and ctx.agent_id != str(agent_id):
                return False
            if session_id is not None and ctx.session_id != str(session_id):
                return False

            self._docs.pop(doc_id, None)
            self.registry.unregister(doc_id)
            if self.temp_store is not None:
                self.temp_store.delete_doc(ctx.tenant_id, ctx.user_id, ctx.agent_id, doc_id)

            redis_client = await self._get_redis()
            if redis_client is not None:
                try:
                    await redis_client.delete(f"ephem:doc:{doc_id}")
                    await redis_client.srem(f"ephem:agent:{ctx.tenant_id}:{ctx.user_id}:{ctx.agent_id}", doc_id)
                except Exception:
                    pass
            return True

    async def delete_agent_documents(self, tenant_id: str, user_id: str, agent_id: str) -> int:
        clean_tenant = _require_non_sentinel_id(tenant_id, "tenant_id")
        clean_user = _require_non_sentinel_id(user_id, "user_id")
        eff_agent = _require_non_sentinel_id(agent_id, "agent_id")
        async with self._lock:
            doc_ids = self.registry.pop_agent(clean_tenant, clean_user, eff_agent)
            removed = 0
            redis_client = await self._get_redis()
            for did in doc_ids:
                ctx = self._docs.get(did)
                if ctx and ctx.active_queries == 0:
                    self._docs.pop(did, None)
                    removed += 1
                    if redis_client is not None:
                        try:
                            await redis_client.delete(f"ephem:doc:{did}")
                        except Exception:
                            pass
            if self.temp_store is not None:
                disk_removed = self.temp_store.delete_agent(clean_tenant, clean_user, eff_agent)
                removed = max(removed, disk_removed)
            if redis_client is not None:
                try:
                    await redis_client.delete(f"ephem:agent:{clean_tenant}:{clean_user}:{eff_agent}")
                except Exception:
                    pass
            return removed

    async def delete_session(self, tenant_id: str, user_id: str, session_id: str) -> int:
        # Preserve agent-scoped temporary PDFs when deleting an individual chat session
        # unless session cleanup is explicitly requested. Still clears session index.
        async with self._lock:
            doc_ids = self.registry.get_doc_ids(tenant_id, user_id, session_id)
            redis_client = await self._get_redis()
            if redis_client is not None:
                try:
                    await redis_client.delete(f"ephem:sess:{tenant_id}:{user_id}:{session_id}")
                except Exception:
                    pass
            return len(doc_ids)

    async def purge_expired(self) -> int:
        async with self._lock:
            now = time.time()
            expired_ids = [
                did
                for did, ctx in self._docs.items()
                if ctx.is_expired(now) and ctx.active_queries == 0
            ]
            for did in expired_ids:
                ctx = self._docs.pop(did, None)
                self.registry.unregister(did)
                if ctx and self.temp_store is not None:
                    self.temp_store.delete_doc(ctx.tenant_id, ctx.user_id, ctx.agent_id, did)
            disk_swept = self.temp_store.sweep_expired() if self.temp_store is not None else 0
            return len(expired_ids) + disk_swept

    async def purge_all(self) -> int:
        async with self._lock:
            count = len(self._docs)
            self._docs.clear()
            for did in list(self.registry.all_doc_ids()):
                self.registry.unregister(did)
            return count


_CONTEXT_MANAGER: Optional[ContextManager] = None


def get_context_manager() -> ContextManager:
    global _CONTEXT_MANAGER
    if _CONTEXT_MANAGER is None:
        _CONTEXT_MANAGER = ContextManager()
    return _CONTEXT_MANAGER
