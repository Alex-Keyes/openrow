"""OpenGym API client for syncing WaterRower workouts (and triggering OpenGym's Strava sync)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from .exporters import format_duration, format_split

logger = logging.getLogger("openrow.opengym")

# OpenGym catalogue ID for "rowing (with rowing machine)" (cardio -> Strava sport_type "Rowing")
OPENGYM_ROWING_EXERCISE_ID = "1161"
TIMEOUT_S = 15.0
MAX_CONFLICT_RETRIES = 3


def _paths_for(token: str) -> dict[str, str]:
    if token.startswith("ogt_"):
        return {"me": "/api/token/me", "data": "/api/token/data", "mode": "scoped_token"}
    return {"me": "/api/me", "data": "/api/data", "mode": "session_token"}


def _clean_base(url: str) -> str:
    return url.strip().rstrip("/")


def build_opengym_workout(workout: dict[str, Any]) -> dict[str, Any]:
    """Build a native OpenGym cardio workout record matching openGym's log-workout.js schema."""
    start_ms = int(round(workout["started_at"] * 1000))
    end_ms = int(round(workout["ended_at"] * 1000))
    if end_ms <= start_ms:
        end_ms = start_ms + max(60_000, int(round(workout["duration_s"] * 1000)))

    local_date = datetime.fromtimestamp(workout["started_at"]).astimezone().strftime("%Y-%m-%d")
    minutes = max(1, int(round(workout["duration_s"] / 60.0)))
    km = round(max(0.01, workout["distance_m"] / 1000.0), 4)
    speed_kmh = round(min(45.0, km / (minutes / 60.0)), 2)

    parts = [
        f"WaterRower S4",
        f"{workout['distance_m']:.0f} m",
        format_duration(workout["duration_s"]),
        f"avg split {format_split(workout['avg_split_500m_s'])} /500m",
        f"{workout['avg_watts']:.0f} W",
        f"{workout['avg_spm']:.0f} spm",
        f"{workout['strokes']} strokes",
        f"{workout['calories_kcal']:.0f} kcal",
    ]
    if workout.get("avg_hr", 0) > 0:
        parts.append(f"HR {workout['avg_hr']:.0f} bpm")
    note = " · ".join(parts)
    if workout.get("notes"):
        note = f"{workout['notes']}\n{note}"
    note = note[:500]

    og_id = f"or_{workout['id']}"
    return {
        "id": og_id,
        "d": local_date,
        "start": start_ms,
        "end": end_ms,
        "name": (workout.get("name") or "WaterRower Session")[:80],
        "bw": None,
        "routineIds": [],
        "note": note,
        "vol": 0,
        "prs": [],
        "entries": [
            {
                "id": OPENGYM_ROWING_EXERCISE_ID,
                "sets": [
                    {
                        "min": minutes,
                        "km": km,
                        "speed": speed_kmh,
                        "done": True,
                    }
                ],
                "target": {
                    "id": OPENGYM_ROWING_EXERCISE_ID,
                    "mode": "cardio",
                },
            }
        ],
    }


def test_opengym_connection(base_url: str, token: str) -> dict[str, Any]:
    base = _clean_base(base_url)
    tok = token.strip()
    if not base:
        return {"ok": False, "error": "OpenGym URL is not configured."}
    if not tok:
        return {"ok": False, "error": "OpenGym API token is not configured. Create one in OpenGym Settings → Integrations → API tokens."}

    paths = _paths_for(tok)
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    try:
        with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False) as client:
            r = client.get(base + paths["me"], headers=headers)
            if r.status_code == 401:
                return {"ok": False, "error": "OpenGym rejected the token (401). Check or recreate it in Settings → Integrations → API tokens."}
            if not r.is_success:
                return {"ok": False, "error": f"OpenGym returned HTTP {r.status_code}."}
            data = r.json()
            user = data.get("user") or {}
            scopes = data.get("scopes") or {}
            can_write = paths["mode"] == "session_token" or scopes.get("workouts") == "apply"
            return {
                "ok": True,
                "mode": paths["mode"],
                "user": user.get("name") or user.get("id") or "connected",
                "scopes": scopes,
                "can_write_workouts": can_write,
                "warning": None if can_write else "Token does not have 'Workouts: Change directly' scope.",
            }
    except Exception as exc:
        return {"ok": False, "error": f"Could not reach OpenGym at {base}: {exc}"}


def sync_workout_to_opengym(base_url: str, token: str, workout: dict[str, Any]) -> dict[str, Any]:
    """Push a finished WaterRower workout to OpenGym via GET+PUT /api/token/data (or /api/data)."""
    base = _clean_base(base_url)
    tok = token.strip()
    if not base or not tok:
        return {"ok": False, "error": "OpenGym URL or API token not configured."}

    paths = _paths_for(tok)
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    og_workout = build_opengym_workout(workout)
    og_id = og_workout["id"]

    try:
        with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False) as client:
            r = client.get(base + paths["data"], headers=headers)
            if r.status_code == 401:
                return {"ok": False, "error": "OpenGym rejected the token (401)."}
            if r.status_code == 403:
                return {"ok": False, "error": "Token lacks Workouts write scope (403)."}
            if not r.is_success:
                return {"ok": False, "error": f"OpenGym GET failed (HTTP {r.status_code})."}
            got = r.json()

            for attempt in range(1, MAX_CONFLICT_RETRIES + 1):
                state = got.get("state")
                rev = got.get("rev", 0)
                if not isinstance(state, dict):
                    return {
                        "ok": False,
                        "error": "OpenGym profile has no synced state yet — sign in to OpenGym once first.",
                    }

                workouts = list(state.get("workouts") or [])
                if any(isinstance(w, dict) and w.get("id") == og_id for w in workouts):
                    return {"ok": True, "already_synced": True, "workout_id": og_id, "rev": rev}

                workouts.append(og_workout)
                workouts.sort(key=lambda w: (w.get("start") or 0) if isinstance(w, dict) else 0)
                next_state = dict(state)
                next_state["workouts"] = workouts

                body: dict[str, Any] = {"state": next_state, "baseRev": rev}
                if isinstance(state.get("_wid"), str):
                    body["baseWid"] = state["_wid"]

                put = client.put(base + paths["data"], headers=headers, json=body)
                if put.status_code == 409:
                    conflict = put.json()
                    if isinstance(conflict.get("state"), dict) and isinstance(conflict.get("rev"), int):
                        got = {"state": conflict["state"], "rev": conflict["rev"]}
                        logger.info("OpenGym PUT conflict on attempt %d, retrying on rev %d", attempt, got["rev"])
                        continue
                    return {"ok": False, "error": "OpenGym returned 409 conflict without current state."}
                if put.status_code == 401:
                    return {"ok": False, "error": "OpenGym rejected the token on PUT (401)."}
                if put.status_code == 403:
                    return {"ok": False, "error": "Token needs 'Workouts: Change directly' scope in OpenGym (403)."}
                if not put.is_success:
                    detail = ""
                    try:
                        detail = put.json().get("error", "")
                    except Exception:
                        pass
                    return {"ok": False, "error": f"OpenGym PUT failed (HTTP {put.status_code}): {detail}".strip()}

                res = put.json()
                logger.info("Synced workout %s to OpenGym as %s (rev %s)", workout["id"], og_id, res.get("rev"))
                return {"ok": True, "workout_id": og_id, "rev": res.get("rev")}

            return {"ok": False, "error": "OpenGym profile kept changing (409 conflict after retries). Try again."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to sync to OpenGym: {exc}"}
