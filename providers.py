from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import random
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import mutagen
import yt_dlp
from mutagen.flac import Picture
from ytmusicapi import YTMusic

from cache_manager import touch_cache_file
from config import APP_DIR


@dataclass(slots=True)
class TrackInfo:
    """Provider-agnostic track metadata."""

    id: str
    title: str
    artist: str
    album: str = ""
    duration: int = 0
    thumbnail: str = ""
    is_explicit: bool = False
    is_clean_or_edit: bool = False
    source: str = "unknown"
    is_local: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


Track = TrackInfo


class AudioProvider(ABC):
    """Abstract interface for music search, related recommendations, and audio caching."""

    @abstractmethod
    async def search(self, query: str, limit: int = 20) -> list[TrackInfo]:
        """Search for tracks and return normalized TrackInfo objects."""

    @abstractmethod
    async def get_related(self, track_id: str, limit: int = 15) -> list[TrackInfo]:
        """Return related/recommended tracks for a given seed track_id."""

    @abstractmethod
    async def get_audio_file(self, track_id: str) -> Path:
        """Ensure the track is cached locally and return the file path."""

    async def get_audio_path(self, track_id: str) -> Path:
        """Compatibility alias for get_audio_file."""
        return await self.get_audio_file(track_id)


_CLEAN_EDIT_PATTERN = re.compile(
    r"\b(clean(\s+version|\s+edit)?|radio\s+(edit|version|mix)|edited|censored)\b",
    re.IGNORECASE,
)

_LOCAL_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".wav", ".opus"}


def _parse_duration(duration_str: str | None, duration_seconds: int | None) -> int:
    if isinstance(duration_seconds, int) and duration_seconds >= 0:
        return duration_seconds
    if not duration_str:
        return 0
    parts = duration_str.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return 0


def _best_thumbnail(thumbnails: list[dict[str, Any]] | None) -> str:
    if not thumbnails:
        return ""
    best = max(thumbnails, key=lambda t: (t.get("width", 0) or 0) * (t.get("height", 0) or 0))
    return str(best.get("url", ""))


def _extract_embedded_cover(audio_file: Any) -> tuple[bytes, str] | None:
    if audio_file is None:
        return None
    try:
        # FLAC / Ogg FLAC pictures
        pictures = getattr(audio_file, "pictures", None)
        if pictures:
            pic = pictures[0]
            return bytes(pic.data), str(getattr(pic, "mime", "") or "image/jpeg")

        tags = getattr(audio_file, "tags", None)
        if not tags:
            return None

        # ID3 APIC frames (MP3)
        for key in tags.keys():
            if str(key).startswith("APIC"):
                frame = tags[key]
                data = getattr(frame, "data", None)
                if data:
                    return bytes(data), str(getattr(frame, "mime", "") or "image/jpeg")

        # MP4 / M4A covr atom
        if "covr" in tags and tags["covr"]:
            cov = tags["covr"][0]
            data = bytes(cov)
            mime = "image/png" if getattr(cov, "imageformat", None) == 14 else "image/jpeg"
            return data, mime

        # Vorbis / Opus metadata_block_picture
        if "metadata_block_picture" in tags and tags["metadata_block_picture"]:
            raw_b64 = tags["metadata_block_picture"][0]
            pic = Picture(base64.b64decode(raw_b64))
            return bytes(pic.data), str(pic.mime or "image/jpeg")
    except Exception:
        return None
    return None


class LocalProvider(AudioProvider):
    """Local FLAC/MP3/M4A/WAV/Opus library provider backed by mutagen."""

    def __init__(self, music_dir: str | Path = "local_music") -> None:
        self.music_dir = Path(music_dir)
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tracks: dict[str, tuple[TrackInfo, Path]] = {}
        self._covers: dict[str, tuple[bytes, str]] = {}
        self.scan()

    def scan(self) -> list[TrackInfo]:
        self.music_dir.mkdir(parents=True, exist_ok=True)
        new_tracks: dict[str, tuple[TrackInfo, Path]] = {}
        new_covers: dict[str, tuple[bytes, str]] = {}

        for file_path in sorted(self.music_dir.rglob("*")):
            if not file_path.is_file() or file_path.suffix.lower() not in _LOCAL_AUDIO_EXTS:
                continue
            try:
                rel = file_path.relative_to(self.music_dir).as_posix()
            except ValueError:
                rel = file_path.name
            track_id = "local_" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]

            title = file_path.stem
            artist = "Local Library"
            album = ""
            duration = 0
            cover_pair: tuple[bytes, str] | None = None

            try:
                audio_raw = mutagen.File(str(file_path), easy=False)
                audio_easy = mutagen.File(str(file_path), easy=True)
                if audio_raw is not None and getattr(audio_raw, "info", None):
                    duration = int(round(float(getattr(audio_raw.info, "length", 0) or 0)))
                if audio_easy is not None:
                    t_list = audio_easy.get("title")
                    a_list = audio_easy.get("artist")
                    al_list = audio_easy.get("album")
                    if t_list and str(t_list[0]).strip():
                        title = str(t_list[0]).strip()
                    if a_list and str(a_list[0]).strip():
                        artist = str(a_list[0]).strip()
                    if al_list and str(al_list[0]).strip():
                        album = str(al_list[0]).strip()
                cover_pair = _extract_embedded_cover(audio_raw)
            except Exception:
                pass

            if cover_pair is not None:
                new_covers[track_id] = cover_pair

            info = TrackInfo(
                id=track_id,
                title=title,
                artist=artist,
                album=album,
                duration=duration,
                thumbnail=f"/api/local/cover/{track_id}",
                is_explicit=False,
                is_clean_or_edit=False,
                source="local",
                is_local=True,
            )
            new_tracks[track_id] = (info, file_path)

        with self._lock:
            self._tracks = new_tracks
            self._covers = new_covers
            return [entry[0] for entry in self._tracks.values()]

    def get_all_tracks(self) -> list[TrackInfo]:
        with self._lock:
            return [entry[0] for entry in self._tracks.values()]

    def get_cover(self, track_id: str) -> tuple[bytes, str] | None:
        with self._lock:
            return self._covers.get(track_id)

    def get_track_info(self, track_id: str) -> TrackInfo | None:
        with self._lock:
            entry = self._tracks.get(track_id)
            return entry[0] if entry else None

    async def search(self, query: str, limit: int = 20) -> list[TrackInfo]:
        q = query.strip().lower()
        with self._lock:
            all_entries = list(self._tracks.values())
        if not q:
            return [t for t, _ in all_entries[:limit]]

        matches: list[TrackInfo] = []
        for info, path in all_entries:
            haystack = f"{info.title} {info.artist} {info.album} {path.stem}".lower()
            if q in haystack:
                matches.append(info)
                if len(matches) >= limit:
                    break
        return matches

    async def get_related(self, track_id: str, limit: int = 15) -> list[TrackInfo]:
        with self._lock:
            others = [info for tid, (info, _) in self._tracks.items() if tid != track_id]
        random.shuffle(others)
        return others[:limit]

    async def get_audio_file(self, track_id: str) -> Path:
        with self._lock:
            entry = self._tracks.get(track_id)
        if entry is None:
            raise FileNotFoundError(f"Local track {track_id} not found")
        path = entry[1]
        if not path.is_file():
            raise FileNotFoundError(f"Local audio file missing: {path}")
        return path


class YTMusicProvider(AudioProvider):
    """YouTube Music provider using ytmusicapi for search/radio and yt-dlp for caching."""

    def __init__(
        self,
        cache_dir: str | Path = "cache",
        on_download: Callable[[Path], Awaitable[None] | None] | None = None,
        cookies_file: str | Path | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cookies_file = (Path(cookies_file) if cookies_file else (APP_DIR / "cookies.txt")).resolve()
        self.ytm = YTMusic()
        self._on_download = on_download
        self._download_locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def _get_lock(self, track_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._download_locks.get(track_id)
            if lock is None:
                lock = asyncio.Lock()
                self._download_locks[track_id] = lock
            return lock

    def _find_cached_file(self, track_id: str) -> Path | None:
        for path in self.cache_dir.glob(f"{track_id}.*"):
            if path.is_file() and path.suffix.lower() not in {".part", ".ytdl", ".temp"}:
                return path
        return None

    def _normalize_and_sort_tracks(self, raw_items: list[dict[str, Any]]) -> list[TrackInfo]:
        tracks: list[tuple[int, int, TrackInfo]] = []
        for idx, item in enumerate(raw_items):
            video_id = item.get("videoId")
            if not video_id:
                continue

            title = str(item.get("title") or "Unknown Title")
            artists_list = item.get("artists") or []
            artist = ", ".join(
                str(a.get("name")) for a in artists_list if a.get("name")
            ) or "Unknown Artist"

            album_obj = item.get("album")
            album = str(album_obj.get("name", "")) if isinstance(album_obj, dict) else ""

            duration = _parse_duration(
                item.get("duration") or item.get("length"),
                item.get("duration_seconds"),
            )
            thumbnails = item.get("thumbnails") or item.get("thumbnail")
            thumbnail = _best_thumbnail(thumbnails if isinstance(thumbnails, list) else None)
            is_explicit = bool(item.get("isExplicit", False))
            is_clean_or_edit = bool(
                _CLEAN_EDIT_PATTERN.search(title) or _CLEAN_EDIT_PATTERN.search(album)
            )

            track = TrackInfo(
                id=str(video_id),
                title=title,
                artist=artist,
                album=album,
                duration=duration,
                thumbnail=thumbnail,
                is_explicit=is_explicit,
                is_clean_or_edit=is_clean_or_edit,
                source="ytmusic",
                is_local=False,
            )

            if is_clean_or_edit:
                tier = 2
            elif is_explicit:
                tier = 0
            else:
                tier = 1

            tracks.append((tier, idx, track))

        tracks.sort(key=lambda entry: (entry[0], entry[1]))
        return [entry[2] for entry in tracks]

    async def search(self, query: str, limit: int = 20) -> list[TrackInfo]:
        q = query.strip()
        if not q:
            return []

        raw_results = await asyncio.to_thread(
            self.ytm.search, q, filter="songs", limit=limit
        )
        return self._normalize_and_sort_tracks(raw_results or [])

    async def get_related(self, track_id: str, limit: int = 15) -> list[TrackInfo]:
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "", track_id)
        if not safe_id:
            return []

        playlist = await asyncio.to_thread(
            self.ytm.get_watch_playlist, videoId=safe_id, limit=limit
        )
        raw_tracks = (playlist or {}).get("tracks") or []
        filtered = [t for t in raw_tracks if t.get("videoId") and t.get("videoId") != safe_id]
        return self._normalize_and_sort_tracks(filtered)

    async def get_audio_file(self, track_id: str) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "", track_id)
        if not safe_id:
            raise ValueError("Invalid track ID")

        cached = self._find_cached_file(safe_id)
        if cached is not None:
            touch_cache_file(cached)
            return cached

        lock = await self._get_lock(safe_id)
        async with lock:
            cached = self._find_cached_file(safe_id)
            if cached is not None:
                touch_cache_file(cached)
                return cached

            await asyncio.to_thread(self._download_audio, safe_id)
            cached = self._find_cached_file(safe_id)
            if cached is None:
                raise FileNotFoundError(f"Failed to cache audio for track {safe_id}")
            touch_cache_file(cached)
            if self._on_download is not None:
                res = self._on_download(cached)
                if inspect.isawaitable(res):
                    await res
            return cached

    def _download_audio(self, track_id: str) -> None:
        url = f"https://music.youtube.com/watch?v={track_id}"
        outtmpl = str(self.cache_dir / f"{track_id}.%(ext)s")

        ydl_opts: dict[str, Any] = {
            "format": "bestaudio[ext=m4a]/bestaudio",
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 3,
            "fragment_retries": 3,
        }
        if self.cookies_file.is_file():
            ydl_opts["cookiefile"] = str(self.cookies_file.resolve())

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])


class HybridProvider(AudioProvider):
    """Combines LocalProvider (priority matches) with a remote AudioProvider (e.g. YTMusicProvider)."""

    def __init__(self, local_provider: LocalProvider, remote_provider: AudioProvider) -> None:
        self.local = local_provider
        self.remote = remote_provider

    async def search(self, query: str, limit: int = 20) -> list[TrackInfo]:
        local_task = self.local.search(query, limit=limit)
        remote_task = self.remote.search(query, limit=limit)
        local_results, remote_results = await asyncio.gather(
            local_task, remote_task, return_exceptions=True
        )

        combined: list[TrackInfo] = []
        if isinstance(local_results, list):
            combined.extend(local_results)
        if isinstance(remote_results, list):
            remaining = max(1, limit - len(combined)) if len(combined) < limit else limit
            combined.extend(remote_results[:remaining])
        return combined

    async def get_related(self, track_id: str, limit: int = 15) -> list[TrackInfo]:
        if track_id.startswith("local_"):
            info = self.local.get_track_info(track_id)
            local_rel = await self.local.get_related(track_id, limit=min(5, limit))
            remote_rel: list[TrackInfo] = []
            if info is not None:
                q = f"{info.artist} {info.title}".strip()
                try:
                    remote_rel = await self.remote.search(q, limit=limit)
                except Exception:
                    remote_rel = []
            return [*local_rel, *remote_rel][:limit]
        return await self.remote.get_related(track_id, limit=limit)

    async def get_audio_file(self, track_id: str) -> Path:
        if track_id.startswith("local_"):
            return await self.local.get_audio_file(track_id)
        return await self.remote.get_audio_file(track_id)

    def rescan_local(self) -> list[TrackInfo]:
        return self.local.scan()

    def get_local_tracks(self) -> list[TrackInfo]:
        return self.local.get_all_tracks()

    def get_local_cover(self, track_id: str) -> tuple[bytes, str] | None:
        return self.local.get_cover(track_id)
