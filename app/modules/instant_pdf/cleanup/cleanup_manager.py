"""Secure temporary directory creation, zero-overwrite deletion, and startup/shutdown sweeps."""

import atexit
import logging
import os
import shutil
import tempfile
import threading
from typing import Set

logger = logging.getLogger(__name__)


class CleanupManager:
    """Manages ephemeral temp directories and guarantees best-effort erasure."""

    _lock = threading.Lock()
    _active_dirs: Set[str] = set()
    _atexit_registered: bool = False

    @classmethod
    def _ensure_atexit(cls) -> None:
        if not cls._atexit_registered:
            atexit.register(cls.purge_all_temp_dirs)
            cls._atexit_registered = True

    @classmethod
    def create_ephemeral_dir(cls, prefix: str = "gsearch_ephem_") -> str:
        cls._ensure_atexit()
        path = tempfile.mkdtemp(prefix=prefix)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        with cls._lock:
            cls._active_dirs.add(path)
        return path

    @classmethod
    def _overwrite_and_unlink(cls, file_path: str) -> None:
        try:
            if os.path.isfile(file_path):
                size = os.path.getsize(file_path)
                if size > 0 and size <= 64 * 1024 * 1024:
                    with open(file_path, "r+b") as f:
                        f.seek(0)
                        f.write(b"\x00" * min(size, 1024 * 1024))
                        f.flush()
                os.unlink(file_path)
        except OSError:
            pass

    @classmethod
    def remove_temp_dir(cls, dir_path: str) -> None:
        if not dir_path:
            return
        with cls._lock:
            cls._active_dirs.discard(dir_path)
        if not os.path.exists(dir_path):
            return
        try:
            for root, _, files in os.walk(dir_path):
                for fname in files:
                    cls._overwrite_and_unlink(os.path.join(root, fname))
            shutil.rmtree(dir_path, ignore_errors=True)
        except Exception as exc:
            logger.warning(f"[INSTANT_PDF_CLEANUP] Failed to remove temp dir: {exc}")

    @classmethod
    def sweep_abandoned_temp_dirs(cls, prefix: str = "gsearch_ephem_") -> int:
        """Sweep abandoned ephemeral directories left by crashed processes on startup."""
        tmp_root = tempfile.gettempdir()
        removed = 0
        try:
            for entry in os.listdir(tmp_root):
                if entry.startswith(prefix):
                    full_path = os.path.join(tmp_root, entry)
                    if os.path.isdir(full_path):
                        with cls._lock:
                            if full_path in cls._active_dirs:
                                continue
                        cls.remove_temp_dir(full_path)
                        removed += 1
        except Exception as exc:
            logger.warning(f"[INSTANT_PDF_CLEANUP] Startup sweep warning: {exc}")
        if removed:
            logger.info(f"[INSTANT_PDF_CLEANUP] Swept {removed} abandoned temp directories.")
        return removed

    @classmethod
    def purge_all_temp_dirs(cls) -> None:
        with cls._lock:
            dirs = list(cls._active_dirs)
        for d in dirs:
            cls.remove_temp_dir(d)
