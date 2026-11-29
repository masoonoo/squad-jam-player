from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Callable

from fastapi import WebSocket


def _sanitize_name(name: str | None) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        return "Гость"
    return cleaned[:24]


class JamRoom:
    """Synchronized playback room for multiple WebSocket listeners."""

    def __init__(
        self,
        room_id: str,
        on_precache_next: Callable[[str], None] | None = None,
        on_wave_needed: Callable[[JamRoom], None] | None = None,
        on_skip_early: Callable[[str, dict[str, Any], float], None] | None = None,
        on_track_start: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.room_id = room_id
        self.queue: list[dict[str, Any]] = []
        self.played_history: list[dict[str, Any]] = []
        self.current_index: int = -1
        self.is_playing: bool = False
        self.position: float = 0.0
        self.updated_at: float = time.time()
        self.connections: dict[WebSocket, str] = {}
        self.wave_enabled: bool = False
        self.wave_mode: str = "flow"
        self.wave_vibe: str = "any"
        self.wave_user: str = "Гость"
        self.repeat_one: bool = False
        self._lock = asyncio.Lock()
        self._reaction_times: dict[WebSocket, list[float]] = {}
        self._on_precache_next = on_precache_next
        self._on_wave_needed = on_wave_needed
        self._on_skip_early = on_skip_early
        self._on_track_start = on_track_start

    @property
    def current_track(self) -> dict[str, Any] | None:
        if 0 <= self.current_index < len(self.queue):
            return self.queue[self.current_index]
        return None

    @property
    def next_queued_track(self) -> dict[str, Any] | None:
        next_idx = self.current_index + 1
        if self.current_index >= 0 and 0 <= next_idx < len(self.queue):
            return self.queue[next_idx]
        return None

    def needs_wave_track(self) -> bool:
        """Return True when Wave is enabled and queue has no upcoming track after current_index."""
        if not self.wave_enabled:
            return False
        return self.current_index == -1 or self.current_index >= len(self.queue) - 1

    def _schedule_next_precache(self) -> None:
        if self._on_precache_next is None:
            return
        next_track = self.next_queued_track
        if next_track and next_track.get("id"):
            self._on_precache_next(str(next_track["id"]))

    def _trigger_wave_if_needed(self) -> None:
        if self._on_wave_needed is not None and self.needs_wave_track():
            self._on_wave_needed(self)

    def _notify_track_start(self, user_name: str | None = None) -> None:
        if self._on_track_start is None:
            return
        track = self.current_track
        if track and track.get("id"):
            actor = user_name or self.get_active_wave_user()
            self._on_track_start(actor, dict(track))

    def _push_played_history(self, track: dict[str, Any] | None) -> None:
        """Record the previous track in played_history (bounded to 20 entries)."""
        if not track or not track.get("id"):
            return
        tid = str(track["id"])
        if self.played_history and str(self.played_history[-1].get("id")) == tid:
            return
        self.played_history.append(dict(track))
        if len(self.played_history) > 20:
            self.played_history = self.played_history[-20:]

    def get_live_position(self) -> float:
        """Calculate current playback position in seconds using server time."""
        track = self.current_track
        if track is None:
            return 0.0
        if not self.is_playing:
            return max(0.0, self.position)
        elapsed = max(0.0, time.time() - self.updated_at)
        live_pos = self.position + elapsed
        duration = float(track.get("duration") or 0)
        if duration > 0 and live_pos > duration:
            return duration
        return live_pos

    def get_state(self) -> dict[str, Any]:
        users = list(self.connections.values())
        return {
            "type": "state",
            "room_id": self.room_id,
            "queue": self.queue,
            "current_index": self.current_index,
            "current_track": self.current_track,
            "is_playing": self.is_playing,
            "position": self.position,
            "live_position": self.get_live_position(),
            "server_time": time.time(),
            "listeners": len(users),
            "users": users,
            "wave_enabled": self.wave_enabled,
            "wave_mode": self.wave_mode,
            "wave_vibe": self.wave_vibe,
            "repeat_one": self.repeat_one,
        }

    async def connect(self, websocket: WebSocket, name: str | None = None) -> None:
        await websocket.accept()
        async with self._lock:
            clean = _sanitize_name(name)
            self.connections[websocket] = clean
            if self.wave_user == "Гость" and clean != "Гость":
                self.wave_user = clean
        await self.broadcast_state()

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self.connections.pop(websocket, None)
            self._reaction_times.pop(websocket, None)
        await self.broadcast_state()

    async def send_reaction(self, websocket: WebSocket, emoji: str) -> bool:
        """Broadcast an animated reaction emoji with a per-user rate limit (max 3/sec)."""
        clean_emoji = (emoji or "").strip()[:8]
        if not clean_emoji:
            return False

        now = time.time()
        async with self._lock:
            sender = self.connections.get(websocket, "Гость")
            times = [t for t in self._reaction_times.get(websocket, []) if (now - t) < 1.0]
            if len(times) >= 3:
                self._reaction_times[websocket] = times
                return False
            times.append(now)
            self._reaction_times[websocket] = times
            sockets = list(self.connections.keys())

        payload = {
            "type": "reaction",
            "emoji": clean_emoji,
            "sender": sender,
        }
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                pass
        return True

    def get_recent_queue_tracks(self, limit: int = 5) -> list[dict[str, Any]]:
        """Return current track followed by preceding tracks in the queue (most recent first)."""
        if not self.queue:
            return []
        idx = self.current_index if self.current_index >= 0 else len(self.queue) - 1
        result: list[dict[str, Any]] = []
        for i in range(idx, -1, -1):
            result.append(self.queue[i])
            if len(result) >= limit:
                break
        return result

    async def set_name(self, websocket: WebSocket, name: str | None) -> None:
        async with self._lock:
            if websocket in self.connections:
                clean = _sanitize_name(name)
                self.connections[websocket] = clean
                if clean != "Гость":
                    self.wave_user = clean
        await self.broadcast_state()

    def get_user_name(self, websocket: WebSocket) -> str:
        return self.connections.get(websocket, "Гость")

    def get_active_wave_user(self) -> str:
        if self.wave_user and self.wave_user != "Гость":
            return self.wave_user
        for u in self.connections.values():
            if u != "Гость":
                return u
        return "Гость"

    async def broadcast_state(self) -> None:
        state = self.get_state()
        dead: list[WebSocket] = []
        for ws in list(self.connections.keys()):
            try:
                await ws.send_json(state)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self.connections.pop(ws, None)

    async def add_track(
        self,
        track: dict[str, Any],
        added_by: str = "Гость",
        play_now: bool = False,
        raw_author: bool = False,
    ) -> None:
        author = added_by if raw_author else _sanitize_name(added_by)
        track_entry = {**track, "added_by": author}
        async with self._lock:
            prev_track = self.current_track
            self.queue.append(track_entry)
            if play_now or self.current_index == -1:
                if (
                    play_now
                    and prev_track is not None
                    and str(prev_track.get("id") or "") != str(track_entry.get("id") or "")
                ):
                    self._push_played_history(prev_track)
                self.current_index = len(self.queue) - 1
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(author)
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def add_next(self, track: dict[str, Any], added_by: str = "Гость") -> None:
        author = _sanitize_name(added_by)
        track_entry = {**track, "added_by": author}
        async with self._lock:
            if self.current_index == -1 or not self.queue:
                self.queue.append(track_entry)
                self.current_index = len(self.queue) - 1
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(author)
            else:
                insert_idx = min(self.current_index + 1, len(self.queue))
                self.queue.insert(insert_idx, track_entry)
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def add_many(
        self,
        tracks: list[dict[str, Any]],
        added_by: str = "Гость",
        shuffle: bool = False,
    ) -> None:
        author = _sanitize_name(added_by)
        entries = [
            {**t, "added_by": author}
            for t in tracks
            if isinstance(t, dict) and t.get("id")
        ]
        if not entries:
            return
        if shuffle:
            random.shuffle(entries)

        async with self._lock:
            was_idle = self.current_index == -1 or not self.queue
            self.queue.extend(entries)
            if was_idle:
                self.current_index = 0
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(author)
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def shuffle_queue(self) -> None:
        async with self._lock:
            if len(self.queue) <= 1:
                return
            current = self.current_track
            if current is not None:
                rest = [t for idx, t in enumerate(self.queue) if idx != self.current_index]
                random.shuffle(rest)
                self.queue = [current, *rest]
                self.current_index = 0
            else:
                random.shuffle(self.queue)
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def toggle_repeat(self) -> None:
        async with self._lock:
            self.repeat_one = not self.repeat_one
        await self.broadcast_state()

    async def toggle_wave(
        self,
        enabled: bool | None = None,
        mode: str | None = None,
        vibe: str | None = None,
        user_name: str | None = None,
    ) -> None:
        async with self._lock:
            if enabled is None:
                self.wave_enabled = not self.wave_enabled
            else:
                self.wave_enabled = bool(enabled)
            if mode in {"flow", "discovery", "favorites"}:
                self.wave_mode = mode
            if vibe in {"any", "gym", "focus", "chill"}:
                self.wave_vibe = vibe
            if user_name:
                clean = _sanitize_name(user_name)
                if clean != "Гость":
                    self.wave_user = clean
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def play(self, position: float | None = None, actor: str | None = None) -> None:
        async with self._lock:
            started_new = False
            if self.current_track is None:
                if self.queue:
                    self.current_index = 0
                    self.position = 0.0
                    started_new = True
                else:
                    self._trigger_wave_if_needed()
                    return
            elif position is not None:
                self.position = max(0.0, float(position))
            else:
                self.position = self.get_live_position()
            self.is_playing = True
            self.updated_at = time.time()
            if started_new:
                self._notify_track_start(actor)
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def pause(self, position: float | None = None) -> None:
        async with self._lock:
            if position is not None:
                self.position = max(0.0, float(position))
            else:
                self.position = self.get_live_position()
            self.is_playing = False
            self.updated_at = time.time()
        await self.broadcast_state()

    async def seek(self, position: float) -> None:
        async with self._lock:
            if self.current_track is None:
                return
            duration = float(self.current_track.get("duration") or 0)
            target = max(0.0, float(position))
            if duration > 0:
                target = min(target, duration)
            self.position = target
            self.updated_at = time.time()
        await self.broadcast_state()

    async def next_track(
        self,
        expected_track_id: str | None = None,
        skipped_by: str | None = None,
        record_skip: bool = False,
    ) -> None:
        async with self._lock:
            if expected_track_id is not None:
                current = self.current_track
                if current is None or current.get("id") != expected_track_id:
                    return

                if self.repeat_one:
                    self.position = 0.0
                    self.updated_at = time.time()
                    self.is_playing = True
                    self._notify_track_start(skipped_by)
                    await self._broadcast_locked_safe()
                    return

            if record_skip and skipped_by and self.current_track is not None:
                listened = self.get_live_position()
                if 2.0 <= listened <= 20.0 and self._on_skip_early is not None:
                    self._on_skip_early(skipped_by, dict(self.current_track), listened)

            if not self.queue:
                self.current_index = -1
                self.is_playing = False
                self.position = 0.0
                self.updated_at = time.time()
            elif self.current_index + 1 < len(self.queue):
                prev_track = self.current_track
                if prev_track is not None:
                    self._push_played_history(prev_track)
                self.current_index += 1
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(skipped_by)
            else:
                self.is_playing = False
                self.position = 0.0
                self.updated_at = time.time()
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def _broadcast_locked_safe(self) -> None:
        state = self.get_state()
        for ws in list(self.connections.keys()):
            try:
                await ws.send_json(state)
            except Exception:
                self.connections.pop(ws, None)

    async def prev_track(self, actor: str | None = None) -> None:
        async with self._lock:
            if not self.queue and not self.played_history:
                return

            if self.current_track is not None and self.get_live_position() > 3.0:
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(actor)
                self._schedule_next_precache()
                self._trigger_wave_if_needed()
            elif self.played_history:
                prev_entry = self.played_history.pop()
                prev_id = str(prev_entry.get("id") or "")
                cur_track = self.current_track

                if (
                    self.current_index > 0
                    and str(self.queue[self.current_index - 1].get("id") or "") == prev_id
                ):
                    self.current_index -= 1
                elif cur_track is not None and 0 <= self.current_index < len(self.queue):
                    cur_removed = self.queue.pop(self.current_index)
                    self.queue = [t for t in self.queue if str(t.get("id") or "") != prev_id]
                    self.queue.insert(0, cur_removed)
                    self.queue.insert(0, prev_entry)
                    self.current_index = 0
                else:
                    self.queue = [t for t in self.queue if str(t.get("id") or "") != prev_id]
                    self.queue.insert(0, prev_entry)
                    self.current_index = 0

                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(actor)
                self._schedule_next_precache()
                self._trigger_wave_if_needed()
            else:
                if self.current_index > 0:
                    self.current_index -= 1
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(actor)
                self._schedule_next_precache()
                self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def play_index(self, index: int, actor: str | None = None) -> None:
        async with self._lock:
            if 0 <= index < len(self.queue):
                if index != self.current_index and self.current_track is not None:
                    self._push_played_history(self.current_track)
                self.current_index = index
                self.position = 0.0
                self.updated_at = time.time()
                self.is_playing = True
                self._notify_track_start(actor)
                self._schedule_next_precache()
                self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def remove_track(self, index: int) -> None:
        async with self._lock:
            if not (0 <= index < len(self.queue)):
                return
            self.queue.pop(index)
            if not self.queue:
                self.current_index = -1
                self.is_playing = False
                self.position = 0.0
            elif index < self.current_index:
                self.current_index -= 1
            elif index == self.current_index:
                if self.current_index >= len(self.queue):
                    self.current_index = len(self.queue) - 1
                    self.is_playing = False
                else:
                    self._notify_track_start()
                self.position = 0.0
            self.updated_at = time.time()
            self._schedule_next_precache()
            self._trigger_wave_if_needed()
        await self.broadcast_state()

    async def clear_queue(self, keep_current: bool = True) -> None:
        async with self._lock:
            current = self.current_track
            if keep_current and current is not None and len(self.queue) > 1:
                self.queue = [current]
                self.current_index = 0
            else:
                self.queue = []
                self.current_index = -1
                self.is_playing = False
                self.position = 0.0
                self.updated_at = time.time()
            self._trigger_wave_if_needed()
        await self.broadcast_state()


class JamManager:
    """Manages active Jam rooms by room_id."""

    def __init__(
        self,
        on_precache_next: Callable[[str], None] | None = None,
        on_wave_needed: Callable[[JamRoom], None] | None = None,
        on_skip_early: Callable[[str, dict[str, Any], float], None] | None = None,
        on_track_start: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._rooms: dict[str, JamRoom] = {}
        self._on_precache_next = on_precache_next
        self._on_wave_needed = on_wave_needed
        self._on_skip_early = on_skip_early
        self._on_track_start = on_track_start

    def get_active_track_ids(self) -> set[str]:
        """Return track IDs currently playing or queued next in active rooms."""
        active: set[str] = set()
        for room in self._rooms.values():
            if not room.connections and not room.is_playing:
                continue
            if room.current_track and room.current_track.get("id"):
                active.add(str(room.current_track["id"]))
            if room.next_queued_track and room.next_queued_track.get("id"):
                active.add(str(room.next_queued_track["id"]))
        return active

    def get_or_create_room(self, room_id: str) -> JamRoom:
        clean_id = room_id.strip() or "main"
        room = self._rooms.get(clean_id)
        if room is None:
            room = JamRoom(
                clean_id,
                on_precache_next=self._on_precache_next,
                on_wave_needed=self._on_wave_needed,
                on_skip_early=self._on_skip_early,
                on_track_start=self._on_track_start,
            )
            self._rooms[clean_id] = room
        return room
