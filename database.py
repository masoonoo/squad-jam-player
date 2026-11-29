from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


class Database:
    """Thread-safe SQLite persistence for tracks, likes, dislikes, pins, playlists, lyrics, and events."""

    def __init__(self, db_path: str | Path = "jam_player.db") -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tracks (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    duration INTEGER NOT NULL DEFAULT 0,
                    cover TEXT NOT NULL DEFAULT '',
                    is_explicit INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    UNIQUE(source, external_id)
                );

                CREATE TABLE IF NOT EXISTS likes (
                    user_name TEXT NOT NULL,
                    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                    created_at REAL NOT NULL,
                    UNIQUE(user_name, track_id)
                );

                CREATE TABLE IF NOT EXISTS play_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_name TEXT NOT NULL,
                    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    listened_sec REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS disliked_tracks (
                    user_name TEXT NOT NULL,
                    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                    created_at REAL NOT NULL,
                    UNIQUE(user_name, track_id)
                );

                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (playlist_id, track_id)
                );

                CREATE TABLE IF NOT EXISTS lyrics_cache (
                    track_id TEXT PRIMARY KEY,
                    synced_lyrics TEXT NOT NULL DEFAULT '',
                    plain_lyrics TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS pinned_tracks (
                    track_id TEXT PRIMARY KEY,
                    pinned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_likes_user ON likes(user_name, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_user ON play_events(user_name, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_created ON play_events(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_disliked_user ON disliked_tracks(user_name);
                CREATE INDEX IF NOT EXISTS idx_playlist_tracks_pos ON playlist_tracks(playlist_id, position ASC);
                """
            )
            self._conn.commit()

    @staticmethod
    def _clean_user(user_name: str | None) -> str:
        name = (user_name or "").strip()
        return name[:24] if name else "Гость"

    @staticmethod
    def _row_to_track(r: sqlite3.Row) -> dict[str, Any]:
        ext_id = str(r["external_id"])
        source = str(r["source"])
        return {
            "id": ext_id,
            "db_id": r["db_id"],
            "source": source,
            "external_id": ext_id,
            "title": r["title"],
            "artist": r["artist"],
            "duration": int(r["duration"] or 0),
            "thumbnail": r["cover"],
            "cover": r["cover"],
            "is_explicit": bool(r["is_explicit"]),
            "is_local": source == "local" or ext_id.startswith("local_"),
        }

    def upsert_track(self, track: dict[str, Any]) -> str:
        """Insert or update a track and return its internal tracks.id."""
        external_id = str(track.get("external_id") or track.get("id") or "").strip()
        if not external_id:
            raise ValueError("Track must have an id or external_id")

        source = str(track.get("source") or ("local" if external_id.startswith("local_") else "ytmusic"))
        title = str(track.get("title") or "Unknown Title")
        artist = str(track.get("artist") or "Unknown Artist")
        duration = int(track.get("duration") or 0)
        cover = str(track.get("cover") or track.get("thumbnail") or "")
        is_explicit = 1 if track.get("is_explicit") else 0
        now = time.time()

        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM tracks WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            if row is not None:
                internal_id = str(row["id"])
                self._conn.execute(
                    """
                    UPDATE tracks
                    SET title = ?, artist = ?, duration = ?, cover = ?, is_explicit = ?
                    WHERE id = ?
                    """,
                    (title, artist, duration, cover, is_explicit, internal_id),
                )
            else:
                internal_id = uuid.uuid4().hex
                self._conn.execute(
                    """
                    INSERT INTO tracks (id, source, external_id, title, artist, duration, cover, is_explicit, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (internal_id, source, external_id, title, artist, duration, cover, is_explicit, now),
                )
            self._conn.commit()
            return internal_id

    def resolve_internal_track_id(
        self,
        track_id: str,
        artist: str = "",
        title: str = "",
        duration: int = 0,
    ) -> str:
        """Resolve an internal tracks.id from an internal ID or external_id."""
        tid = str(track_id).strip()
        if not tid:
            raise ValueError("track_id is required")
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM tracks WHERE id = ? OR external_id = ? LIMIT 1",
                (tid, tid),
            ).fetchone()
            if row is not None:
                return str(row["id"])
            if artist.strip() or title.strip():
                return self.upsert_track(
                    {
                        "id": tid,
                        "source": "local" if tid.startswith("local_") else "ytmusic",
                        "artist": artist.strip() or "Unknown Artist",
                        "title": title.strip() or "Unknown Title",
                        "duration": int(duration or 0),
                    }
                )
            return tid

    # --- Pin to Cache ---

    def toggle_pin(self, track_id: str) -> bool:
        """Toggle offline pin for track_id. Returns True if pinned, False if unpinned."""
        tid = str(track_id).strip()
        if not tid:
            raise ValueError("track_id is required")
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM pinned_tracks WHERE track_id = ?",
                (tid,),
            ).fetchone()
            if existing is not None:
                self._conn.execute("DELETE FROM pinned_tracks WHERE track_id = ?", (tid,))
                self._conn.commit()
                return False

            self._conn.execute(
                "INSERT INTO pinned_tracks (track_id) VALUES (?)",
                (tid,),
            )
            self._conn.commit()
            return True

    def set_pinned(self, track_id: str, pinned: bool = True) -> None:
        tid = str(track_id).strip()
        if not tid:
            return
        with self._lock:
            if pinned:
                self._conn.execute(
                    "INSERT OR IGNORE INTO pinned_tracks (track_id) VALUES (?)",
                    (tid,),
                )
            else:
                self._conn.execute("DELETE FROM pinned_tracks WHERE track_id = ?", (tid,))
            self._conn.commit()

    def get_pinned_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT track_id FROM pinned_tracks").fetchall()
            pinned = {str(r["track_id"]) for r in rows}
            if pinned:
                placeholders = ",".join("?" for _ in pinned)
                mapped = self._conn.execute(
                    f"SELECT external_id FROM tracks WHERE id IN ({placeholders})",
                    tuple(pinned),
                ).fetchall()
                for mr in mapped:
                    pinned.add(str(mr["external_id"]))
        return pinned

    # --- Likes / Dislikes / Events ---

    def toggle_like(self, user_name: str, track: dict[str, Any]) -> bool:
        user = self._clean_user(user_name)
        track_id = self.upsert_track(track)
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM likes WHERE user_name = ? AND track_id = ?",
                (user, track_id),
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "DELETE FROM likes WHERE user_name = ? AND track_id = ?",
                    (user, track_id),
                )
                self._conn.commit()
                return False

            self._conn.execute(
                "INSERT INTO likes (user_name, track_id, created_at) VALUES (?, ?, ?)",
                (user, track_id, time.time()),
            )
            self._conn.execute(
                "DELETE FROM disliked_tracks WHERE user_name = ? AND track_id = ?",
                (user, track_id),
            )
            self._conn.commit()
            return True

    def get_likes(self, user_name: str) -> list[dict[str, Any]]:
        user = self._clean_user(user_name)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                       t.duration, t.cover, t.is_explicit, l.created_at AS liked_at
                FROM likes l
                JOIN tracks t ON t.id = l.track_id
                WHERE l.user_name = ?
                ORDER BY l.created_at DESC
                """,
                (user,),
            ).fetchall()

        result = []
        for r in rows:
            item = self._row_to_track(r)
            item["liked_at"] = r["liked_at"]
            result.append(item)
        return result

    def add_dislike(self, user_name: str, track: dict[str, Any], listened_sec: float = 0.0) -> None:
        user = self._clean_user(user_name)
        track_id = self.upsert_track(track)
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO disliked_tracks (user_name, track_id, created_at)
                VALUES (?, ?, ?)
                """,
                (user, track_id, now),
            )
            self._conn.execute(
                "DELETE FROM likes WHERE user_name = ? AND track_id = ?",
                (user, track_id),
            )
            self._conn.execute(
                """
                INSERT INTO play_events (user_name, track_id, event_type, listened_sec, created_at)
                VALUES (?, ?, 'dislike', ?, ?)
                """,
                (user, track_id, float(listened_sec or 0.0), now),
            )
            self._conn.commit()

    def get_disliked_external_ids(self, user_name: str) -> set[str]:
        user = self._clean_user(user_name)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.external_id
                FROM disliked_tracks d
                JOIN tracks t ON t.id = d.track_id
                WHERE d.user_name = ?
                """,
                (user,),
            ).fetchall()
        return {str(r["external_id"]) for r in rows}

    def log_event(
        self,
        user_name: str,
        track: dict[str, Any],
        event_type: str,
        listened_sec: float = 0.0,
    ) -> None:
        if event_type not in {"start", "finish", "skip_early", "dislike"}:
            raise ValueError(f"Unsupported event_type: {event_type}")
        user = self._clean_user(user_name)
        track_id = self.upsert_track(track)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO play_events (user_name, track_id, event_type, listened_sec, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user, track_id, event_type, float(listened_sec or 0.0), time.time()),
            )
            self._conn.commit()

    def get_artist_scores(self, user_name: str) -> dict[str, float]:
        user = self._clean_user(user_name)
        scores: dict[str, float] = {}
        event_weights = {
            "finish": 1.0,
            "skip_early": -2.0,
            "dislike": -5.0,
        }

        with self._lock:
            like_rows = self._conn.execute(
                """
                SELECT t.artist
                FROM likes l
                JOIN tracks t ON t.id = l.track_id
                WHERE l.user_name = ?
                """,
                (user,),
            ).fetchall()
            for r in like_rows:
                artist = str(r["artist"] or "").strip()
                if artist:
                    scores[artist] = scores.get(artist, 0.0) + 3.0

            event_rows = self._conn.execute(
                """
                SELECT t.artist, e.event_type
                FROM play_events e
                JOIN tracks t ON t.id = e.track_id
                WHERE e.user_name = ?
                """,
                (user,),
            ).fetchall()
            for r in event_rows:
                artist = str(r["artist"] or "").strip()
                weight = event_weights.get(str(r["event_type"]), 0.0)
                if artist and weight != 0.0:
                    scores[artist] = scores.get(artist, 0.0) + weight

        return scores

    def get_recent_track_ids(self, limit: int = 30) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT t.external_id
                FROM play_events e
                JOIN tracks t ON t.id = e.track_id
                ORDER BY e.created_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [str(r["external_id"]) for r in rows]

    def get_history(self, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                       t.duration, t.cover, t.is_explicit, e.user_name, e.event_type, e.created_at AS played_at
                FROM play_events e
                JOIN tracks t ON t.id = e.track_id
                WHERE e.event_type IN ('start', 'finish')
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT ?
                """,
                (safe_limit * 5,),
            ).fetchall()

        history: list[dict[str, Any]] = []
        last_db_id: str | None = None
        for r in rows:
            db_id = str(r["db_id"])
            if db_id == last_db_id:
                continue
            last_db_id = db_id
            item = self._row_to_track(r)
            item["played_at"] = r["played_at"]
            item["user_name"] = r["user_name"]
            item["event_type"] = r["event_type"]
            history.append(item)
            if len(history) >= safe_limit:
                break
        return history

    # --- Wrapped Stats & Smart Playlists ---

    def get_wrapped_stats(self, days: int = 30) -> dict[str, Any]:
        cutoff = time.time() - (days * 86400) if days > 0 else 0.0
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.event_type, e.listened_sec, e.created_at,
                       t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                       t.duration, t.cover, t.is_explicit
                FROM play_events e
                JOIN tracks t ON t.id = e.track_id
                WHERE e.created_at >= ?
                ORDER BY e.created_at ASC, e.id ASC
                """,
                (cutoff,),
            ).fetchall()

        starts = 0
        finishes = 0
        total_sec = 0.0
        artist_counts: dict[str, int] = {}
        track_counts: dict[str, int] = {}
        track_meta: dict[str, dict[str, Any]] = {}
        hour_counts = [0] * 24

        last_counted_start: tuple[str, float] | None = None
        for r in rows:
            ev = str(r["event_type"])
            db_id = str(r["db_id"])
            artist = str(r["artist"] or "Unknown Artist")
            dur = float(r["duration"] or 0)
            listened = float(r["listened_sec"] or 0)
            ts = float(r["created_at"] or 0)

            if ev == "start":
                starts += 1
                last_counted_start = (db_id, ts)
                artist_counts[artist] = artist_counts.get(artist, 0) + 1
                track_counts[db_id] = track_counts.get(db_id, 0) + 1
                track_meta[db_id] = self._row_to_track(r)
                total_sec += min(dur, 120.0) if dur > 0 else 90.0
                if ts > 0:
                    hour_counts[datetime.fromtimestamp(ts).hour] += 1
            elif ev == "finish":
                finishes += 1
                # Avoid double counting plays if preceded directly by start of same track
                was_just_started = (
                    last_counted_start is not None
                    and last_counted_start[0] == db_id
                    and abs(ts - last_counted_start[1]) < max(dur + 120.0, 600.0)
                )
                if not was_just_started:
                    artist_counts[artist] = artist_counts.get(artist, 0) + 1
                    track_counts[db_id] = track_counts.get(db_id, 0) + 1
                    track_meta[db_id] = self._row_to_track(r)
                    total_sec += dur if dur > 0 else listened
                    if ts > 0:
                        hour_counts[datetime.fromtimestamp(ts).hour] += 1
                else:
                    # Replace initial 120s estimate with full track duration
                    if dur > 120.0:
                        total_sec += (dur - 120.0)
                last_counted_start = None
            elif ev == "skip_early":
                total_sec += max(0.0, min(listened, 20.0))

        total_plays = max(starts, sum(track_counts.values()))
        completion_rate = (
            min(100.0, round((finishes / starts) * 100.0, 1))
            if starts > 0
            else (100.0 if finishes > 0 else 0.0)
        )

        top_artists = [
            {"artist": name, "plays": cnt}
            for name, cnt in sorted(artist_counts.items(), key=lambda x: (-x[1], x[0]))[:5]
        ]

        top_tracks = []
        for db_id, cnt in sorted(track_counts.items(), key=lambda x: -x[1])[:5]:
            info = dict(track_meta[db_id])
            info["plays"] = cnt
            top_tracks.append(info)

        peak_hour = max(range(24), key=lambda h: hour_counts[h]) if any(hour_counts) else None

        return {
            "days": days,
            "total_plays": total_plays,
            "total_finishes": finishes,
            "total_minutes": round(total_sec / 60.0, 1),
            "total_hours": round(total_sec / 3600.0, 2),
            "completion_rate": completion_rate,
            "top_artists": top_artists,
            "top_tracks": top_tracks,
            "peak_hour": peak_hour,
            "active_hours": [{"hour": h, "plays": hour_counts[h]} for h in range(24)],
        }

    def get_smart_playlists(self) -> dict[str, Any]:
        now = time.time()
        week_ago = now - 7 * 86400
        two_weeks_ago = now - 14 * 86400

        with self._lock:
            repeat_rows = self._conn.execute(
                """
                SELECT t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                       t.duration, t.cover, t.is_explicit,
                       COUNT(e.id) AS play_count, MAX(e.created_at) AS last_played
                FROM play_events e
                JOIN tracks t ON t.id = e.track_id
                WHERE e.created_at >= ? AND e.event_type IN ('start', 'finish')
                GROUP BY t.id
                ORDER BY play_count DESC, last_played DESC
                LIMIT 20
                """,
                (week_ago,),
            ).fetchall()

            forgotten_rows = self._conn.execute(
                """
                SELECT t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                       t.duration, t.cover, t.is_explicit,
                       MAX(e.created_at) AS last_played,
                       MAX(l.created_at) AS liked_at
                FROM likes l
                JOIN tracks t ON t.id = l.track_id
                LEFT JOIN play_events e ON e.track_id = t.id AND e.event_type IN ('start', 'finish')
                GROUP BY t.id
                HAVING last_played IS NULL OR last_played < ?
                ORDER BY COALESCE(last_played, 0) ASC, liked_at ASC
                LIMIT 20
                """,
                (two_weeks_ago,),
            ).fetchall()

            # Fallback if all likes were played recently: take oldest-played likes
            if not forgotten_rows:
                forgotten_rows = self._conn.execute(
                    """
                    SELECT t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                           t.duration, t.cover, t.is_explicit,
                           MAX(e.created_at) AS last_played,
                           MAX(l.created_at) AS liked_at
                    FROM likes l
                    JOIN tracks t ON t.id = l.track_id
                    LEFT JOIN play_events e ON e.track_id = t.id AND e.event_type IN ('start', 'finish')
                    GROUP BY t.id
                    ORDER BY COALESCE(last_played, 0) ASC, liked_at ASC
                    LIMIT 20
                    """
                ).fetchall()

        repeat_tracks = []
        for r in repeat_rows:
            item = self._row_to_track(r)
            item["play_count"] = int(r["play_count"] or 0)
            repeat_tracks.append(item)

        forgotten_tracks = [self._row_to_track(r) for r in forgotten_rows]

        smart_list = [
            {
                "id": "smart_repeat_7d",
                "name": "🔥 На репите (7 дней)",
                "track_count": len(repeat_tracks),
                "cover_url": repeat_tracks[0]["thumbnail"] if repeat_tracks else "",
                "tracks": repeat_tracks,
            },
            {
                "id": "smart_forgotten",
                "name": "💎 Забытые хиты",
                "track_count": len(forgotten_tracks),
                "cover_url": forgotten_tracks[0]["thumbnail"] if forgotten_tracks else "",
                "tracks": forgotten_tracks,
            },
        ]
        return {
            "playlists": smart_list,
            "repeat_7d": repeat_tracks,
            "forgotten_hits": forgotten_tracks,
        }

    # --- Lyrics Cache ---

    def get_cached_lyrics(self, track_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT track_id, synced_lyrics, plain_lyrics, updated_at
                FROM lyrics_cache
                WHERE track_id = ?
                """,
                (str(track_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "track_id": str(row["track_id"]),
            "synced_lyrics": str(row["synced_lyrics"] or ""),
            "plain_lyrics": str(row["plain_lyrics"] or ""),
            "updated_at": str(row["updated_at"]),
            "cached": True,
        }

    def save_cached_lyrics(
        self,
        track_id: str,
        synced_lyrics: str,
        plain_lyrics: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO lyrics_cache (track_id, synced_lyrics, plain_lyrics, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (str(track_id), synced_lyrics or "", plain_lyrics or ""),
            )
            self._conn.commit()

    # --- Playlists ---

    def playlist_exists(self, playlist_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM playlists WHERE id = ?",
                (int(playlist_id),),
            ).fetchone()
        return row is not None

    def create_playlist(self, name: str) -> dict[str, Any]:
        clean_name = (name or "").strip()[:80]
        if not clean_name:
            raise ValueError("Playlist name cannot be empty")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO playlists (name) VALUES (?)",
                (clean_name,),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id, name, created_at FROM playlists WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "created_at": str(row["created_at"]),
            "track_count": 0,
            "cover_url": "",
        }

    def delete_playlist(self, playlist_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM playlists WHERE id = ?",
                (int(playlist_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_playlists(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    p.id,
                    p.name,
                    p.created_at,
                    COUNT(pt.track_id) AS track_count,
                    COALESCE(
                        (
                            SELECT t.cover
                            FROM playlist_tracks pt2
                            JOIN tracks t ON t.id = pt2.track_id
                            WHERE pt2.playlist_id = p.id
                            ORDER BY pt2.position ASC
                            LIMIT 1
                        ),
                        ''
                    ) AS cover_url
                FROM playlists p
                LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
                GROUP BY p.id
                ORDER BY p.created_at DESC, p.id DESC
                """
            ).fetchall()

        return [
            {
                "id": int(r["id"]),
                "name": str(r["name"]),
                "created_at": str(r["created_at"]),
                "track_count": int(r["track_count"] or 0),
                "cover_url": str(r["cover_url"] or ""),
            }
            for r in rows
        ]

    def get_playlist_tracks(self, playlist_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.id AS db_id, t.source, t.external_id, t.title, t.artist,
                       t.duration, t.cover, t.is_explicit, pt.position, pt.added_at
                FROM playlist_tracks pt
                JOIN tracks t ON t.id = pt.track_id
                WHERE pt.playlist_id = ?
                ORDER BY pt.position ASC
                """,
                (int(playlist_id),),
            ).fetchall()

        result = []
        for r in rows:
            item = self._row_to_track(r)
            item["position"] = int(r["position"])
            item["added_at"] = str(r["added_at"])
            result.append(item)
        return result

    def add_track_to_playlist(self, playlist_id: int, track: dict[str, Any]) -> bool:
        pid = int(playlist_id)
        with self._lock:
            if not self.playlist_exists(pid):
                raise LookupError("Playlist not found")
            internal_id = self.upsert_track(track)
            existing = self._conn.execute(
                "SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                (pid, internal_id),
            ).fetchone()
            if existing is not None:
                return False

            pos_row = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM playlist_tracks WHERE playlist_id = ?",
                (pid,),
            ).fetchone()
            next_pos = int(pos_row["next_pos"]) if pos_row is not None else 0
            self._conn.execute(
                "INSERT INTO playlist_tracks (playlist_id, track_id, position) VALUES (?, ?, ?)",
                (pid, internal_id, next_pos),
            )
            self._conn.commit()
            return True

    def remove_track_from_playlist(self, playlist_id: int, track_id: str) -> bool:
        pid = int(playlist_id)
        tid = str(track_id).strip()
        if not tid:
            return False
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
                (pid, tid),
            )
            if cur.rowcount == 0:
                cur = self._conn.execute(
                    """
                    DELETE FROM playlist_tracks
                    WHERE playlist_id = ?
                      AND track_id IN (SELECT id FROM tracks WHERE external_id = ?)
                    """,
                    (pid, tid),
                )
            self._conn.commit()
            return cur.rowcount > 0
