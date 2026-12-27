"""WaterRower S4 USB Serial Protocol reader with auto-detection and graceful reconnect."""

from __future__ import annotations

import glob
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import serial

logger = logging.getLogger("openrow.s4")

BAUD_RATE = 19200
# S4 memory map poll list (commands sent round-robin with polite pacing)
POLL_COMMANDS = (
    "IRD055",  # total distance meters (2B)
    "IRS054",  # fractional distance 1/256 m (1B)
    "IRD14A",  # instantaneous speed cm/s (2B)
    "IRD148",  # average speed cm/s (2B)
    "IRD088",  # watts (2B)
    "IRT08A",  # total calories in cal (3B -> /1000 = kcal)
    "IRD140",  # total stroke count (2B)
    "IRS1A9",  # stroke rate spm (1B)
    "IRS1A0",  # heart rate bpm (1B)
    "IRT1E1",  # display time HHMMSS in BCD (3B)
    "IRS1E0",  # display time tenths in BCD (1B)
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

    # Raw monitor values
    distance_m_whole: int = 0
    distance_m_frac: float = 0.0
    speed_cm_s: int = 0
    avg_speed_cm_s: int = 0
    watts_raw: int = 0
    calories_cal: int = 0
    strokes: int = 0
    stroke_rate: int = 0
    heart_rate: int = 0
    display_time_s: float = 0.0
    display_tenths: int = 0
    stroke_phase: str = "idle"  # "drive" after SS, "recovery" after SE, "idle"
    pulse_count: int = 0
    has_initial_poll: bool = False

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
    def watts(self) -> float:
        if self.watts_raw > 0:
            return float(self.watts_raw)
        if self.speed_cm_s > 0:
            v = self.speed_cm_s / 100.0
            # Standard rowing ergometer power curve P = 2.80 * v^3
            return round(2.80 * (v**3), 1)
        return 0.0

    @property
    def split_500m_s(self) -> float:
        v = self.speed_mps
        if v <= 0.15:
            return 0.0
        return round(500.0 / v, 1)

    @property
    def calories_kcal(self) -> float:
        return round(self.calories_cal / 1000.0, 2)

    @property
    def elapsed_s(self) -> float:
        return round(self.display_time_s + (self.display_tenths / 10.0), 1)

    def to_dict(self) -> dict:
        return {
            "connected": self.connected,
            "port": self.port,
            "model": self.model,
            "firmware": self.firmware,
            "error": self.error,
            "distance_m": self.distance_m,
            "speed_mps": round(self.speed_mps, 3),
            "avg_speed_mps": round(self.avg_speed_mps, 3),
            "split_500m_s": self.split_500m_s,
            "watts": self.watts,
            "calories_kcal": self.calories_kcal,
            "strokes": self.strokes,
            "stroke_rate": self.stroke_rate,
            "heart_rate": self.heart_rate,
            "display_time_s": self.elapsed_s,
            "stroke_phase": self.stroke_phase,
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
    ) -> None:
        self._get_preferred_port = get_preferred_port
        self._on_update = on_update
        self._stop_event = threading.Event()
        self._cmd_queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.RLock()
        self._state = S4RawState()
        self._thread: threading.Thread | None = None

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

    def get_state(self) -> S4RawState:
        with self._lock:
            return S4RawState(
                connected=self._state.connected,
                port=self._state.port,
                firmware=self._state.firmware,
                model=self._state.model,
                error=self._state.error,
                last_rx_ts=self._state.last_rx_ts,
                last_pulse_ts=self._state.last_pulse_ts,
                last_stroke_ts=self._state.last_stroke_ts,
                distance_m_whole=self._state.distance_m_whole,
                distance_m_frac=self._state.distance_m_frac,
                speed_cm_s=self._state.speed_cm_s,
                avg_speed_cm_s=self._state.avg_speed_cm_s,
                watts_raw=self._state.watts_raw,
                calories_cal=self._state.calories_cal,
                strokes=self._state.strokes,
                stroke_rate=self._state.stroke_rate,
                heart_rate=self._state.heart_rate,
                display_time_s=self._state.display_time_s,
                display_tenths=self._state.display_tenths,
                stroke_phase=self._state.stroke_phase,
                pulse_count=self._state.pulse_count,
                has_initial_poll=self._state.has_initial_poll,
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
            snap = self.get_state()
        logger.info("Connected to WaterRower %s (fw %s) on %s", model, firmware or "unknown", port_path)
        self._on_update(snap, "status")
        return True

    def _session_loop(self, ser: serial.Serial) -> None:
        buf = b""
        poll_idx = 0
        last_poll_t = 0.0
        last_emit_t = 0.0
        poll_interval = 0.032  # ~31 cmd/s -> full 11-register cycle ~2.8 Hz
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
                        self._on_update(self.get_state(), "reset")
                        time.sleep(0.25)
            except queue.Empty:
                pass

            now_mono = time.monotonic()
            if now_mono - last_poll_t >= poll_interval:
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
            if since_rx > 6.0:
                raise TimeoutError("No data from S4 for 6s")

            if now_mono - last_emit_t >= emit_interval:
                last_emit_t = now_mono
                snap = self.get_state()
                if snap.has_initial_poll:
                    self._on_update(snap, "telemetry")

    def _handle_line(self, line: str) -> str | None:
        now = time.time()
        with self._lock:
            self._state.last_rx_ts = now

            if line == "PING" or line == "_WR_":
                return None
            if line == "ERROR":
                return None
            if line == "SS":
                self._state.stroke_phase = "drive"
                self._state.last_stroke_ts = now
                self._state.last_pulse_ts = now
                return "stroke_start"
            if line == "SE":
                self._state.stroke_phase = "recovery"
                return "stroke_end"
            if line.startswith("P") and len(line) == 3:
                try:
                    pulses = int(line[1:3], 16)
                except ValueError:
                    return None
                if pulses > 0:
                    self._state.pulse_count += pulses
                    self._state.last_pulse_ts = now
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
                            self._state.heart_rate = val
                        elif addr == "1E0":
                            self._state.display_tenths = min(9, decode_bcd(val_hex[:2]))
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
