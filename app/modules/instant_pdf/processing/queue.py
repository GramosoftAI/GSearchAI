"""Bounded asynchronous processing queue with concurrency semaphore and cancellation."""

import asyncio
from dataclasses import dataclass, field
import logging
from typing import Awaitable, Callable, Dict, Optional

from ..config import InstantPDFConfig, get_instant_pdf_config
from ..exceptions import ProcessingQueueFullError

logger = logging.getLogger(__name__)


@dataclass
class QueuedJob:
    doc_id: str
    coro_factory: Callable[[], Awaitable[None]]
    cancelled: bool = False
    task: Optional[asyncio.Task] = field(default=None, repr=False)


class BoundedProcessingQueue:
    """Manages bounded worker execution so PDF extraction cannot overwhelm FastAPI workers."""

    def __init__(self, config: Optional[InstantPDFConfig] = None):
        self.config = config or get_instant_pdf_config()
        self._queue: asyncio.Queue[QueuedJob] = asyncio.Queue(maxsize=self.config.max_queue_size)
        self._semaphore = asyncio.Semaphore(self.config.max_concurrent_jobs)
        self._jobs: Dict[str, QueuedJob] = {}
        self._workers: list[asyncio.Task] = []
        self._started = False

    def ensure_started(self) -> None:
        if self._started:
            return
        self._started = True
        for idx in range(self.config.max_concurrent_jobs):
            t = asyncio.create_task(self._worker_loop(idx), name=f"instant_pdf_worker_{idx}")
            self._workers.append(t)

    async def enqueue(self, doc_id: str, coro_factory: Callable[[], Awaitable[None]]) -> None:
        self.ensure_started()
        job = QueuedJob(doc_id=doc_id, coro_factory=coro_factory)
        try:
            self._queue.put_nowait(job)
            self._jobs[doc_id] = job
        except asyncio.QueueFull as exc:
            raise ProcessingQueueFullError() from exc

    async def cancel(self, doc_id: str) -> bool:
        job = self._jobs.get(doc_id)
        if not job:
            return False
        job.cancelled = True
        if job.task and not job.task.done():
            job.task.cancel()
        return True

    async def shutdown(self) -> None:
        for job in list(self._jobs.values()):
            job.cancelled = True
            if job.task and not job.task.done():
                job.task.cancel()
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._jobs.clear()
        self._started = False

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            try:
                job = await self._queue.get()
                try:
                    if job.cancelled:
                        continue
                    async with self._semaphore:
                        if job.cancelled:
                            continue
                        job.task = asyncio.current_task()
                        await job.coro_factory()
                except asyncio.CancelledError:
                    logger.info(f"[INSTANT_PDF_QUEUE] Job {job.doc_id} cancelled on worker {worker_idx}.")
                except Exception as exc:
                    logger.error(f"[INSTANT_PDF_QUEUE] Unhandled error in job {job.doc_id}: {exc}")
                finally:
                    self._jobs.pop(job.doc_id, None)
                    self._queue.task_done()
            except asyncio.CancelledError:
                break
