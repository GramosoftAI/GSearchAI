"""Processing manager coordinating extraction, analysis, chunking, optional embeddings, and raw-byte cleanup."""

import asyncio
import logging
from typing import Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..context.context_manager import ContextManager, get_context_manager
from ..extractors.pdf_engine import PDFExtractionEngine
from ..intelligence.chunker import StructureAwareChunker
from ..schemas import DocumentStatus
from ..upload.handler import EphemeralUploadPayload
from .analyzer import DocumentAnalyzer
from .queue import BoundedProcessingQueue

logger = logging.getLogger(__name__)


class ProcessingManager:
    """Runs the ephemeral PDF pipeline with strict timeouts, state transitions, and guaranteed raw-byte disposal."""

    def __init__(
        self,
        context_manager: Optional[ContextManager] = None,
        config: Optional[InstantPDFConfig] = None,
    ):
        self.config = config or get_instant_pdf_config()
        self.context_manager = context_manager or get_context_manager()
        self.queue = BoundedProcessingQueue(self.config)
        self.extractor = PDFExtractionEngine(self.config)
        self.chunker = StructureAwareChunker(self.config)

    async def submit(self, doc_id: str, payload: EphemeralUploadPayload) -> None:
        async def _run() -> None:
            try:
                await asyncio.wait_for(
                    self._process_pipeline(doc_id, payload),
                    timeout=self.config.processing_timeout_seconds,
                )
            except asyncio.TimeoutError:
                await self.context_manager.update_context(
                    doc_id,
                    status=DocumentStatus.FAILED,
                    progress_pct=0,
                    error=f"PDF processing timed out after {int(self.config.processing_timeout_seconds)}s.",
                )
            except asyncio.CancelledError:
                await self.context_manager.update_context(
                    doc_id,
                    status=DocumentStatus.CANCELLED,
                    progress_pct=0,
                    error="Processing was cancelled.",
                )
                raise
            except Exception as exc:
                logger.error(f"[INSTANT_PDF_PROC] Processing failed for {doc_id}: {exc}")
                await self.context_manager.update_context(
                    doc_id,
                    status=DocumentStatus.FAILED,
                    progress_pct=0,
                    error=str(exc),
                )
            finally:
                # CRITICAL: Discard raw PDF bytes & remove any temporary file immediately
                payload.discard_raw_bytes()

        await self.queue.enqueue(doc_id, _run)

    async def cancel(self, doc_id: str) -> bool:
        return await self.queue.cancel(doc_id)

    async def shutdown(self) -> None:
        await self.queue.shutdown()

    async def _process_pipeline(self, doc_id: str, payload: EphemeralUploadPayload) -> None:
        ctx = await self.context_manager.update_context(
            doc_id, status=DocumentStatus.EXTRACTING, progress_pct=20
        )
        if ctx is None:
            raise RuntimeError(f"Missing ephemeral document context for doc_id={doc_id}")

        if self.config.privacy.can_use_external_embeddings():
            from app.core.llm.deepinfra_runtime import build_trusted_privacy_context

            build_trusted_privacy_context(
                request_id=f"instant-pdf-ingest-{doc_id}",
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                source_module="instant_pdf_ingestion",
                purpose="ephemeral_pdf_embedding",
            )

        ocr_pgw_ctx = None
        if self.config.privacy.can_use_vision_ocr():
            from app.core.llm.deepinfra_runtime import build_trusted_privacy_context

            ocr_pgw_ctx = build_trusted_privacy_context(
                request_id=f"instant-pdf-ocr-{doc_id}",
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                source_module="instant_pdf_ocr",
                purpose="ephemeral_pdf_ocr",
            )

        pdf_bytes = payload.read_bytes()
        await self.context_manager.save_original_pdf_bytes(
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            doc_id=doc_id,
            pdf_bytes=pdf_bytes,
        )
        extracted = await self.extractor.extract(pdf_bytes, payload.filename, privacy_context=ocr_pgw_ctx)

        # Discard raw PDF bytes from RAM as soon as extraction finishes
        payload.discard_raw_bytes()

        await self.context_manager.update_context(
            doc_id,
            status=DocumentStatus.ANALYZING,
            progress_pct=55,
            ocr_pages=extracted.ocr_pages,
        )

        analyzed = DocumentAnalyzer.analyze(extracted)
        chunks = self.chunker.chunk(doc_id, analyzed)

        await self.context_manager.update_context(
            doc_id,
            status=DocumentStatus.INDEXING,
            progress_pct=75,
            table_count=len(analyzed.tables),
        )

        has_embeddings = False
        if chunks and self.config.privacy.can_use_external_embeddings():
            has_embeddings = await self._compute_ephemeral_embeddings(chunks, doc_ctx=ctx, doc_id=doc_id)

        await self.context_manager.update_context(
            doc_id,
            status=DocumentStatus.READY,
            progress_pct=100,
            chunks=chunks,
            tables=analyzed.tables,
            has_embeddings=has_embeddings,
            error=None,
        )
        logger.info(
            f"[INSTANT_PDF_PROC] Ready doc_id={doc_id} pages={extracted.page_count} "
            f"chunks={len(chunks)} ocr_pages={len(extracted.ocr_pages)} embeddings={has_embeddings}"
        )

    @staticmethod
    async def _compute_ephemeral_embeddings(chunks, *, doc_ctx=None, doc_id: Optional[str] = None) -> bool:
        try:
            from app.core.llm.deepinfra import DeepInfraEmbeddingClient
            from app.core.llm.deepinfra_runtime import build_trusted_privacy_context

            pgw_ctx = build_trusted_privacy_context(
                request_id=f"instant-pdf-ingest-{doc_id or getattr(doc_ctx, 'doc_id', '')}",
                tenant_id=getattr(doc_ctx, "tenant_id", None),
                user_id=getattr(doc_ctx, "user_id", None),
                session_id=getattr(doc_ctx, "session_id", None),
                agent_id=getattr(doc_ctx, "agent_id", None),
                source_module="instant_pdf_ingestion",
                purpose="ephemeral_pdf_embedding",
            )
            client = DeepInfraEmbeddingClient()
            texts = [c.content for c in chunks]
            vectors = await client.generate_embeddings_batch(texts, privacy_context=pgw_ctx)
            if vectors and len(vectors) == len(chunks):
                for chunk, vec in zip(chunks, vectors):
                    chunk.embedding = vec
                return True
        except Exception as exc:
            from app.core.llm.gateway.exceptions import AIGatewayError
            if isinstance(exc, AIGatewayError):
                raise
            logger.warning(f"[INSTANT_PDF_PROC] Ephemeral embedding failed; using BM25-only fallback: {exc}")
        return False


_PROCESSING_MANAGER: Optional[ProcessingManager] = None


def get_processing_manager() -> ProcessingManager:
    global _PROCESSING_MANAGER
    if _PROCESSING_MANAGER is None:
        _PROCESSING_MANAGER = ProcessingManager()
    return _PROCESSING_MANAGER
