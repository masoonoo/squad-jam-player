from __future__ import annotations

import asyncio
import random
import re
from typing import Any

from database import Database
from providers import AudioProvider, TrackInfo

_PRIMARY_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:,|&|\bfeat\.?\b|\bft\.?\b)\s*",
    re.IGNORECASE,
)

_VIBE_CONFIG: dict[str, dict[str, Any]] = {
    "gym": {
        "queries": [
            "phonk workout",
            "hype hip hop workout",
            "hard rock gym",
            "drift phonk",
            "trap workout",
        ],
        "boost_words": (
            "phonk", "workout", "gym", "drift", "remix", "rage", "hype",
            "rock", "metal", "hip-hop", "rap", "trap", "hard", "bass",
        ),
        "penalty_words": ("lofi", "ambient", "sleep", "piano", "meditation", "acoustic", "slowed"),
    },
    "focus": {
        "queries": [
            "instrumental electronic focus",
            "synthwave darksynth",
            "deep house instrumental",
            "cyberpunk electronic",
            "electronic beats",
        ],
        "boost_words": (
            "instrumental", "electronic", "synth", "house", "techno", "beat",
            "cyber", "focus", "ost", "soundtrack", "mix",
        ),
        "penalty_words": ("live", "karaoke", "acoustic"),
    },
    "chill": {
        "queries": [
            "lofi chill beats",
            "night chill ambient",
            "late night r&b",
            "chillhop atmospheric",
            "slowed chill",
        ],
        "boost_words": (
            "lofi", "lo-fi", "chill", "ambient", "slow", "night", "dream",
            "soft", "soul", "r&b", "acoustic", "rain",
        ),
        "penalty_words": ("phonk", "metal", "hardstyle", "screamo", "earrape"),
    },
}


def normalize_primary_artist(artist_name: str | None) -> str:
    """Normalize primary artist name by stripping collaborators and whitespace."""
    raw = (artist_name or "").strip().lower()
    if not raw:
        return ""
    return _PRIMARY_ARTIST_SPLIT_RE.split(raw)[0].strip()


def _artist_score(artist_name: str, artist_scores: dict[str, float]) -> float:
    if not artist_name or not artist_scores:
        return 0.0
    lower_map = {k.lower(): v for k, v in artist_scores.items()}
    full_key = artist_name.strip().lower()
    if full_key in lower_map:
        return lower_map[full_key]
    parts = [p.strip().lower() for p in artist_name.split(",") if p.strip()]
    matched = [lower_map[p] for p in parts if p in lower_map]
    return sum(matched) / len(matched) if matched else 0.0


def _vibe_adjustment(track_dict: dict[str, Any], vibe: str) -> float:
    cfg = _VIBE_CONFIG.get(vibe)
    if not cfg:
        return 0.0
    text = f"{track_dict.get('title', '')} {track_dict.get('artist', '')} {track_dict.get('album', '')}".lower()
    adj = 0.0
    if any(w in text for w in cfg["boost_words"]):
        adj += 3.0
    if any(w in text for w in cfg["penalty_words"]):
        adj -= 4.0
    if vibe == "gym" and track_dict.get("is_explicit"):
        adj += 1.0
    return adj


class WaveEngine:
    """Provider-agnostic Multi-Seed recommendation engine ("Своя Волна 2.0") with Artist Cooldown & Vibes."""

    def __init__(self, provider: AudioProvider, db: Database) -> None:
        self.provider = provider
        self.db = db

    def _build_seed_pool(
        self,
        seed_track: dict[str, Any] | None,
        likes: list[dict[str, Any]],
        history: list[dict[str, Any]],
        vibe: str = "any",
    ) -> list[dict[str, Any]]:
        seeds: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        used_artists: set[str] = set()

        if seed_track and seed_track.get("id"):
            seeds.append(seed_track)
            used_ids.add(str(seed_track["id"]))
            pa = normalize_primary_artist(seed_track.get("artist"))
            if pa:
                used_artists.add(pa)

        extra_pool: list[dict[str, Any]] = []
        if likes:
            likes_copy = list(likes)
            random.shuffle(likes_copy)
            extra_pool.extend(likes_copy)
        if history:
            hist_copy = list(history[:25])
            random.shuffle(hist_copy)
            extra_pool.extend(hist_copy)

        # Prefer tracks matching selected vibe first
        if vibe in _VIBE_CONFIG and extra_pool:
            extra_pool.sort(key=lambda t: _vibe_adjustment(t, vibe), reverse=True)

        for candidate in extra_pool:
            if len(seeds) >= 3:
                break
            cid = str(candidate.get("id") or "")
            if not cid or cid in used_ids:
                continue
            pa = normalize_primary_artist(candidate.get("artist"))
            if pa and pa in used_artists:
                continue
            seeds.append(candidate)
            used_ids.add(cid)
            if pa:
                used_artists.add(pa)

        return seeds

    async def pick_next_tracks(
        self,
        user_name: str,
        seed_track: dict[str, Any] | None,
        mode: str = "flow",
        vibe: str = "any",
        exclude_ids: set[str] | None = None,
        recent_tracks: list[dict[str, Any]] | None = None,
        count: int = 1,
    ) -> list[dict[str, Any]]:
        mode = mode if mode in {"flow", "discovery", "favorites"} else "flow"
        vibe = vibe if vibe in {"any", "gym", "focus", "chill"} else "any"
        base_exclude = set(exclude_ids or set())

        likes, disliked_ids, recent_ids_list, artist_scores, history = await asyncio.gather(
            asyncio.to_thread(self.db.get_likes, user_name),
            asyncio.to_thread(self.db.get_disliked_external_ids, user_name),
            asyncio.to_thread(self.db.get_recent_track_ids, 30),
            asyncio.to_thread(self.db.get_artist_scores, user_name),
            asyncio.to_thread(self.db.get_history, 30),
        )

        liked_ids = {str(t["id"]) for t in likes if t.get("id")}
        recent_ids = set(recent_ids_list)

        rolling_recent: list[dict[str, Any]] = []
        seen_recent_ids: set[str] = set()
        for t in [*(recent_tracks or []), *([seed_track] if seed_track else []), *history]:
            if not isinstance(t, dict) or not t.get("id"):
                continue
            tid = str(t["id"])
            if tid in seen_recent_ids:
                continue
            seen_recent_ids.add(tid)
            rolling_recent.append(t)
            if len(rolling_recent) >= 5:
                break

        seeds = self._build_seed_pool(seed_track, likes, history, vibe=vibe)

        tasks: list[Any] = [self.provider.get_related(str(s["id"]), limit=15) for s in seeds]
        if vibe in _VIBE_CONFIG:
            vibe_query = random.choice(_VIBE_CONFIG[vibe]["queries"])
            tasks.append(self.provider.search(vibe_query, limit=12))

        if not tasks:
            return []

        batches = await asyncio.gather(*tasks, return_exceptions=True)

        seed_ids = {str(s["id"]) for s in seeds}
        candidates: dict[str, tuple[float, dict[str, Any]]] = {}

        related_count = len(seeds)
        for batch_idx, batch in enumerate(batches):
            if isinstance(batch, Exception) or not isinstance(batch, list):
                continue
            is_vibe_search = batch_idx >= related_count
            for idx, track in enumerate(batch):
                if not isinstance(track, TrackInfo):
                    continue
                tid = track.id
                if tid in base_exclude or tid in disliked_ids or tid in seed_ids:
                    continue
                base_val = 4.6 if is_vibe_search else 5.0
                rank_score = max(0.5, base_val - idx * 0.22)
                if tid in candidates:
                    prev_score, prev_dict = candidates[tid]
                    candidates[tid] = (max(prev_score, rank_score) + 0.5, prev_dict)
                else:
                    candidates[tid] = (rank_score, track.to_dict())

        # Mix liked tracks in flow / favorites modes
        if mode in {"flow", "favorites"} and likes:
            eligible_likes = [
                t
                for t in likes
                if t.get("id")
                and str(t["id"]) not in base_exclude
                and str(t["id"]) not in disliked_ids
                and str(t["id"]) not in seed_ids
            ]
            random.shuffle(eligible_likes)
            sample_count = len(eligible_likes) if mode == "favorites" else min(5, len(eligible_likes))
            for liked_track in eligible_likes[:sample_count]:
                tid = str(liked_track["id"])
                if tid not in candidates:
                    candidates[tid] = (3.5, liked_track)

        if not candidates:
            return []

        cooldown_limit = 2 if mode == "favorites" else 4
        current_artist = (
            normalize_primary_artist(seed_track.get("artist"))
            if seed_track
            else (
                normalize_primary_artist(rolling_recent[0].get("artist"))
                if rolling_recent
                else ""
            )
        )

        picked_tracks: list[dict[str, Any]] = []
        batch_artists: set[str] = set()
        used_candidate_ids: set[str] = set(base_exclude)

        for _ in range(max(1, count)):
            recent_artists_window = [
                normalize_primary_artist(t.get("artist"))
                for t in rolling_recent[:cooldown_limit]
                if normalize_primary_artist(t.get("artist"))
            ]
            cooldown_artists = set(recent_artists_window) | batch_artists

            pool: list[tuple[float, dict[str, Any]]] = []
            for tid, (base_score, t_dict) in candidates.items():
                if tid in used_candidate_ids:
                    continue
                if mode == "discovery" and (tid in liked_ids or tid in recent_ids):
                    continue
                if mode == "flow" and (tid in recent_ids and tid not in liked_ids):
                    continue
                pa = normalize_primary_artist(t_dict.get("artist"))
                if pa and pa in cooldown_artists:
                    continue
                pool.append((base_score, t_dict))

            if not pool and mode != "discovery":
                for tid, (base_score, t_dict) in candidates.items():
                    if tid in used_candidate_ids:
                        continue
                    pa = normalize_primary_artist(t_dict.get("artist"))
                    if pa and pa in cooldown_artists:
                        continue
                    pool.append((base_score, t_dict))

            if not pool:
                for tid, (base_score, t_dict) in candidates.items():
                    if tid in used_candidate_ids:
                        continue
                    pa = normalize_primary_artist(t_dict.get("artist"))
                    if pa and (pa == current_artist or pa in batch_artists):
                        continue
                    pool.append((base_score, t_dict))

            if not pool:
                pool = [
                    (base_score, t_dict)
                    for tid, (base_score, t_dict) in candidates.items()
                    if tid not in used_candidate_ids
                ]

            if not pool:
                break

            scored: list[tuple[float, dict[str, Any]]] = []
            for base_score, track_dict in pool:
                tid = str(track_dict["id"])
                score = base_score
                if track_dict.get("is_explicit") and not track_dict.get("is_clean_or_edit"):
                    score += 2.0
                elif track_dict.get("is_clean_or_edit"):
                    score -= 4.0

                score += _artist_score(str(track_dict.get("artist") or ""), artist_scores)
                score += _vibe_adjustment(track_dict, vibe)

                pa = normalize_primary_artist(track_dict.get("artist"))
                if current_artist and pa == current_artist:
                    score -= 10.0

                if tid in liked_ids:
                    if mode == "favorites":
                        score += 6.0
                    elif mode == "flow":
                        score += 1.5

                if tid in recent_ids:
                    score -= 3.0

                score += random.uniform(0.0, 1.5)
                scored.append((score, track_dict))

            scored.sort(key=lambda item: item[0], reverse=True)
            top_k = scored[:5]
            min_s = min(s for s, _ in top_k)
            weights = [max(0.1, s - min_s + 1.0) for s, _ in top_k]
            chosen = random.choices([t for _, t in top_k], weights=weights, k=1)[0]

            picked_tracks.append(chosen)
            used_candidate_ids.add(str(chosen["id"]))
            chosen_artist = normalize_primary_artist(chosen.get("artist"))
            if chosen_artist:
                batch_artists.add(chosen_artist)
                current_artist = chosen_artist
            rolling_recent.insert(0, chosen)

        return picked_tracks

    async def pick_next_track(
        self,
        user_name: str,
        seed_track: dict[str, Any] | None,
        mode: str = "flow",
        vibe: str = "any",
        exclude_ids: set[str] | None = None,
        recent_tracks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        picks = await self.pick_next_tracks(
            user_name=user_name,
            seed_track=seed_track,
            mode=mode,
            vibe=vibe,
            exclude_ids=exclude_ids,
            recent_tracks=recent_tracks,
            count=1,
        )
        return picks[0] if picks else None
