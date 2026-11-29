from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("squad_jam.cache")

_IGNORED_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp"}
_cleanup_lock = threading.Lock()


def touch_cache_file(path: Path) -> None:
    """Update file mtime/atime so LRU tracking reflects recent playback."""
    try:
        os.utime(path, None)
    except OSError:
        pass


def _is_audio_cache_file(path: Path) -> bool:
    if not path.is_file():
        return False
    suffix = path.suffix.lower()
    if suffix in _IGNORED_SUFFIXES:
        return False
    if path.name.endswith(".part") or path.name.endswith(".ytdl"):
        return False
    return True


def _is_protected(path: Path, protected_files: set[str]) -> bool:
    if not protected_files:
        return False
    return path.name in protected_files or path.stem in protected_files


def cleanup_cache(
    cache_dir: str | Path,
    max_gb: float,
    protected_files: set[str] | None = None,
    min_age_seconds: int = 600,
) -> dict[str, float | int]:
    """
    Enforce LRU cache disk limit with 85% hysteresis and active/recent file protection.
    Returns stats dict: removed_files, freed_bytes, remaining_bytes.
    """
    cache_path = Path(cache_dir)
    if not cache_path.exists() or max_gb <= 0:
        return {"removed_files": 0, "freed_bytes": 0, "remaining_bytes": 0}

    protected = set(protected_files or set())
    max_bytes = int(max_gb * 1024 * 1024 * 1024)
    target_bytes = int(max_bytes * 0.85)
    now = time.time()

    with _cleanup_lock:
        entries: list[tuple[Path, int, float]] = []
        total_bytes = 0

        for item in cache_path.iterdir():
            if not _is_audio_cache_file(item):
                continue
            try:
                stat = item.stat()
            except OSError:
                continue
            total_bytes += stat.st_size
            entries.append((item, stat.st_size, stat.st_mtime))

        if total_bytes <= max_bytes:
            return {
                "removed_files": 0,
                "freed_bytes": 0,
                "remaining_bytes": total_bytes,
            }

        # Protect active tracks and files accessed/modified less than 10 minutes ago
        candidates = [
            (item, size, mtime)
            for item, size, mtime in entries
            if not _is_protected(item, protected) and (now - mtime) >= min_age_seconds
        ]
        candidates.sort(key=lambda entry: entry[2])

        removed_files = 0
        freed_bytes = 0

        for item, size, _ in candidates:
            if total_bytes <= target_bytes:
                break
            try:
                item.unlink()
                total_bytes -= size
                freed_bytes += size
                removed_files += 1
            except (PermissionError, OSError):
                continue

        if removed_files > 0:
            freed_mb = freed_bytes / (1024 * 1024)
            remaining_mb = total_bytes / (1024 * 1024)
            msg = (
                f"Cache cleanup: removed {removed_files} file(s), "
                f"freed {freed_mb:.2f} MB (remaining {remaining_mb:.2f} MB)"
            )
            logger.info(msg)
            print(msg)

        return {
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "remaining_bytes": total_bytes,
        }
