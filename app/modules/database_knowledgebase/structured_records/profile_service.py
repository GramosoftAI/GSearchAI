"""Persistent Entity Profile Management & Local Status-Mapping Recompute Service.

Stores StructuredEntityProfile configurations in DatabaseKnowledgebase.settings
validated against introspected schemas, and recalculates mapped statuses and
metadata hashes locally in db_structured_records without scanning source DBs
or regenerating issue embeddings.
"""

from datetime import datetime, timezone
import hashlib
import json
import uuid
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.structured_sync import (
    DBSyncCheckpoint,
    DBSyncRun,
    DBStructuredRecord,
)
from .html_normalizer import normalize_for_json
from .profile import StatusDefinition, StructuredEntityProfile, default_ticket_profile
from .verifier import TicketEvidenceVerifier

_PROFILES_SETTINGS_KEY = "structured_profiles"


def _compute_metadata_hash_from_record(
    rec: DBStructuredRecord,
    *,
    mapped_status: str,
    effective_state: str,
    resolution_quality: str,
    status_mapping_version: str,
) -> str:
    """Recompute metadata_hash locally when status mappings change."""
    lifecycle_vals = {
        "created_at": normalize_for_json(rec.source_created_at),
        "modified_at": normalize_for_json(rec.source_modified_at),
        "resolved_at": normalize_for_json(rec.source_resolved_at),
        "closed_at": None,
        "reopened_at": normalize_for_json(rec.source_reopened_at),
        "second_resolved_at": normalize_for_json(rec.source_second_resolved_at),
    }
    payload = {
        "status_code": normalize_for_json(rec.status_code),
        "mapped_status": mapped_status,
        "effective_state": effective_state,
        "resolution_quality": resolution_quality,
        "normalized_resolution": rec.normalized_resolution or "",
        "lifecycle": lifecycle_vals,
        "priority": normalize_for_json(rec.priority_code),
        "group": normalize_for_json(rec.group_code),
        "status_mapping_version": status_mapping_version,
        "structured_metadata": normalize_for_json(rec.structured_metadata or {}),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class EntityProfileService:
    """Manages StructuredEntityProfile persistence and local status-mapping recalculations."""

    def __init__(self, db: AsyncSession, tenant_id: str | uuid.UUID):
        self.db = db
        self.tenant_id = uuid.UUID(str(tenant_id))

    async def _get_owned_kb(self, kb_id: uuid.UUID) -> DatabaseKnowledgebase:
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.id == kb_id,
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
            DatabaseKnowledgebase.is_active == True,  # noqa: E712
        )
        res = await self.db.execute(stmt)
        kb = res.scalar_one_or_none()
        if not kb:
            raise ValueError(f"Database knowledgebase '{kb_id}' not found for tenant.")
        return kb

    async def get_profiles(self, kb_id: uuid.UUID) -> List[StructuredEntityProfile]:
        """Return configured StructuredEntityProfiles for a database knowledgebase."""
        kb = await self._get_owned_kb(kb_id)
        raw_settings = kb.settings if isinstance(kb.settings, dict) else {}
        raw_profiles = raw_settings.get(_PROFILES_SETTINGS_KEY, [])
        return [StructuredEntityProfile(**p) for p in raw_profiles]

    async def get_profile(
        self,
        kb_id: uuid.UUID,
        schema_name: str,
        table_name: str,
    ) -> Optional[StructuredEntityProfile]:
        """Retrieve a specific table profile if configured."""
        profiles = await self.get_profiles(kb_id)
        for p in profiles:
            if p.schema_name == schema_name and p.table_name == table_name:
                return p
        return None

    async def upsert_profile(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
    ) -> StructuredEntityProfile:
        """Persist or replace a StructuredEntityProfile inside DatabaseKnowledgebase.settings."""
        kb = await self._get_owned_kb(kb_id)
        current_settings = dict(kb.settings) if isinstance(kb.settings, dict) else {}
        existing = [
            p for p in current_settings.get(_PROFILES_SETTINGS_KEY, [])
            if not (
                p.get("schema_name") == profile.schema_name
                and p.get("table_name") == profile.table_name
            )
        ]
        existing.append(profile.model_dump(mode="json"))
        current_settings[_PROFILES_SETTINGS_KEY] = existing
        kb.settings = current_settings
        flag_modified(kb, "settings")
        await self.db.commit()
        return profile

    async def update_status_mapping_and_recompute(
        self,
        *,
        kb_id: uuid.UUID,
        schema_name: str,
        table_name: str,
        status_mapping: Dict[str, StatusDefinition],
        status_mapping_version: str,
    ) -> Dict[str, Any]:
        """Update status mapping in profile and recompute local mirror rows without re-embedding."""
        kb = await self._get_owned_kb(kb_id)
        profiles = await self.get_profiles(kb_id)
        target: Optional[StructuredEntityProfile] = None
        for p in profiles:
            if p.schema_name == schema_name and p.table_name == table_name:
                target = p
                break
        if target is None:
            target = default_ticket_profile(schema_name=schema_name, table_name=table_name)

        updated_profile = target.model_copy(
            update={
                "status_mapping": status_mapping,
                "status_mapping_version": status_mapping_version,
            }
        )
        await self.upsert_profile(kb_id, updated_profile)

        # Recalculate existing local mirror records (zero client DB calls, zero embeddings)
        stmt = select(DBStructuredRecord).where(
            DBStructuredRecord.tenant_id == self.tenant_id,
            DBStructuredRecord.db_knowledgebase_id == kb_id,
            DBStructuredRecord.schema_name == schema_name,
            DBStructuredRecord.table_name == table_name,
        )
        res = await self.db.execute(stmt)
        records = res.scalars().all()

        updated_count = 0
        for rec in records:
            raw_row = {
                updated_profile.lifecycle_date_columns.resolved_at: rec.source_resolved_at,
                updated_profile.lifecycle_date_columns.reopened_at: rec.source_reopened_at,
                updated_profile.lifecycle_date_columns.second_resolved_at: rec.source_second_resolved_at,
            }
            verified = TicketEvidenceVerifier.verify_record(
                profile=updated_profile,
                source_pk=rec.source_pk,
                ticket_num=rec.business_key,
                subject=rec.normalized_subject,
                cleaned_description=rec.normalized_description,
                status_code=rec.status_code,
                resolution_text=rec.normalized_resolution,
                raw_row=raw_row,
            )
            new_meta_hash = _compute_metadata_hash_from_record(
                rec,
                mapped_status=verified.mapped_status,
                effective_state=verified.effective_state.value,
                resolution_quality=verified.resolution_quality.value,
                status_mapping_version=status_mapping_version,
            )
            changed = (
                rec.mapped_status != verified.mapped_status
                or rec.effective_state != verified.effective_state.value
                or rec.resolution_quality != verified.resolution_quality.value
                or rec.status_mapping_version != status_mapping_version
                or rec.metadata_hash != new_meta_hash
            )
            if changed:
                status_def = status_mapping.get(rec.status_code)
                rec.mapped_status = verified.mapped_status
                rec.is_resolved_status = bool(status_def and status_def.is_resolved)
                rec.effective_state = verified.effective_state.value
                rec.resolution_quality = verified.resolution_quality.value
                rec.status_mapping_version = status_mapping_version
                rec.metadata_hash = new_meta_hash
                updated_count += 1

        # Record lightweight sync run if checkpoint exists
        ckpt_stmt = select(DBSyncCheckpoint).where(
            DBSyncCheckpoint.tenant_id == self.tenant_id,
            DBSyncCheckpoint.db_knowledgebase_id == kb_id,
            DBSyncCheckpoint.schema_name == schema_name,
            DBSyncCheckpoint.table_name == table_name,
        )
        ckpt = (await self.db.execute(ckpt_stmt)).scalar_one_or_none()
        if ckpt:
            now = datetime.now(timezone.utc)
            run = DBSyncRun(
                tenant_id=self.tenant_id,
                db_knowledgebase_id=kb_id,
                checkpoint_id=ckpt.id,
                mode="status_recompute",
                status="completed",
                rows_scanned=len(records),
                rows_updated=updated_count,
                rows_skipped_unchanged=len(records) - updated_count,
                started_at=now,
                completed_at=now,
            )
            self.db.add(run)

        await self.db.commit()
        return {
            "kb_id": str(kb.id),
            "schema_name": schema_name,
            "table_name": table_name,
            "status_mapping_version": status_mapping_version,
            "records_scanned": len(records),
            "records_updated": updated_count,
        }
