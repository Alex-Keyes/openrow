# OpenRow

Lightweight WaterRower S4 USB telemetry service, live Web UI, `.fit`/`.tcx` workout exporter, and OpenGym (→ Strava) sync bridge.

## Features

- **WaterRower S4 USB reader** (`19200 8N1`): auto-detects `/dev/waterrower`, `/dev/serial/by-id/*WR-S4*`, or `/dev/ttyACM*`, handles disconnects/reconnects gracefully, and streams live split (`/500m`), meters, watts, stroke rate (SPM), strokes, calories, elapsed time, drive:recovery timing, flywheel pulse curve, and heart rate.
- **18L Tank Water Level Wattage Calibration**: defaults to **18.0 L** (`TANK_WATER_LEVEL_L=18`, configurable in Settings / API). Calibrates speed-derived power with `P = 2.80 × (L / 17.0) × v³` (+5.9% over the 17.0 L factory baseline), and scales raw S4 `0x088` watts by `configured_L / s4_0x0A9_L` only when the S4 monitor's own register `0x0A9` differs from the configured water level (preventing double-scaling when S4 Program 8 is already set to 18L).
- **Auto workout detection**: automatically starts recording when you pull the handle, logs 1 Hz telemetry to SQLite, and auto-saves + exports after an idle timeout (default 120s) or monitor reset.
- **Live Web UI** (`:8095`): responsive dark-mode ergometer dashboard via WebSocket (with SSE fallback), header toggle between **"On the Rower"** (full-viewport, zero-scroll, high-contrast big-number mode with Screen Wake Lock) and **"Detailed"** (live power/SPM chart, stroke mechanics, 500m splits & ETAs, Ghost/PB pacer, and workout history).
- **FIT & TCX exports**: every saved workout is exported to `data/exports/*.fit` (Garmin FIT v2.0 Indoor Rowing) and `*.tcx` for direct upload to Strava, Garmin Connect, or Intervals.icu.
- **OpenGym & Strava integration**: logs finished sessions natively to OpenGym (`rowing (with rowing machine)`, exercise `1161`). When Strava integration is enabled in OpenGym, OpenGym automatically uploads the session to Strava as `Rowing`.

## Quick Start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m openrow
```

Open `http://localhost:8095` in your browser. Ensure your user has access to the USB serial device (e.g. member of the `dialout` group on Linux, or configure a udev rule for `/dev/waterrower`).

## Setup OpenGym Sync

1. Open OpenGym → **Settings → Integrations → API tokens** → create a token with **Workouts: Change directly**.
2. Click the gear icon (or **OpenGym Setup** pill) in OpenRow (`http://localhost:8095`), paste the `ogt_...` token, click **Test OpenGym Connection**, and save.

## Configuration

Copy `.env.example` to `.env` to override defaults (`OPENROW_HOST`, `OPENROW_PORT`, `OPENROW_SERIAL_PORT`, `TANK_WATER_LEVEL_L`, `OPENGYM_URL`, `OPENGYM_TOKEN`, `OPENGYM_AUTO_SYNC`, `AUTO_FINISH_IDLE_SEC`, `MIN_WORKOUT_METERS`). Most settings can also be updated at runtime from the Web UI Settings modal.
