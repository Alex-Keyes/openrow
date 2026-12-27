"""FastAPI server for OpenRow live telemetry (WebSocket + SSE), REST API, and Web UI."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import AppConfig, PROJECT_DIR, ensure_dirs
from .db import Database
from .opengym import test_opengym_connection
from .s4 import STANDARD_TANK_VOLUME_L, clamp_tank_volume_l, tank_calibration_factor
from .workout_manager import WorkoutManager, compute_500m_splits

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("openrow.server")

STATIC_DIR = PROJECT_DIR / "static"

cfg = AppConfig()
ensure_dirs()
db = Database()
manager = WorkoutManager(cfg, db)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    manager.bind_loop(asyncio.get_running_loop())
    manager.start()
    logger.info("OpenRow started on http://%s:%d", cfg.host, cfg.port)
    try:
        yield
    finally:
        manager.stop()
        db.close()
        logger.info("OpenRow stopped")


app = FastAPI(title="OpenRow", version="0.2.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class SaveWorkoutBody(BaseModel):
    name: str | None = None
    notes: str = ""


class UpdateWorkoutBody(BaseModel):
    name: str | None = None
    notes: str | None = None


class GhostBody(BaseModel):
    mode: str = "auto"


class SettingsBody(BaseModel):
    serial_port: str | None = None
    opengym_url: str | None = None
    opengym_token: str | None = None
    opengym_auto_sync: bool | None = None
    auto_finish_idle_sec: int | None = None
    min_workout_meters: int | None = None
    tank_water_level_l: float | None = None


class TestOpenGymBody(BaseModel):
    opengym_url: str | None = None
    opengym_token: str | None = None


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    snap = manager.get_snapshot()
    return {
        "ok": True,
        "s4_connected": snap["s4"]["connected"],
        "s4_port": snap["s4"]["port"],
        "s4_firmware": snap["s4"]["firmware"],
        "s4_tank_volume_l": snap["s4"]["tank_volume_l"],
        "tank_water_level_l": snap["s4"]["configured_tank_volume_l"],
        "watt_calibration_factor": snap["s4"]["watt_calibration_factor"],
        "s4_battery_status": snap["s4"]["battery_status"],
        "workout_status": snap["workout"]["status"],
    }


@app.get("/api/status")
async def status() -> dict[str, Any]:
    return manager.get_snapshot()


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    q = manager.subscribe()
    try:
        await ws.send_json({"type": "state", "data": manager.get_snapshot()})
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=15.0)
                await ws.send_json(msg)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "heartbeat", "data": manager.get_snapshot()})
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        manager.unsubscribe(q)


@app.get("/api/events")
async def sse_events() -> StreamingResponse:
    q = manager.subscribe()

    async def gen():
        try:
            init = json.dumps({"type": "state", "data": manager.get_snapshot()})
            yield f"data: {init}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {json.dumps(msg)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            manager.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- Workout Controls ----------


@app.post("/api/workout/start")
async def start_workout() -> dict[str, Any]:
    return {"ok": True, "snapshot": manager.start_manual()}


@app.post("/api/workout/save")
async def save_workout(body: SaveWorkoutBody | None = None) -> dict[str, Any]:
    b = body or SaveWorkoutBody()
    res = manager.save_manual(name=b.name, notes=b.notes)
    if not res.get("saved"):
        raise HTTPException(status_code=400, detail=res.get("error", "Cannot save workout"))
    return res


@app.post("/api/workout/discard")
async def discard_workout() -> dict[str, Any]:
    return {"ok": True, "snapshot": manager.discard_active()}


@app.post("/api/s4/reset")
async def reset_s4() -> dict[str, Any]:
    return {"ok": True, **manager.reset_s4()}


# ---------- Ghost / PB Pacer ----------


@app.get("/api/ghost")
async def get_ghost() -> dict[str, Any]:
    snap = manager.get_snapshot()
    return {"ghost": snap["workout"]["ghost"]}


@app.put("/api/ghost")
async def set_ghost(body: GhostBody) -> dict[str, Any]:
    try:
        snap = manager.set_ghost_mode(body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True, "ghost": snap["workout"]["ghost"], "snapshot": snap}


# ---------- Workout History & Exports ----------


@app.get("/api/workouts")
async def list_workouts(limit: int = 100) -> dict[str, Any]:
    return {"workouts": db.list_workouts(limit=min(500, max(1, limit)))}


@app.get("/api/workouts/{workout_id}")
async def get_workout(workout_id: str) -> dict[str, Any]:
    w = db.get_workout(workout_id)
    if not w:
        raise HTTPException(status_code=404, detail="Workout not found")
    samples = db.get_samples(workout_id)
    splits_500m = compute_500m_splits(
        samples,
        current_elapsed_s=w["duration_s"],
        current_distance_m=w["distance_m"],
        current_strokes=w["strokes"],
        current_split_500m_s=w["avg_split_500m_s"],
        is_active=False,
        tank_volume_l=w.get("tank_volume_l") or db.get_effective_settings(cfg)["tank_water_level_l"],
    )
    return {"workout": w, "samples": samples, "splits_500m": splits_500m}


@app.patch("/api/workouts/{workout_id}")
async def update_workout(workout_id: str, body: UpdateWorkoutBody) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if body.name is not None:
        fields["name"] = body.name.strip()[:80] or "WaterRower Session"
    if body.notes is not None:
        fields["notes"] = body.notes.strip()[:500]
    updated = db.update_workout(workout_id, **fields)
    if not updated:
        raise HTTPException(status_code=404, detail="Workout not found")
    manager.refresh_ghost_cache()
    return {"workout": updated}


@app.delete("/api/workouts/{workout_id}")
async def delete_workout(workout_id: str) -> dict[str, Any]:
    deleted = db.delete_workout(workout_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Workout not found")
    for k in ("tcx_path", "fit_path"):
        p = deleted.get(k)
        if p:
            try:
                Path(p).unlink(missing_ok=True)
            except Exception:
                pass
    manager.refresh_ghost_cache()
    return {"ok": True, "deleted_id": workout_id}


@app.get("/api/workouts/{workout_id}/tcx")
async def download_tcx(workout_id: str) -> FileResponse:
    path = manager.ensure_export_file(workout_id, "tcx")
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="Workout not found")
    return FileResponse(
        path,
        media_type="application/vnd.garmin.tcx+xml",
        filename=f"{workout_id}.tcx",
    )


@app.get("/api/workouts/{workout_id}/fit")
async def download_fit(workout_id: str) -> FileResponse:
    path = manager.ensure_export_file(workout_id, "fit")
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="Workout not found")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{workout_id}.fit",
    )


@app.post("/api/workouts/{workout_id}/sync-opengym")
async def sync_workout(workout_id: str) -> dict[str, Any]:
    res = await asyncio.to_thread(manager.sync_workout_by_id, workout_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "OpenGym sync failed"))
    return res


# ---------- Settings ----------


def _mask_token(tok: str) -> str:
    if not tok:
        return ""
    if len(tok) <= 10:
        return "*" * len(tok)
    return tok[:6] + "…" + tok[-4:]


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    s = db.get_effective_settings(cfg)
    tank_l = s["tank_water_level_l"]
    return {
        "serial_port": s["serial_port"],
        "opengym_url": s["opengym_url"],
        "opengym_token_set": bool(s["opengym_token"]),
        "opengym_token_hint": _mask_token(s["opengym_token"]),
        "opengym_auto_sync": s["opengym_auto_sync"],
        "auto_finish_idle_sec": s["auto_finish_idle_sec"],
        "min_workout_meters": s["min_workout_meters"],
        "tank_water_level_l": tank_l,
        "standard_tank_volume_l": STANDARD_TANK_VOLUME_L,
        "watt_calibration_factor": round(tank_calibration_factor(tank_l, STANDARD_TANK_VOLUME_L), 4),
        "ghost_mode": s["ghost_mode"],
    }


@app.put("/api/settings")
async def save_settings(body: SettingsBody) -> dict[str, Any]:
    if body.serial_port is not None:
        db.set_setting("serial_port", body.serial_port.strip())
    if body.opengym_url is not None:
        db.set_setting("opengym_url", body.opengym_url.strip())
    if body.opengym_token is not None:
        tok = body.opengym_token.strip()
        # Allow clearing with explicit "__CLEAR__", otherwise only overwrite if non-empty and not masked
        if tok == "__CLEAR__":
            db.set_setting("opengym_token", "")
        elif tok and "…" not in tok:
            db.set_setting("opengym_token", tok)
    if body.opengym_auto_sync is not None:
        db.set_setting("opengym_auto_sync", "true" if body.opengym_auto_sync else "false")
    if body.auto_finish_idle_sec is not None:
        db.set_setting("auto_finish_idle_sec", str(max(15, min(1800, body.auto_finish_idle_sec))))
    if body.min_workout_meters is not None:
        db.set_setting("min_workout_meters", str(max(10, min(5000, body.min_workout_meters))))
    if body.tank_water_level_l is not None:
        db.set_setting("tank_water_level_l", str(clamp_tank_volume_l(body.tank_water_level_l)))
    manager.notify_settings_changed()
    return await get_settings()


@app.post("/api/settings/test-opengym")
async def test_opengym(body: TestOpenGymBody | None = None) -> dict[str, Any]:
    s = db.get_effective_settings(cfg)
    url = (body.opengym_url.strip() if body and body.opengym_url else s["opengym_url"])
    tok = (
        body.opengym_token.strip()
        if body and body.opengym_token and "…" not in body.opengym_token
        else s["opengym_token"]
    )
    return await asyncio.to_thread(test_opengym_connection, url, tok)
