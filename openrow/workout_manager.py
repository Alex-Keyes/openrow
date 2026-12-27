"""Workout session state machine: auto-detect start/finish, 1 Hz sampling, export, and OpenGym sync."""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import AppConfig, EXPORTS_DIR
from .db import Database
from .exporters import export_fit, export_tcx
from .opengym import sync_workout_to_opengym
from .s4 import S4RawState, S4Reader

logger = logging.getLogger("openrow.workout")


class WorkoutManager:
    def __init__(self, cfg: AppConfig, db: Database) -> None:
        self.cfg = cfg
        self.db = db
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

        # Workout state
        self._status: str = "idle"  # "idle" | "active"
        self._started_at: float = 0.0
        self._last_activity_ts: float = 0.0
        self._last_sample_ts: float = 0.0
        self._adopted_initial_session: bool = False

        # Baseline offsets from raw S4 counters
        self._base_distance_m: float = 0.0
        self._base_strokes: int = 0
        self._base_calories_kcal: float = 0.0

        # Current workout metrics
        self._distance_m: float = 0.0
        self._strokes: int = 0
        self._calories_kcal: float = 0.0
        self._samples: list[dict[str, Any]] = []

        # Previous raw values for delta / reset detection
        self._prev_raw_distance_m: float | None = None
        self._prev_raw_strokes: int | None = None

        self._last_raw = S4RawState()
        self._last_saved_workout_id: str | None = None

        self.reader = S4Reader(
            get_preferred_port=lambda: self.db.get_effective_settings(self.cfg)["serial_port"],
            on_update=self._on_s4_update,
        )

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def start(self) -> None:
        self.reader.start()

    def stop(self) -> None:
        self.reader.stop()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            subs = list(self._subscribers)
        if not subs:
            return

        def _deliver() -> None:
            for q in subs:
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    try:
                        q.get_nowait()
                        q.put_nowait(payload)
                    except Exception:
                        pass

        try:
            loop.call_soon_threadsafe(_deliver)
        except RuntimeError:
            pass

    # ---------- Manual Controls ----------

    def start_manual(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            raw = self._last_raw
            if self._status == "active":
                return self.get_snapshot()
            self._begin_workout_locked(
                now=now,
                base_distance_m=raw.distance_m,
                base_strokes=raw.strokes,
                base_calories_kcal=raw.calories_kcal,
                started_at=now,
            )
            snap = self.get_snapshot()
        self._broadcast({"type": "state", "data": snap})
        return snap

    def discard_active(self) -> dict[str, Any]:
        with self._lock:
            raw = self._last_raw
            self._status = "idle"
            self._samples = []
            self._distance_m = 0.0
            self._strokes = 0
            self._calories_kcal = 0.0
            self._started_at = 0.0
            self._base_distance_m = raw.distance_m
            self._base_strokes = raw.strokes
            self._base_calories_kcal = raw.calories_kcal
            self._adopted_initial_session = True
            snap = self.get_snapshot()
        self._broadcast({"type": "state", "data": snap})
        return snap

    def reset_s4(self) -> dict[str, Any]:
        """Send RESET to S4 monitor; if an active workout has enough distance, save it first."""
        saved = None
        with self._lock:
            settings = self.db.get_effective_settings(self.cfg)
            if self._status == "active" and self._distance_m >= settings["min_workout_meters"]:
                saved = self._finalize_workout_locked(reason="s4_reset")
            else:
                self._status = "idle"
                self._samples = []
                self._distance_m = 0.0
                self._strokes = 0
                self._calories_kcal = 0.0
            self._base_distance_m = 0.0
            self._base_strokes = 0
            self._base_calories_kcal = 0.0
            self._prev_raw_distance_m = 0.0
            self._prev_raw_strokes = 0
            self._adopted_initial_session = True
        self.reader.send_reset()
        snap = self.get_snapshot()
        self._broadcast({"type": "state", "data": snap})
        return {"snapshot": snap, "saved_workout": saved}

    def save_manual(self, name: str | None = None, notes: str = "") -> dict[str, Any]:
        with self._lock:
            if self._status != "active":
                return {"saved": False, "error": "No active workout to save."}
            if self._distance_m < 1.0 and len(self._samples) < 2:
                return {"saved": False, "error": "Workout has no recorded rowing data yet."}
            workout = self._finalize_workout_locked(reason="manual", name_override=name, notes=notes)
            snap = self.get_snapshot()
        self._broadcast({"type": "workout_saved", "workout": workout, "data": snap})
        return {"saved": True, "workout": workout, "snapshot": snap}

    def sync_workout_by_id(self, workout_id: str) -> dict[str, Any]:
        workout = self.db.get_workout(workout_id)
        if not workout:
            return {"ok": False, "error": "Workout not found."}
        settings = self.db.get_effective_settings(self.cfg)
        result = sync_workout_to_opengym(settings["opengym_url"], settings["opengym_token"], workout)
        if result.get("ok"):
            updated = self.db.update_workout(
                workout_id,
                opengym_synced=1,
                opengym_workout_id=result.get("workout_id", ""),
                opengym_error="",
            )
            return {"ok": True, "workout": updated, "result": result}
        updated = self.db.update_workout(
            workout_id,
            opengym_error=str(result.get("error", "Sync failed"))[:300],
        )
        return {"ok": False, "error": result.get("error", "Sync failed"), "workout": updated}

    # ---------- S4 Event Handler ----------

    def _begin_workout_locked(
        self,
        now: float,
        base_distance_m: float,
        base_strokes: int,
        base_calories_kcal: float,
        started_at: float,
    ) -> None:
        self._status = "active"
        self._started_at = started_at
        self._last_activity_ts = now
        self._last_sample_ts = 0.0
        self._base_distance_m = base_distance_m
        self._base_strokes = base_strokes
        self._base_calories_kcal = base_calories_kcal
        self._distance_m = max(0.0, self._last_raw.distance_m - base_distance_m)
        self._strokes = max(0, self._last_raw.strokes - base_strokes)
        self._calories_kcal = max(0.0, self._last_raw.calories_kcal - base_calories_kcal)
        self._samples = []
        self._adopted_initial_session = True
        logger.info(
            "Workout started (base_dist=%.1fm, initial_dist=%.1fm)",
            base_distance_m,
            self._distance_m,
        )

    def _on_s4_update(self, raw: S4RawState, event_kind: str) -> None:
        now = time.time()
        saved_workout: dict[str, Any] | None = None

        with self._lock:
            self._last_raw = raw
            if not raw.connected or not raw.has_initial_poll:
                snap = self.get_snapshot()
                self._broadcast({"type": "state", "event": event_kind, "data": snap})
                return

            settings = self.db.get_effective_settings(self.cfg)
            idle_timeout = settings["auto_finish_idle_sec"]
            min_meters = settings["min_workout_meters"]

            if self._prev_raw_distance_m is None:
                self._prev_raw_distance_m = raw.distance_m
                self._prev_raw_strokes = raw.strokes

            dist_delta = raw.distance_m - self._prev_raw_distance_m
            stroke_delta = raw.strokes - (self._prev_raw_strokes or 0)

            # Detect S4 monitor reset (distance dropped significantly)
            if dist_delta < -5.0:
                logger.info(
                    "Detected S4 monitor reset (%.1fm -> %.1fm)",
                    self._prev_raw_distance_m,
                    raw.distance_m,
                )
                if self._status == "active" and self._distance_m >= min_meters:
                    saved_workout = self._finalize_workout_locked(reason="monitor_reset")
                elif self._status == "active":
                    self._status = "idle"
                    self._samples = []
                    self._distance_m = 0.0
                    self._strokes = 0
                    self._calories_kcal = 0.0
                self._base_distance_m = 0.0
                self._base_strokes = 0
                self._base_calories_kcal = 0.0
                dist_delta = 0.0
                stroke_delta = 0

            self._prev_raw_distance_m = raw.distance_m
            self._prev_raw_strokes = raw.strokes

            is_moving = (
                dist_delta > 0.05
                or stroke_delta > 0
                or event_kind == "stroke_start"
                or (raw.speed_mps > 0.3 and (now - raw.last_pulse_ts) < 2.5)
            )

            if self._status == "idle":
                if is_moving:
                    # On very first movement after server boot, if monitor already has an active
                    # session in progress (e.g. service started mid-row), adopt monitor totals.
                    if not self._adopted_initial_session and raw.distance_m > 1.0 and raw.elapsed_s > 0:
                        self._begin_workout_locked(
                            now=now,
                            base_distance_m=0.0,
                            base_strokes=0,
                            base_calories_kcal=0.0,
                            started_at=max(now - raw.elapsed_s, now - 14400),
                        )
                    else:
                        self._begin_workout_locked(
                            now=now,
                            base_distance_m=max(0.0, raw.distance_m - max(0.0, dist_delta)),
                            base_strokes=max(0, raw.strokes - max(0, stroke_delta)),
                            base_calories_kcal=raw.calories_kcal,
                            started_at=now,
                        )
            else:
                # Active workout update
                self._distance_m = max(self._distance_m, round(raw.distance_m - self._base_distance_m, 2))
                self._strokes = max(self._strokes, raw.strokes - self._base_strokes)
                self._calories_kcal = max(self._calories_kcal, round(raw.calories_kcal - self._base_calories_kcal, 2))

                if is_moving:
                    self._last_activity_ts = now

                # Record 1 Hz sample
                if now - self._last_sample_ts >= 0.95:
                    self._last_sample_ts = now
                    elapsed = max(0.0, round(now - self._started_at, 1))
                    self._samples.append(
                        {
                            "t": now,
                            "elapsed_s": elapsed,
                            "distance_m": self._distance_m,
                            "speed_mps": round(raw.speed_mps, 3),
                            "split_500m_s": raw.split_500m_s,
                            "watts": raw.watts,
                            "stroke_rate": raw.stroke_rate,
                            "strokes": self._strokes,
                            "calories_kcal": self._calories_kcal,
                            "heart_rate": raw.heart_rate,
                        }
                    )

                # Auto-finish after sustained inactivity
                idle_for = now - self._last_activity_ts
                if idle_for >= idle_timeout:
                    if self._distance_m >= min_meters:
                        saved_workout = self._finalize_workout_locked(reason="auto_idle", ended_at=self._last_activity_ts)
                    else:
                        logger.info(
                            "Discarding short idle session (%.1fm < %dm)",
                            self._distance_m,
                            min_meters,
                        )
                        self._status = "idle"
                        self._samples = []
                        self._distance_m = 0.0
                        self._strokes = 0
                        self._calories_kcal = 0.0
                        self._base_distance_m = raw.distance_m
                        self._base_strokes = raw.strokes
                        self._base_calories_kcal = raw.calories_kcal

            snap = self.get_snapshot()

        if saved_workout:
            self._broadcast({"type": "workout_saved", "workout": saved_workout, "data": snap})
        else:
            self._broadcast({"type": "state", "event": event_kind, "data": snap})

    def _finalize_workout_locked(
        self,
        reason: str,
        name_override: str | None = None,
        notes: str = "",
        ended_at: float | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        end_ts = ended_at if ended_at and ended_at > self._started_at else now
        samples = [s for s in self._samples if s["t"] <= end_ts + 1.0]
        if not samples:
            samples = list(self._samples)

        duration_s = max(1.0, round(end_ts - self._started_at, 1))
        distance_m = round(self._distance_m, 1)
        strokes = int(self._strokes)
        calories_kcal = round(self._calories_kcal, 1)

        avg_speed_mps = round(distance_m / duration_s, 3) if duration_s > 0 else 0.0
        avg_split_500m_s = round(500.0 / avg_speed_mps, 1) if avg_speed_mps > 0.1 else 0.0

        active_watts = [s["watts"] for s in samples if s["watts"] > 0]
        active_spm = [s["stroke_rate"] for s in samples if s["stroke_rate"] > 0]
        active_hr = [s["heart_rate"] for s in samples if s["heart_rate"] > 0]

        avg_watts = round(sum(active_watts) / len(active_watts), 1) if active_watts else (
            round(2.80 * (avg_speed_mps**3), 1) if avg_speed_mps > 0 else 0.0
        )
        max_watts = round(max(active_watts), 1) if active_watts else avg_watts
        avg_spm = round(sum(active_spm) / len(active_spm), 1) if active_spm else (
            round(strokes / (duration_s / 60.0), 1) if strokes > 0 and duration_s >= 10 else 0.0
        )
        max_spm = float(max(active_spm)) if active_spm else avg_spm
        avg_hr = round(sum(active_hr) / len(active_hr), 1) if active_hr else 0.0
        max_hr = float(max(active_hr)) if active_hr else 0.0

        stamp = datetime.fromtimestamp(self._started_at).strftime("%Y%m%d_%H%M%S")
        workout_id = f"wr_{stamp}_{secrets.token_hex(2)}"
        default_name = f"WaterRower {int(round(distance_m)):,}m" if distance_m >= 100 else "WaterRower Session"
        name = (name_override or "").strip() or default_name

        tcx_path = EXPORTS_DIR / f"{workout_id}.tcx"
        fit_path = EXPORTS_DIR / f"{workout_id}.fit"

        workout_rec: dict[str, Any] = {
            "id": workout_id,
            "name": name,
            "started_at": self._started_at,
            "ended_at": end_ts,
            "duration_s": duration_s,
            "distance_m": distance_m,
            "strokes": strokes,
            "calories_kcal": calories_kcal,
            "avg_speed_mps": avg_speed_mps,
            "avg_split_500m_s": avg_split_500m_s,
            "avg_watts": avg_watts,
            "max_watts": max_watts,
            "avg_spm": avg_spm,
            "max_spm": max_spm,
            "avg_hr": avg_hr,
            "max_hr": max_hr,
            "notes": notes.strip(),
            "tcx_path": str(tcx_path),
            "fit_path": str(fit_path),
            "opengym_synced": 0,
            "opengym_workout_id": "",
            "opengym_error": "",
            "created_at": now,
        }

        try:
            export_tcx(workout_rec, samples, tcx_path)
            export_fit(workout_rec, samples, fit_path)
        except Exception as exc:
            logger.exception("Export failed for workout %s: %s", workout_id, exc)

        saved = self.db.save_workout(workout_rec, samples)
        self._last_saved_workout_id = workout_id
        logger.info(
            "Saved workout %s (%s): %.0fm in %.0fs (%.1fW, %.1f spm)",
            workout_id,
            reason,
            distance_m,
            duration_s,
            avg_watts,
            avg_spm,
        )

        # Reset active state, keeping current raw S4 counters as baseline for the next session
        raw = self._last_raw
        self._status = "idle"
        self._samples = []
        self._distance_m = 0.0
        self._strokes = 0
        self._calories_kcal = 0.0
        self._started_at = 0.0
        self._base_distance_m = raw.distance_m
        self._base_strokes = raw.strokes
        self._base_calories_kcal = raw.calories_kcal

        # Trigger OpenGym auto-sync asynchronously if enabled and configured
        settings = self.db.get_effective_settings(self.cfg)
        if settings["opengym_auto_sync"] and settings["opengym_token"]:
            threading.Thread(
                target=self._auto_sync_worker,
                args=(workout_id,),
                name=f"openrow-sync-{workout_id}",
                daemon=True,
            ).start()

        return saved

    def _auto_sync_worker(self, workout_id: str) -> None:
        res = self.sync_workout_by_id(workout_id)
        if res.get("ok"):
            logger.info("Auto-synced workout %s to OpenGym", workout_id)
        else:
            logger.warning("Auto-sync to OpenGym failed for %s: %s", workout_id, res.get("error"))
        self._broadcast({"type": "sync_updated", "workout_id": workout_id, "result": res})

    def ensure_export_file(self, workout_id: str, fmt: str) -> Path | None:
        workout = self.db.get_workout(workout_id)
        if not workout:
            return None
        path_key = "tcx_path" if fmt == "tcx" else "fit_path"
        raw_path = workout.get(path_key) or str(EXPORTS_DIR / f"{workout_id}.{fmt}")
        path = Path(raw_path)
        if not path.exists():
            samples = self.db.get_samples(workout_id)
            if fmt == "tcx":
                export_tcx(workout, samples, path)
            else:
                export_fit(workout, samples, path)
            self.db.update_workout(workout_id, **{path_key: str(path)})
        return path

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            raw = self._last_raw
            settings = self.db.get_effective_settings(self.cfg)
            elapsed_s = max(0.0, round(now - self._started_at, 1)) if self._status == "active" and self._started_at > 0 else 0.0
            idle_for = max(0.0, round(now - self._last_activity_ts, 1)) if self._status == "active" else 0.0
            auto_finish_in = max(0.0, round(settings["auto_finish_idle_sec"] - idle_for, 1)) if self._status == "active" else 0.0

            avg_speed = (self._distance_m / elapsed_s) if (self._status == "active" and elapsed_s > 1.0) else raw.avg_speed_mps
            avg_split = round(500.0 / avg_speed, 1) if avg_speed > 0.15 else 0.0

            active_watts = [s["watts"] for s in self._samples if s["watts"] > 0]
            avg_watts = round(sum(active_watts) / len(active_watts), 1) if active_watts else (
                round(2.80 * (avg_speed**3), 1) if avg_speed > 0.15 else 0.0
            )
            active_spm = [s["stroke_rate"] for s in self._samples if s["stroke_rate"] > 0]
            avg_spm = round(sum(active_spm) / len(active_spm), 1) if active_spm else 0.0

            # Chart tail (last 300 points = 5 min rolling, or full downsampled)
            chart_pts = self._samples[-300:]

            return {
                "ts": now,
                "s4": raw.to_dict(),
                "workout": {
                    "status": self._status,
                    "started_at": self._started_at,
                    "elapsed_s": elapsed_s if self._status == "active" else raw.elapsed_s,
                    "distance_m": self._distance_m if self._status == "active" else raw.distance_m,
                    "strokes": self._strokes if self._status == "active" else raw.strokes,
                    "calories_kcal": self._calories_kcal if self._status == "active" else raw.calories_kcal,
                    "speed_mps": round(raw.speed_mps, 3),
                    "split_500m_s": raw.split_500m_s,
                    "avg_split_500m_s": avg_split,
                    "watts": raw.watts,
                    "avg_watts": avg_watts,
                    "stroke_rate": raw.stroke_rate,
                    "avg_spm": avg_spm,
                    "heart_rate": raw.heart_rate,
                    "idle_for_s": idle_for,
                    "auto_finish_in_s": auto_finish_in,
                    "sample_count": len(self._samples),
                    "chart": [
                        {
                            "e": s["elapsed_s"],
                            "w": s["watts"],
                            "p": s["split_500m_s"],
                            "r": s["stroke_rate"],
                            "hr": s["heart_rate"],
                        }
                        for s in chart_pts
                    ],
                },
                "opengym": {
                    "configured": bool(settings["opengym_token"]),
                    "url": settings["opengym_url"],
                    "auto_sync": settings["opengym_auto_sync"],
                },
            }
