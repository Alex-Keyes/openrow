"""SQLite persistence for OpenRow workouts, 1 Hz samples, and runtime settings."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import AppConfig, DB_PATH, ensure_dirs

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workouts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    duration_s REAL NOT NULL,
    distance_m REAL NOT NULL,
    strokes INTEGER NOT NULL DEFAULT 0,
    calories_kcal REAL NOT NULL DEFAULT 0,
    avg_speed_mps REAL NOT NULL DEFAULT 0,
    avg_split_500m_s REAL NOT NULL DEFAULT 0,
    avg_watts REAL NOT NULL DEFAULT 0,
    max_watts REAL NOT NULL DEFAULT 0,
    avg_spm REAL NOT NULL DEFAULT 0,
    max_spm REAL NOT NULL DEFAULT 0,
    avg_hr REAL NOT NULL DEFAULT 0,
    max_hr REAL NOT NULL DEFAULT 0,
    avg_drive_s REAL NOT NULL DEFAULT 0,
    avg_recovery_s REAL NOT NULL DEFAULT 0,
    avg_ratio REAL NOT NULL DEFAULT 0,
    tank_volume_l REAL NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    tcx_path TEXT NOT NULL DEFAULT '',
    fit_path TEXT NOT NULL DEFAULT '',
    opengym_synced INTEGER NOT NULL DEFAULT 0,
    opengym_workout_id TEXT NOT NULL DEFAULT '',
    opengym_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workout_id TEXT NOT NULL,
    t REAL NOT NULL,
    elapsed_s REAL NOT NULL,
    distance_m REAL NOT NULL,
    speed_mps REAL NOT NULL,
    split_500m_s REAL NOT NULL,
    watts REAL NOT NULL,
    stroke_rate INTEGER NOT NULL,
    strokes INTEGER NOT NULL,
    calories_kcal REAL NOT NULL,
    heart_rate INTEGER NOT NULL,
    drive_s REAL NOT NULL DEFAULT 0,
    recovery_s REAL NOT NULL DEFAULT 0,
    kcal_hr REAL NOT NULL DEFAULT 0,
    FOREIGN KEY (workout_id) REFERENCES workouts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_samples_workout ON samples(workout_id, elapsed_s);
CREATE INDEX IF NOT EXISTS idx_workouts_started ON workouts(started_at DESC);
"""

_WORKOUT_MIGRATIONS = (
    ("avg_drive_s", "REAL NOT NULL DEFAULT 0"),
    ("avg_recovery_s", "REAL NOT NULL DEFAULT 0"),
    ("avg_ratio", "REAL NOT NULL DEFAULT 0"),
    ("tank_volume_l", "REAL NOT NULL DEFAULT 0"),
)

_SAMPLE_MIGRATIONS = (
    ("drive_s", "REAL NOT NULL DEFAULT 0"),
    ("recovery_s", "REAL NOT NULL DEFAULT 0"),
    ("kcal_hr", "REAL NOT NULL DEFAULT 0"),
)


class Database:
    def __init__(self, path: Path = DB_PATH) -> None:
        ensure_dirs()
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(SCHEMA)
            self._migrate_locked()
            self._conn.commit()

    def _migrate_locked(self) -> None:
        w_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(workouts)").fetchall()}
        for col, spec in _WORKOUT_MIGRATIONS:
            if col not in w_cols:
                self._conn.execute(f"ALTER TABLE workouts ADD COLUMN {col} {spec}")
        s_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(samples)").fetchall()}
        for col, spec in _SAMPLE_MIGRATIONS:
            if col not in s_cols:
                self._conn.execute(f"ALTER TABLE samples ADD COLUMN {col} {spec}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Settings ----------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    def get_effective_settings(self, cfg: AppConfig) -> dict[str, Any]:
        with self._lock:
            rows = {r["key"]: r["value"] for r in self._conn.execute("SELECT key, value FROM settings").fetchall()}
        try:
            tank_l = float(rows.get("tank_water_level_l", str(cfg.tank_water_level_l)))
        except (TypeError, ValueError):
            tank_l = cfg.tank_water_level_l
        tank_l = round(max(13.0, min(21.0, tank_l)), 1)
        return {
            "serial_port": rows.get("serial_port", cfg.serial_port),
            "opengym_url": rows.get("opengym_url", cfg.opengym_url),
            "opengym_token": rows.get("opengym_token", cfg.opengym_token),
            "opengym_auto_sync": rows.get("opengym_auto_sync", "true" if cfg.opengym_auto_sync else "false").lower()
            in ("1", "true", "yes", "on"),
            "auto_finish_idle_sec": max(15, int(rows.get("auto_finish_idle_sec", str(cfg.auto_finish_idle_sec)))),
            "min_workout_meters": max(10, int(rows.get("min_workout_meters", str(cfg.min_workout_meters)))),
            "tank_water_level_l": tank_l,
            "ghost_mode": rows.get("ghost_mode", "auto"),
        }

    # ---------- Workouts ----------

    def save_workout(self, workout: dict[str, Any], samples: list[dict[str, Any]]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO workouts (
                    id, name, started_at, ended_at, duration_s, distance_m, strokes,
                    calories_kcal, avg_speed_mps, avg_split_500m_s, avg_watts, max_watts,
                    avg_spm, max_spm, avg_hr, max_hr,
                    avg_drive_s, avg_recovery_s, avg_ratio, tank_volume_l,
                    notes, tcx_path, fit_path,
                    opengym_synced, opengym_workout_id, opengym_error, created_at
                ) VALUES (
                    :id, :name, :started_at, :ended_at, :duration_s, :distance_m, :strokes,
                    :calories_kcal, :avg_speed_mps, :avg_split_500m_s, :avg_watts, :max_watts,
                    :avg_spm, :max_spm, :avg_hr, :max_hr,
                    :avg_drive_s, :avg_recovery_s, :avg_ratio, :tank_volume_l,
                    :notes, :tcx_path, :fit_path,
                    :opengym_synced, :opengym_workout_id, :opengym_error, :created_at
                )
                """,
                {
                    "id": workout["id"],
                    "name": workout["name"],
                    "started_at": workout["started_at"],
                    "ended_at": workout["ended_at"],
                    "duration_s": workout["duration_s"],
                    "distance_m": workout["distance_m"],
                    "strokes": workout["strokes"],
                    "calories_kcal": workout["calories_kcal"],
                    "avg_speed_mps": workout["avg_speed_mps"],
                    "avg_split_500m_s": workout["avg_split_500m_s"],
                    "avg_watts": workout["avg_watts"],
                    "max_watts": workout["max_watts"],
                    "avg_spm": workout["avg_spm"],
                    "max_spm": workout["max_spm"],
                    "avg_hr": workout["avg_hr"],
                    "max_hr": workout["max_hr"],
                    "avg_drive_s": workout.get("avg_drive_s", 0.0),
                    "avg_recovery_s": workout.get("avg_recovery_s", 0.0),
                    "avg_ratio": workout.get("avg_ratio", 0.0),
                    "tank_volume_l": workout.get("tank_volume_l", 0.0),
                    "notes": workout.get("notes", ""),
                    "tcx_path": workout.get("tcx_path", ""),
                    "fit_path": workout.get("fit_path", ""),
                    "opengym_synced": 1 if workout.get("opengym_synced") else 0,
                    "opengym_workout_id": workout.get("opengym_workout_id", ""),
                    "opengym_error": workout.get("opengym_error", ""),
                    "created_at": workout.get("created_at", now),
                },
            )
            if samples:
                self._conn.executemany(
                    """
                    INSERT INTO samples (
                        workout_id, t, elapsed_s, distance_m, speed_mps, split_500m_s,
                        watts, stroke_rate, strokes, calories_kcal, heart_rate,
                        drive_s, recovery_s, kcal_hr
                    ) VALUES (
                        :workout_id, :t, :elapsed_s, :distance_m, :speed_mps, :split_500m_s,
                        :watts, :stroke_rate, :strokes, :calories_kcal, :heart_rate,
                        :drive_s, :recovery_s, :kcal_hr
                    )
                    """,
                    [
                        {
                            "workout_id": workout["id"],
                            "t": s["t"],
                            "elapsed_s": s["elapsed_s"],
                            "distance_m": s["distance_m"],
                            "speed_mps": s["speed_mps"],
                            "split_500m_s": s["split_500m_s"],
                            "watts": s["watts"],
                            "stroke_rate": s["stroke_rate"],
                            "strokes": s["strokes"],
                            "calories_kcal": s["calories_kcal"],
                            "heart_rate": s["heart_rate"],
                            "drive_s": s.get("drive_s", 0.0),
                            "recovery_s": s.get("recovery_s", 0.0),
                            "kcal_hr": s.get("kcal_hr", 0.0),
                        }
                        for s in samples
                    ],
                )
            self._conn.commit()
        return self.get_workout(workout["id"]) or workout

    def list_workouts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM workouts ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_best_pace_workout(self, min_distance_m: float = 200.0) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM workouts
                WHERE avg_split_500m_s > 60 AND distance_m >= ?
                ORDER BY avg_split_500m_s ASC
                LIMIT 1
                """,
                (min_distance_m,),
            ).fetchone()
            if row:
                return dict(row)
            # Fallback to any valid saved workout
            row = self._conn.execute(
                """
                SELECT * FROM workouts
                WHERE avg_split_500m_s > 60 AND distance_m > 0
                ORDER BY avg_split_500m_s ASC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row else None

    def get_workout(self, workout_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM workouts WHERE id = ?", (workout_id,)).fetchone()
            return dict(row) if row else None

    def get_samples(self, workout_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t, elapsed_s, distance_m, speed_mps, split_500m_s,
                       watts, stroke_rate, strokes, calories_kcal, heart_rate,
                       drive_s, recovery_s, kcal_hr
                FROM samples
                WHERE workout_id = ?
                ORDER BY elapsed_s ASC
                """,
                (workout_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_workout(self, workout_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "name",
            "notes",
            "tcx_path",
            "fit_path",
            "opengym_synced",
            "opengym_workout_id",
            "opengym_error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_workout(workout_id)
        sets = ", ".join(f"{k} = :{k}" for k in updates)
        updates["id"] = workout_id
        with self._lock:
            self._conn.execute(f"UPDATE workouts SET {sets} WHERE id = :id", updates)
            self._conn.commit()
        return self.get_workout(workout_id)

    def delete_workout(self, workout_id: str) -> dict[str, Any] | None:
        existing = self.get_workout(workout_id)
        if not existing:
            return None
        with self._lock:
            self._conn.execute("DELETE FROM workouts WHERE id = ?", (workout_id,))
            self._conn.commit()
        return existing
