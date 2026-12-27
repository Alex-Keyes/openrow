"""Workout session state machine: auto-detect start/finish, 1 Hz sampling, live splits, projections, ghost pacer, export, and OpenGym sync."""

from __future__ import annotations

import asyncio
from bisect import bisect_right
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
from .s4 import DEFAULT_TANK_VOLUME_L, S4RawState, S4Reader, speed_to_watts

logger = logging.getLogger("openrow.workout")


def compute_500m_splits(
    samples: list[dict[str, Any]],
    current_elapsed_s: float | None = None,
    current_distance_m: float | None = None,
    current_strokes: int | None = None,
    current_split_500m_s: float = 0.0,
    is_active: bool = False,
    tank_volume_l: float = DEFAULT_TANK_VOLUME_L,
) -> list[dict[str, Any]]:
    """Compute completed 500m splits plus an optional in-progress partial split."""
    if not samples:
        if is_active and current_distance_m and current_distance_m >= 5.0 and (current_elapsed_s or 0.0) > 1.0:
            seg_dist = float(current_distance_m)
            seg_dur = float(current_elapsed_s or 0.0)
            pace = round(500.0 / (seg_dist / seg_dur), 1) if seg_dist > 10.0 and seg_dur > 2.0 else current_split_500m_s
            return [
                {
                    "split_num": 1,
                    "start_m": 0,
                    "end_m": round(seg_dist, 1),
                    "distance_m": round(seg_dist, 1),
                    "duration_s": round(seg_dur, 1),
                    "pace_500m_s": pace,
                    "avg_watts": speed_to_watts(seg_dist / seg_dur, tank_volume_l) if seg_dur > 0 else 0.0,
                    "avg_spm": 0.0,
                    "strokes": int(current_strokes or 0),
                    "avg_hr": 0.0,
                    "in_progress": True,
                }
            ]
        return []

    # Build monotonic anchor points starting from first sample (or 0 if session began at 0)
    first = samples[0]
    first_dist = float(first.get("distance_m", 0.0) or 0.0)
    first_el = float(first.get("elapsed_s", 0.0) or 0.0)
    first_str = int(first.get("strokes", 0) or 0)

    # Determine starting 500m bracket (handles mid-row adopted sessions cleanly)
    if first_dist < 50.0:
        start_bracket = 0
        prev_t = 0.0
        prev_str = 0
    else:
        # Adopted mid-row: start full split tracking at the next 500m boundary
        start_bracket = int(first_dist // 500) + 1
        prev_t = first_el
        prev_str = first_str

    splits: list[dict[str, Any]] = []

    def _interp_crossing(target_m: float, idx_hi: int) -> tuple[float, int]:
        s_hi = samples[idx_hi]
        d_hi = float(s_hi.get("distance_m", 0.0) or 0.0)
        t_hi = float(s_hi.get("elapsed_s", 0.0) or 0.0)
        str_hi = int(s_hi.get("strokes", 0) or 0)
        if idx_hi == 0:
            if d_hi > 0 and target_m < d_hi:
                frac = target_m / d_hi
                return t_hi * frac, int(round(str_hi * frac))
            return t_hi, str_hi
        s_lo = samples[idx_hi - 1]
        d_lo = float(s_lo.get("distance_m", 0.0) or 0.0)
        t_lo = float(s_lo.get("elapsed_s", 0.0) or 0.0)
        str_lo = int(s_lo.get("strokes", 0) or 0)
        span = d_hi - d_lo
        if span <= 0.001:
            return t_hi, str_hi
        frac = max(0.0, min(1.0, (target_m - d_lo) / span))
        return t_lo + frac * (t_hi - t_lo), int(round(str_lo + frac * (str_hi - str_lo)))

    def _segment_stats(start_m: float, end_m: float, dur_s: float) -> tuple[float, float, float]:
        seg = [s for s in samples if start_m <= float(s.get("distance_m", 0.0) or 0.0) <= end_m]
        ws = [float(s["watts"]) for s in seg if float(s.get("watts", 0.0) or 0.0) > 0]
        spms = [float(s["stroke_rate"]) for s in seg if float(s.get("stroke_rate", 0.0) or 0.0) > 0]
        hrs = [float(s["heart_rate"]) for s in seg if float(s.get("heart_rate", 0.0) or 0.0) > 0]
        seg_dist = max(0.0, end_m - start_m)
        avg_w = round(sum(ws) / len(ws), 1) if ws else (
            speed_to_watts(seg_dist / dur_s, tank_volume_l) if dur_s > 0.5 and seg_dist > 0 else 0.0
        )
        avg_spm = round(sum(spms) / len(spms), 1) if spms else 0.0
        avg_hr = round(sum(hrs) / len(hrs), 1) if hrs else 0.0
        return avg_w, avg_spm, avg_hr

    # If mid-row adoption started inside a bracket, anchor at start_bracket * 500 when crossed
    next_boundary_idx = start_bracket + 1
    if start_bracket > 0:
        anchor_m = start_bracket * 500.0
        anchor_i = next((i for i, s in enumerate(samples) if float(s.get("distance_m", 0.0) or 0.0) >= anchor_m), None)
        if anchor_i is not None:
            prev_t, prev_str = _interp_crossing(anchor_m, anchor_i)
        else:
            # Haven't crossed the next 500m mark yet — report partial segment since capture start
            last = samples[-1]
            cur_d = float(current_distance_m if current_distance_m is not None else last.get("distance_m", 0.0))
            cur_t = float(current_elapsed_s if current_elapsed_s is not None else last.get("elapsed_s", 0.0))
            cur_s = int(current_strokes if current_strokes is not None else last.get("strokes", 0))
            seg_d = max(0.0, cur_d - first_dist)
            seg_t = max(0.1, cur_t - first_el)
            if seg_d >= 5.0:
                avg_w, avg_spm, avg_hr = _segment_stats(first_dist, cur_d, seg_t)
                pace = round(500.0 / (seg_d / seg_t), 1) if seg_d > 10.0 and seg_t > 2.0 else current_split_500m_s
                splits.append(
                    {
                        "split_num": start_bracket,
                        "start_m": round(first_dist, 1),
                        "end_m": round(cur_d, 1),
                        "distance_m": round(seg_d, 1),
                        "duration_s": round(seg_t, 1),
                        "pace_500m_s": pace,
                        "avg_watts": avg_w,
                        "avg_spm": avg_spm,
                        "strokes": max(0, cur_s - first_str),
                        "avg_hr": avg_hr,
                        "in_progress": True,
                    }
                )
            return splits

    # Walk samples and emit completed 500m splits
    last_boundary_m = start_bracket * 500.0
    for idx, s in enumerate(samples):
        d = float(s.get("distance_m", 0.0) or 0.0)
        while d >= next_boundary_idx * 500.0:
            boundary_m = next_boundary_idx * 500.0
            cross_t, cross_str = _interp_crossing(boundary_m, idx)
            dur_s = max(0.1, cross_t - prev_t)
            avg_w, avg_spm, avg_hr = _segment_stats(last_boundary_m, boundary_m, dur_s)
            splits.append(
                {
                    "split_num": next_boundary_idx,
                    "start_m": int(last_boundary_m),
                    "end_m": int(boundary_m),
                    "distance_m": 500.0,
                    "duration_s": round(dur_s, 1),
                    "pace_500m_s": round(dur_s, 1),
                    "avg_watts": avg_w,
                    "avg_spm": avg_spm,
                    "strokes": max(0, cross_str - prev_str),
                    "avg_hr": avg_hr,
                    "in_progress": False,
                }
            )
            prev_t = cross_t
            prev_str = cross_str
            last_boundary_m = boundary_m
            next_boundary_idx += 1

    # Add trailing partial split (in-progress during live row, or final partial split for saved workout)
    last = samples[-1]
    end_dist = float(current_distance_m if current_distance_m is not None else last.get("distance_m", 0.0))
    end_t = float(current_elapsed_s if current_elapsed_s is not None else last.get("elapsed_s", 0.0))
    end_str = int(current_strokes if current_strokes is not None else last.get("strokes", 0))
    rem_dist = end_dist - last_boundary_m
    rem_dur = max(0.0, end_t - prev_t)
    if rem_dist >= (5.0 if is_active else 20.0) and rem_dur >= 1.0:
        avg_w, avg_spm, avg_hr = _segment_stats(last_boundary_m, end_dist, rem_dur)
        pace = round(500.0 / (rem_dist / rem_dur), 1) if rem_dist > 10.0 and rem_dur > 2.0 else current_split_500m_s
        splits.append(
            {
                "split_num": next_boundary_idx,
                "start_m": int(last_boundary_m),
                "end_m": round(end_dist, 1),
                "distance_m": round(rem_dist, 1),
                "duration_s": round(rem_dur, 1),
                "pace_500m_s": pace,
                "avg_watts": avg_w,
                "avg_spm": avg_spm,
                "strokes": max(0, end_str - prev_str),
                "avg_hr": avg_hr,
                "in_progress": bool(is_active),
            }
        )

    return splits


def compute_projections(
    distance_m: float,
    elapsed_s: float,
    cur_speed_mps: float,
    avg_speed_mps: float,
) -> dict[str, Any]:
    """Compute live /2km pace and projected 2k / 5k finish times at current & average pace."""
    split_2k = round(2000.0 / cur_speed_mps, 1) if cur_speed_mps > 0.15 else 0.0
    avg_split_2k = round(2000.0 / avg_speed_mps, 1) if avg_speed_mps > 0.15 else 0.0

    def _eta(target_m: float, speed_mps: float) -> float:
        if distance_m >= target_m:
            return 0.0
        if speed_mps <= 0.15:
            return 0.0
        rem = target_m - distance_m
        return round(elapsed_s + (rem / speed_mps), 1)

    return {
        "split_2000m_s": split_2k,
        "avg_split_2000m_s": avg_split_2k,
        "rem_2k_m": round(max(0.0, 2000.0 - distance_m), 1),
        "rem_5k_m": round(max(0.0, 5000.0 - distance_m), 1),
        "completed_2k": distance_m >= 2000.0,
        "completed_5k": distance_m >= 5000.0,
        "eta_2k_avg_s": _eta(2000.0, avg_speed_mps),
        "eta_2k_cur_s": _eta(2000.0, cur_speed_mps),
        "eta_5k_avg_s": _eta(5000.0, avg_speed_mps),
        "eta_5k_cur_s": _eta(5000.0, cur_speed_mps),
    }


def _interpolate_ghost_at(
    times: list[float],
    samples: list[dict[str, Any]],
    avg_speed_mps: float,
    avg_watts: float,
    avg_split_500m_s: float,
    elapsed_s: float,
) -> tuple[float, float, float, bool]:
    """Return (distance_m, watts, split_500m_s, extrapolated) for a ghost workout at elapsed_s."""
    if elapsed_s <= 0.0:
        return 0.0, avg_watts, avg_split_500m_s, False
    if not samples or not times:
        return round(avg_speed_mps * elapsed_s, 1), avg_watts, avg_split_500m_s, True

    if elapsed_s <= times[0]:
        s0 = samples[0]
        frac = (elapsed_s / times[0]) if times[0] > 0 else 1.0
        return (
            round(float(s0["distance_m"]) * frac, 1),
            float(s0.get("watts") or avg_watts),
            float(s0.get("split_500m_s") or avg_split_500m_s),
            False,
        )

    if elapsed_s >= times[-1]:
        last = samples[-1]
        extra_t = elapsed_s - times[-1]
        dist = float(last["distance_m"]) + avg_speed_mps * extra_t
        return round(dist, 1), avg_watts, avg_split_500m_s, extra_t > 1.0

    idx = bisect_right(times, elapsed_s)
    idx = max(1, min(idx, len(samples) - 1))
    s_lo = samples[idx - 1]
    s_hi = samples[idx]
    t_lo = times[idx - 1]
    t_hi = times[idx]
    span = t_hi - t_lo
    frac = ((elapsed_s - t_lo) / span) if span > 0.001 else 0.0

    dist = float(s_lo["distance_m"]) + frac * (float(s_hi["distance_m"]) - float(s_lo["distance_m"]))
    watts = float(s_lo["watts"]) + frac * (float(s_hi["watts"]) - float(s_lo["watts"]))
    split_lo = float(s_lo.get("split_500m_s") or avg_split_500m_s)
    split_hi = float(s_hi.get("split_500m_s") or avg_split_500m_s)
    split = split_lo + frac * (split_hi - split_lo)
    return round(dist, 1), round(watts, 1), round(split, 1), False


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

        # Cached ghost pacer state
        self._ghost_mode: str = self.db.get_setting("ghost_mode", "auto") or "auto"
        self._ghost_workout: dict[str, Any] | None = None
        self._ghost_samples: list[dict[str, Any]] = []
        self._ghost_times: list[float] = []
        self._ghost_target_split_s: float = 0.0
        self._reload_ghost_locked()

        self.reader = S4Reader(
            get_preferred_port=lambda: self.db.get_effective_settings(self.cfg)["serial_port"],
            on_update=self._on_s4_update,
            get_tank_volume_l=lambda: self.db.get_effective_settings(self.cfg)["tank_water_level_l"],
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

    # ---------- Ghost / PB Pacer ----------

    def _reload_ghost_locked(self) -> None:
        mode = (self._ghost_mode or "auto").strip()
        self._ghost_workout = None
        self._ghost_samples = []
        self._ghost_times = []
        self._ghost_target_split_s = 0.0

        if mode == "off":
            return

        if mode.startswith("target:"):
            try:
                split_s = float(mode.split(":", 1)[1])
                if 75.0 <= split_s <= 600.0:
                    self._ghost_target_split_s = round(split_s, 1)
                    return
            except ValueError:
                pass
            mode = "auto"

        workout: dict[str, Any] | None = None
        if mode == "auto":
            workout = self.db.get_best_pace_workout()
        else:
            workout = self.db.get_workout(mode)
            if workout is None:
                # Saved workout was deleted; fall back to auto PB
                self._ghost_mode = "auto"
                self.db.set_setting("ghost_mode", "auto")
                workout = self.db.get_best_pace_workout()

        if workout:
            samples = self.db.get_samples(workout["id"])
            self._ghost_workout = workout
            self._ghost_samples = samples
            self._ghost_times = [float(s["elapsed_s"]) for s in samples]

    def set_ghost_mode(self, mode: str) -> dict[str, Any]:
        cleaned = (mode or "auto").strip()
        if cleaned not in ("auto", "off") and not cleaned.startswith("target:"):
            if not self.db.get_workout(cleaned):
                raise ValueError("Selected ghost workout was not found.")
        with self._lock:
            self._ghost_mode = cleaned
            self.db.set_setting("ghost_mode", cleaned)
            self._reload_ghost_locked()
            snap = self.get_snapshot()
        self._broadcast({"type": "state", "data": snap})
        return snap

    def refresh_ghost_cache(self) -> None:
        with self._lock:
            self._reload_ghost_locked()

    def notify_settings_changed(self) -> dict[str, Any]:
        with self._lock:
            snap = self.get_snapshot()
        self._broadcast({"type": "state", "event": "settings", "data": snap})
        return snap

    def _evaluate_ghost_locked(
        self,
        elapsed_s: float,
        current_distance_m: float,
        is_active: bool,
        tank_volume_l: float = DEFAULT_TANK_VOLUME_L,
    ) -> dict[str, Any]:
        mode = self._ghost_mode
        if mode == "off":
            return {"active": False, "mode": "off", "label": "Off"}

        if self._ghost_target_split_s > 0:
            split_s = self._ghost_target_split_s
            speed_mps = 500.0 / split_s
            watts = speed_to_watts(speed_mps, tank_volume_l)
            ghost_dist = round(speed_mps * elapsed_s, 1) if is_active else 0.0
            delta_m = round(current_distance_m - ghost_dist, 1) if is_active else 0.0
            delta_s = round(delta_m / speed_mps, 1) if is_active and speed_mps > 0 else 0.0
            mins = int(split_s // 60)
            secs = split_s - mins * 60
            return {
                "active": True,
                "mode": mode,
                "kind": "target",
                "workout_id": "",
                "label": f"Target {mins}:{secs:04.1f} /500m",
                "avg_split_500m_s": split_s,
                "avg_watts": watts,
                "avg_speed_mps": round(speed_mps, 3),
                "distance_m": ghost_dist,
                "delta_m": delta_m,
                "delta_s": delta_s,
                "extrapolated": False,
            }

        w = self._ghost_workout
        if not w:
            return {
                "active": False,
                "mode": mode,
                "kind": "none",
                "label": "No saved PB yet",
            }

        avg_speed = float(w.get("avg_speed_mps") or 0.0)
        if avg_speed <= 0.1 and float(w.get("avg_split_500m_s") or 0.0) > 0:
            avg_speed = 500.0 / float(w["avg_split_500m_s"])
        avg_watts = float(w.get("avg_watts") or 0.0)
        avg_split = float(w.get("avg_split_500m_s") or 0.0)

        if is_active and elapsed_s > 0:
            g_dist, g_watts, g_split, extrap = _interpolate_ghost_at(
                self._ghost_times,
                self._ghost_samples,
                avg_speed,
                avg_watts,
                avg_split,
                elapsed_s,
            )
            delta_m = round(current_distance_m - g_dist, 1)
            delta_s = round(delta_m / avg_speed, 1) if avg_speed > 0.1 else 0.0
        else:
            g_dist, g_watts, g_split, extrap = 0.0, avg_watts, avg_split, False
            delta_m, delta_s = 0.0, 0.0

        return {
            "active": True,
            "mode": mode,
            "kind": "pb" if mode == "auto" else "workout",
            "workout_id": w["id"],
            "label": w["name"],
            "workout_distance_m": w["distance_m"],
            "workout_duration_s": w["duration_s"],
            "avg_split_500m_s": avg_split,
            "avg_watts": avg_watts,
            "avg_speed_mps": round(avg_speed, 3),
            "distance_m": g_dist,
            "watts": g_watts,
            "split_500m_s": g_split,
            "delta_m": delta_m,
            "delta_s": delta_s,
            "extrapolated": extrap,
        }

    def _ghost_watts_at_locked(
        self,
        elapsed_s: float,
        tank_volume_l: float = DEFAULT_TANK_VOLUME_L,
    ) -> float | None:
        if self._ghost_mode == "off":
            return None
        if self._ghost_target_split_s > 0:
            speed_mps = 500.0 / self._ghost_target_split_s
            return speed_to_watts(speed_mps, tank_volume_l)
        w = self._ghost_workout
        if not w:
            return None
        avg_speed = float(w.get("avg_speed_mps") or 0.0)
        avg_watts = float(w.get("avg_watts") or 0.0)
        avg_split = float(w.get("avg_split_500m_s") or 0.0)
        _, gw, _, _ = _interpolate_ghost_at(
            self._ghost_times,
            self._ghost_samples,
            avg_speed,
            avg_watts,
            avg_split,
            elapsed_s,
        )
        return round(gw, 1)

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
                            "drive_s": raw.drive_time_s,
                            "recovery_s": raw.recovery_time_s,
                            "kcal_hr": raw.kcal_per_hr,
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
        active_drive = [s["drive_s"] for s in samples if s.get("drive_s", 0) > 0]
        active_rec = [s["recovery_s"] for s in samples if s.get("recovery_s", 0) > 0]

        settings = self.db.get_effective_settings(self.cfg)
        eff_tank_l = settings["tank_water_level_l"]
        avg_watts = round(sum(active_watts) / len(active_watts), 1) if active_watts else (
            speed_to_watts(avg_speed_mps, eff_tank_l) if avg_speed_mps > 0 else 0.0
        )
        max_watts = round(max(active_watts), 1) if active_watts else avg_watts
        avg_spm = round(sum(active_spm) / len(active_spm), 1) if active_spm else (
            round(strokes / (duration_s / 60.0), 1) if strokes > 0 and duration_s >= 10 else 0.0
        )
        max_spm = float(max(active_spm)) if active_spm else avg_spm
        avg_hr = round(sum(active_hr) / len(active_hr), 1) if active_hr else 0.0
        max_hr = float(max(active_hr)) if active_hr else 0.0
        avg_drive = round(sum(active_drive) / len(active_drive), 2) if active_drive else 0.0
        avg_rec = round(sum(active_rec) / len(active_rec), 2) if active_rec else 0.0
        avg_ratio = round(avg_rec / avg_drive, 2) if avg_drive >= 0.15 and avg_rec >= 0.15 else 0.0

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
            "avg_drive_s": avg_drive,
            "avg_recovery_s": avg_rec,
            "avg_ratio": avg_ratio,
            "tank_volume_l": eff_tank_l,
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
        self._reload_ghost_locked()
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
            eff_tank_l = settings["tank_water_level_l"]
            raw.configured_tank_volume_l = eff_tank_l
            is_active = self._status == "active"
            elapsed_s = max(0.0, round(now - self._started_at, 1)) if is_active and self._started_at > 0 else 0.0
            idle_for = max(0.0, round(now - self._last_activity_ts, 1)) if is_active else 0.0
            auto_finish_in = max(0.0, round(settings["auto_finish_idle_sec"] - idle_for, 1)) if is_active else 0.0

            eff_elapsed = elapsed_s if is_active else raw.elapsed_s
            eff_dist = self._distance_m if is_active else raw.distance_m
            eff_strokes = self._strokes if is_active else raw.strokes
            eff_kcal = self._calories_kcal if is_active else raw.calories_kcal

            avg_speed = (eff_dist / elapsed_s) if (is_active and elapsed_s > 1.0) else raw.avg_speed_mps
            avg_split = round(500.0 / avg_speed, 1) if avg_speed > 0.15 else 0.0

            active_watts = [s["watts"] for s in self._samples if s["watts"] > 0]
            avg_watts = round(sum(active_watts) / len(active_watts), 1) if active_watts else (
                speed_to_watts(avg_speed, eff_tank_l) if avg_speed > 0.15 else 0.0
            )
            active_spm = [s["stroke_rate"] for s in self._samples if s["stroke_rate"] > 0]
            avg_spm = round(sum(active_spm) / len(active_spm), 1) if active_spm else 0.0

            dist_per_stroke = round(eff_dist / eff_strokes, 2) if eff_strokes > 0 else 0.0

            # Live 500m splits, projections, and ghost pacer
            splits_500m = compute_500m_splits(
                self._samples,
                current_elapsed_s=elapsed_s,
                current_distance_m=self._distance_m,
                current_strokes=self._strokes,
                current_split_500m_s=raw.split_500m_s,
                is_active=is_active,
                tank_volume_l=eff_tank_l,
            ) if is_active else []

            projections = compute_projections(
                distance_m=eff_dist,
                elapsed_s=eff_elapsed,
                cur_speed_mps=raw.speed_mps,
                avg_speed_mps=avg_speed,
            )

            ghost = self._evaluate_ghost_locked(elapsed_s, self._distance_m, is_active, tank_volume_l=eff_tank_l)

            # Chart tail (last 300 points = 5 min rolling) with optional ghost watts reference
            chart_pts = self._samples[-300:]
            has_ghost_ref = bool(ghost.get("active"))
            chart_data = []
            for s in chart_pts:
                pt: dict[str, Any] = {
                    "e": s["elapsed_s"],
                    "w": s["watts"],
                    "p": s["split_500m_s"],
                    "r": s["stroke_rate"],
                    "hr": s["heart_rate"],
                }
                if has_ghost_ref:
                    gw = self._ghost_watts_at_locked(s["elapsed_s"], tank_volume_l=eff_tank_l)
                    if gw is not None:
                        pt["gw"] = gw
                chart_data.append(pt)

            return {
                "ts": now,
                "s4": raw.to_dict(),
                "workout": {
                    "status": self._status,
                    "started_at": self._started_at,
                    "elapsed_s": eff_elapsed,
                    "distance_m": eff_dist,
                    "strokes": eff_strokes,
                    "dist_per_stroke_m": dist_per_stroke,
                    "last_stroke_distance_m": raw.last_stroke_distance_m,
                    "calories_kcal": eff_kcal,
                    "kcal_per_hr": raw.kcal_per_hr,
                    "speed_mps": round(raw.speed_mps, 3),
                    "avg_speed_mps": round(avg_speed, 3),
                    "split_500m_s": raw.split_500m_s,
                    "avg_split_500m_s": avg_split,
                    "split_2000m_s": projections["split_2000m_s"],
                    "avg_split_2000m_s": projections["avg_split_2000m_s"],
                    "watts": raw.watts,
                    "avg_watts": avg_watts,
                    "stroke_rate": raw.stroke_rate,
                    "avg_spm": avg_spm,
                    "heart_rate": raw.heart_rate,
                    "drive_time_s": raw.drive_time_s,
                    "recovery_time_s": raw.recovery_time_s,
                    "drive_recovery_ratio": raw.drive_recovery_ratio,
                    "drive_recovery_source": raw.drive_recovery_source,
                    "stroke_curve": raw.stroke_curve,
                    "idle_for_s": idle_for,
                    "auto_finish_in_s": auto_finish_in,
                    "sample_count": len(self._samples),
                    "splits_500m": splits_500m,
                    "projections": projections,
                    "ghost": ghost,
                    "chart": chart_data,
                },
                "opengym": {
                    "configured": bool(settings["opengym_token"]),
                    "url": settings["opengym_url"],
                    "auto_sync": settings["opengym_auto_sync"],
                },
            }
