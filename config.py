from __future__ import annotations

import hashlib
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    APP_DIR = Path(sys.executable).resolve().parent
else:
    BUNDLE_DIR = Path(__file__).resolve().parent
    APP_DIR = BUNDLE_DIR

# BASE_DIR is used for bundled static assets (index.html, mom.html)
BASE_DIR = BUNDLE_DIR

if load_dotenv is not None:
    if (APP_DIR / ".env").is_file():
        load_dotenv(APP_DIR / ".env")
    elif (BUNDLE_DIR / ".env").is_file():
        load_dotenv(BUNDLE_DIR / ".env")


def _resolve_dir(raw_path: str) -> Path:
    path = Path(raw_path)
    if not path.is_absolute():
        return (APP_DIR / path).resolve()
    return path


def _load_or_create_secret(password: str) -> str:
    env_secret = os.getenv("AUTH_SECRET", "").strip()
    if env_secret:
        return env_secret

    secret_file = APP_DIR / ".secret"
    try:
        if secret_file.is_file():
            stored = secret_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        generated = secrets.token_hex(32)
        secret_file.write_text(generated, encoding="utf-8")
        return generated
    except OSError:
        return hashlib.sha256(f"squad-jam-fallback:{password}".encode("utf-8")).hexdigest()


def _parse_float(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


@dataclass(slots=True)
class Settings:
    squad_password: str
    auth_secret: str
    cache_max_gb: float
    cache_dir: Path
    mom_temp_dir: Path
    db_path: Path
    local_music_dir: Path
    discord_client_id: str

    @classmethod
    def from_env(cls) -> Settings:
        password = os.getenv("SQUAD_PASSWORD", "squad123").strip()
        auth_secret = _load_or_create_secret(password)
        cache_max_gb = _parse_float(os.getenv("CACHE_MAX_GB"), 5.0)
        cache_dir = _resolve_dir(os.getenv("CACHE_DIR", "cache").strip() or "cache")
        mom_temp_dir = _resolve_dir(os.getenv("MOM_TEMP_DIR", "temp_mom").strip() or "temp_mom")
        db_path = _resolve_dir(os.getenv("DB_PATH", "jam_player.db").strip() or "jam_player.db")
        local_music_dir = _resolve_dir(os.getenv("LOCAL_MUSIC_DIR", "local_music").strip() or "local_music")
        local_music_dir.mkdir(parents=True, exist_ok=True)
        discord_client_id = os.getenv("DISCORD_CLIENT_ID", "1337000000000000000").strip()
        return cls(
            squad_password=password,
            auth_secret=auth_secret,
            cache_max_gb=cache_max_gb,
            cache_dir=cache_dir,
            mom_temp_dir=mom_temp_dir,
            db_path=db_path,
            local_music_dir=local_music_dir,
            discord_client_id=discord_client_id,
        )


settings = Settings.from_env()
