"""Configuration loader for OpenRow (.env + defaults)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_DIR / "data"
EXPORTS_DIR = DATA_DIR / "exports"
DB_PATH = DATA_DIR / "openrow.db"
ENV_PATH = PROJECT_DIR / ".env"

load_dotenv(ENV_PATH)


def _parse_tank_level(raw: str, default: float = 18.0) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return round(max(13.0, min(21.0, val)), 1)


@dataclass
class AppConfig:
    host: str = os.getenv("OPENROW_HOST", "0.0.0.0")
    port: int = int(os.getenv("OPENROW_PORT", "8095"))
    serial_port: str = os.getenv("OPENROW_SERIAL_PORT", "").strip()
    opengym_url: str = os.getenv("OPENGYM_URL", "http://127.0.0.1:3001").strip()
    opengym_token: str = os.getenv("OPENGYM_TOKEN", "").strip()
    opengym_auto_sync: bool = os.getenv("OPENGYM_AUTO_SYNC", "true").lower() in ("1", "true", "yes", "on")
    auto_finish_idle_sec: int = int(os.getenv("AUTO_FINISH_IDLE_SEC", "120"))
    min_workout_meters: int = int(os.getenv("MIN_WORKOUT_METERS", "50"))
    tank_water_level_l: float = _parse_tank_level(os.getenv("TANK_WATER_LEVEL_L", "18.0"))


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
