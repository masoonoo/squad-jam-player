from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from database import Database

logger = logging.getLogger("squad_jam.lyrics")

_LRCLIB_GET_URL = "https://lrclib.net/api/get"
_LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"

_TITLE_JUNK_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:official\s*(?:music\s*)?(?:video|audio|visualizer)|"
    r"lyrics?(?:\s*video)?|audio|video|hd|4k|explicit|clean(?:\s*version)?|"
    r"remastered(?:\s*\d{4})?|radio\s*edit|visualizer|live)"
    r"[\)\]]",
    re.IGNORECASE,
)
_FEAT_RE = re.compile(r"\s*(?:\(|\[)?\b(?:feat\.?|ft\.?)\b[^)\]]*(?:\)|\])?", re.IGNORECASE)
_ARTIST_PRIMARY_RE = re.compile(r"\s*(?:,|&|\bfeat\.?\b|\bft\.?\b)\s*", re.IGNORECASE)


def clean_track_metadata(artist: str, title: str) -> tuple[str, str]:
    clean_title = _TITLE_JUNK_RE.sub("", title or "")
    clean_title = _FEAT_RE.sub("", clean_title)
    clean_title = re.sub(r"\s+", " ", clean_title).strip(" -")

    clean_artist = _ARTIST_PRIMARY_RE.split((artist or "").strip())[0].strip()
    return clean_artist or (artist or "").strip(), clean_title or (title or "").strip()


def _pick_best_search_item(items: list[dict[str, Any]], duration: int | None) -> dict[str, Any] | None:
    candidates = [
        item
        for item in items
        if isinstance(item, dict) and (item.get("syncedLyrics") or item.get("plainLyrics"))
    ]
    if not candidates:
        return None

    def _score(item: dict[str, Any]) -> tuple[int, float]:
        has_synced = 1 if item.get("syncedLyrics") else 0
        dur = item.get("duration")
        dur_diff = abs(float(dur) - float(duration)) if duration and dur else 0.0
        return (has_synced, -dur_diff)

    return max(candidates, key=_score)


async def get_lyrics(
    track_id: str,
    artist: str,
    title: str,
    duration: int | None = None,
    db: Database | None = None,
) -> dict[str, Any]:
    """Fetch synced/plain lyrics from SQLite cache or lrclib.net and cache the result."""
    cache_key = track_id
    if db is not None:
        cache_key = await asyncio.to_thread(
            db.resolve_internal_track_id, track_id, artist, title, int(duration or 0)
        )
        cached = await asyncio.to_thread(db.get_cached_lyrics, cache_key)
        if cached is not None:
            return cached

    clean_artist, clean_title = clean_track_metadata(artist, title)
    if not clean_title:
        return {"track_id": cache_key, "synced_lyrics": "", "plain_lyrics": "", "cached": False}

    synced_lyrics = ""
    plain_lyrics = ""
    should_cache = False

    headers = {"User-Agent": "SquadJamPlayer/0.6"}
    try:
        async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
            params: dict[str, Any] = {
                "artist_name": clean_artist,
                "track_name": clean_title,
            }
            if duration and duration > 0:
                params["duration"] = int(duration)

            resp = await client.get(_LRCLIB_GET_URL, params=params)
            if resp.status_code == 200:
                data = resp.json()
                synced_lyrics = str(data.get("syncedLyrics") or "").strip()
                plain_lyrics = str(data.get("plainLyrics") or "").strip()
                should_cache = True
            elif resp.status_code == 404:
                should_cache = True

            if not synced_lyrics and not plain_lyrics:
                search_params = {"q": f"{clean_artist} {clean_title}".strip()}
                s_resp = await client.get(_LRCLIB_SEARCH_URL, params=search_params)
                if s_resp.status_code == 200:
                    results = s_resp.json()
                    if isinstance(results, list):
                        best = _pick_best_search_item(results, duration)
                        if best is not None:
                            synced_lyrics = str(best.get("syncedLyrics") or "").strip()
                            plain_lyrics = str(best.get("plainLyrics") or "").strip()
                    should_cache = True
    except Exception as exc:
        logger.warning("lrclib lookup failed for %s - %s: %s", clean_artist, clean_title, exc)

    if db is not None and should_cache:
        await asyncio.to_thread(db.save_cached_lyrics, cache_key, synced_lyrics, plain_lyrics)

    return {
        "track_id": cache_key,
        "synced_lyrics": synced_lyrics,
        "plain_lyrics": plain_lyrics,
        "cached": False,
    }
