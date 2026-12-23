"""
Restart-safe, multi-worker-compatible OS temporary store for agent-scoped ephemeral PDFs.

Stores temporary context and original PDF bytes strictly under an isolated OS temp folder
with strict TTL expiration and explicit deletion — never touching PostgreSQL, Neo4j, or S3.
"""

import logging
import os
import pickle
import re
import shutil
import tempfile
import time
from typing import List, Optional

from .lifecycle import EphemeralDocumentContext

logger = logging.getLogger(__name__)

_SAFE_SEG_RE = re.compile(r"[^A-Za-z0-9._\-]")


def _safe_seg(val: str) -> str:
    return _SAFE_SEG_RE.sub("_", str(val or "default"))[:120]


class AgentTempStore:
    """File-backed ephemeral temporary store scoped by (tenant_id, user_id, agent_id, doc_id)."""

    def __init__(self, root_dir_name: str = "gsearch_agent_ephem", base_dir: Optional[str] = None):
        self.root_dir = base_dir or os.path.join(tempfile.gettempdir(), root_dir_name)
        os.makedirs(self.root_dir, mode=0o700, exist_ok=True)

    def _doc_dir(self, tenant_id: str, user_id: str, agent_id: str, doc_id: str) -> str:
        return os.path.join(
            self.root_dir,
            _safe_seg(tenant_id),
            _safe_seg(user_id),
            _safe_seg(agent_id),
            _safe_seg(doc_id),
        )

    def _agent_dir(self, tenant_id: str, user_id: str, agent_id: str) -> str:
        return os.path.join(
            self.root_dir,
            _safe_seg(tenant_id),
            _safe_seg(user_id),
            _safe_seg(agent_id),
        )

    def save_context(self, ctx: EphemeralDocumentContext) -> None:
        doc_dir = self._doc_dir(ctx.tenant_id, ctx.user_id, ctx.agent_id, ctx.doc_id)
        os.makedirs(doc_dir, mode=0o700, exist_ok=True)
        ctx_path = os.path.join(doc_dir, "context.pkl")
        tmp_path = os.path.join(doc_dir, "context.pkl.tmp")
        with open(tmp_path, "wb") as f:
            pickle.dump(ctx, f)
        os.replace(tmp_path, ctx_path)

    def save_pdf_bytes(
        self, tenant_id: str, user_id: str, agent_id: str, doc_id: str, pdf_bytes: bytes
    ) -> None:
        doc_dir = self._doc_dir(tenant_id, user_id, agent_id, doc_id)
        os.makedirs(doc_dir, mode=0o700, exist_ok=True)
        pdf_path = os.path.join(doc_dir, "original.pdf")
        tmp_path = os.path.join(doc_dir, "original.pdf.tmp")
        with open(tmp_path, "wb") as f:
            f.write(pdf_bytes)
        os.replace(tmp_path, pdf_path)

    def load_pdf_bytes(
        self, tenant_id: str, user_id: str, agent_id: str, doc_id: str
    ) -> Optional[bytes]:
        pdf_path = os.path.join(self._doc_dir(tenant_id, user_id, agent_id, doc_id), "original.pdf")
        if not os.path.isfile(pdf_path):
            return None
        try:
            with open(pdf_path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def load_context_by_id(
        self, doc_id: str, tenant_id: str, user_id: str, agent_id: Optional[str] = None
    ) -> Optional[EphemeralDocumentContext]:
        user_dir = os.path.join(self.root_dir, _safe_seg(tenant_id), _safe_seg(user_id))
        if not os.path.isdir(user_dir):
            return None

        candidate_agents = [_safe_seg(agent_id)] if agent_id else os.listdir(user_dir)
        for ag in candidate_agents:
            ctx_path = os.path.join(user_dir, ag, _safe_seg(doc_id), "context.pkl")
            if os.path.isfile(ctx_path):
                try:
                    with open(ctx_path, "rb") as f:
                        ctx: EphemeralDocumentContext = pickle.load(f)
                    if ctx.is_expired():
                        self.delete_doc(ctx.tenant_id, ctx.user_id, ctx.agent_id, ctx.doc_id)
                        return None
                    return ctx
                except Exception as exc:
                    logger.debug(f"[AGENT_TEMP_STORE] Failed to load context {doc_id}: {exc}")
        return None

    def list_agent_contexts(
        self, tenant_id: str, user_id: str, agent_id: str
    ) -> List[EphemeralDocumentContext]:
        ag_dir = self._agent_dir(tenant_id, user_id, agent_id)
        if not os.path.isdir(ag_dir):
            return []
        results: List[EphemeralDocumentContext] = []
        now = time.time()
        for entry in os.listdir(ag_dir):
            ctx_path = os.path.join(ag_dir, entry, "context.pkl")
            if not os.path.isfile(ctx_path):
                continue
            try:
                with open(ctx_path, "rb") as f:
                    ctx: EphemeralDocumentContext = pickle.load(f)
                if ctx.is_expired(now):
                    self.delete_doc(tenant_id, user_id, agent_id, ctx.doc_id)
                else:
                    results.append(ctx)
            except Exception:
                continue
        results.sort(key=lambda c: c.created_at)
        return results

    def delete_doc(self, tenant_id: str, user_id: str, agent_id: str, doc_id: str) -> None:
        doc_dir = self._doc_dir(tenant_id, user_id, agent_id, doc_id)
        if os.path.isdir(doc_dir):
            shutil.rmtree(doc_dir, ignore_errors=True)

    def delete_agent(self, tenant_id: str, user_id: str, agent_id: str) -> int:
        ag_dir = self._agent_dir(tenant_id, user_id, agent_id)
        if not os.path.isdir(ag_dir):
            return 0
        count = len([d for d in os.listdir(ag_dir) if os.path.isdir(os.path.join(ag_dir, d))])
        shutil.rmtree(ag_dir, ignore_errors=True)
        return count

    def sweep_expired(self) -> int:
        if not os.path.isdir(self.root_dir):
            return 0
        removed = 0
        now = time.time()
        for root, dirs, files in os.walk(self.root_dir):
            if "context.pkl" in files:
                ctx_path = os.path.join(root, "context.pkl")
                try:
                    with open(ctx_path, "rb") as f:
                        ctx: EphemeralDocumentContext = pickle.load(f)
                    if ctx.is_expired(now):
                        shutil.rmtree(root, ignore_errors=True)
                        removed += 1
                except Exception:
                    shutil.rmtree(root, ignore_errors=True)
                    removed += 1
        return removed
