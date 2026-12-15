"""KB-Scoped Value Alias Knowledge & Cache Store.

Stores and caches learned mappings from informal/misspelled user filter terms
to exact database column values (e.g., 'novmebr' -> 'Nov' on sales.month),
scoped strictly by tenant_id + db_knowledgebase_id + table_name + column_name.
"""

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select, and_, delete
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.value_alias import KBValueAlias

logger = logging.getLogger(__name__)

# Cache structure: kb_id_str -> (loaded_monotonic_ts, {(table_low, col_low, term_low): [entry_dict, ...]})
_ALIAS_CACHE: Dict[str, Tuple[float, Dict[Tuple[str, str, str], List[Dict[str, Any]]]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 900.0  # 15 minutes


def _norm_table(table_name: str) -> str:
    return (table_name or "").split(".")[-1].strip().lower()


def _norm_col(column_name: str) -> str:
    return (column_name or "").strip().lower()


def _norm_term(term: str) -> str:
    return " ".join((term or "").strip().lower().split())


class ValueAliasStore:
    """Manages persisted KB-level value aliases and their fast in-memory cache."""

    @classmethod
    def invalidate_kb(cls, kb_id: uuid.UUID | str) -> None:
        kb_key = str(kb_id)
        with _CACHE_LOCK:
            _ALIAS_CACHE.pop(kb_key, None)

    @classmethod
    async def _load_kb_map(
        cls,
        session: AsyncSession,
        kb_id: uuid.UUID | str,
        tenant_id: Optional[uuid.UUID | str] = None,
    ) -> Dict[Tuple[str, str, str], List[Dict[str, Any]]]:
        kb_uuid = uuid.UUID(str(kb_id))
        kb_key = str(kb_uuid)
        now = time.monotonic()

        with _CACHE_LOCK:
            cached = _ALIAS_CACHE.get(kb_key)
            if cached and (now - cached[0] <= _CACHE_TTL_SECONDS):
                return cached[1]

        stmt = select(KBValueAlias).where(
            KBValueAlias.db_knowledgebase_id == kb_uuid,
            KBValueAlias.is_active == True,
        )
        if tenant_id:
            stmt = stmt.where(KBValueAlias.tenant_id == uuid.UUID(str(tenant_id)))
        stmt = stmt.order_by(KBValueAlias.hit_count.desc(), KBValueAlias.last_used_at.desc())

        mapping: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        try:
            res = await session.execute(stmt)
            rows = res.scalars().all()
            for r in rows:
                k = (_norm_table(r.table_name), _norm_col(r.column_name), _norm_term(r.user_term))
                mapping.setdefault(k, []).append({
                    "id": str(r.id),
                    "table_name": r.table_name,
                    "column_name": r.column_name,
                    "user_term": r.user_term,
                    "resolved_value": r.resolved_value,
                    "hit_count": r.hit_count or 1,
                    "source": r.source,
                })
        except Exception as exc:
            logger.debug(f"[ValueAliasStore] Failed loading k2b_value_aliases for KB {kb_key}: {exc}")
            return {}

        with _CACHE_LOCK:
            _ALIAS_CACHE[kb_key] = (now, mapping)

        return mapping

    @classmethod
    async def lookup_learned_values(
        cls,
        session: Optional[AsyncSession],
        kb_id: uuid.UUID | str,
        table_name: str,
        column_name: str,
        user_term: str,
        tenant_id: Optional[uuid.UUID | str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Look up cached/persisted resolved values for (kb_id, table, column, user_term).
        Returns list sorted by hit_count descending. Empty if none stored yet.
        """
        if not session or not kb_id or not table_name or not column_name or not user_term:
            return []

        kb_map = await cls._load_kb_map(session=session, kb_id=kb_id, tenant_id=tenant_id)
        k = (_norm_table(table_name), _norm_col(column_name), _norm_term(user_term))
        return list(kb_map.get(k, []))

    @classmethod
    async def record_learned_value(
        cls,
        session: Optional[AsyncSession],
        kb_id: uuid.UUID | str,
        tenant_id: uuid.UUID | str,
        table_name: str,
        column_name: str,
        user_term: str,
        resolved_value: str,
        source: str = "user_disambiguation",
    ) -> Optional[KBValueAlias]:
        """
        Persist a user-confirmed (or high-confidence) mapping into k2b_value_aliases
        and refresh the in-memory cache so future users resolve immediately.
        """
        if not session or not kb_id or not tenant_id:
            return None

        t_clean = _norm_table(table_name)
        c_clean = (column_name or "").strip()
        term_clean = _norm_term(user_term)
        val_clean = str(resolved_value or "").strip()
        norm_val = val_clean.lower()[:255]

        if not t_clean or not c_clean or not term_clean or not val_clean:
            return None
        # No need to persist trivial identity mappings unless explicitly confirmed
        if term_clean == norm_val and source != "admin_confirmed":
            return None

        kb_uuid = uuid.UUID(str(kb_id))
        tenant_uuid = uuid.UUID(str(tenant_id))

        try:
            stmt = select(KBValueAlias).where(
                and_(
                    KBValueAlias.db_knowledgebase_id == kb_uuid,
                    KBValueAlias.table_name == t_clean,
                    KBValueAlias.column_name == c_clean,
                    KBValueAlias.user_term == term_clean,
                    KBValueAlias.normalized_resolved_value == norm_val,
                )
            )
            res = await session.execute(stmt)
            existing = res.scalar_one_or_none()
            now_dt = datetime.now(timezone.utc)

            if existing:
                existing.resolved_value = val_clean
                existing.hit_count = int(existing.hit_count or 0) + 1
                existing.is_active = True
                existing.last_used_at = now_dt
                if source:
                    existing.source = source
                session.add(existing)
                target = existing
            else:
                target = KBValueAlias(
                    id=uuid.uuid4(),
                    db_knowledgebase_id=kb_uuid,
                    tenant_id=tenant_uuid,
                    table_name=t_clean,
                    column_name=c_clean,
                    user_term=term_clean[:255],
                    resolved_value=val_clean,
                    normalized_resolved_value=norm_val,
                    hit_count=1,
                    source=source,
                    is_active=True,
                    last_used_at=now_dt,
                )
                session.add(target)

            await session.flush()
            cls.invalidate_kb(kb_uuid)
            logger.info(
                f"[ValueAliasStore] Saved KB={kb_uuid} mapping: "
                f"{t_clean}.{c_clean} '{term_clean}' -> '{val_clean}' (source={source})"
            )
            return target
        except Exception as exc:
            logger.warning(f"[ValueAliasStore] Failed saving learned value alias: {exc}")
            return None

    @classmethod
    async def list_learned_values(
        cls,
        session: AsyncSession,
        kb_id: uuid.UUID | str,
        tenant_id: Optional[uuid.UUID | str] = None,
        table_name: Optional[str] = None,
        column_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        kb_uuid = uuid.UUID(str(kb_id))
        stmt = select(KBValueAlias).where(
            KBValueAlias.db_knowledgebase_id == kb_uuid,
            KBValueAlias.is_active == True,
        )
        if tenant_id:
            stmt = stmt.where(KBValueAlias.tenant_id == uuid.UUID(str(tenant_id)))
        if table_name:
            stmt = stmt.where(KBValueAlias.table_name == _norm_table(table_name))
        if column_name:
            stmt = stmt.where(KBValueAlias.column_name == column_name.strip())
        stmt = stmt.order_by(KBValueAlias.table_name, KBValueAlias.column_name, KBValueAlias.hit_count.desc())

        res = await session.execute(stmt)
        rows = res.scalars().all()
        return [
            {
                "id": str(r.id),
                "db_knowledgebase_id": str(r.db_knowledgebase_id),
                "table_name": r.table_name,
                "column_name": r.column_name,
                "user_term": r.user_term,
                "resolved_value": r.resolved_value,
                "hit_count": r.hit_count,
                "source": r.source,
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]

    @classmethod
    async def delete_learned_value(
        cls,
        session: AsyncSession,
        kb_id: uuid.UUID | str,
        alias_id: uuid.UUID | str,
        tenant_id: Optional[uuid.UUID | str] = None,
    ) -> bool:
        kb_uuid = uuid.UUID(str(kb_id))
        alias_uuid = uuid.UUID(str(alias_id))
        stmt = delete(KBValueAlias).where(
            KBValueAlias.id == alias_uuid,
            KBValueAlias.db_knowledgebase_id == kb_uuid,
        )
        if tenant_id:
            stmt = stmt.where(KBValueAlias.tenant_id == uuid.UUID(str(tenant_id)))
        res = await session.execute(stmt)
        await session.flush()
        cls.invalidate_kb(kb_uuid)
        return (res.rowcount or 0) > 0
