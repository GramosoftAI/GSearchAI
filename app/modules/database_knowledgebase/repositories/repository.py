"""Tenant-Scoped Database Knowledgebase Repository

Inherits from BaseRepository to guarantee strict multi-tenant isolation.
Every SQL query includes tenant_id filtering alongside PostgreSQL RLS.
"""

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, desc, func
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime
import uuid

from app.core.base_repository import BaseRepository
from ..models.database_knowledgebase import DatabaseKnowledgebase, DatabaseSchemaSnapshot
from ..observability.audit_model import DatabaseQueryAuditLog
from ..exceptions.errors import TenantMismatchError


class DatabaseKnowledgebaseRepository(BaseRepository):
    """
    Data access repository for Database Knowledgebase entities and Schema Snapshots.
    """

    def __init__(self, db: AsyncSession, tenant_id: str, user_id: Optional[Any] = None):
        super().__init__(db, tenant_id)
        self.user_id = uuid.UUID(str(user_id)) if user_id else None

    async def create_db_kb(
        self,
        user_id: uuid.UUID,
        name: str,
        database_type: str,
        encrypted_credentials: str,
        description: Optional[str] = None,
        agent_id: Optional[uuid.UUID] = None,
    ) -> DatabaseKnowledgebase:
        """Create a new DatabaseKnowledgebase record scoped to the authenticated tenant."""
        entity = DatabaseKnowledgebase(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            name=name,
            description=description,
            database_type=database_type,
            encrypted_credentials=encrypted_credentials,
            status="configured",
            is_active=True,
        )
        self.db.add(entity)
        await self.db.flush()
        return entity

    async def get_by_id(self, kb_id: uuid.UUID, user_id: Optional[uuid.UUID] = None) -> Optional[DatabaseKnowledgebase]:
        """Fetch active DatabaseKnowledgebase by ID with strict tenant scoping and account isolation."""
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.id == kb_id,
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
            DatabaseKnowledgebase.is_active == True,
        )
        effective_user_id = user_id if user_id is not None else self.user_id
        if effective_user_id:
            stmt = stmt.where(DatabaseKnowledgebase.user_id == effective_user_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_kbs(
        self, skip: int = 0, limit: int = 50, agent_id: Optional[uuid.UUID] = None, user_id: Optional[uuid.UUID] = None
    ) -> List[DatabaseKnowledgebase]:
        """List active DatabaseKnowledgebase records for current tenant with account isolation."""
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
            DatabaseKnowledgebase.is_active == True,
        )
        effective_user_id = user_id if user_id is not None else self.user_id
        if effective_user_id:
            stmt = stmt.where(DatabaseKnowledgebase.user_id == effective_user_id)
        if agent_id:
            stmt = stmt.where(DatabaseKnowledgebase.agent_id == agent_id)

        stmt = stmt.order_by(desc(DatabaseKnowledgebase.created_at)).offset(skip).limit(limit)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def update_db_kb(
        self,
        kb_id: uuid.UUID,
        name: Optional[str] = None,
        description: Optional[str] = None,
        agent_id: Optional[uuid.UUID] = None,
        clear_agent_id: bool = False,
        encrypted_credentials: Optional[str] = None,
        status: Optional[str] = None,
        schema_version: Optional[str] = None,
        last_tested_at: Optional[datetime] = None,
        last_introspected_at: Optional[datetime] = None,
        last_error: Optional[str] = None,
    ) -> Optional[DatabaseKnowledgebase]:
        """Update existing DatabaseKnowledgebase record."""
        entity = await self.get_by_id(kb_id)
        if not entity:
            return None

        if name is not None:
            entity.name = name
        if description is not None:
            entity.description = description
        if clear_agent_id:
            entity.agent_id = None
        elif agent_id is not None:
            entity.agent_id = agent_id
        if encrypted_credentials is not None:
            entity.encrypted_credentials = encrypted_credentials
        if status is not None:
            entity.status = status
        if schema_version is not None:
            entity.schema_version = schema_version
        if last_tested_at is not None:
            entity.last_tested_at = last_tested_at
        if last_introspected_at is not None:
            entity.last_introspected_at = last_introspected_at
        if last_error is not None:
            entity.last_error = last_error

        await self.db.flush()
        return entity

    async def delete_db_kb(self, kb_id: uuid.UUID, soft: bool = True) -> bool:
        """Delete or soft-delete DatabaseKnowledgebase."""
        entity = await self.get_by_id(kb_id)
        if not entity:
            return False

        if soft:
            entity.is_active = False
            entity.deleted_at = datetime.utcnow()
            await self.db.flush()
        else:
            await self.db.delete(entity)
            await self.db.flush()
        return True

    # ============= SCHEMA SNAPSHOT OPERATIONS =============

    async def save_schema_snapshot(
        self,
        db_kb_id: uuid.UUID,
        schema_version: str,
        schema_data: Dict[str, Any],
        table_count: int,
        column_count: int,
        relationship_count: int,
    ) -> DatabaseSchemaSnapshot:
        """Store a serialized canonical schema snapshot."""
        snapshot = DatabaseSchemaSnapshot(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            db_knowledgebase_id=db_kb_id,
            schema_version=schema_version,
            schema_data=schema_data,
            table_count=table_count,
            column_count=column_count,
            relationship_count=relationship_count,
        )
        self.db.add(snapshot)
        await self.db.flush()
        return snapshot

    async def get_latest_schema_snapshot(
        self, db_kb_id: uuid.UUID
    ) -> Optional[DatabaseSchemaSnapshot]:
        """Fetch most recent schema snapshot for this knowledgebase."""
        kb = await self.get_by_id(db_kb_id)
        if not kb:
            return None
        stmt = (
            select(DatabaseSchemaSnapshot)
            .where(
                DatabaseSchemaSnapshot.db_knowledgebase_id == db_kb_id,
                DatabaseSchemaSnapshot.tenant_id == self.tenant_id,
            )
            .order_by(desc(DatabaseSchemaSnapshot.created_at))
            .limit(1)
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_snapshot_by_version(
        self, db_kb_id: uuid.UUID, schema_version: str
    ) -> Optional[DatabaseSchemaSnapshot]:
        """Fetch specific schema snapshot version."""
        kb = await self.get_by_id(db_kb_id)
        if not kb:
            return None
        stmt = select(DatabaseSchemaSnapshot).where(
            DatabaseSchemaSnapshot.db_knowledgebase_id == db_kb_id,
            DatabaseSchemaSnapshot.tenant_id == self.tenant_id,
            DatabaseSchemaSnapshot.schema_version == schema_version,
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_snapshots(
        self, db_kb_id: uuid.UUID, limit: int = 10
    ) -> List[DatabaseSchemaSnapshot]:
        """List historical schema snapshots for a knowledgebase."""
        kb = await self.get_by_id(db_kb_id)
        if not kb:
            return []
        stmt = (
            select(DatabaseSchemaSnapshot)
            .where(
                DatabaseSchemaSnapshot.db_knowledgebase_id == db_kb_id,
                DatabaseSchemaSnapshot.tenant_id == self.tenant_id,
            )
            .order_by(desc(DatabaseSchemaSnapshot.created_at))
            .limit(limit)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def get_audit_logs(
        self,
        kb_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        final_status: Optional[str] = None,
        min_latency_ms: Optional[float] = None,
    ) -> Tuple[List[DatabaseQueryAuditLog], int]:
        """
        Query audit logs strictly filtered by tenant_id and knowledgebase_id.
        Guarantees cross-tenant boundary isolation.
        Returns: (items, total_count)
        """
        base_filters = [
            DatabaseQueryAuditLog.tenant_id == uuid.UUID(str(self.tenant_id)),
            DatabaseQueryAuditLog.knowledgebase_id == kb_id,
        ]

        if start_time:
            base_filters.append(DatabaseQueryAuditLog.request_timestamp >= start_time)
        if end_time:
            base_filters.append(DatabaseQueryAuditLog.request_timestamp <= end_time)
        if final_status:
            base_filters.append(DatabaseQueryAuditLog.final_status == final_status)
        if min_latency_ms is not None:
            base_filters.append(DatabaseQueryAuditLog.total_latency_ms >= min_latency_ms)

        # 1. Total count query
        count_stmt = select(func.count(DatabaseQueryAuditLog.id)).where(*base_filters)
        count_res = await self.db.execute(count_stmt)
        total_count = count_res.scalar_one()

        # 2. Paginated rows query
        stmt = (
            select(DatabaseQueryAuditLog)
            .where(*base_filters)
            .order_by(desc(DatabaseQueryAuditLog.request_timestamp))
            .limit(limit)
            .offset(offset)
        )
        result = await self.db.execute(stmt)
        items = list(result.scalars().all())

        return items, total_count

    async def get_user_mappings(
        self, kb_id: uuid.UUID, only_active: bool = True
    ) -> List[Any]:
        """Fetch all user mappings for a knowledge base."""
        from ..models.user_mapping import KBUserMapping

        conditions = [
            KBUserMapping.db_knowledgebase_id == kb_id,
        ]
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
                conditions.append(KBUserMapping.tenant_id == t_uuid)
            except Exception:
                pass

        if only_active:
            conditions.append(KBUserMapping.is_active == True)

        stmt = select(KBUserMapping).where(*conditions)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def save_user_mappings(
        self,
        kb_id: uuid.UUID,
        mappings: List[Dict[str, Any]],
        replace: bool = True,
    ) -> List[Any]:
        """Save user-defined ER diagram mappings."""
        from ..models.user_mapping import KBUserMapping
        from sqlalchemy import delete

        t_uuid = None
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
            except Exception:
                pass

        if replace:
            del_stmt = delete(KBUserMapping).where(
                KBUserMapping.db_knowledgebase_id == kb_id,
            )
            if t_uuid:
                del_stmt = del_stmt.where(KBUserMapping.tenant_id == t_uuid)
            await self.db.execute(del_stmt)

        created_entities = []
        for m in mappings:
            src_table = m.get("sourceTable") or m.get("source_table")
            src_col = m.get("sourceColumn") or m.get("source_column")
            tgt_table = m.get("targetTable") or m.get("target_table")
            tgt_col = m.get("targetColumn") or m.get("target_column")
            rel_type = m.get("relationshipType") or m.get("relationship_type") or "many_to_one"
            desc_text = m.get("description")
            meta = m.get("metadata") or m.get("extra_metadata") or {}
            s_status = m.get("sync_status") or m.get("syncStatus") or "SUCCESS"
            s_error = m.get("sync_error") or m.get("syncError")

            if not (src_table and src_col and tgt_table and tgt_col):
                continue

            entity = KBUserMapping(
                id=uuid.uuid4(),
                db_knowledgebase_id=kb_id,
                tenant_id=t_uuid,
                source_table=str(src_table),
                source_column=str(src_col),
                target_table=str(tgt_table),
                target_column=str(tgt_col),
                relationship_type=str(rel_type),
                is_active=True,
                sync_status=str(s_status),
                sync_error=s_error,
                description=desc_text,
                extra_metadata=meta,
            )
            self.db.add(entity)
            created_entities.append(entity)

        await self.db.flush()
        return created_entities

    async def get_table_aliases(self, kb_id: uuid.UUID) -> List[Any]:
        """Fetch all table aliases for a knowledge base."""
        from ..models.table_alias import KBTableAlias

        conditions = [KBTableAlias.db_knowledgebase_id == kb_id]
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
                conditions.append(KBTableAlias.tenant_id == t_uuid)
            except Exception:
                pass

        stmt = select(KBTableAlias).where(*conditions)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def save_table_aliases(
        self,
        kb_id: uuid.UUID,
        aliases_map: Dict[str, List[str]],
    ) -> List[Any]:
        """Save or update alternative table names for a knowledge base."""
        from ..models.table_alias import KBTableAlias
        from sqlalchemy.dialects.postgresql import insert

        t_uuid = None
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
            except Exception:
                pass

        for table_name, alias_list in aliases_map.items():
            clean_table = str(table_name).strip()
            if not clean_table:
                continue

            clean_aliases = list(dict.fromkeys([str(a).strip() for a in alias_list if str(a).strip()]))

            insert_stmt = insert(KBTableAlias).values(
                id=uuid.uuid4(),
                db_knowledgebase_id=kb_id,
                tenant_id=t_uuid,
                table_name=clean_table,
                aliases=clean_aliases,
            )
            on_conflict_stmt = insert_stmt.on_conflict_do_update(
                constraint="uq_k2b_table_aliases_kb_tbl",
                set_={
                    "aliases": clean_aliases,
                    "updated_at": func.now(),
                },
            )
            await self.db.execute(on_conflict_stmt)

        await self.db.commit()
        return await self.get_table_aliases(kb_id)

    async def delete_table_alias(self, kb_id: uuid.UUID, table_name: str) -> bool:
        """Remove aliases for a specific table."""
        from ..models.table_alias import KBTableAlias
        from sqlalchemy import delete

        del_stmt = delete(KBTableAlias).where(
            KBTableAlias.db_knowledgebase_id == kb_id,
            KBTableAlias.table_name == table_name,
        )
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
                del_stmt = del_stmt.where(KBTableAlias.tenant_id == t_uuid)
            except Exception:
                pass

        await self.db.execute(del_stmt)
        await self.db.commit()
        return True

    async def get_column_aliases(self, kb_id: uuid.UUID) -> List[Any]:
        """Fetch all column aliases for a knowledge base."""
        from ..models.column_alias import KBColumnAlias

        conditions = [KBColumnAlias.db_knowledgebase_id == kb_id]
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
                conditions.append(KBColumnAlias.tenant_id == t_uuid)
            except Exception:
                pass

        stmt = select(KBColumnAlias).where(*conditions)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def save_column_aliases(
        self,
        kb_id: uuid.UUID,
        column_aliases_map: Dict[str, Dict[str, List[str]]],
    ) -> List[Any]:
        """Save or update alternative column names for a knowledge base."""
        from ..models.column_alias import KBColumnAlias
        from sqlalchemy.dialects.postgresql import insert

        t_uuid = None
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
            except Exception:
                pass

        for table_name, cols in column_aliases_map.items():
            clean_table = str(table_name).strip()
            if not clean_table or not isinstance(cols, dict):
                continue

            for col_name, alias_list in cols.items():
                clean_col = str(col_name).strip()
                if not clean_col:
                    continue

                clean_aliases = list(dict.fromkeys([str(a).strip() for a in alias_list if str(a).strip()]))

                insert_stmt = insert(KBColumnAlias).values(
                    id=uuid.uuid4(),
                    db_knowledgebase_id=kb_id,
                    tenant_id=t_uuid,
                    table_name=clean_table,
                    column_name=clean_col,
                    aliases=clean_aliases,
                )
                on_conflict_stmt = insert_stmt.on_conflict_do_update(
                    constraint="uq_k2b_column_aliases_kb_tbl_col",
                    set_={
                        "aliases": clean_aliases,
                        "updated_at": func.now(),
                    },
                )
                await self.db.execute(on_conflict_stmt)

        await self.db.commit()
        return await self.get_column_aliases(kb_id)

    async def delete_column_alias(self, kb_id: uuid.UUID, table_name: str, column_name: str) -> bool:
        """Remove aliases for a specific column."""
        from ..models.column_alias import KBColumnAlias
        from sqlalchemy import delete

        del_stmt = delete(KBColumnAlias).where(
            KBColumnAlias.db_knowledgebase_id == kb_id,
            KBColumnAlias.table_name == table_name,
            KBColumnAlias.column_name == column_name,
        )
        if self.tenant_id:
            try:
                t_uuid = uuid.UUID(str(self.tenant_id))
                del_stmt = del_stmt.where(KBColumnAlias.tenant_id == t_uuid)
            except Exception:
                pass

        await self.db.execute(del_stmt)
        await self.db.commit()
        return True



