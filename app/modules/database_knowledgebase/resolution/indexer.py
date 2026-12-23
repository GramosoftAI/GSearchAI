"""Setup Step 7: Column & Metric Hybrid Indexer (pgvector + tsvector)

Embeds column descriptions, business names, and synonyms into pgvector AND
updates the PostgreSQL `tsv` tsvector column for keyword search.
Does the same for named metrics in `k2b_semantic_metrics`.
"""

import logging
import uuid
from typing import Any, Dict, List, Optional, Sequence
from sqlalchemy import select, update, func, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.embeddings import EmbeddingGenerator
from ..models.column_alias import KBColumnAlias
from ..models.semantic_catalog import KBSemanticMetric

logger = logging.getLogger(__name__)


def build_column_index_text(
    table_name: str,
    column_name: str,
    business_name: Optional[str] = None,
    description: Optional[str] = None,
    aliases: Optional[Sequence[str]] = None,
    data_type: Optional[str] = None,
) -> str:
    """Build deterministic searchable text from column mapping + synonyms."""
    parts = [f"Table {table_name}", f"Column {column_name}"]
    if business_name:
        parts.append(f"Business name: {business_name}")
    if description:
        parts.append(f"Description: {description}")
    clean_aliases = [str(a).strip() for a in (aliases or []) if str(a).strip()]
    if clean_aliases:
        parts.append(f"Synonyms: {', '.join(clean_aliases)}")
    if data_type:
        parts.append(f"Type: {data_type}")
    return ". ".join(parts)


def build_metric_index_text(
    name: str,
    description: Optional[str] = None,
    formula_sql: Optional[str] = None,
    table_name: Optional[str] = None,
    synonyms: Optional[Sequence[str]] = None,
) -> str:
    """Build deterministic searchable text for a named metric definition."""
    parts = [f"Metric {name}"]
    if table_name:
        parts.append(f"Table: {table_name}")
    if description:
        parts.append(f"Description: {description}")
    if formula_sql:
        parts.append(f"Formula: {formula_sql}")
    clean_syns = [str(s).strip() for s in (synonyms or []) if str(s).strip()]
    if clean_syns:
        parts.append(f"Synonyms: {', '.join(clean_syns)}")
    return ". ".join(parts)


class ColumnCatalogIndexer:
    """Embeds and keyword-indexes columns and metrics in PostgreSQL."""

    @classmethod
    async def index_columns(
        cls,
        session: AsyncSession,
        kb_id: uuid.UUID,
        table_name: Optional[str] = None,
        column_names: Optional[List[str]] = None,
        generate_vectors: bool = True,
    ) -> int:
        """
        Update `tsv` (keyword) and `embedding` (pgvector) for columns in `k2b_column_aliases`.
        """
        conditions = [KBColumnAlias.db_knowledgebase_id == kb_id]
        if table_name:
            conditions.append(func.lower(KBColumnAlias.table_name) == table_name.lower())
        if column_names:
            lower_cols = [c.lower() for c in column_names]
            conditions.append(func.lower(KBColumnAlias.column_name).in_(lower_cols))

        res = await session.execute(select(KBColumnAlias).where(and_(*conditions)))
        rows = list(res.scalars().all())
        if not rows:
            return 0

        texts = [
            build_column_index_text(
                table_name=r.table_name,
                column_name=r.column_name,
                business_name=r.business_name,
                description=r.description,
                aliases=r.aliases if isinstance(r.aliases, list) else [],
                data_type=r.data_type,
            )
            for r in rows
        ]

        embeddings: Optional[List[Optional[List[float]]]] = None
        if generate_vectors:
            embeddings = [None] * len(rows)
            batch_size = 32
            for i in range(0, len(texts), batch_size):
                batch_texts = texts[i : i + batch_size]
                try:
                    batch_vecs = await EmbeddingGenerator.generate_embeddings_batch(batch_texts)
                    for j, vec in enumerate(batch_vecs):
                        embeddings[i + j] = vec
                except Exception as emb_err:
                    logger.warning(f"[ColumnCatalogIndexer] Embedding batch {i} skipped (keyword index still updated): {emb_err}")

        updated = 0
        for idx, r in enumerate(rows):
            doc_txt = texts[idx]
            vals: Dict[str, Any] = {
                "tsv": func.to_tsvector("simple", doc_txt),
            }
            if embeddings and embeddings[idx] is not None:
                vals["embedding"] = embeddings[idx]

            await session.execute(
                update(KBColumnAlias)
                .where(KBColumnAlias.id == r.id)
                .values(**vals)
            )
            updated += 1

        await session.commit()
        return updated

    @classmethod
    async def index_metrics(
        cls,
        session: AsyncSession,
        kb_id: uuid.UUID,
        metric_ids: Optional[List[uuid.UUID]] = None,
        generate_vectors: bool = True,
    ) -> int:
        """Update `tsv` and `embedding` for named metrics in `k2b_semantic_metrics`."""
        conditions = [KBSemanticMetric.db_knowledgebase_id == kb_id]
        if metric_ids:
            conditions.append(KBSemanticMetric.id.in_(metric_ids))

        res = await session.execute(select(KBSemanticMetric).where(and_(*conditions)))
        rows = list(res.scalars().all())
        if not rows:
            return 0

        texts = [
            build_metric_index_text(
                name=r.name,
                description=r.description,
                formula_sql=r.formula_sql,
                table_name=r.table_name,
                synonyms=r.synonyms if isinstance(r.synonyms, list) else [],
            )
            for r in rows
        ]

        embeddings: Optional[List[Optional[List[float]]]] = None
        if generate_vectors:
            embeddings = [None] * len(rows)
            try:
                vecs = await EmbeddingGenerator.generate_embeddings_batch(texts)
                for j, vec in enumerate(vecs):
                    embeddings[j] = vec
            except Exception as emb_err:
                logger.warning(f"[ColumnCatalogIndexer] Metric embedding skipped: {emb_err}")

        for idx, r in enumerate(rows):
            vals: Dict[str, Any] = {"tsv": func.to_tsvector("simple", texts[idx])}
            if embeddings and embeddings[idx] is not None:
                vals["embedding"] = embeddings[idx]
            await session.execute(
                update(KBSemanticMetric)
                .where(KBSemanticMetric.id == r.id)
                .values(**vals)
            )

        await session.commit()
        return len(rows)
