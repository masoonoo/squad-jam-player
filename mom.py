from __future__ import annotations

import asyncio
import logging
import re
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask

from config import BASE_DIR, settings
from providers import AudioProvider

logger = logging.getLogger("squad_jam.mom")

_FORBIDDEN_FILENAME_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def sanitize_filename_part(value: str, fallback: str = "") -> str:
    cleaned = _FORBIDDEN_FILENAME_CHARS.sub(" ", value or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or fallback


def build_mp3_filename(artist: str, title: str, track_id: str) -> str:
    safe_artist = sanitize_filename_part(artist)
    safe_title = sanitize_filename_part(title)
    if safe_artist and safe_title:
        base = f"{safe_artist} - {safe_title}"
    elif safe_title:
        base = safe_title
    elif safe_artist:
        base = safe_artist
    else:
        base = sanitize_filename_part(track_id, "track")
    return f"{base[:150]}.mp3"


def cleanup_mom_temp(temp_dir: Path | None = None) -> int:
    """Remove leftover temporary MP3 files on startup."""
    target = temp_dir or settings.mom_temp_dir
    target.mkdir(parents=True, exist_ok=True)
    removed = 0
    for item in target.iterdir():
        if item.is_file():
            try:
                item.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _remove_file_quietly(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def create_mom_router(provider: AudioProvider) -> APIRouter:
    router = APIRouter()

    @router.get("/mom")
    async def mom_index() -> FileResponse:
        return FileResponse(BASE_DIR / "mom.html", media_type="text/html")

    @router.get("/mom/manifest.json")
    async def mom_manifest() -> JSONResponse:
        return JSONResponse(
            content={
                "name": "Музыка — Скачать",
                "short_name": "Музыка",
                "description": "Простой поиск и скачивание песен в MP3",
                "start_url": "/mom",
                "display": "standalone",
                "background_color": "#f8fafc",
                "theme_color": "#2563eb",
                "orientation": "portrait-primary",
                "icons": [
                    {
                        "src": "/mom/icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                        "purpose": "any maskable",
                    }
                ],
            },
            media_type="application/manifest+json",
        )

    @router.get("/mom/icon.svg")
    async def mom_icon() -> Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
            '<rect width="512" height="512" rx="112" fill="#2563eb"/>'
            '<path d="M296 132v188a56 56 0 1 1-38-53V172l120-30v136a56 56 0 1 1-38-53V132z" fill="#ffffff"/>'
            "</svg>"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @router.get("/api/mom/search")
    async def mom_search(q: str = Query(..., min_length=1)) -> JSONResponse:
        try:
            tracks = await provider.search(q, limit=20)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Ошибка поиска: {exc}") from exc

        clean_tracks = [
            {
                "id": t.id,
                "title": t.title,
                "artist": t.artist,
                "duration": t.duration,
                "thumbnail": t.thumbnail,
            }
            for t in tracks
        ]
        return JSONResponse(content={"tracks": clean_tracks})

    @router.get("/api/mom/download/{track_id}")
    async def mom_download(
        track_id: str,
        title: str = Query(""),
        artist: str = Query(""),
    ) -> FileResponse:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise HTTPException(
                status_code=503,
                detail="На сервере не установлен ffmpeg для конвертации в MP3.",
            )

        try:
            source_path = await provider.get_audio_file(track_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Не удалось скачать трек: {exc}") from exc

        settings.mom_temp_dir.mkdir(parents=True, exist_ok=True)
        temp_mp3 = settings.mom_temp_dir / f"{uuid.uuid4().hex}.mp3"

        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(source_path),
            "-vn",
            "-acodec",
            "libmp3lame",
            "-ab",
            "256k",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-id3v2_version",
            "3",
        ]
        if title.strip():
            cmd.extend(["-metadata", f"title={title.strip()}"])
        if artist.strip():
            cmd.extend(["-metadata", f"artist={artist.strip()}"])
        cmd.append(str(temp_mp3))

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr_bytes = await proc.communicate()
        except FileNotFoundError as exc:
            _remove_file_quietly(temp_mp3)
            raise HTTPException(
                status_code=503,
                detail="На сервере не установлен ffmpeg для конвертации в MP3.",
            ) from exc
        except Exception as exc:
            _remove_file_quietly(temp_mp3)
            raise HTTPException(status_code=500, detail=f"Ошибка запуска ffmpeg: {exc}") from exc

        if proc.returncode != 0 or not temp_mp3.is_file():
            _remove_file_quietly(temp_mp3)
            err_tail = stderr_bytes.decode("utf-8", errors="ignore")[-300:]
            logger.warning("ffmpeg conversion failed for %s: %s", track_id, err_tail)
            raise HTTPException(status_code=500, detail="Ошибка конвертации аудио в MP3.")

        download_name = build_mp3_filename(artist, title, track_id)
        ascii_fallback = re.sub(r"[^\x20-\x7e]", "_", download_name)
        if ascii_fallback.strip("_.") == "mp3":
            ascii_fallback = f"{sanitize_filename_part(track_id, 'track')}.mp3"
        encoded_utf8 = quote(download_name)

        return FileResponse(
            path=temp_mp3,
            media_type="audio/mpeg",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_utf8}"
                )
            },
            background=BackgroundTask(_remove_file_quietly, temp_mp3),
        )

    return router
