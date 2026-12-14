# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

from genlayer import *
from datetime import datetime, timezone
import hashlib
import json
import re
import typing

NOAA_COOPS_BASE = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
MAX_WINDOW_HOURS = 48
SLOT_SECONDS = 360  # 6-minute NOAA CO-OPS observation interval


def canonical_json(data: typing.Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_chain_datetime_epoch(raw_dt: str) -> int:
    s = str(raw_dt or "").strip()
    if not s:
        raise ValueError("Missing trusted chain timestamp in gl.message_raw['datetime']")
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


def validate_station_id(station_id: str) -> str:
    s = str(station_id or "").strip()
    if not re.match(r"^\d{7}$", s):
        raise ValueError(f"Invalid 7-digit NOAA CO-OPS station ID: {station_id}")
    return s


def parse_iso_utc_6min(ts: str) -> typing.Tuple[str, int]:
    """
    Parse YYYY-MM-DDTHH:MM:00 (or with Z) and enforce alignment to NOAA 6-minute boundaries.
    """
    s = str(ts or "").strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1]
    if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00$", s):
        raise ValueError(f"Timestamp must be YYYY-MM-DDTHH:MM:00 UTC: {ts}")
    dt = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
    if dt.minute % 6 != 0:
        raise ValueError(f"Minute must be a 6-minute NOAA CO-OPS multiple (00,06,12,...,54): {ts}")
    return s, int(dt.timestamp())


def format_noaa_query_date(epoch: int) -> str:
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%Y%m%d%%20%H:%M")


def parse_noaa_timestamp_epoch(t_str: str) -> typing.Optional[int]:
    """Parse NOAA CO-OPS 'YYYY-MM-DD HH:MM' UTC string into epoch seconds."""
    s = str(t_str or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", s):
        return None
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def parse_meters_to_mm(v_str: typing.Any) -> typing.Optional[int]:
    """
    Pure integer conversion from decimal meters string (e.g. '1.086', '-0.25') to millimeters.
    Avoids floating-point rounding drift across validators.
    """
    if isinstance(v_str, bool) or v_str is None:
        return None
    s = str(v_str).strip()
    m = re.match(r"^([+-]?)(\d+)(?:\.(\d+))?$", s)
    if not m:
        return None
    sign = -1 if m.group(1) == "-" else 1
    whole = int(m.group(2))
    frac = m.group(3) or ""
    if len(frac) <= 3:
        frac_mm = int(frac.ljust(3, "0"))
    else:
        frac_mm = int(frac[:3])
        if int(frac[3]) >= 5:
            frac_mm += 1
    val = whole * 1000 + frac_mm
    return sign * val


def is_qc_flag_hard_fault(flag_val: typing.Any) -> bool:
    """
    NOAA CO-OPS water_level 'f' field is 'O,F,R,L' (sigma/outlier, flat, rate, min/max limit).
    Treat malformed flag format or hard limit fault (L != 0) or flat-sensor fault (F != 0) as invalid.
    """
    if not isinstance(flag_val, str):
        return True
    parts = [p.strip() for p in flag_val.split(",")]
    if len(parts) != 4 or not all(re.match(r"^\d+$", p) for p in parts):
        return True
    flat_flag = int(parts[1])
    limit_flag = int(parts[3])
    return flat_flag != 0 or limit_flag != 0


def parse_water_level_feed(raw_json: str, start_epoch: int, end_epoch: int) -> dict:
    """
    Strictly parse NOAA CO-OPS water_level JSON.
    Never silently drops malformed or hard-fault rows inside the target window.
    """
    try:
        payload = json.loads(raw_json)
    except Exception:
        return {"ok": False, "error": "obs_malformed_json", "station_name": "", "values": {}, "malformed": 0, "max_epoch": 0}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "obs_unexpected_type", "station_name": "", "values": {}, "malformed": 0, "max_epoch": 0}
    if "error" in payload:
        return {"ok": False, "error": "obs_api_error", "station_name": "", "values": {}, "malformed": 0, "max_epoch": 0}
    rows = payload.get("data")
    if not isinstance(rows, list):
        return {"ok": False, "error": "obs_missing_data", "station_name": "", "values": {}, "malformed": 0, "max_epoch": 0}

    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    station_name = str(meta.get("name", "")).strip()

    values: dict = {}
    malformed = 0
    max_epoch = 0

    for row in rows:
        if not isinstance(row, dict):
            malformed += 1
            continue
        ep = parse_noaa_timestamp_epoch(row.get("t", ""))
        if ep is None:
            malformed += 1
            continue
        if ep > max_epoch:
            max_epoch = ep
        if ep < start_epoch or ep > end_epoch:
            continue
        if (ep - start_epoch) % SLOT_SECONDS != 0:
            malformed += 1
            continue
        mm = parse_meters_to_mm(row.get("v"))
        if mm is None or is_qc_flag_hard_fault(row.get("f")):
            malformed += 1
            continue
        if ep in values and values[ep] != mm:
            malformed += 1
            continue
        values[ep] = mm

    return {
        "ok": True,
        "error": "",
        "station_name": station_name,
        "values": values,
        "malformed": malformed,
        "max_epoch": max_epoch,
    }


def parse_predictions_feed(raw_json: str, start_epoch: int, end_epoch: int) -> dict:
    """Strictly parse NOAA CO-OPS astronomical tide predictions JSON."""
    try:
        payload = json.loads(raw_json)
    except Exception:
        return {"ok": False, "error": "pred_malformed_json", "values": {}, "malformed": 0}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "pred_unexpected_type", "values": {}, "malformed": 0}
    if "error" in payload:
        return {"ok": False, "error": "pred_api_error", "values": {}, "malformed": 0}
    rows = payload.get("predictions")
    if not isinstance(rows, list):
        return {"ok": False, "error": "pred_missing_predictions", "values": {}, "malformed": 0}

    values: dict = {}
    malformed = 0
    for row in rows:
        if not isinstance(row, dict):
            malformed += 1
            continue
        ep = parse_noaa_timestamp_epoch(row.get("t", ""))
        if ep is None:
            malformed += 1
            continue
        if ep < start_epoch or ep > end_epoch:
            continue
        if (ep - start_epoch) % SLOT_SECONDS != 0:
            malformed += 1
            continue
        mm = parse_meters_to_mm(row.get("v"))
        if mm is None:
            malformed += 1
            continue
        if ep in values and values[ep] != mm:
            malformed += 1
            continue
        values[ep] = mm

    return {"ok": True, "error": "", "values": values, "malformed": malformed}


def evaluate_surge_window(obs_parsed: dict, pred_parsed: dict, start_epoch: int, end_epoch: int) -> dict:
    """
    Pure deterministic surge residual evaluation across every 6-minute slot in [start_epoch, end_epoch].
    Returns PENDING if NOAA has not yet published the tail of the interval (retryable),
    ORACLE_UNAVAILABLE on malformed rows / missing interior slots / API errors (fail-closed),
    or SURGE_VERIFIED when 100% of 6-minute observed and predicted slots match cleanly.
    """
    expected_slots = ((end_epoch - start_epoch) // SLOT_SECONDS) + 1

    if not obs_parsed["ok"]:
        return {
            "status": "ORACLE_UNAVAILABLE",
            "reason": obs_parsed["error"],
            "station_name": "",
            "expected_slots": expected_slots,
            "matched_slots": 0,
            "malformed_rows": obs_parsed["malformed"],
            "peak_surge_mm": 0,
            "min_surge_mm": 0,
            "peak_water_level_mm": 0,
            "peak_timestamp_utc": "",
        }
    if not pred_parsed["ok"]:
        return {
            "status": "ORACLE_UNAVAILABLE",
            "reason": pred_parsed["error"],
            "station_name": obs_parsed["station_name"],
            "expected_slots": expected_slots,
            "matched_slots": 0,
            "malformed_rows": obs_parsed["malformed"] + pred_parsed["malformed"],
            "peak_surge_mm": 0,
            "min_surge_mm": 0,
            "peak_water_level_mm": 0,
            "peak_timestamp_utc": "",
        }

    total_malformed = obs_parsed["malformed"] + pred_parsed["malformed"]
    obs_map = obs_parsed["values"]
    pred_map = pred_parsed["values"]

    if total_malformed > 0:
        return {
            "status": "ORACLE_UNAVAILABLE",
            "reason": f"malformed_or_fault_rows:{total_malformed}",
            "station_name": obs_parsed["station_name"],
            "expected_slots": expected_slots,
            "matched_slots": 0,
            "malformed_rows": total_malformed,
            "peak_surge_mm": 0,
            "min_surge_mm": 0,
            "peak_water_level_mm": 0,
            "peak_timestamp_utc": "",
        }

    # Check if NOAA has not yet published up to end_epoch (unpublished tail -> retryable PENDING)
    if obs_parsed["max_epoch"] < end_epoch:
        return {
            "status": "PENDING",
            "reason": f"noaa_tail_unpublished:max_epoch={obs_parsed['max_epoch']}<end={end_epoch}",
            "station_name": obs_parsed["station_name"],
            "expected_slots": expected_slots,
            "matched_slots": len(obs_map),
            "malformed_rows": 0,
            "peak_surge_mm": 0,
            "min_surge_mm": 0,
            "peak_water_level_mm": 0,
            "peak_timestamp_utc": "",
        }

    # Verify 100% slot-by-slot alignment between water_level and astronomical predictions
    peak_surge_mm = None
    min_surge_mm = None
    peak_water_mm = None
    peak_epoch = None
    matched = 0

    for ep in range(start_epoch, end_epoch + 1, SLOT_SECONDS):
        if ep not in obs_map or ep not in pred_map:
            return {
                "status": "ORACLE_UNAVAILABLE",
                "reason": f"missing_slot_at_epoch:{ep}",
                "station_name": obs_parsed["station_name"],
                "expected_slots": expected_slots,
                "matched_slots": matched,
                "malformed_rows": 0,
                "peak_surge_mm": 0,
                "min_surge_mm": 0,
                "peak_water_level_mm": 0,
                "peak_timestamp_utc": "",
            }
        obs_mm = obs_map[ep]
        pred_mm = pred_map[ep]
        surge_mm = obs_mm - pred_mm
        matched += 1
        if peak_surge_mm is None or surge_mm > peak_surge_mm:
            peak_surge_mm = surge_mm
            peak_epoch = ep
        if min_surge_mm is None or surge_mm < min_surge_mm:
            min_surge_mm = surge_mm
        if peak_water_mm is None or obs_mm > peak_water_mm:
            peak_water_mm = obs_mm

    peak_ts = datetime.fromtimestamp(peak_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:00Z")
    return {
        "status": "SURGE_VERIFIED",
        "reason": "complete_dual_product_match",
        "station_name": obs_parsed["station_name"],
        "expected_slots": expected_slots,
        "matched_slots": matched,
        "malformed_rows": 0,
        "peak_surge_mm": peak_surge_mm,
        "min_surge_mm": min_surge_mm,
        "peak_water_level_mm": peak_water_mm,
        "peak_timestamp_utc": peak_ts,
    }


class CoastalSurgeOracle(gl.Contract):
    """
    Dual-Product NOAA CO-OPS Coastal Storm Surge Residual Oracle on GenLayer.

    Cross-verifies official 6-minute observed water levels (product=water_level, MLLW) against
    official astronomical tide predictions (product=predictions, MLLW) at the same NOAA gauge
    under gl.eq_principle.strict_eq to isolate true meteorological storm surge (obs - predicted)
    in exact integer millimeters with 100% 6-minute slot coverage & QC-flag enforcement.
    """

    owner: Address
    window_counter: u256
    windows: TreeMap[str, str]
    window_ids: DynArray[str]

    def __init__(self):
        self.owner = gl.message.sender_address
        self.window_counter = u256(0)

    @gl.public.write
    def register_surge_window(
        self,
        station_id: str,
        label: str,
        start_utc: str,
        end_utc: str,
    ) -> str:
        norm_station = validate_station_id(station_id)
        clean_label = str(label or "").strip()
        if not (1 <= len(clean_label) <= 100):
            raise ValueError("Label must be 1..100 characters")
        start_norm, start_epoch = parse_iso_utc_6min(start_utc)
        end_norm, end_epoch = parse_iso_utc_6min(end_utc)
        if end_epoch < start_epoch:
            raise ValueError("end_utc must be >= start_utc")
        if end_epoch - start_epoch > MAX_WINDOW_HOURS * 3600:
            raise ValueError(f"Window span cannot exceed {MAX_WINDOW_HOURS} hours")

        self.window_counter = u256(int(self.window_counter) + 1)
        window_id = f"SUR-{int(self.window_counter):04d}"
        expected_slots = ((end_epoch - start_epoch) // SLOT_SECONDS) + 1

        record = {
            "window_id": window_id,
            "station_id": norm_station,
            "station_name": "",
            "label": clean_label,
            "start_utc": start_norm,
            "end_utc": end_norm,
            "start_epoch": start_epoch,
            "end_epoch": end_epoch,
            "expected_slots": expected_slots,
            "matched_slots": 0,
            "malformed_rows": 0,
            "peak_surge_mm": 0,
            "min_surge_mm": 0,
            "peak_water_level_mm": 0,
            "peak_timestamp_utc": "",
            "status": "PENDING",
            "reason": "",
            "sealed_at_epoch": 0,
            "evidence_hash": "",
        }
        self.windows[window_id] = canonical_json(record)
        self.window_ids.append(window_id)
        return window_id

    @gl.public.write
    def seal_surge_window(self, window_id: str) -> str:
        raw = self.windows.get(window_id)
        if not raw:
            raise ValueError(f"Surge window not found: {window_id}")
        rec = json.loads(raw)
        if rec["status"] != "PENDING":
            raise ValueError(f"Surge window already finalized with status {rec['status']}")

        chain_now = parse_chain_datetime_epoch(gl.message_raw.get("datetime", ""))
        if chain_now <= int(rec["end_epoch"]):
            raise ValueError(
                f"Observation window has not ended yet (chain_now={chain_now} <= end_epoch={rec['end_epoch']})"
            )

        station_id = rec["station_id"]
        start_epoch = int(rec["start_epoch"])
        end_epoch = int(rec["end_epoch"])
        begin_q = format_noaa_query_date(start_epoch)
        end_q = format_noaa_query_date(end_epoch)

        obs_url = (
            f"{NOAA_COOPS_BASE}?begin_date={begin_q}&end_date={end_q}"
            f"&station={station_id}&product=water_level&datum=MLLW"
            f"&time_zone=gmt&units=metric&format=json"
        )
        pred_url = (
            f"{NOAA_COOPS_BASE}?begin_date={begin_q}&end_date={end_q}"
            f"&station={station_id}&product=predictions&datum=MLLW"
            f"&time_zone=gmt&units=metric&interval=6&format=json"
        )

        def fetch_and_compute() -> str:
            obs_resp = gl.nondet.web.get(obs_url)
            if obs_resp.status != 200:
                obs_parsed = {"ok": False, "error": f"obs_http_{obs_resp.status}", "station_name": "", "values": {}, "malformed": 0, "max_epoch": 0}
            else:
                obs_parsed = parse_water_level_feed(obs_resp.body.decode("utf-8", errors="replace"), start_epoch, end_epoch)

            pred_resp = gl.nondet.web.get(pred_url)
            if pred_resp.status != 200:
                pred_parsed = {"ok": False, "error": f"pred_http_{pred_resp.status}", "values": {}, "malformed": 0}
            else:
                pred_parsed = parse_predictions_feed(pred_resp.body.decode("utf-8", errors="replace"), start_epoch, end_epoch)

            result = evaluate_surge_window(obs_parsed, pred_parsed, start_epoch, end_epoch)
            return canonical_json(result)

        consensus_raw = gl.eq_principle.strict_eq(fetch_and_compute)
        result = json.loads(consensus_raw)

        rec["station_name"] = result["station_name"]
        rec["matched_slots"] = int(result["matched_slots"])
        rec["malformed_rows"] = int(result["malformed_rows"])
        rec["peak_surge_mm"] = int(result["peak_surge_mm"])
        rec["min_surge_mm"] = int(result["min_surge_mm"])
        rec["peak_water_level_mm"] = int(result["peak_water_level_mm"])
        rec["peak_timestamp_utc"] = str(result["peak_timestamp_utc"])
        rec["status"] = str(result["status"])
        rec["reason"] = str(result["reason"])

        if rec["status"] != "PENDING":
            rec["sealed_at_epoch"] = chain_now
            rec["evidence_hash"] = sha256_hex(
                canonical_json(
                    {
                        "window_id": window_id,
                        "station_id": station_id,
                        "start_epoch": start_epoch,
                        "end_epoch": end_epoch,
                        "status": rec["status"],
                        "matched_slots": rec["matched_slots"],
                        "peak_surge_mm": rec["peak_surge_mm"],
                        "peak_timestamp_utc": rec["peak_timestamp_utc"],
                    }
                )
            )

        self.windows[window_id] = canonical_json(rec)
        return rec["status"]

    @gl.public.view
    def get_window_json(self, window_id: str) -> str:
        return self.windows.get(window_id, "")

    @gl.public.view
    def get_window(self, window_id: str) -> dict:
        raw = self.windows.get(window_id)
        if not raw:
            raise ValueError(f"Surge window not found: {window_id}")
        return json.loads(raw)

    @gl.public.view
    def list_windows(self) -> list:
        return [json.loads(self.windows[wid]) for wid in self.window_ids]
