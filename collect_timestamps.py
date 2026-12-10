"""
Automated AMSS SYNOP arrival timestamp collector.
Fetches live GTS bulletins from AMSS Delhi, checks which configured stations
have reported, and records the UTC first-seen timestamp in shared_timestamps.json.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(BASE_DIR, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fetcher import AMSSFetcher
from gts_parser import GTSParser
from sla_engine import SLAEngine, SYNOPTIC_HOURS, resolve_slot_datetime

CONFIG_PATH = os.path.join(BACKEND_DIR, "stations_config.json")
OUTPUT_PATH = os.path.join(BASE_DIR, "shared_timestamps.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("TimestampCollector")


def load_json(path: str, default: Dict[str, Any]) -> Dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Could not read {path}: {e}")
    return dict(default)


def closest_slot_dt(now_utc: datetime, hour_str: str) -> datetime:
    return resolve_slot_datetime(now_utc, hour_str)


def collect_timestamps_from_stream(
    raw_text: str,
    stations_cfg: list[Dict[str, Any]],
    timestamps: Dict[str, Dict[str, Any]],
    now_utc: datetime,
    prev_updated_utc: datetime | None = None,
) -> tuple[bool, int]:
    """
    Parses raw GTS bulletin stream, evaluates stations at now_utc, and updates
    timestamps in-place for newly observed valid SYNOP slots.
    Returns (changed, added_count).
    """
    parsed = GTSParser.parse_bulletin_stream(raw_text, ref_utc=now_utc)
    changed = False
    added_count = 0

    # Snapshot cycles already present BEFORE this run so a single delayed batch
    # cannot self-verify stations #2..#N inside the same loop.
    preexisting_slots = {
        (str(v.get("date_utc") or ""), str(v.get("hour") or ""))
        for v in timestamps.values()
        if isinstance(v, dict)
    }

    for st_cfg in stations_cfg:
        st_id = str(st_cfg["id"])
        st_synops = parsed.get("synops_by_station", {}).get(st_id, [])
        eval_res = SLAEngine.evaluate_station_timeliness(st_cfg, st_synops, now_utc)

        for h in SYNOPTIC_HOURS:
            slot_dt = resolve_slot_datetime(now_utc, h)
            if h == "0000" and slot_dt.date() > now_utc.date():
                slot = eval_res.get("next_day_00z") or {}
            else:
                slot = eval_res.get("slots", {}).get(h, {})

            if not slot.get("received"):
                continue

            earliest_rep = slot.get("earliest_report") or {}
            obs_day = earliest_rep.get("observation_day")
            if not obs_day or not str(obs_day).isdigit() or str(obs_day).zfill(2) != f"{slot_dt.day:02d}":
                continue

            delta_mins = (now_utc - slot_dt).total_seconds() / 60.0
            if not (-45 <= delta_mins <= 120):
                continue

            date_str = slot_dt.strftime("%Y-%m-%d")
            key = f"{st_id}_{date_str}_{h}"
            if key not in timestamps:
                prior_slot_entries = (date_str, h) in preexisting_slots
                recent_prior_poll = (
                    prev_updated_utc is not None
                    and prev_updated_utc >= (slot_dt - timedelta(minutes=5))
                    and (now_utc - prev_updated_utc).total_seconds() <= 20 * 60
                )
                is_verified = (delta_mins <= 10.0) or prior_slot_entries or recent_prior_poll
                timestamps[key] = {
                    "station_id": st_id,
                    "station_name": st_cfg.get("name", st_id),
                    "date_utc": date_str,
                    "hour": h,
                    "header_timestamp": earliest_rep.get("header_timestamp", ""),
                    "first_seen_utc": now_utc.isoformat(),
                    "delta_minutes": round(delta_mins, 1),
                    "verified_live": bool(is_verified),
                    "source": "github_actions_live" if is_verified else "github_actions_snapshot",
                }
                changed = True
                added_count += 1

    # Prune entries older than 48 hours
    cutoff = now_utc - timedelta(hours=48)
    for k in list(timestamps.keys()):
        try:
            dt = datetime.fromisoformat(timestamps[k].get("first_seen_utc", ""))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt < cutoff:
                del timestamps[k]
                changed = True
        except Exception:
            del timestamps[k]
            changed = True

    return changed, added_count


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _should_record_empty_poll_heartbeat(
    now_utc: datetime,
    timestamps: Dict[str, Dict[str, Any]],
    prev_poll_dt: datetime | None,
) -> bool:
    """
    Returns True when polling inside an active synoptic window (-5m..+35m) with zero
    arrivals recorded yet for that slot, so a later arrival knows a live poll ran.
    """
    for h in SYNOPTIC_HOURS:
        slot_dt = resolve_slot_datetime(now_utc, h)
        delta_mins = (now_utc - slot_dt).total_seconds() / 60.0
        if -5.0 <= delta_mins <= 35.0:
            date_str = slot_dt.strftime("%Y-%m-%d")
            has_slot = any(
                isinstance(v, dict)
                and str(v.get("date_utc") or "") == date_str
                and str(v.get("hour") or "") == h
                for v in timestamps.values()
            )
            if has_slot:
                return False
            if prev_poll_dt is None:
                return True
            return (now_utc - prev_poll_dt).total_seconds() >= 8 * 60
    return False


def main() -> int:
    now_utc = datetime.now(timezone.utc)
    stations_cfg = load_json(CONFIG_PATH, {"stations": []}).get("stations", [])
    if not stations_cfg:
        logger.error("No stations found in stations_config.json")
        return 1

    shared = load_json(OUTPUT_PATH, {"schema_version": 1, "updated_utc": "", "station_timestamps": {}})
    timestamps: Dict[str, Dict[str, Any]] = dict(shared.get("station_timestamps", {}))

    fetcher = AMSSFetcher()
    try:
        raw_text = fetcher.fetch_live_data()
    except Exception as e:
        logger.warning(f"AMSS live fetch failed: {e}")
        return 0  # Do not fail workflow on transient AMSS outage

    prev_candidates = [
        dt
        for dt in (
            _parse_utc_iso(shared.get("last_poll_utc")),
            _parse_utc_iso(shared.get("updated_utc")),
        )
        if dt is not None
    ]
    prev_poll_dt = max(prev_candidates) if prev_candidates else None

    changed, added_count = collect_timestamps_from_stream(
        raw_text,
        stations_cfg,
        timestamps,
        now_utc,
        prev_updated_utc=prev_poll_dt,
    )

    record_heartbeat = (not changed) and _should_record_empty_poll_heartbeat(now_utc, timestamps, prev_poll_dt)
    if changed or record_heartbeat:
        payload = {
            "schema_version": 1,
            "updated_utc": now_utc.isoformat() if changed else (shared.get("updated_utc") or now_utc.isoformat()),
            "last_poll_utc": now_utc.isoformat(),
            "station_timestamps": dict(sorted(timestamps.items())),
        }
        with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        if changed:
            logger.info(f"Updated shared_timestamps.json (+{added_count} new, total {len(timestamps)}).")
        else:
            logger.info(f"Recorded active-window poll heartbeat in shared_timestamps.json (total cached: {len(timestamps)}).")
    else:
        logger.info(f"No new SYNOP arrivals to record (total cached: {len(timestamps)}).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
