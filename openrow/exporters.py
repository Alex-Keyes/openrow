"""Workout file exporters: Garmin TCX (XML) and FIT v2.0 (binary) for Strava / Garmin / Intervals.icu."""

from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# FIT epoch: 1989-12-31T00:00:00Z
FIT_EPOCH_OFFSET = 631065600

# FIT CRC-16 lookup table (official Garmin FIT SDK nibble algorithm)
_CRC_TABLE = (
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
)


def fit_crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[byte & 0xF]
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc & 0xFFFF


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _fit_ts(ts: float) -> int:
    return max(0, int(round(ts)) - FIT_EPOCH_OFFSET)


def _clamp_u8(val: float, invalid: int = 0xFF) -> int:
    iv = int(round(val))
    if iv <= 0:
        return invalid
    return min(254, iv)


def _clamp_u16(val: float, invalid: int = 0xFFFF) -> int:
    iv = int(round(val))
    if iv < 0:
        return invalid
    return min(65534, iv)


def _clamp_u32(val: float, invalid: int = 0xFFFFFFFF) -> int:
    iv = int(round(val))
    if iv < 0:
        return invalid
    return min(0xFFFFFFFE, iv)


def format_split(split_s: float) -> str:
    if split_s <= 0 or split_s > 3600:
        return "--:--"
    mins = int(split_s // 60)
    secs = split_s - mins * 60
    return f"{mins}:{secs:04.1f}"


def format_duration(sec: float) -> str:
    total = max(0, int(round(sec)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# ---------- TCX Exporter ----------


def build_tcx_bytes(workout: dict[str, Any], samples: list[dict[str, Any]]) -> bytes:
    ns_tcx = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
    ns_tpx = "http://www.garmin.com/xmlschemas/ActivityExtension/v2"
    ns_xsi = "http://www.w3.org/2001/XMLSchema-instance"

    ET.register_namespace("", ns_tcx)
    ET.register_namespace("tpx", ns_tpx)
    ET.register_namespace("xsi", ns_xsi)

    root = ET.Element(
        f"{{{ns_tcx}}}TrainingCenterDatabase",
        {
            f"{{{ns_xsi}}}schemaLocation": (
                f"{ns_tcx} http://www.garmin.com/xmlschemas/TrainingCenterDatabasev2.xsd"
            )
        },
    )
    activities = ET.SubElement(root, f"{{{ns_tcx}}}Activities")
    # TCX schema allows Running, Biking, Other — Strava/Garmin parse "Other" cleanly and read Notes
    activity = ET.SubElement(activities, f"{{{ns_tcx}}}Activity", {"Sport": "Other"})

    start_iso = _iso_utc(workout["started_at"])
    ET.SubElement(activity, f"{{{ns_tcx}}}Id").text = start_iso

    lap = ET.SubElement(activity, f"{{{ns_tcx}}}Lap", {"StartTime": start_iso})
    ET.SubElement(lap, f"{{{ns_tcx}}}TotalTimeSeconds").text = f"{workout['duration_s']:.1f}"
    ET.SubElement(lap, f"{{{ns_tcx}}}DistanceMeters").text = f"{workout['distance_m']:.1f}"
    max_speed = max((s["speed_mps"] for s in samples), default=workout["avg_speed_mps"])
    ET.SubElement(lap, f"{{{ns_tcx}}}MaximumSpeed").text = f"{max_speed:.3f}"
    ET.SubElement(lap, f"{{{ns_tcx}}}Calories").text = str(int(round(workout["calories_kcal"])))

    if workout.get("avg_hr", 0) > 0:
        ahr = ET.SubElement(lap, f"{{{ns_tcx}}}AverageHeartRateBpm")
        ET.SubElement(ahr, f"{{{ns_tcx}}}Value").text = str(int(round(workout["avg_hr"])))
    if workout.get("max_hr", 0) > 0:
        mhr = ET.SubElement(lap, f"{{{ns_tcx}}}MaximumHeartRateBpm")
        ET.SubElement(mhr, f"{{{ns_tcx}}}Value").text = str(int(round(workout["max_hr"])))

    ET.SubElement(lap, f"{{{ns_tcx}}}Intensity").text = "Active"
    if workout.get("avg_spm", 0) > 0:
        ET.SubElement(lap, f"{{{ns_tcx}}}Cadence").text = str(min(254, int(round(workout["avg_spm"]))))
    ET.SubElement(lap, f"{{{ns_tcx}}}TriggerMethod").text = "Manual"

    track = ET.SubElement(lap, f"{{{ns_tcx}}}Track")
    # Ensure at least start/end trackpoints even if samples list is sparse
    pts = samples or [
        {
            "t": workout["started_at"],
            "distance_m": 0.0,
            "speed_mps": workout["avg_speed_mps"],
            "watts": workout["avg_watts"],
            "stroke_rate": int(round(workout["avg_spm"])),
            "heart_rate": int(round(workout["avg_hr"])),
        },
        {
            "t": workout["ended_at"],
            "distance_m": workout["distance_m"],
            "speed_mps": workout["avg_speed_mps"],
            "watts": workout["avg_watts"],
            "stroke_rate": int(round(workout["avg_spm"])),
            "heart_rate": int(round(workout["avg_hr"])),
        },
    ]

    for s in pts:
        tp = ET.SubElement(track, f"{{{ns_tcx}}}Trackpoint")
        ET.SubElement(tp, f"{{{ns_tcx}}}Time").text = _iso_utc(s["t"])
        ET.SubElement(tp, f"{{{ns_tcx}}}DistanceMeters").text = f"{s['distance_m']:.2f}"
        hr = int(s.get("heart_rate", 0) or 0)
        if hr > 0:
            hr_el = ET.SubElement(tp, f"{{{ns_tcx}}}HeartRateBpm")
            ET.SubElement(hr_el, f"{{{ns_tcx}}}Value").text = str(min(254, hr))
        spm = int(s.get("stroke_rate", 0) or 0)
        if spm > 0:
            ET.SubElement(tp, f"{{{ns_tcx}}}Cadence").text = str(min(254, spm))
        ext = ET.SubElement(tp, f"{{{ns_tcx}}}Extensions")
        tpx = ET.SubElement(ext, f"{{{ns_tpx}}}TPX")
        ET.SubElement(tpx, f"{{{ns_tpx}}}Speed").text = f"{s.get('speed_mps', 0.0):.3f}"
        ET.SubElement(tpx, f"{{{ns_tpx}}}Watts").text = str(int(round(s.get("watts", 0.0))))

    lap_ext = ET.SubElement(lap, f"{{{ns_tcx}}}Extensions")
    lx = ET.SubElement(lap_ext, f"{{{ns_tpx}}}LX")
    ET.SubElement(lx, f"{{{ns_tpx}}}AvgSpeed").text = f"{workout['avg_speed_mps']:.3f}"
    ET.SubElement(lx, f"{{{ns_tpx}}}AvgWatts").text = str(int(round(workout["avg_watts"])))
    ET.SubElement(lx, f"{{{ns_tpx}}}MaxWatts").text = str(int(round(workout["max_watts"])))

    summary_note = (
        f"{workout['name']} · WaterRower S4 Indoor Rowing · "
        f"{workout['distance_m']:.0f} m · {format_duration(workout['duration_s'])} · "
        f"avg split {format_split(workout['avg_split_500m_s'])} /500m · "
        f"{workout['avg_watts']:.0f} W · {workout['avg_spm']:.0f} spm · {workout['strokes']} strokes"
    )
    if workout.get("notes"):
        summary_note = f"{summary_note}\n{workout['notes']}"
    ET.SubElement(activity, f"{{{ns_tcx}}}Notes").text = summary_note

    creator = ET.SubElement(activity, f"{{{ns_tcx}}}Creator", {f"{{{ns_xsi}}}type": "Device_t"})
    ET.SubElement(creator, f"{{{ns_tcx}}}Name").text = "WaterRower S4 (OpenRow)"
    ET.SubElement(creator, f"{{{ns_tcx}}}UnitId").text = "0"
    ET.SubElement(creator, f"{{{ns_tcx}}}ProductID").text = "4"

    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def export_tcx(workout: dict[str, Any], samples: list[dict[str, Any]], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(build_tcx_bytes(workout, samples))
    return out_path


# ---------- FIT v2.0 Binary Exporter ----------
# Base types (little-endian):
#   0x00 = enum (1B, B)
#   0x02 = uint8 (1B, B)
#   0x84 = uint16 (2B, H)
#   0x86 = uint32 (4B, I)
_FIT_FMT = {
    0x00: ("B", 1),
    0x02: ("B", 1),
    0x84: ("H", 2),
    0x86: ("I", 4),
}


class _FitWriter:
    def __init__(self) -> None:
        self._body = bytearray()
        self._defs: dict[int, list[tuple[int, int]]] = {}

    def define(self, local_id: int, global_mesg: int, fields: list[tuple[int, int]]) -> None:
        """Write a FIT definition message (little-endian architecture=0)."""
        self._defs[local_id] = fields
        header = 0x40 | (local_id & 0x0F)
        self._body.extend(struct.pack("<BBHB", header, 0, global_mesg, len(fields)))
        for field_num, base_type in fields:
            _, size = _FIT_FMT[base_type]
            self._body.extend(struct.pack("<BBB", field_num, size, base_type))

    def data(self, local_id: int, values: list[int]) -> None:
        fields = self._defs[local_id]
        header = local_id & 0x0F
        self._body.append(header)
        for (_, base_type), val in zip(fields, values):
            fmt, _ = _FIT_FMT[base_type]
            self._body.extend(struct.pack("<" + fmt, val))

    def finish(self) -> bytes:
        data_bytes = bytes(self._body)
        # 14-byte FIT v2.0 header
        header_wo_crc = struct.pack(
            "<BBHI4s",
            14,             # header size
            0x20,           # protocol version 2.0
            2100,           # profile version 21.00
            len(data_bytes),
            b".FIT",
        )
        header_crc = fit_crc16(header_wo_crc)
        header = header_wo_crc + struct.pack("<H", header_crc)
        file_crc = fit_crc16(header + data_bytes)
        return header + data_bytes + struct.pack("<H", file_crc)


def build_fit_bytes(workout: dict[str, Any], samples: list[dict[str, Any]]) -> bytes:
    w = _FitWriter()

    start_fit = _fit_ts(workout["started_at"])
    end_fit = _fit_ts(workout["ended_at"])
    if end_fit <= start_fit:
        end_fit = start_fit + max(1, int(round(workout["duration_s"])))

    # Local 0: file_id (global 0)
    w.define(
        0,
        0,
        [
            (0, 0x00),  # type: 4 = activity
            (1, 0x84),  # manufacturer: 255 = development
            (2, 0x84),  # product: 4 (S4)
            (3, 0x86),  # serial_number
            (4, 0x86),  # time_created
        ],
    )
    w.data(0, [4, 255, 4, 40210, start_fit])

    # Local 1: event (global 21)
    w.define(
        1,
        21,
        [
            (253, 0x86),  # timestamp
            (0, 0x00),    # event: 0 = timer
            (1, 0x00),    # event_type: 0 = start, 4 = stop_all
            (4, 0x00),    # event_group: 0
        ],
    )
    w.data(1, [start_fit, 0, 0, 0])

    # Local 2: record (global 20)
    w.define(
        2,
        20,
        [
            (253, 0x86),  # timestamp (s)
            (5, 0x86),    # distance (m * 100)
            (6, 0x84),    # speed (m/s * 1000)
            (7, 0x84),    # power (watts)
            (4, 0x02),    # cadence (spm)
            (3, 0x02),    # heart_rate (bpm)
        ],
    )
    pts = samples or [
        {
            "t": workout["started_at"],
            "distance_m": 0.0,
            "speed_mps": workout["avg_speed_mps"],
            "watts": workout["avg_watts"],
            "stroke_rate": int(round(workout["avg_spm"])),
            "heart_rate": int(round(workout["avg_hr"])),
        },
        {
            "t": workout["ended_at"],
            "distance_m": workout["distance_m"],
            "speed_mps": workout["avg_speed_mps"],
            "watts": workout["avg_watts"],
            "stroke_rate": int(round(workout["avg_spm"])),
            "heart_rate": int(round(workout["avg_hr"])),
        },
    ]
    for s in pts:
        w.data(
            2,
            [
                _fit_ts(s["t"]),
                _clamp_u32(s["distance_m"] * 100.0),
                _clamp_u16(s.get("speed_mps", 0.0) * 1000.0),
                _clamp_u16(s.get("watts", 0.0)),
                _clamp_u8(s.get("stroke_rate", 0)),
                _clamp_u8(s.get("heart_rate", 0)),
            ],
        )

    # Stop timer event
    w.data(1, [end_fit, 0, 4, 0])

    dur_ms = _clamp_u32(workout["duration_s"] * 1000.0)
    dist_cm = _clamp_u32(workout["distance_m"] * 100.0)
    kcal = _clamp_u16(workout["calories_kcal"])
    avg_spd = _clamp_u16(workout["avg_speed_mps"] * 1000.0)
    max_spd = _clamp_u16(max((s.get("speed_mps", 0.0) for s in pts), default=workout["avg_speed_mps"]) * 1000.0)
    avg_pwr = _clamp_u16(workout["avg_watts"])
    max_pwr = _clamp_u16(workout["max_watts"])
    avg_cad = _clamp_u8(workout["avg_spm"])
    max_cad = _clamp_u8(workout["max_spm"])
    avg_hr = _clamp_u8(workout.get("avg_hr", 0))
    max_hr = _clamp_u8(workout.get("max_hr", 0))
    strokes = _clamp_u32(workout.get("strokes", 0))

    # Local 3: lap (global 19)
    # FIT Sport 15 = rowing, SubSport 14 = indoor_rowing
    w.define(
        3,
        19,
        [
            (254, 0x84),  # message_index
            (253, 0x86),  # timestamp
            (2, 0x86),    # start_time
            (7, 0x86),    # total_elapsed_time (ms)
            (8, 0x86),    # total_timer_time (ms)
            (9, 0x86),    # total_distance (cm)
            (10, 0x86),   # total_cycles (strokes)
            (11, 0x84),   # total_calories (kcal)
            (13, 0x84),   # avg_speed (mm/s)
            (14, 0x84),   # max_speed (mm/s)
            (15, 0x02),   # avg_heart_rate
            (16, 0x02),   # max_heart_rate
            (17, 0x02),   # avg_cadence
            (18, 0x02),   # max_cadence
            (19, 0x84),   # avg_power
            (20, 0x84),   # max_power
            (0, 0x00),    # event: 9 = lap
            (1, 0x00),    # event_type: 1 = stop
            (24, 0x00),   # lap_trigger: 7 = session_end
            (25, 0x00),   # sport: 15 = rowing
            (39, 0x00),   # sub_sport: 14 = indoor_rowing
        ],
    )
    w.data(
        3,
        [
            0, end_fit, start_fit, dur_ms, dur_ms, dist_cm, strokes, kcal,
            avg_spd, max_spd, avg_hr, max_hr, avg_cad, max_cad, avg_pwr, max_pwr,
            9, 1, 7, 15, 14,
        ],
    )

    # Local 4: session (global 18)
    w.define(
        4,
        18,
        [
            (254, 0x84),  # message_index
            (253, 0x86),  # timestamp
            (2, 0x86),    # start_time
            (5, 0x00),    # sport: 15 = rowing
            (6, 0x00),    # sub_sport: 14 = indoor_rowing
            (7, 0x86),    # total_elapsed_time (ms)
            (8, 0x86),    # total_timer_time (ms)
            (9, 0x86),    # total_distance (cm)
            (10, 0x86),   # total_cycles (strokes)
            (11, 0x84),   # total_calories (kcal)
            (14, 0x84),   # avg_speed (mm/s)
            (15, 0x84),   # max_speed (mm/s)
            (16, 0x02),   # avg_heart_rate
            (17, 0x02),   # max_heart_rate
            (18, 0x02),   # avg_cadence
            (19, 0x02),   # max_cadence
            (20, 0x84),   # avg_power
            (21, 0x84),   # max_power
            (25, 0x84),   # first_lap_index
            (26, 0x84),   # num_laps
            (0, 0x00),    # event: 9 = lap / session
            (1, 0x00),    # event_type: 1 = stop
            (28, 0x00),   # trigger: 0 = activity_end
        ],
    )
    w.data(
        4,
        [
            0, end_fit, start_fit, 15, 14, dur_ms, dur_ms, dist_cm, strokes, kcal,
            avg_spd, max_spd, avg_hr, max_hr, avg_cad, max_cad, avg_pwr, max_pwr,
            0, 1, 9, 1, 0,
        ],
    )

    # Local 5: activity (global 34)
    local_offset = int(datetime.now().astimezone().utcoffset().total_seconds())
    w.define(
        5,
        34,
        [
            (253, 0x86),  # timestamp
            (0, 0x86),    # total_timer_time (ms)
            (1, 0x84),    # num_sessions
            (2, 0x00),    # type: 0 = manual
            (3, 0x00),    # event: 26 = activity
            (4, 0x00),    # event_type: 1 = stop
            (5, 0x86),    # local_timestamp
        ],
    )
    w.data(5, [end_fit, dur_ms, 1, 0, 26, 1, max(0, end_fit + local_offset)])

    return w.finish()


def export_fit(workout: dict[str, Any], samples: list[dict[str, Any]], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(build_fit_bytes(workout, samples))
    return out_path
