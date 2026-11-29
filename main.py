from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from auth import (
    clear_auth_cookie,
    is_auth_required,
    is_authenticated,
    require_auth,
    set_auth_cookie,
    verify_password,
)
from cache_manager import cleanup_cache, touch_cache_file
from config import BASE_DIR, settings
from database import Database
from jam import JamManager, JamRoom
from lyrics import get_lyrics
from mom import cleanup_mom_temp, create_mom_router
from providers import HybridProvider, LocalProvider, YTMusicProvider
from wave import WaveEngine

logger = logging.getLogger("squad_jam")

_precache_tasks: dict[str, asyncio.Task[None]] = {}
_wave_tasks: dict[str, asyncio.Task[None]] = {}
_wave_room_locks: dict[str, asyncio.Lock] = {}


def _run_cache_cleanup_sync() -> dict[str, float | int]:
    protected = jam_manager.get_active_track_ids() | db.get_pinned_ids()
    return cleanup_cache(
        cache_dir=settings.cache_dir,
        max_gb=settings.cache_max_gb,
        protected_files=protected,
    )


def schedule_cache_cleanup(_path: Path | None = None) -> None:
    """Schedule background LRU cache cleanup without blocking the event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _task() -> None:
        try:
            await asyncio.to_thread(_run_cache_cleanup_sync)
        except Exception as exc:
            logger.warning("Background cache cleanup failed: %s", exc)

    loop.create_task(_task())


# Decoupled components
local_provider = LocalProvider(music_dir=settings.local_music_dir)
yt_provider = YTMusicProvider(
    cache_dir=settings.cache_dir,
    on_download=schedule_cache_cleanup,
)
provider = HybridProvider(local_provider=local_provider, remote_provider=yt_provider)
db = Database(db_path=settings.db_path)
wave_engine = WaveEngine(provider=provider, db=db)


async def _precache_track(track_id: str) -> None:
    if track_id.startswith("local_"):
        return
    try:
        await provider.get_audio_file(track_id)
    except Exception as exc:
        logger.warning("Background pre-cache failed for %s: %s", track_id, exc)


def schedule_precache(track_id: str) -> None:
    """Schedule background pre-caching for an upcoming track if not already running."""
    if track_id.startswith("local_"):
        return
    existing = _precache_tasks.get(track_id)
    if existing is not None and not existing.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_precache_track(track_id))
    _precache_tasks[track_id] = task
    task.add_done_callback(lambda t: _precache_tasks.pop(track_id, None))


async def _fill_wave_room(room: JamRoom) -> None:
    lock = _wave_room_locks.setdefault(room.room_id, asyncio.Lock())
    async with lock:
        needed = 0
        if room.needs_wave_track():
            needed = 2 if room.current_index == -1 else 1
        if needed == 0:
            return

        seed = room.current_track or (room.queue[-1] if room.queue else None)
        exclude_ids = {str(t["id"]) for t in room.queue if t.get("id")}
        recent_tracks = room.get_recent_queue_tracks(5)
        user_name = room.get_active_wave_user()
        try:
            picked_list = await wave_engine.pick_next_tracks(
                user_name=user_name,
                seed_track=seed,
                mode=room.wave_mode,
                vibe=room.wave_vibe,
                exclude_ids=exclude_ids,
                recent_tracks=recent_tracks,
                count=needed,
            )
        except Exception as exc:
            logger.warning("WaveEngine error in room %s: %s", room.room_id, exc)
            return

        for picked in picked_list:
            if not room.needs_wave_track():
                break
            await room.add_track(
                picked,
                added_by="Своя Волна",
                play_now=(room.current_index == -1),
                raw_author=True,
            )


def schedule_wave_fill(room: JamRoom) -> None:
    """Schedule async Wave recommendation fill when room reaches the end of its queue."""
    existing = _wave_tasks.get(room.room_id)
    if existing is not None and not existing.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_fill_wave_room(room))
    _wave_tasks[room.room_id] = task
    task.add_done_callback(lambda t: _wave_tasks.pop(room.room_id, None))


def _schedule_event(user_name: str, track: dict[str, Any], event_type: str, listened_sec: float = 0.0) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _log() -> None:
        try:
            await asyncio.to_thread(db.log_event, user_name, track, event_type, listened_sec)
        except Exception as exc:
            logger.warning("Failed to log %s event: %s", event_type, exc)

    loop.create_task(_log())


def schedule_skip_early(user_name: str, track: dict[str, Any], listened_sec: float) -> None:
    """Persist early skip (2-20 sec) asynchronously without blocking WebSocket loop."""
    _schedule_event(user_name, track, "skip_early", listened_sec)


def schedule_track_start(user_name: str, track: dict[str, Any]) -> None:
    """Persist track start event asynchronously for listening history."""
    _schedule_event(user_name, track, "start", 0.0)


jam_manager = JamManager(
    on_precache_next=schedule_precache,
    on_wave_needed=schedule_wave_fill,
    on_skip_early=schedule_skip_early,
    on_track_start=schedule_track_start,
)


async def _periodic_cache_cleanup_loop() -> None:
    while True:
        await asyncio.sleep(1800)  # 30 minutes
        try:
            await asyncio.to_thread(_run_cache_cleanup_sync)
        except Exception as exc:
            logger.warning("Periodic cache cleanup failed: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await asyncio.to_thread(cleanup_mom_temp, settings.mom_temp_dir)
    await asyncio.to_thread(_run_cache_cleanup_sync)
    cleanup_task = asyncio.create_task(_periodic_cache_cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task


app = FastAPI(title="Squad Jam Player", version="0.8.1", lifespan=lifespan)

# /mom module (completely independent from squad password auth)
app.include_router(create_mom_router(provider))


class LoginPayload(BaseModel):
    password: str = ""


class TrackActionPayload(BaseModel):
    user_name: str = "Гость"
    track: dict[str, Any]
    listened_sec: float = 0.0


class PlaylistCreatePayload(BaseModel):
    name: str


class PlaylistAddTrackPayload(BaseModel):
    track: dict[str, Any]


class PlaylistImportPayload(BaseModel):
    name: str
    text: str


_AUDIO_MIME_TYPES = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
}


def _detect_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _AUDIO_MIME_TYPES:
        return _AUDIO_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _iter_file_range(path: Path, start: int, end: int, chunk_size: int = 65536) -> AsyncIterator[bytes]:
    async def _generator() -> AsyncIterator[bytes]:
        remaining = end - start + 1
        with path.open("rb") as f:
            f.seek(start)
            while remaining > 0:
                read_size = min(chunk_size, remaining)
                data = f.read(read_size)
                if not data:
                    break
                remaining -= len(data)
                yield data

    return _generator()


# --- Public routes ---


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html", media_type="text/html")


@app.get("/manifest.json")
async def manifest() -> JSONResponse:
    return JSONResponse(
        content={
            "name": "Squad Jam Player",
            "short_name": "Squad Jam",
            "description": "Synchronized music jam player for desktop and iPhone",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0b0d12",
            "theme_color": "#0b0d12",
            "orientation": "portrait-primary",
            "icons": [
                {
                    "src": "/icon.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any maskable",
                }
            ],
        },
        media_type="application/manifest+json",
    )


@app.get("/icon.svg")
async def icon_svg() -> Response:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<rect width="512" height="512" rx="112" fill="#0b0d12"/>'
        '<circle cx="256" cy="256" r="168" fill="#1db954" opacity="0.16"/>'
        '<path d="M292 140v182a54 54 0 1 1-36-50.9V178l116-28v132a54 54 0 1 1-36-50.9V140z" fill="#1db954"/>'
        "</svg>"
    )
    return Response(content=svg, media_type="image/svg+xml")


@app.post("/api/auth/login")
async def auth_login(payload: LoginPayload, request: Request, response: Response) -> JSONResponse:
    if not verify_password(payload.password):
        raise HTTPException(status_code=401, detail="Неверный пароль")
    res = JSONResponse(content={"ok": True})
    set_auth_cookie(res, request)
    return res


@app.get("/api/auth/status")
async def auth_status(request: Request) -> JSONResponse:
    return JSONResponse(
        content={
            "authenticated": is_authenticated(request),
            "auth_required": is_auth_required(),
        }
    )


@app.post("/api/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    res = JSONResponse(content={"ok": True})
    clear_auth_cookie(res, request)
    return res


# --- Protected Squad Jam API routes ---


@app.get("/api/search", dependencies=[Depends(require_auth)])
async def search_tracks(q: str = Query(..., min_length=1)) -> JSONResponse:
    try:
        results = await provider.search(q, limit=20)
        return JSONResponse(content={"tracks": [t.to_dict() for t in results]})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Search failed: {exc}") from exc


@app.get("/api/likes", dependencies=[Depends(require_auth)])
async def get_user_likes(user: str = Query("Гость")) -> JSONResponse:
    tracks = await asyncio.to_thread(db.get_likes, user)
    return JSONResponse(content={"tracks": tracks})


@app.post("/api/likes/toggle", dependencies=[Depends(require_auth)])
async def toggle_user_like(payload: TrackActionPayload) -> JSONResponse:
    if not payload.track.get("id") and not payload.track.get("external_id"):
        raise HTTPException(status_code=400, detail="Track id is required")
    liked = await asyncio.to_thread(db.toggle_like, payload.user_name, payload.track)
    likes = await asyncio.to_thread(db.get_likes, payload.user_name)
    return JSONResponse(content={"liked": liked, "tracks": likes})


@app.post("/api/dislike", dependencies=[Depends(require_auth)])
async def dislike_track(payload: TrackActionPayload) -> JSONResponse:
    if not payload.track.get("id") and not payload.track.get("external_id"):
        raise HTTPException(status_code=400, detail="Track id is required")
    await asyncio.to_thread(db.add_dislike, payload.user_name, payload.track, payload.listened_sec)
    if 2.0 <= payload.listened_sec <= 20.0:
        await asyncio.to_thread(
            db.log_event, payload.user_name, payload.track, "skip_early", payload.listened_sec
        )
    return JSONResponse(content={"ok": True})


@app.post("/api/events/finish", dependencies=[Depends(require_auth)])
async def log_finish_event(payload: TrackActionPayload) -> JSONResponse:
    if not payload.track.get("id") and not payload.track.get("external_id"):
        raise HTTPException(status_code=400, detail="Track id is required")
    await asyncio.to_thread(
        db.log_event, payload.user_name, payload.track, "finish", payload.listened_sec
    )
    return JSONResponse(content={"ok": True})


@app.get("/api/history", dependencies=[Depends(require_auth)])
async def get_listening_history(limit: int = Query(50, ge=1, le=200)) -> JSONResponse:
    tracks = await asyncio.to_thread(db.get_history, limit)
    return JSONResponse(content={"tracks": tracks})


@app.get("/api/lyrics/{track_id}", dependencies=[Depends(require_auth)])
async def fetch_track_lyrics(
    track_id: str,
    artist: str = Query(""),
    title: str = Query(""),
    duration: int | None = Query(None),
) -> JSONResponse:
    result = await get_lyrics(
        track_id=track_id,
        artist=artist,
        title=title,
        duration=duration,
        db=db,
    )
    return JSONResponse(content=result)


# --- Playlists API (protected) ---


@app.get("/api/playlists", dependencies=[Depends(require_auth)])
async def list_playlists() -> JSONResponse:
    playlists = await asyncio.to_thread(db.get_playlists)
    return JSONResponse(content={"playlists": playlists})


@app.get("/api/playlists/smart", dependencies=[Depends(require_auth)])
async def get_smart_playlists() -> JSONResponse:
    data = await asyncio.to_thread(db.get_smart_playlists)
    return JSONResponse(content=data)


@app.get("/api/stats/wrapped", dependencies=[Depends(require_auth)])
async def get_wrapped_stats(days: int = Query(30, ge=0, le=3650)) -> JSONResponse:
    stats = await asyncio.to_thread(db.get_wrapped_stats, days)
    return JSONResponse(content=stats)


@app.get("/api/cache/pins", dependencies=[Depends(require_auth)])
async def list_pinned_tracks() -> JSONResponse:
    pins = sorted(await asyncio.to_thread(db.get_pinned_ids))
    return JSONResponse(content={"pinned_ids": pins})


@app.post("/api/cache/pin/{track_id}", dependencies=[Depends(require_auth)])
async def toggle_pin_track(track_id: str) -> JSONResponse:
    pinned = await asyncio.to_thread(db.toggle_pin, track_id)
    if pinned and not track_id.startswith("local_"):
        schedule_precache(track_id)
    pins = sorted(await asyncio.to_thread(db.get_pinned_ids))
    return JSONResponse(content={"track_id": track_id, "pinned": pinned, "pinned_ids": pins})


@app.get("/api/local/tracks", dependencies=[Depends(require_auth)])
async def list_local_tracks() -> JSONResponse:
    tracks = await asyncio.to_thread(provider.get_local_tracks)
    return JSONResponse(content={"tracks": [t.to_dict() for t in tracks]})


@app.post("/api/local/rescan", dependencies=[Depends(require_auth)])
async def rescan_local_tracks() -> JSONResponse:
    tracks = await asyncio.to_thread(provider.rescan_local)
    return JSONResponse(content={"count": len(tracks), "tracks": [t.to_dict() for t in tracks]})


@app.get("/api/local/cover/{track_id}", dependencies=[Depends(require_auth)])
async def get_local_cover(track_id: str) -> Response:
    cover = provider.get_local_cover(track_id)
    if cover is not None:
        data, mime = cover
        return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})
    fallback_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">'
        '<rect width="256" height="256" rx="28" fill="#141821"/>'
        '<circle cx="128" cy="128" r="78" fill="#22d3ee" opacity="0.14"/>'
        '<path d="M148 64v94a28 28 0 1 1-18-26.2V84l60-15v68a28 28 0 1 1-18-26.2V64z" fill="#22d3ee"/>'
        '</svg>'
    )
    return Response(content=fallback_svg, media_type="image/svg+xml")


@app.post("/api/playlists", dependencies=[Depends(require_auth)])
async def create_playlist(payload: PlaylistCreatePayload) -> JSONResponse:
    try:
        playlist = await asyncio.to_thread(db.create_playlist, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(content={"playlist": playlist})


_IMPORT_LINE_PREFIX_RE = re.compile(r"^\s*(?:\d+\s*[\.\)\-:]\s*|[•\-\*]\s+)")


@app.post("/api/playlists/import", dependencies=[Depends(require_auth)])
async def import_playlist(payload: PlaylistImportPayload) -> JSONResponse:
    raw_lines = (payload.text or "").splitlines()
    cleaned_lines: list[str] = []
    for raw in raw_lines:
        cleaned = _IMPORT_LINE_PREFIX_RE.sub("", raw).strip()
        if cleaned:
            cleaned_lines.append(cleaned)
        if len(cleaned_lines) >= 100:
            break

    if not cleaned_lines:
        raise HTTPException(status_code=400, detail="Список треков пуст")

    try:
        playlist = await asyncio.to_thread(db.create_playlist, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sem = asyncio.Semaphore(3)

    async def _search_line(query: str) -> tuple[str, dict[str, Any] | None]:
        async with sem:
            try:
                found = await provider.search(query, limit=3)
                return query, (found[0].to_dict() if found else None)
            except Exception as exc:
                logger.warning("Playlist import search failed for %r: %s", query, exc)
                return query, None

    results = await asyncio.gather(*(_search_line(line) for line in cleaned_lines))

    added = 0
    not_found: list[str] = []
    for query, track_dict in results:
        if track_dict is None:
            not_found.append(query)
            continue
        was_added = await asyncio.to_thread(db.add_track_to_playlist, playlist["id"], track_dict)
        if was_added:
            added += 1

    all_playlists = await asyncio.to_thread(db.get_playlists)
    updated_pl = next((p for p in all_playlists if p["id"] == playlist["id"]), playlist)

    return JSONResponse(
        content={
            "playlist": updated_pl,
            "total": len(cleaned_lines),
            "added": added,
            "not_found": not_found,
        }
    )


@app.delete("/api/playlists/{playlist_id}", dependencies=[Depends(require_auth)])
async def delete_playlist(playlist_id: int) -> JSONResponse:
    deleted = await asyncio.to_thread(db.delete_playlist, playlist_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return JSONResponse(content={"ok": True})


@app.get("/api/playlists/{playlist_id}/tracks", dependencies=[Depends(require_auth)])
async def get_playlist_tracks(playlist_id: int) -> JSONResponse:
    exists = await asyncio.to_thread(db.playlist_exists, playlist_id)
    if not exists:
        raise HTTPException(status_code=404, detail="Playlist not found")
    tracks = await asyncio.to_thread(db.get_playlist_tracks, playlist_id)
    return JSONResponse(content={"tracks": tracks})


@app.post("/api/playlists/{playlist_id}/tracks", dependencies=[Depends(require_auth)])
async def add_playlist_track(playlist_id: int, payload: PlaylistAddTrackPayload) -> JSONResponse:
    if not payload.track.get("id") and not payload.track.get("external_id"):
        raise HTTPException(status_code=400, detail="Track id is required")
    try:
        added = await asyncio.to_thread(db.add_track_to_playlist, playlist_id, payload.track)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    tracks = await asyncio.to_thread(db.get_playlist_tracks, playlist_id)
    return JSONResponse(content={"added": added, "tracks": tracks})


@app.delete("/api/playlists/{playlist_id}/tracks/{track_id}", dependencies=[Depends(require_auth)])
async def remove_playlist_track(playlist_id: int, track_id: str) -> JSONResponse:
    exists = await asyncio.to_thread(db.playlist_exists, playlist_id)
    if not exists:
        raise HTTPException(status_code=404, detail="Playlist not found")
    removed = await asyncio.to_thread(db.remove_track_from_playlist, playlist_id, track_id)
    return JSONResponse(content={"removed": removed})


@app.get("/api/stream/{track_id}", dependencies=[Depends(require_auth)])
async def stream_track(track_id: str, request: Request) -> Response:
    try:
        audio_path = await provider.get_audio_file(track_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load track: {exc}") from exc

    if not audio_path.is_file():
        raise HTTPException(status_code=404, detail="Audio file not found")

    if not track_id.startswith("local_"):
        touch_cache_file(audio_path)

    file_size = audio_path.stat().st_size
    media_type = _detect_media_type(audio_path)
    range_header = request.headers.get("range")

    common_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400",
    }

    if not range_header:
        headers = {
            **common_headers,
            "Content-Length": str(file_size),
        }
        return StreamingResponse(
            _iter_file_range(audio_path, 0, file_size - 1),
            status_code=200,
            media_type=media_type,
            headers=headers,
        )

    # Parse Range: bytes=start-end (required for Safari audio seeking)
    if not range_header.startswith("bytes="):
        raise HTTPException(status_code=416, detail="Invalid Range header")

    range_spec = range_header.removeprefix("bytes=").split(",")[0].strip()
    start_str, _, end_str = range_spec.partition("-")

    try:
        if start_str == "":
            suffix_len = int(end_str)
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1
    except ValueError as exc:
        raise HTTPException(status_code=416, detail="Malformed Range header") from exc

    if start < 0 or end >= file_size or start > end:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    content_length = end - start + 1
    headers = {
        **common_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(content_length),
    }

    return StreamingResponse(
        _iter_file_range(audio_path, start, end),
        status_code=206,
        media_type=media_type,
        headers=headers,
    )


@app.websocket("/ws/jam/{room_id}")
async def jam_websocket(websocket: WebSocket, room_id: str, name: str = "") -> None:
    if not is_authenticated(websocket):
        await websocket.accept()
        await websocket.close(code=4401, reason="Unauthorized")
        return

    room = jam_manager.get_or_create_room(room_id)
    await room.connect(websocket, name=name)
    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("action") or data.get("type")
            sender_name = room.get_user_name(websocket)

            if action == "sync":
                await websocket.send_json(room.get_state())
            elif action == "set_name":
                await room.set_name(websocket, data.get("name"))
            elif action == "add":
                track = data.get("track")
                if isinstance(track, dict) and track.get("id"):
                    await room.add_track(
                        track,
                        added_by=sender_name,
                        play_now=bool(data.get("play_now", False)),
                    )
            elif action == "add_next":
                track = data.get("track")
                if isinstance(track, dict) and track.get("id"):
                    await room.add_next(track, added_by=sender_name)
            elif action == "add_many":
                tracks = data.get("tracks")
                if isinstance(tracks, list):
                    await room.add_many(
                        tracks,
                        added_by=sender_name,
                        shuffle=bool(data.get("shuffle", False)),
                    )
            elif action == "shuffle_queue":
                await room.shuffle_queue()
            elif action == "toggle_repeat":
                await room.toggle_repeat()
            elif action == "reaction":
                await room.send_reaction(websocket, str(data.get("emoji") or ""))
            elif action == "toggle_wave":
                await room.toggle_wave(
                    enabled=data.get("enabled"),
                    mode=data.get("mode"),
                    vibe=data.get("vibe"),
                    user_name=sender_name,
                )
            elif action == "play":
                pos = data.get("position")
                await room.play(float(pos) if pos is not None else None, actor=sender_name)
            elif action == "pause":
                pos = data.get("position")
                await room.pause(float(pos) if pos is not None else None)
            elif action == "seek":
                pos = data.get("position")
                if pos is not None:
                    await room.seek(float(pos))
            elif action == "next":
                from_dislike = bool(data.get("from_dislike", False))
                await room.next_track(skipped_by=sender_name, record_skip=not from_dislike)
            elif action == "dislike":
                current = room.current_track
                if current is not None:
                    listened = room.get_live_position()
                    await asyncio.to_thread(db.add_dislike, sender_name, current, listened)
                await room.next_track(skipped_by=sender_name, record_skip=True)
            elif action == "prev":
                await room.prev_track(actor=sender_name)
            elif action == "play_index":
                idx = data.get("index")
                if isinstance(idx, int):
                    await room.play_index(idx, actor=sender_name)
            elif action in ("remove_track", "remove"):
                idx = data.get("index")
                if isinstance(idx, int):
                    await room.remove_track(idx)
            elif action == "clear_queue":
                keep_current = bool(data.get("keep_current", True))
                await room.clear_queue(keep_current=keep_current)
            elif action == "track_ended":
                track_id = data.get("track_id")
                await room.next_track(
                    expected_track_id=track_id,
                    skipped_by=sender_name,
                    record_skip=False,
                )
            elif action == "ping":
                await websocket.send_json({"type": "pong", "state": room.get_state()})
    except WebSocketDisconnect:
        await room.disconnect(websocket)
    except Exception:
        await room.disconnect(websocket)
