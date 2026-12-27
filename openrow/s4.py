"""WaterRower S4 USB Serial Protocol reader with auto-detection, stroke mechanics, and graceful reconnect."""

from __future__ import annotations

from collections import deque
import glob
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import serial

logger = logging.getLogger("openrow.s4")

BAUD_RATE = 19200
# WaterRower S4 fluid drag / wattage calibration constants:
# Standard WaterRower factory calibration is 17.0 L (where P ≈ 2.80 * v^3).
# Fluid drag power scales proportionally with tank water volume: P = 2.80 * (L / 17.0) * v^3.
STANDARD_TANK_VOLUME_L = 17.0
DEFAULT_TANK_VOLUME_L = 18.0
MIN_TANK_VOLUME_L = 13.0
MAX_TANK_VOLUME_L = 21.0
BASE_POWER_COEFF = 2.80


def clamp_tank_volume_l(volume_l: float) -> float:
    """Clamp configured tank water level (liters) to realistic WaterRower bounds."""
    return round(max(MIN_TANK_VOLUME_L, min(MAX_TANK_VOLUME_L, float(volume_l))), 1)


def tank_calibration_factor(
    tank_volume_l: float = DEFAULT_TANK_VOLUME_L,
    reference_volume_l: float = STANDARD_TANK_VOLUME_L,
) -> float:
    """Return fluid-drag scaling ratio L / reference_L (default 18.0 / 17.0 ≈ 1.0588)."""
    ref = reference_volume_l if reference_volume_l > 0 else STANDARD_TANK_VOLUME_L
    vol = clamp_tank_volume_l(tank_volume_l) if tank_volume_l > 0 else DEFAULT_TANK_VOLUME_L
    return vol / ref


def speed_to_watts(speed_mps: float, tank_volume_l: float = DEFAULT_TANK_VOLUME_L) -> float:
    """Compute water-level-calibrated rowing power: P = 2.80 * (L / 17.0) * v^3."""
    if speed_mps <= 0.0:
        return 0.0
    factor = tank_calibration_factor(tank_volume_l, STANDARD_TANK_VOLUME_L)
    return round(BASE_POWER_COEFF * factor * (speed_mps**3), 1)
# S4 memory map poll list (commands sent round-robin with polite pacing)
POLL_COMMANDS = (
    "IRD055",  # total distance meters (2B)
    "IRS054",  # fractional distance 1/256 m (1B)
    "IRD14A",  # instantaneous average speed cm/s (2B)
    "IRD148",  # total speed cm/s (2B)
    "IRD088",  # watts (2B)
    "IRT08A",  # total calories in cal (3B -> /1000 = kcal)
    "IRD140",  # total stroke count (2B)
    "IRS1A9",  # stroke rate spm (1B)
    "IRS1A0",  # heart rate bpm (1B)
    "IRS142",  # S4 average whole stroke time (1B, 25ms ticks)
    "IRS143",  # S4 average pull/drive time (1B, 25ms ticks)
    "IRT1E1",  # display time HHMMSS in BCD (3B)
    "IRS1E0",  # display time tenths in BCD (1B)
)

# Low-frequency S4 hardware / device info commands (polled on connect + every 30s)
HW_POLL_COMMANDS = (
    "IRS0A9",  # tank volume (1B, tenths of a liter e.g. 170 -> 17.0 L)
    "IRS049",  # fmisc_flags (1B: bit 2 = lowbat, bit 3 = pc connected)
    "IRS03E",  # fextended (1B: programmed workout / zone mode flags)
    "IRT080",  # lifetime stored total distance odometer (3B: hi, lo, dec)
)

S4_WORKOUT_MODES = (
    (0x10, "Distance"),
    (0x20, "Duration"),
    (0x40, "Distance Intervals"),
    (0x80, "Duration Intervals"),
)


def decode_bcd(hex_two_chars: str) -> int:
    """Decode a 2-character BCD byte (e.g. '45' -> 45). Falls back to hex if non-decimal."""
    try:
        return int(hex_two_chars, 10)
    except ValueError:
        try:
            return int(hex_two_chars, 16)
        except ValueError:
            return 0


def find_s4_port(preferred: str = "") -> str | None:
    """Auto-detect the WaterRower S4 USB CDC serial device."""
    candidates: list[str] = []
    if preferred:
        candidates.append(preferred)
    candidates.append("/dev/waterrower")
    candidates.extend(sorted(glob.glob("/dev/serial/by-id/*WR-S4*")))
    candidates.extend(sorted(glob.glob("/dev/serial/by-id/*WaterRower*")))
    candidates.extend(sorted(glob.glob("/dev/ttyACM*")))

    seen: set[str] = set()
    for path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if os.path.exists(path):
            return path
    return None


def build_stroke_curve(
    raw_pulses: list[tuple[int, int, int]],
    se_dt_ms: int = 0,
    max_points: int = 40,
) -> dict[str, Any] | None:
    """Smooth and downsample a stroke's 25ms flywheel pulse stream into a compact curve."""
    if len(raw_pulses) < 3:
        return None

    # Convert pulse counts per 25ms into pulses/sec (40 Hz window)
    pps_vals = [p * 40.0 for _, p, _ in raw_pulses]
    n = len(pps_vals)
    # 3-point triangular moving average (0.25, 0.5, 0.25) to smooth 25ms quantization
    smoothed: list[float] = []
    for i in range(n):
        prev_v = pps_vals[i - 1] if i > 0 else pps_vals[i]
        next_v = pps_vals[i + 1] if i + 1 < n else pps_vals[i]
        smoothed.append(0.25 * prev_v + 0.5 * pps_vals[i] + 0.25 * next_v)

    peak_pps = round(max(smoothed), 1) if smoothed else 0.0
    if peak_pps <= 0.0:
        return None

    total_ms = raw_pulses[-1][0]
    if n <= max_points:
        indices = list(range(n))
    else:
        step = (n - 1) / float(max_points - 1)
        indices = sorted({min(n - 1, int(round(i * step))) for i in range(max_points)})

    points = [
        {
            "t": raw_pulses[idx][0],
            "v": round(smoothed[idx], 1),
            "d": raw_pulses[idx][2],
        }
        for idx in indices
    ]
    return {
        "se_ms": se_dt_ms,
        "total_ms": total_ms,
        "peak_pps": peak_pps,
        "points": points,
    }


@dataclass
class S4RawState:
    connected: bool = False
    port: str = ""
    firmware: str = ""
    model: str = ""
    error: str = ""
    last_rx_ts: float = 0.0
    last_pulse_ts: float = 0.0
    last_stroke_ts: float = 0.0

    # Hardware / device info
    tank_volume_l: float = 0.0  # Raw S4 register 0x0A9 reading (0.0 if unread)
    configured_tank_volume_l: float = DEFAULT_TANK_VOLUME_L  # Active calibration setting (default 18.0L)
    battery_low: bool | None = None
    misc_flags: int | None = None
    workout_flags: int | None = None
    s4_workout_mode: str = ""
    odometer_m: float = 0.0

    # Raw monitor values
    distance_m_whole: int = 0
    distance_m_frac: float = 0.0
    speed_cm_s: int = 0
    avg_speed_cm_s: int = 0
    watts_raw: int = 0
    calories_cal: int = 0
    kcal_per_hr_measured: float = 0.0
    strokes: int = 0
    stroke_rate: int = 0
    heart_rate: int = 0
    display_time_s: float = 0.0
    display_tenths: int = 0
    stroke_phase: str = "idle"  # "drive" after SS, "recovery" after SE, "idle"
    pulse_count: int = 0
    has_initial_poll: bool = False

    # Stroke mechanics (SS/SE live + S4 0x142/0x143 fallback)
    s4_stroke_whole_ticks: int = 0
    s4_stroke_pull_ticks: int = 0
    drive_time_s: float = 0.0
    recovery_time_s: float = 0.0
    drive_recovery_ratio: float = 0.0
    drive_recovery_source: str = ""
    last_stroke_distance_m: float = 0.0
    stroke_curve: dict[str, Any] | None = None

    # Internal tracking
    _seen_addrs: set[str] = field(default_factory=set)

    @property
    def distance_m(self) -> float:
        return round(self.distance_m_whole + self.distance_m_frac, 2)

    @property
    def speed_mps(self) -> float:
        return self.speed_cm_s / 100.0

    @property
    def avg_speed_mps(self) -> float:
        return self.avg_speed_cm_s / 100.0

    @property
    def effective_tank_volume_l(self) -> float:
        if self.configured_tank_volume_l > 0:
            return clamp_tank_volume_l(self.configured_tank_volume_l)
        if self.tank_volume_l >= MIN_TANK_VOLUME_L:
            return clamp_tank_volume_l(self.tank_volume_l)
        return DEFAULT_TANK_VOLUME_L

    @property
    def watt_calibration_factor(self) -> float:
        """Power multiplier relative to 17.0L standard ergometer baseline (e.g. 18/17 = 1.0588)."""
        return round(tank_calibration_factor(self.effective_tank_volume_l, STANDARD_TANK_VOLUME_L), 4)

    @property
    def s4_watt_scale(self) -> float:
        """Correction factor for raw S4 0x088 watts if S4's internal 0x0A9 volume differs from configured water level.

        When the S4 monitor's own register 0x0A9 already matches the configured water level
        (e.g. both 18.0L), scale is 1.0 so raw S4 watts are not double-scaled. If the S4 is
        still on factory 17.0L (or 0x0A9 is unread) while configured for 18.0L, scale is 18/17.
        """
        s4_ref = (
            self.tank_volume_l
            if MIN_TANK_VOLUME_L <= self.tank_volume_l <= MAX_TANK_VOLUME_L
            else STANDARD_TANK_VOLUME_L
        )
        return self.effective_tank_volume_l / s4_ref

    @property
    def speed_watts(self) -> float:
        if self.speed_cm_s > 0:
            v = self.speed_cm_s / 100.0
            # Water-level-calibrated rowing power curve: P = 2.80 * (L / 17.0) * v^3
            return speed_to_watts(v, self.effective_tank_volume_l)
        return 0.0

    @property
    def watts(self) -> float:
        sw = self.speed_watts
        if self.watts_raw > 0:
            calibrated_raw = round(self.watts_raw * self.s4_watt_scale, 1)
            # S4 register 0x088 can momentarily spike or drop to 1W between strokes;
            # accept calibrated raw S4 watts when consistent with flywheel speed, otherwise use smooth speed power.
            if sw > 0:
                if (0.35 * sw) <= calibrated_raw <= max(sw * 2.2, 60.0):
                    return calibrated_raw
                return sw
            if self.stroke_phase == "drive" and calibrated_raw <= 1500:
                return calibrated_raw
        return sw

    @property
    def split_500m_s(self) -> float:
        v = self.speed_mps
        if v <= 0.15:
            return 0.0
        return round(500.0 / v, 1)

    @property
    def split_2000m_s(self) -> float:
        v = self.speed_mps
        if v <= 0.15:
            return 0.0
        return round(2000.0 / v, 1)

    @property
    def calories_kcal(self) -> float:
        return round(self.calories_cal / 1000.0, 2)

    @property
    def kcal_per_hr(self) -> float:
        if self.speed_mps <= 0.15 and self.watts <= 1.0:
            return 0.0
        if self.kcal_per_hr_measured > 0:
            return round(self.kcal_per_hr_measured, 0)
        if self.watts > 1.0:
            # Standard rowing ergometer energy expenditure: watts * 4 * 0.8604 + 300 kcal/hr
            return round(self.watts * 3.4416 + 300.0, 0)
        return 0.0

    @property
    def elapsed_s(self) -> float:
        return round(self.display_time_s + (self.display_tenths / 10.0), 1)

    @property
    def battery_status(self) -> str:
        if self.battery_low is None:
            return "Unknown"
        return "Low" if self.battery_low else "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "port": self.port,
            "model": self.model,
            "firmware": self.firmware,
            "error": self.error,
            "tank_volume_l": self.tank_volume_l,
            "configured_tank_volume_l": self.effective_tank_volume_l,
            "watt_calibration_factor": self.watt_calibration_factor,
            "s4_watt_scale": round(self.s4_watt_scale, 4),
            "battery_low": self.battery_low,
            "battery_status": self.battery_status,
            "misc_flags": self.misc_flags,
            "workout_flags": self.workout_flags,
            "s4_workout_mode": self.s4_workout_mode,
            "odometer_m": self.odometer_m,
            "distance_m": self.distance_m,
            "speed_mps": round(self.speed_mps, 3),
            "avg_speed_mps": round(self.avg_speed_mps, 3),
            "split_500m_s": self.split_500m_s,
            "split_2000m_s": self.split_2000m_s,
            "watts": self.watts,
            "watts_raw": self.watts_raw,
            "calories_kcal": self.calories_kcal,
            "kcal_per_hr": self.kcal_per_hr,
            "strokes": self.strokes,
            "stroke_rate": self.stroke_rate,
            "heart_rate": self.heart_rate,
            "display_time_s": self.elapsed_s,
            "stroke_phase": self.stroke_phase,
            "drive_time_s": self.drive_time_s,
            "recovery_time_s": self.recovery_time_s,
            "drive_recovery_ratio": self.drive_recovery_ratio,
            "drive_recovery_source": self.drive_recovery_source,
            "last_stroke_distance_m": self.last_stroke_distance_m,
            "stroke_curve": self.stroke_curve,
            "last_pulse_ts": self.last_pulse_ts,
            "last_stroke_ts": self.last_stroke_ts,
            "last_rx_ts": self.last_rx_ts,
        }


class S4Reader:
    """Background reader thread for the WaterRower S4 monitor."""

    def __init__(
        self,
        get_preferred_port: Callable[[], str],
        on_update: Callable[[S4RawState, str], None],
        get_tank_volume_l: Callable[[], float] | None = None,
    ) -> None:
        self._get_preferred_port = get_preferred_port
        self._on_update = on_update
        self._get_tank_volume_l = get_tank_volume_l or (lambda: DEFAULT_TANK_VOLUME_L)
        self._stop_event = threading.Event()
        self._cmd_queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._state = S4RawState()
        self._thread: threading.Thread | None = None

        # Stroke mechanics tracking (monotonic clock)
        self._cur_ss_mono: float | None = None
        self._cur_se_mono: float | None = None
        self._last_se_mono: float | None = None
        self._cur_se_dt_ms: int = 0
        self._stroke_start_dist_m: float | None = None
        self._cur_stroke_pulses: list[tuple[int, int, int]] = []
        self._recent_drives: deque[float] = deque(maxlen=4)
        self._recent_recoveries: deque[float] = deque(maxlen=4)

        # Rolling calorie history for live S4 kcal/hr slope: (mono_ts, calories_kcal)
        self._kcal_history: deque[tuple[float, float]] = deque(maxlen=60)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="openrow-s4", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def send_reset(self) -> None:
        """Queue a RESET command to the WaterRower S4 monitor."""
        self._cmd_queue.put("RESET")

    def _reset_mechanics_locked(self) -> None:
        self._cur_ss_mono = None
        self._cur_se_mono = None
        self._last_se_mono = None
        self._cur_se_dt_ms = 0
        self._stroke_start_dist_m = None
        self._cur_stroke_pulses = []
        self._recent_drives.clear()
        self._recent_recoveries.clear()
        self._kcal_history.clear()
        self._state.drive_time_s = 0.0
        self._state.recovery_time_s = 0.0
        self._state.drive_recovery_ratio = 0.0
        self._state.drive_recovery_source = ""
        self._state.last_stroke_distance_m = 0.0
        self._state.stroke_curve = None
        self._state.kcal_per_hr_measured = 0.0

    def get_state(self) -> S4RawState:
        with self._lock:
            curve_copy = None
            if self._state.stroke_curve is not None:
                curve_copy = {
                    **self._state.stroke_curve,
                    "points": list(self._state.stroke_curve["points"]),
                }
            return S4RawState(
                connected=self._state.connected,
                port=self._state.port,
                firmware=self._state.firmware,
                model=self._state.model,
                error=self._state.error,
                last_rx_ts=self._state.last_rx_ts,
                last_pulse_ts=self._state.last_pulse_ts,
                last_stroke_ts=self._state.last_stroke_ts,
                tank_volume_l=self._state.tank_volume_l,
                configured_tank_volume_l=clamp_tank_volume_l(self._get_tank_volume_l()),
                battery_low=self._state.battery_low,
                misc_flags=self._state.misc_flags,
                workout_flags=self._state.workout_flags,
                s4_workout_mode=self._state.s4_workout_mode,
                odometer_m=self._state.odometer_m,
                distance_m_whole=self._state.distance_m_whole,
                distance_m_frac=self._state.distance_m_frac,
                speed_cm_s=self._state.speed_cm_s,
                avg_speed_cm_s=self._state.avg_speed_cm_s,
                watts_raw=self._state.watts_raw,
                calories_cal=self._state.calories_cal,
                kcal_per_hr_measured=self._state.kcal_per_hr_measured,
                strokes=self._state.strokes,
                stroke_rate=self._state.stroke_rate,
                heart_rate=self._state.heart_rate,
                display_time_s=self._state.display_time_s,
                display_tenths=self._state.display_tenths,
                stroke_phase=self._state.stroke_phase,
                pulse_count=self._state.pulse_count,
                has_initial_poll=self._state.has_initial_poll,
                s4_stroke_whole_ticks=self._state.s4_stroke_whole_ticks,
                s4_stroke_pull_ticks=self._state.s4_stroke_pull_ticks,
                drive_time_s=self._state.drive_time_s,
                recovery_time_s=self._state.recovery_time_s,
                drive_recovery_ratio=self._state.drive_recovery_ratio,
                drive_recovery_source=self._state.drive_recovery_source,
                last_stroke_distance_m=self._state.last_stroke_distance_m,
                stroke_curve=curve_copy,
            )

    def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            preferred = self._get_preferred_port()
            port_path = find_s4_port(preferred)
            if not port_path:
                self._set_disconnected("WaterRower S4 not detected on USB")
                self._stop_event.wait(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
                continue

            ser: serial.Serial | None = None
            try:
                logger.info("Connecting to WaterRower S4 at %s", port_path)
                ser = serial.Serial(
                    port=port_path,
                    baudrate=BAUD_RATE,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    timeout=0.05,
                    write_timeout=1.0,
                )
                ser.reset_input_buffer()
                ser.reset_output_buffer()

                if not self._handshake(ser, port_path):
                    raise RuntimeError("S4 did not respond to USB handshake (_WR_)")

                backoff = 1.0
                self._session_loop(ser)
            except PermissionError as exc:
                msg = f"Permission denied opening {port_path}: {exc}"
                logger.warning(msg)
                self._set_disconnected(msg)
                self._stop_event.wait(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
            except Exception as exc:
                msg = f"S4 connection lost ({port_path}): {exc}"
                logger.warning(msg)
                self._set_disconnected(msg)
                self._stop_event.wait(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
            finally:
                if ser is not None and ser.is_open:
                    try:
                        ser.write(b"EXIT\r\n")
                        ser.flush()
                    except Exception:
                        pass
                    try:
                        ser.close()
                    except Exception:
                        pass

    def _set_disconnected(self, error: str) -> None:
        with self._lock:
            changed = self._state.connected or self._state.error != error
            self._state.connected = False
            self._state.error = error
            self._state.speed_cm_s = 0
            self._state.stroke_rate = 0
            self._state.stroke_phase = "idle"
            self._state.has_initial_poll = False
            self._state._seen_addrs.clear()
            self._reset_mechanics_locked()
            snap = self.get_state()
        if changed:
            self._on_update(snap, "status")

    def _handshake(self, ser: serial.Serial, port_path: str) -> bool:
        ser.write(b"USB\r\n")
        ser.flush()
        deadline = time.monotonic() + 2.5
        buf = b""
        got_wr = False
        while time.monotonic() < deadline and not self._stop_event.is_set():
            chunk = ser.read(256)
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    line_b, buf = buf.split(b"\n", 1)
                    line = line_b.decode("ascii", errors="ignore").strip()
                    if line == "_WR_":
                        got_wr = True
                        break
            if got_wr:
                break
        if not got_wr:
            return False

        # Request firmware version
        ser.write(b"IV?\r\n")
        ser.flush()
        model = "S4"
        firmware = ""
        fw_deadline = time.monotonic() + 1.0
        while time.monotonic() < fw_deadline and not self._stop_event.is_set():
            chunk = ser.read(256)
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    line_b, buf = buf.split(b"\n", 1)
                    line = line_b.decode("ascii", errors="ignore").strip()
                    if line.startswith("IV") and len(line) >= 7:
                        # e.g. IV40210 -> Model 4, FW 02.10
                        model = f"S{line[2]}"
                        firmware = f"{int(line[3:5])}.{line[5:7]}"
                        break
            if firmware:
                break

        now = time.time()
        with self._lock:
            self._state.connected = True
            self._state.port = port_path
            self._state.model = model
            self._state.firmware = firmware
            self._state.error = ""
            self._state.last_rx_ts = now
            self._state.has_initial_poll = False
            self._state._seen_addrs.clear()
            self._reset_mechanics_locked()
            snap = self.get_state()
        logger.info("Connected to WaterRower %s (fw %s) on %s", model, firmware or "unknown", port_path)
        self._on_update(snap, "status")
        return True

    def _session_loop(self, ser: serial.Serial) -> None:
        buf = b""
        poll_idx = 0
        hw_pending: deque[str] = deque(HW_POLL_COMMANDS)
        last_hw_poll_t = time.monotonic()
        last_poll_t = 0.0
        last_emit_t = 0.0
        poll_interval = 0.030  # ~33 cmd/s -> full 13-register cycle ~2.5 Hz
        hw_refresh_interval = 30.0
        emit_interval = 0.25  # 4 Hz live telemetry updates

        while not self._stop_event.is_set():
            # Drain manual commands (e.g. RESET)
            try:
                while True:
                    cmd = self._cmd_queue.get_nowait()
                    ser.write((cmd + "\r\n").encode("ascii"))
                    ser.flush()
                    logger.info("Sent command to S4: %s", cmd)
                    if cmd == "RESET":
                        with self._lock:
                            self._state.distance_m_whole = 0
                            self._state.distance_m_frac = 0.0
                            self._state.speed_cm_s = 0
                            self._state.avg_speed_cm_s = 0
                            self._state.watts_raw = 0
                            self._state.calories_cal = 0
                            self._state.strokes = 0
                            self._state.stroke_rate = 0
                            self._state.display_time_s = 0.0
                            self._state.display_tenths = 0
                            self._state.stroke_phase = "idle"
                            self._state.s4_stroke_whole_ticks = 0
                            self._state.s4_stroke_pull_ticks = 0
                            self._reset_mechanics_locked()
                        hw_pending.extend(HW_POLL_COMMANDS)
                        self._on_update(self.get_state(), "reset")
                        time.sleep(0.25)
            except queue.Empty:
                pass

            now_mono = time.monotonic()
            if now_mono - last_hw_poll_t >= hw_refresh_interval and not hw_pending:
                hw_pending.extend(HW_POLL_COMMANDS)
                last_hw_poll_t = now_mono

            if now_mono - last_poll_t >= poll_interval:
                if hw_pending:
                    cmd = hw_pending.popleft()
                else:
                    cmd = POLL_COMMANDS[poll_idx]
                    poll_idx = (poll_idx + 1) % len(POLL_COMMANDS)
                ser.write((cmd + "\r\n").encode("ascii"))
                last_poll_t = now_mono

            chunk = ser.read(512)
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    line_b, buf = buf.split(b"\n", 1)
                    line = line_b.decode("ascii", errors="ignore").strip()
                    if line:
                        event_kind = self._handle_line(line)
                        if event_kind in ("stroke_start", "stroke_end"):
                            self._on_update(self.get_state(), event_kind)

            # Check serial liveness (S4 sends PING every ~1s when idle + responds to polls)
            with self._lock:
                since_rx = time.time() - self._state.last_rx_ts
                since_pulse = time.time() - self._state.last_pulse_ts
                if since_pulse > 3.5 and self._state.stroke_phase != "idle":
                    self._state.stroke_phase = "idle"
                    self._state.kcal_per_hr_measured = 0.0
            if since_rx > 6.0:
                raise TimeoutError("No data from S4 for 6s")

            if now_mono - last_emit_t >= emit_interval:
                last_emit_t = now_mono
                snap = self.get_state()
                if snap.has_initial_poll:
                    self._on_update(snap, "telemetry")

    def _recompute_drive_recovery_locked(self) -> None:
        """Compute drive time, recovery time, and drive:recovery ratio.

        Prefers live SS/SE measurements; falls back to S4 0x142/0x143 average stroke timers.
        """
        if self._recent_drives and self._recent_recoveries:
            drive = sum(self._recent_drives) / len(self._recent_drives)
            rec = sum(self._recent_recoveries) / len(self._recent_recoveries)
            self._state.drive_time_s = round(drive, 2)
            self._state.recovery_time_s = round(rec, 2)
            self._state.drive_recovery_ratio = round(rec / drive, 2) if drive >= 0.15 else 0.0
            self._state.drive_recovery_source = "ss_se"
            return

        if self._recent_drives:
            self._state.drive_time_s = round(sum(self._recent_drives) / len(self._recent_drives), 2)
            self._state.drive_recovery_source = "ss_se"

        # Fallback to S4's native 25ms stroke timers (0x142 whole, 0x143 pull)
        whole = self._state.s4_stroke_whole_ticks
        pull = self._state.s4_stroke_pull_ticks
        if pull > 0 and whole > pull:
            drive = pull * 0.025
            rec = (whole - pull) * 0.025
            if not self._recent_drives:
                self._state.drive_time_s = round(drive, 2)
            self._state.recovery_time_s = round(rec, 2)
            eff_drive = self._state.drive_time_s or drive
            self._state.drive_recovery_ratio = round(rec / eff_drive, 2) if eff_drive >= 0.15 else 0.0
            if not self._recent_drives:
                self._state.drive_recovery_source = "s4_avg"

    def _update_kcal_rate_locked(self, now_mono: float, kcal: float) -> None:
        if self._kcal_history and kcal < self._kcal_history[-1][1] - 0.1:
            self._kcal_history.clear()
        if not self._kcal_history or now_mono - self._kcal_history[-1][0] >= 0.45:
            self._kcal_history.append((now_mono, kcal))
        # Prune points older than 14s
        while len(self._kcal_history) > 2 and (now_mono - self._kcal_history[0][0]) > 14.0:
            self._kcal_history.popleft()
        if len(self._kcal_history) >= 2:
            t0, k0 = self._kcal_history[0]
            dt = now_mono - t0
            dk = kcal - k0
            if dt >= 4.0 and dk > 0.0:
                rate = (dk / dt) * 3600.0
                if 30.0 <= rate <= 3500.0:
                    if self._state.kcal_per_hr_measured > 0:
                        self._state.kcal_per_hr_measured = 0.65 * self._state.kcal_per_hr_measured + 0.35 * rate
                    else:
                        self._state.kcal_per_hr_measured = rate

    def _handle_line(self, line: str) -> str | None:
        now = time.time()
        now_mono = time.monotonic()
        with self._lock:
            self._state.last_rx_ts = now

            if line == "PING" or line == "_WR_":
                return None
            if line == "ERROR":
                return None
            if line == "SS":
                # Finalize previous stroke's recovery and pulse curve
                if self._last_se_mono is not None:
                    rec = now_mono - self._last_se_mono
                    if 0.15 <= rec <= 8.0:
                        self._recent_recoveries.append(rec)
                if self._cur_stroke_pulses:
                    curve = build_stroke_curve(self._cur_stroke_pulses, self._cur_se_dt_ms)
                    if curve is not None:
                        self._state.stroke_curve = curve
                if self._stroke_start_dist_m is not None:
                    d_stroke = self._state.distance_m - self._stroke_start_dist_m
                    if 0.5 <= d_stroke <= 25.0:
                        self._state.last_stroke_distance_m = round(d_stroke, 2)

                self._cur_ss_mono = now_mono
                self._cur_se_mono = None
                self._cur_se_dt_ms = 0
                self._stroke_start_dist_m = self._state.distance_m
                self._cur_stroke_pulses = []

                self._state.stroke_phase = "drive"
                self._state.last_stroke_ts = now
                self._state.last_pulse_ts = now
                self._recompute_drive_recovery_locked()
                return "stroke_start"
            if line == "SE":
                if self._cur_ss_mono is not None:
                    drv = now_mono - self._cur_ss_mono
                    if 0.15 <= drv <= 4.0:
                        self._recent_drives.append(drv)
                        self._cur_se_mono = now_mono
                        self._last_se_mono = now_mono
                        self._cur_se_dt_ms = int(round(drv * 1000))
                        # Publish drive curve immediately on SE so live sparkline updates right at finish
                        if len(self._cur_stroke_pulses) >= 3:
                            curve = build_stroke_curve(self._cur_stroke_pulses, self._cur_se_dt_ms)
                            if curve is not None:
                                self._state.stroke_curve = curve
                self._state.stroke_phase = "recovery"
                self._recompute_drive_recovery_locked()
                return "stroke_end"
            if line.startswith("P") and len(line) == 3:
                try:
                    pulses = int(line[1:3], 16)
                except ValueError:
                    return None
                if pulses > 0:
                    self._state.pulse_count += pulses
                    self._state.last_pulse_ts = now
                if self._cur_ss_mono is not None:
                    dt_ms = int(round((now_mono - self._cur_ss_mono) * 1000))
                    if 0 <= dt_ms <= 8000 and len(self._cur_stroke_pulses) < 350:
                        phase_int = 1 if self._state.stroke_phase == "drive" else 0
                        self._cur_stroke_pulses.append((dt_ms, pulses, phase_int))
                return None

            # Memory read responses:
            # IDS<AAA><XX> (1 byte)
            # IDD<AAA><XXXX> (2 bytes)
            # IDT<AAA><XXXXXX> (3 bytes)
            if len(line) >= 8 and line[:3] in ("IDS", "IDD", "IDT"):
                kind = line[:3]
                addr = line[3:6].upper()
                val_hex = line[6:]
                try:
                    if kind == "IDS" and len(val_hex) >= 2:
                        val = int(val_hex[:2], 16)
                        if addr == "054":
                            self._state.distance_m_frac = val / 256.0
                        elif addr == "1A9":
                            self._state.stroke_rate = val
                        elif addr == "1A0":
                            self._state.heart_rate = val & 0xFF
                        elif addr == "1E0":
                            self._state.display_tenths = min(9, decode_bcd(val_hex[:2]))
                        elif addr == "142":
                            self._state.s4_stroke_whole_ticks = val
                            self._recompute_drive_recovery_locked()
                        elif addr == "143":
                            self._state.s4_stroke_pull_ticks = val
                            self._recompute_drive_recovery_locked()
                        elif addr == "0A9":
                            # S4 stores tank volume in 0.1 L units (e.g. 170 -> 17.0 L)
                            if val > 0:
                                self._state.tank_volume_l = round(val / 10.0, 1) if val >= 50 else float(val)
                        elif addr == "049":
                            self._state.misc_flags = val
                            self._state.battery_low = bool(val & 0x04)
                        elif addr == "03E":
                            self._state.workout_flags = val
                            mode = next((name for bit, name in S4_WORKOUT_MODES if val & bit), "")
                            self._state.s4_workout_mode = mode
                    elif kind == "IDD" and len(val_hex) >= 4:
                        val = int(val_hex[:4], 16)
                        if addr == "055":
                            self._state.distance_m_whole = val
                        elif addr == "14A":
                            self._state.speed_cm_s = val
                        elif addr == "148":
                            self._state.avg_speed_cm_s = val
                        elif addr == "088":
                            self._state.watts_raw = val
                        elif addr == "140":
                            self._state.strokes = val
                    elif kind == "IDT" and len(val_hex) >= 6:
                        if addr == "08A":
                            self._state.calories_cal = int(val_hex[:6], 16)
                            self._update_kcal_rate_locked(now_mono, self._state.calories_cal / 1000.0)
                        elif addr == "080":
                            # IRT080 returns 082 (hi), 081 (lo), 080 (dec)
                            whole = int(val_hex[0:4], 16)
                            dec = int(val_hex[4:6], 16)
                            self._state.odometer_m = round(whole + (dec / 100.0), 1)
                        elif addr == "1E1":
                            # IRT1E1 returns mem[1E3] (hr), mem[1E2] (min), mem[1E1] (sec) in BCD
                            hr = decode_bcd(val_hex[0:2])
                            mn = decode_bcd(val_hex[2:4])
                            sc = decode_bcd(val_hex[4:6])
                            self._state.display_time_s = float(hr * 3600 + mn * 60 + sc)
                except ValueError:
                    return None

                self._state._seen_addrs.add(addr)
                if {"055", "14A", "140", "1E1"}.issubset(self._state._seen_addrs):
                    self._state.has_initial_poll = True
        return None
