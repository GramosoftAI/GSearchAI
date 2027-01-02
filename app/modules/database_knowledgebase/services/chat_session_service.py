"""Database Knowledgebase Chat Session Service & Conversation Context Helpers.

Provides normal-chat-style session lifecycle (create, list, load, rename, delete),
turn persistence with full metadata/trace, and concise multi-turn conversation
context extraction for follow-up database queries.
"""

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Dict, List, Optional
import uuid

from openai import AsyncOpenAI
import sqlglot
from sqlglot import exp
from sqlalchemy import asc, delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from ..models.chat_history import DBKBChatMessage, DBKBChatSession
from ..observability.langfuse_bridge import dbkb_stage_span, safe_stage_update

logger = logging.getLogger(__name__)

DEFAULT_MEMORY_TURNS = 1
MAX_MEMORY_TURNS = 10
_DEFAULT_TITLES = {"new query", "new conversation", "new chat", "untitled"}


@dataclass
class FollowupResolution:
    """Result of checking whether a query continues the previous turn or starts a new topic."""

    is_followup: bool
    effective_query: str
    previous_turn: Optional[Dict[str, Any]] = None
    target_tables: List[str] = field(default_factory=list)


def serialize_session(
    session_obj: DBKBChatSession,
    turns: Optional[List[DBKBChatMessage]] = None,
) -> Dict[str, Any]:
    """Serialize a DBKBChatSession into an API-friendly dictionary."""
    data: Dict[str, Any] = {
        "id": str(session_obj.id),
        "db_knowledgebase_id": str(session_obj.db_knowledgebase_id),
        "title": session_obj.title,
        "message_count": int(getattr(session_obj, "message_count", 0) or 0),
        "last_message_at": (
            session_obj.last_message_at.isoformat()
            if getattr(session_obj, "last_message_at", None)
            else (session_obj.updated_at.isoformat() if session_obj.updated_at else None)
        ),
        "created_at": session_obj.created_at.isoformat() if session_obj.created_at else None,
        "updated_at": session_obj.updated_at.isoformat() if session_obj.updated_at else None,
    }
    if turns is not None:
        data["turns"] = [serialize_turn(t) for t in turns]
        data["messages"] = format_turns_as_chat_messages(turns)
    return data


def serialize_turn(msg: DBKBChatMessage) -> Dict[str, Any]:
    """Serialize a DBKBChatMessage turn into the canonical turn dictionary."""
    return {
        "id": str(msg.id),
        "session_id": str(msg.session_id),
        "position": int(getattr(msg, "position", 0) or 0),
        "question": msg.question,
        "answer_text": msg.answer_text,
        "sql_query": msg.sql_query,
        "columns": msg.columns or [],
        "rows": msg.rows or [],
        "row_count": msg.row_count,
        "visualization": msg.visualization,
        "grounding_status": getattr(msg, "grounding_status", None) or "VERIFIED",
        "verification_status": getattr(msg, "verification_status", None) or "PASSED",
        "execution_time_ms": getattr(msg, "execution_time_ms", None),
        "warnings": getattr(msg, "warnings", None) or [],
        "pipeline_trace": getattr(msg, "pipeline_trace", None),
        "generation_metadata": getattr(msg, "generation_metadata", None) or (
            {"sql": msg.sql_query} if msg.sql_query else {}
        ),
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }


def format_turns_as_chat_messages(turns: List[DBKBChatMessage]) -> List[Dict[str, Any]]:
    """Expand stored question/answer turns into standard user/assistant chat messages."""
    out: List[Dict[str, Any]] = []
    for idx, t in enumerate(turns):
        ts = t.created_at.isoformat() if t.created_at else None
        base_pos = int(getattr(t, "position", idx) or idx) * 2
        out.append(
            {
                "id": f"{t.id}:user",
                "turn_id": str(t.id),
                "role": "user",
                "content": t.question,
                "position": base_pos,
                "created_at": ts,
            }
        )
        out.append(
            {
                "id": str(t.id),
                "turn_id": str(t.id),
                "role": "assistant",
                "content": t.answer_text or "",
                "position": base_pos + 1,
                "sql_query": t.sql_query,
                "columns": t.columns or [],
                "rows": t.rows or [],
                "row_count": t.row_count,
                "visualization": t.visualization,
                "grounding_status": getattr(t, "grounding_status", None) or "VERIFIED",
                "verification_status": getattr(t, "verification_status", None) or "PASSED",
                "execution_time_ms": getattr(t, "execution_time_ms", None),
                "warnings": getattr(t, "warnings", None) or [],
                "pipeline_trace": getattr(t, "pipeline_trace", None),
                "generation_metadata": getattr(t, "generation_metadata", None) or (
                    {"sql": t.sql_query} if t.sql_query else {}
                ),
                "created_at": ts,
            }
        )
    return out


class DBKBChatSessionService:
    """Encapsulates DB KB chat session CRUD and multi-turn conversation memory."""

    @staticmethod
    async def list_sessions(
        db: AsyncSession,
        kb_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
        include_messages: bool = False,
    ) -> List[Dict[str, Any]]:
        safe_limit = min(max(int(limit), 1), 100)
        safe_offset = max(int(offset), 0)
        order_expr = desc(
            func.coalesce(
                DBKBChatSession.last_message_at,
                DBKBChatSession.updated_at,
                DBKBChatSession.created_at,
            )
        )
        stmt = (
            select(DBKBChatSession)
            .where(
                DBKBChatSession.db_knowledgebase_id == kb_id,
                DBKBChatSession.tenant_id == tenant_id,
                DBKBChatSession.user_id == user_id,
            )
            .order_by(order_expr)
            .limit(safe_limit)
            .offset(safe_offset)
        )
        res = await db.execute(stmt)
        sessions = res.scalars().all()
        if not sessions:
            return []

        turns_by_session: Dict[uuid.UUID, List[DBKBChatMessage]] = defaultdict(list)
        if include_messages:
            s_ids = [s.id for s in sessions]
            msg_stmt = (
                select(DBKBChatMessage)
                .where(
                    DBKBChatMessage.session_id.in_(s_ids),
                    DBKBChatMessage.db_knowledgebase_id == kb_id,
                    DBKBChatMessage.tenant_id == tenant_id,
                    DBKBChatMessage.user_id == user_id,
                )
                .order_by(asc(DBKBChatMessage.position), asc(DBKBChatMessage.created_at))
            )
            msg_res = await db.execute(msg_stmt)
            for m in msg_res.scalars().all():
                turns_by_session[m.session_id].append(m)

        return [
            serialize_session(
                s,
                turns=turns_by_session.get(s.id, []) if include_messages else None,
            )
            for s in sessions
        ]

    @staticmethod
    async def create_session(
        db: AsyncSession,
        kb_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        title: Optional[str] = None,
    ) -> DBKBChatSession:
        op_exc: Optional[BaseException] = None
        session_obj: Optional[DBKBChatSession] = None
        with dbkb_stage_span(
            "dbkb_chat_session_create",
            metadata={"operation": "create"},
            omit_content=True,
        ) as sp:
            try:
                clean_title = str(title or "").strip()[:120] or "New Query"
                now = datetime.now(timezone.utc)
                session_obj = DBKBChatSession(
                    db_knowledgebase_id=kb_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    title=clean_title,
                    message_count=0,
                    last_message_at=now,
                )
                db.add(session_obj)
                await db.commit()
                await db.refresh(session_obj)
                safe_stage_update(sp, metadata={"success": True, "operation": "create"})
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={"success": False, "operation": "create", "error_type": type(exc).__name__},
                )
        if op_exc is not None:
            raise op_exc
        return session_obj

    @staticmethod
    async def get_session(
        db: AsyncSession,
        kb_id: uuid.UUID,
        session_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Optional[DBKBChatSession]:
        op_exc: Optional[BaseException] = None
        session_obj: Optional[DBKBChatSession] = None
        with dbkb_stage_span(
            "dbkb_chat_session_lookup",
            metadata={"operation": "lookup"},
            omit_content=True,
        ) as sp:
            try:
                res = await db.execute(
                    select(DBKBChatSession).where(
                        DBKBChatSession.id == session_id,
                        DBKBChatSession.db_knowledgebase_id == kb_id,
                        DBKBChatSession.tenant_id == tenant_id,
                        DBKBChatSession.user_id == user_id,
                    )
                )
                session_obj = res.scalar_one_or_none()
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "lookup",
                        "session_found": session_obj is not None,
                    },
                )
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={"success": False, "operation": "lookup", "error_type": type(exc).__name__},
                )
        if op_exc is not None:
            raise op_exc
        return session_obj

    @staticmethod
    async def get_session_messages(
        db: AsyncSession,
        kb_id: uuid.UUID,
        session_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> List[DBKBChatMessage]:
        op_exc: Optional[BaseException] = None
        messages: List[DBKBChatMessage] = []
        with dbkb_stage_span(
            "dbkb_chat_session_history_load",
            metadata={"operation": "history_load"},
            omit_content=True,
        ) as sp:
            try:
                stmt = (
                    select(DBKBChatMessage)
                    .where(
                        DBKBChatMessage.session_id == session_id,
                        DBKBChatMessage.db_knowledgebase_id == kb_id,
                        DBKBChatMessage.tenant_id == tenant_id,
                        DBKBChatMessage.user_id == user_id,
                    )
                    .order_by(asc(DBKBChatMessage.position), asc(DBKBChatMessage.created_at))
                )
                res = await db.execute(stmt)
                messages = list(res.scalars().all())
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "history_load",
                        "history_loaded": bool(messages),
                        "message_count": len(messages),
                    },
                )
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={"success": False, "operation": "history_load", "error_type": type(exc).__name__},
                )
        if op_exc is not None:
            raise op_exc
        return messages

    @staticmethod
    async def rename_session(
        db: AsyncSession,
        kb_id: uuid.UUID,
        session_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        title: str,
    ) -> Optional[DBKBChatSession]:
        op_exc: Optional[BaseException] = None
        session_obj: Optional[DBKBChatSession] = None
        with dbkb_stage_span(
            "dbkb_chat_session_update",
            metadata={"operation": "rename"},
            omit_content=True,
        ) as sp:
            try:
                session_obj = await DBKBChatSessionService.get_session(
                    db, kb_id, session_id, tenant_id, user_id
                )
                if not session_obj:
                    safe_stage_update(
                        sp,
                        metadata={"success": True, "operation": "rename", "session_found": False, "updated": False},
                    )
                    return None
                clean_title = str(title or "").strip()[:120]
                updated = False
                if clean_title:
                    session_obj.title = clean_title
                    session_obj.updated_at = datetime.now(timezone.utc)
                    await db.commit()
                    await db.refresh(session_obj)
                    updated = True
                safe_stage_update(
                    sp,
                    metadata={"success": True, "operation": "rename", "session_found": True, "updated": updated},
                )
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={"success": False, "operation": "rename", "error_type": type(exc).__name__},
                )
        if op_exc is not None:
            raise op_exc
        return session_obj

    @staticmethod
    async def delete_session(
        db: AsyncSession,
        kb_id: uuid.UUID,
        session_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> bool:
        op_exc: Optional[BaseException] = None
        deleted = False
        with dbkb_stage_span(
            "dbkb_chat_session_update",
            metadata={"operation": "delete"},
            omit_content=True,
        ) as sp:
            try:
                res = await db.execute(
                    delete(DBKBChatSession).where(
                        DBKBChatSession.id == session_id,
                        DBKBChatSession.db_knowledgebase_id == kb_id,
                        DBKBChatSession.tenant_id == tenant_id,
                        DBKBChatSession.user_id == user_id,
                    )
                )
                await db.commit()
                deleted = bool(res.rowcount and res.rowcount > 0)
                safe_stage_update(
                    sp,
                    metadata={"success": True, "operation": "delete", "deleted": deleted},
                )
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={"success": False, "operation": "delete", "error_type": type(exc).__name__},
                )
        if op_exc is not None:
            raise op_exc
        return deleted

    @staticmethod
    async def save_turn(
        db: AsyncSession,
        kb_id: uuid.UUID,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        op_exc: Optional[BaseException] = None
        result_dict: Optional[Dict[str, Any]] = None
        with dbkb_stage_span(
            "dbkb_chat_session_persistence",
            metadata={"operation": "save_turn"},
            omit_content=True,
        ) as sp:
            try:
                question = str(payload.get("question") or "").strip()
                if not question:
                    raise ValueError("question is required")

                session_obj: Optional[DBKBChatSession] = None
                session_id_raw = payload.get("session_id")
                if session_id_raw:
                    try:
                        s_uuid = uuid.UUID(str(session_id_raw))
                        session_obj = await DBKBChatSessionService.get_session(
                            db, kb_id, s_uuid, tenant_id, user_id
                        )
                    except ValueError:
                        session_obj = None

                now = datetime.now(timezone.utc)
                created_session = session_obj is None
                if session_obj is None:
                    title = str(payload.get("title") or question)[:120].strip() or "New Query"
                    session_obj = DBKBChatSession(
                        db_knowledgebase_id=kb_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        title=title,
                        message_count=0,
                        last_message_at=now,
                    )
                    db.add(session_obj)
                    await db.flush()
                else:
                    if (session_obj.title or "").strip().lower() in _DEFAULT_TITLES:
                        session_obj.title = question[:120].strip() or session_obj.title

                count_res = await db.execute(
                    select(func.count(DBKBChatMessage.id)).where(
                        DBKBChatMessage.session_id == session_obj.id
                    )
                )
                existing_turns = int(count_res.scalar() or 0)

                raw_rows = payload.get("rows")
                capped_rows = raw_rows[:200] if isinstance(raw_rows, list) else None
                raw_exec_ms = payload.get("execution_time_ms")
                exec_ms_val = float(raw_exec_ms) if raw_exec_ms is not None else None

                msg_obj = DBKBChatMessage(
                    session_id=session_obj.id,
                    db_knowledgebase_id=kb_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    question=question,
                    answer_text=payload.get("answer_text"),
                    sql_query=payload.get("sql_query"),
                    columns=payload.get("columns"),
                    rows=capped_rows,
                    row_count=int(payload.get("row_count") or 0),
                    visualization=payload.get("visualization"),
                    grounding_status=payload.get("grounding_status"),
                    verification_status=payload.get("verification_status"),
                    execution_time_ms=exec_ms_val,
                    warnings=payload.get("warnings"),
                    pipeline_trace=payload.get("pipeline_trace"),
                    generation_metadata=payload.get("generation_metadata"),
                    position=existing_turns,
                )
                db.add(msg_obj)

                session_obj.message_count = (existing_turns + 1) * 2
                session_obj.last_message_at = now
                session_obj.updated_at = now

                await db.commit()
                await db.refresh(session_obj)
                await db.refresh(msg_obj)

                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "save_turn",
                        "created_session": created_session,
                        "has_visualization": payload.get("visualization") is not None,
                    },
                )
                result_dict = {
                    "success": True,
                    "session": serialize_session(session_obj),
                    "message": serialize_turn(msg_obj),
                }
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={"success": False, "operation": "save_turn", "error_type": type(exc).__name__},
                )
        if op_exc is not None:
            raise op_exc
        return result_dict

    @staticmethod
    async def load_recent_conversation_history(
        db: AsyncSession,
        kb_id: uuid.UUID,
        session_id: Optional[uuid.UUID],
        tenant_id: uuid.UUID,
        user_id: Optional[uuid.UUID],
        explicit_history: Optional[List[Dict[str, Any]]] = None,
        max_turns: int = DEFAULT_MEMORY_TURNS,
    ) -> List[Dict[str, Any]]:
        """Return up to `max_turns` recent turns in chronological order."""
        op_exc: Optional[BaseException] = None
        history_out: List[Dict[str, Any]] = []
        with dbkb_stage_span(
            "dbkb_chat_session_history_load",
            metadata={"operation": "load_recent_history"},
            omit_content=True,
        ) as sp:
            try:
                if not getattr(get_settings(), "db_kb_chat_memory_enabled", True):
                    safe_stage_update(
                        sp,
                        metadata={
                            "success": True,
                            "operation": "load_recent_history",
                            "source": "disabled",
                            "history_loaded": False,
                            "message_count": 0,
                        },
                    )
                    return []
                limit_n = min(max(int(max_turns), 1), MAX_MEMORY_TURNS)
                if explicit_history:
                    cleaned: List[Dict[str, Any]] = []
                    for item in explicit_history[-limit_n:]:
                        if not isinstance(item, dict):
                            continue
                        q_txt = str(item.get("question") or item.get("query") or "").strip()
                        if not q_txt:
                            continue
                        cleaned.append(
                            {
                                "question": q_txt,
                                "sql_query": item.get("sql_query") or item.get("sql"),
                                "answer_text": item.get("answer_text") or item.get("answer"),
                                "columns": item.get("columns") or [],
                                "row_count": item.get("row_count"),
                            }
                        )
                    if cleaned:
                        safe_stage_update(
                            sp,
                            metadata={
                                "success": True,
                                "operation": "load_recent_history",
                                "source": "explicit",
                                "history_loaded": True,
                                "message_count": len(cleaned),
                            },
                        )
                        return cleaned

                if not session_id or not user_id:
                    safe_stage_update(
                        sp,
                        metadata={
                            "success": True,
                            "operation": "load_recent_history",
                            "source": "none",
                            "history_loaded": False,
                            "message_count": 0,
                        },
                    )
                    return []

                stmt = (
                    select(DBKBChatMessage)
                    .where(
                        DBKBChatMessage.session_id == session_id,
                        DBKBChatMessage.db_knowledgebase_id == kb_id,
                        DBKBChatMessage.tenant_id == tenant_id,
                        DBKBChatMessage.user_id == user_id,
                    )
                    .order_by(desc(DBKBChatMessage.position), desc(DBKBChatMessage.created_at))
                    .limit(limit_n)
                )
                res = await db.execute(stmt)
                recent = list(reversed(res.scalars().all()))
                history_out = [
                    {
                        "question": m.question,
                        "sql_query": m.sql_query,
                        "answer_text": m.answer_text,
                        "columns": m.columns or [],
                        "row_count": m.row_count,
                    }
                    for m in recent
                ]
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "load_recent_history",
                        "source": "db",
                        "history_loaded": bool(history_out),
                        "message_count": len(history_out),
                    },
                )
            except Exception as exc:
                op_exc = exc
                safe_stage_update(
                    sp,
                    metadata={
                        "success": False,
                        "operation": "load_recent_history",
                        "error_type": type(exc).__name__,
                    },
                )
        if op_exc is not None:
            raise op_exc
        return history_out

    @staticmethod
    def extract_tables_from_sql(sql_str: Optional[str], dialect: str = "postgres") -> List[str]:
        """Extract table names referenced by a prior SQL query."""
        if not sql_str or not sql_str.strip():
            return []
        tables: List[str] = []
        seen = set()
        try:
            parsed = sqlglot.parse_one(sql_str, read=dialect)
            for tbl in parsed.find_all(exp.Table):
                name = (tbl.name or "").strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    tables.append(name)
        except Exception:
            for match in re.findall(r"\b(?:FROM|JOIN)\s+[`\"\[]?([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)?)[`\"\]]?", sql_str, re.IGNORECASE):
                clean = match.split(".")[-1].strip()
                if clean and clean.lower() not in seen:
                    seen.add(clean.lower())
                    tables.append(clean)
        return tables

    @staticmethod
    def _is_explicit_standalone_query(user_query: str) -> bool:
        """Return True when `user_query` is clearly a self-contained new question."""
        q = (user_query or "").strip().lower()
        if not q:
            return False
        words = [w for w in re.split(r"\s+", q) if w]
        if len(words) < 3:
            return False

        # Reject queries containing explicit follow-up phrases, anaphora, or elliptical starters.
        if re.search(
            r"\b(it|its|that|those|these|them|they|their|his|her|him|he|she|above|previous|prior|too|also|instead|same)\b",
            q,
        ):
            return False
        if re.match(
            r"^(and|or|but|with|without|only|just|also|except|excluding|including|sorted|ordered|filtered|grouped|by|for|from|in|on|at|to|vs|versus)\b",
            q,
        ):
            return False
        followup_phrases = (
            "what about",
            "how about",
            "full description",
            "full detail",
            "more detail",
            "more info",
            "explain",
            "as well",
            "additionally",
            "for today",
            "for yesterday",
            "sort by",
            "order by",
            "filter by",
            "group by",
            "break down",
            "drill down",
            "add ",
            "exclude ",
            "without ",
            "only ",
        )
        if any(p in q for p in followup_phrases):
            return False

        return bool(
            re.match(
                r"^(list|show|get|find|give|fetch|display|retrieve|select|count|total|sum|average|avg|min|max|top|bottom|highest|lowest|most|least|compare|which|what|who|how\s+many|how\s+much)\b",
                q,
            )
        )

    @staticmethod
    def _heuristic_is_followup(user_query: str) -> bool:
        """Deterministic fallback check for short/elliptical follow-up queries."""
        q = (user_query or "").strip().lower()
        if not q:
            return False
        followup_cues = (
            "what about",
            "how about",
            "full description",
            "full detail",
            "more detail",
            "more info",
            "explain",
            "also show",
            "also include",
            "add ",
            "only ",
            "with ",
            "without ",
            "instead",
            "for today",
            "for yesterday",
            "last week",
            "last month",
            "same ",
            "that ",
            "those ",
            "them",
            "his ",
            "her ",
            "their ",
            "its ",
            "sort by",
            "order by",
            "filter by",
            "group by",
        )
        if any(q.startswith(cue) or f" {cue}" in q for cue in followup_cues):
            return True
        words = [w for w in re.split(r"\s+", q) if w]
        if len(words) <= 4 and not any(v in words for v in ("count", "total", "sum", "average", "avg", "list", "show", "find", "get")):
            return True
        if len(words) <= 4 and any(k in q for k in ("description", "details", "email", "status", "date", "hours", "comments", "notes")):
            return True
        return False

    @classmethod
    def _get_followup_client(cls, timeout_seconds: float = 8.0) -> AsyncOpenAI:
        settings = get_settings()
        return AsyncOpenAI(
            api_key=settings.deepinfra_api_key or "anonymous",
            base_url=settings.deepinfra_api_url or "https://api.deepinfra.com/v1/openai",
            timeout=timeout_seconds,
            max_retries=1,
        )

    @classmethod
    async def resolve_followup_with_last_turn(
        cls,
        user_query: str,
        history: Optional[List[Dict[str, Any]]],
        dialect: str = "postgres",
        model: Optional[str] = None,
    ) -> FollowupResolution:
        """
        Check ONLY the most recent turn (last query + last SQL) to decide whether
        `user_query` continues that conversation or starts a different topic.
        If it continues, produce a standalone contextualized query and return the
        last turn + its SQL tables.
        """
        with dbkb_stage_span(
            "dbkb_chat_session_followup_resolution",
            metadata={"operation": "resolve_followup", "has_history": bool(history)},
            omit_content=True,
        ) as sp:
            clean_query = (user_query or "").strip()
            settings = get_settings()
            if not clean_query or not history or not getattr(settings, "db_kb_chat_memory_enabled", True):
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "resolve_followup",
                        "resolution": "skipped",
                        "is_followup": False,
                        "llm_used": False,
                    },
                )
                return FollowupResolution(is_followup=False, effective_query=clean_query)

            if cls._is_explicit_standalone_query(clean_query):
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "resolve_followup",
                        "resolution": "standalone_fast_path",
                        "is_followup": False,
                        "llm_used": False,
                    },
                )
                logger.info(f"[DB_CHAT_MEMORY] Standalone query detected (skipping memory): '{clean_query}'")
                return FollowupResolution(is_followup=False, effective_query=clean_query)

            last_turn = history[-1]
            last_q = str(last_turn.get("question") or "").strip()
            last_sql = str(last_turn.get("sql_query") or "").strip()
            if not last_q:
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "resolve_followup",
                        "resolution": "skipped",
                        "is_followup": False,
                        "llm_used": False,
                    },
                )
                return FollowupResolution(is_followup=False, effective_query=clean_query)

            last_tables = cls.extract_tables_from_sql(last_sql, dialect=dialect)
            heuristic_flag = cls._heuristic_is_followup(clean_query)

            chosen_model = model or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
            prompt = (
                "Decide if the Current Question is a FOLLOW-UP / CONTINUATION of the Previous Turn, "
                "or a DIFFERENT / NEW standalone question.\n\n"
                f"Previous Question: {last_q}\n"
                f"Previous SQL: {last_sql[:500] if last_sql else '(none)'}\n"
                f"Current Question: {clean_query}\n\n"
                "Rules:\n"
                "- Only set is_followup=true if Current Question explicitly asks to refine/extend Previous Turn "
                "(e.g. 'full description', 'show email too', 'what about today?', 'only completed', 'for arun instead', "
                "or refers to 'it/that/those/them/their/his/her').\n"
                "- If Current Question is already self-contained (e.g. 'list top 4 product sales', 'show monthly revenue') "
                "without explicit reference/refinement words, set is_followup=false and standalone_query=Current Question — "
                "EVEN IF it queries the same table or topic. NEVER carry over old date filters, limits, or WHERE clauses into a new standalone query.\n"
                "- When is_followup=true, rewrite standalone_query as one clear self-contained question combining Previous Question + Current Question "
                "(keeping exact names, dates, and codes from Previous Question unless overridden by Current Question).\n\n"
                'Respond ONLY with valid JSON: {"is_followup": true/false, "standalone_query": "..."}'
            )

            try:
                client = cls._get_followup_client(timeout_seconds=8.0)
                resp = await asyncio.wait_for(
                    client.chat.completions.create(
                        model=chosen_model,
                        temperature=0.0,
                        max_tokens=160,
                        messages=[
                            {"role": "system", "content": "Classify database chat follow-ups and output ONLY JSON."},
                            {"role": "user", "content": prompt},
                        ],
                    ),
                    timeout=9.0,
                )
                raw = (resp.choices[0].message.content or "").strip()
                if "```" in raw:
                    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
                    raw = re.sub(r"\n?```$", "", raw).strip()
                parsed = json.loads(raw)
                is_followup = bool(parsed.get("is_followup"))
                standalone = str(parsed.get("standalone_query") or "").strip() or clean_query
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "resolve_followup",
                        "resolution": "llm",
                        "is_followup": is_followup,
                        "llm_used": True,
                        "target_table_count": len(last_tables) if is_followup else 0,
                    },
                )
                if is_followup:
                    logger.info(f"[DB_CHAT_MEMORY] Follow-up detected: '{clean_query}' -> '{standalone}'")
                    return FollowupResolution(
                        is_followup=True,
                        effective_query=standalone,
                        previous_turn=last_turn,
                        target_tables=last_tables,
                    )
                logger.info(f"[DB_CHAT_MEMORY] New standalone topic detected: '{clean_query}'")
                return FollowupResolution(is_followup=False, effective_query=clean_query)
            except Exception as exc:
                logger.debug(f"[DB_CHAT_MEMORY] LLM follow-up check skipped ({exc}); using heuristic={heuristic_flag}")
                safe_stage_update(
                    sp,
                    metadata={
                        "success": True,
                        "operation": "resolve_followup",
                        "resolution": "heuristic_fallback",
                        "is_followup": heuristic_flag,
                        "llm_used": True,
                        "error_type": type(exc).__name__,
                        "target_table_count": len(last_tables) if heuristic_flag else 0,
                    },
                )
                if heuristic_flag:
                    combined = f"{last_q} ({clean_query})"
                    return FollowupResolution(
                        is_followup=True,
                        effective_query=combined,
                        previous_turn=last_turn,
                        target_tables=last_tables,
                    )
                return FollowupResolution(is_followup=False, effective_query=clean_query)

    @staticmethod
    def format_conversation_history_block(history: Optional[List[Dict[str, Any]]]) -> str:
        """Format the last turn (question + SQL + brief summary) into a compact prompt block."""
        if not history:
            return ""
        turn = history[-1]
        q = str(turn.get("question") or "").strip()
        if not q:
            return ""
        sql = str(turn.get("sql_query") or "").strip()
        ans = str(turn.get("answer_text") or "").strip()
        if len(sql) > 500:
            sql = sql[:500] + "..."
        if len(ans) > 280:
            ans = ans[:280] + "..."
        lines: List[str] = [
            "PREVIOUS TURN MEMORY (The user is continuing from this immediate previous turn):",
            f"- Previous User Question: {q}",
        ]
        if sql:
            lines.append(f"- Previous Executed SQL: {sql}")
        if ans:
            lines.append(f"- Previous Answer Summary: {ans}")
        lines.append(
            "Reuse the previous SQL's tables, joins, and filters where appropriate, and update ONLY the columns/filters requested in the follow-up question."
        )
        return "\n".join(lines)
