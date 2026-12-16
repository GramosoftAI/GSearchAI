"""Background TTL reaper for expired ephemeral PDF contexts."""

import asyncio
import logging
from typing import Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..context.context_manager import ContextManager

logger = logging.getLogger(__name__)


class TTLReaper:
    """Periodically purges expired ephemeral documents without blocking active queries."""

    def __init__(
        self,
        context_manager: ContextManager,
        config: Optional[InstantPDFConfig] = None,
    ):
        self.context_manager = context_manager
        self.config = config or get_instant_pdf_config()
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="instant_pdf_ttl_reaper")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=float(self.config.reaper_interval_seconds),
                )
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            try:
                purged = await self.context_manager.purge_expired()
                if purged:
                    logger.info(f"[INSTANT_PDF_REAPER] Purged {purged} expired ephemeral document(s).")
            except Exception as exc:
                logger.warning(f"[INSTANT_PDF_REAPER] Error during purge cycle: {exc}")
