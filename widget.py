"""
IMD SYNOP Monitor & SLA Sanity Checker - Windows 10/11 Desktop Floating Widget
Apple Design System styled, frameless, translucent, always-on-top desktop mini-widget.
Features:
- Zero-scroll 12-station matrix with instant synoptic cycle status
- Interactive station drill-down with reverse-chronological synop feeds
- Realtime late synop audio/visual alert system
- Glass opacity level changer preserving frosted acrylic blur
- Configurable scan timing intervals (30s, 1m, 2m, 5m, 10m)
- Station list re-structuring and persistent reordering
"""

from __future__ import annotations

import os
import sys
import math
import time
import json
import base64
import socket
import logging
import threading
import subprocess
import webbrowser
import ctypes
from ctypes import windll, wintypes
if os.name == "nt":
    import winreg
else:
    winreg = None
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

import requests
import webview

# Ensure backend directory is in path and support PyInstaller frozen bundles
if getattr(sys, "frozen", False):
    BUNDLE_DIR = sys._MEIPASS
    EXE_DIR = os.path.dirname(sys.executable)
else:
    BUNDLE_DIR = os.path.dirname(os.path.abspath(__file__))
    EXE_DIR = BUNDLE_DIR

BASE_DIR = BUNDLE_DIR
BACKEND_DIR = os.path.join(BUNDLE_DIR, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fetcher import AMSSFetcher
from gts_parser import GTSParser
from sla_engine import (
    SLAEngine,
    get_synoptic_window_status,
    SYNOPTIC_HOURS,
    HOUR_LABELS,
)

DEFAULT_CONFIG_PATH = os.path.join(BACKEND_DIR, "stations_config.json")


def get_app_data_file(filename: str) -> str:
    app_data = os.environ.get("APPDATA")
    if app_data:
        user_dir = os.path.join(app_data, "IMD_SYNOP")
        try:
            os.makedirs(user_dir, exist_ok=True)
            return os.path.join(user_dir, filename)
        except Exception:
            pass
    return os.path.join(EXE_DIR, filename)


def get_user_config_path() -> str:
    return get_app_data_file("stations_config.json")


def get_dump_path() -> str:
    exe_dump = os.path.join(EXE_DIR, "sendata_dump.txt")
    if os.path.exists(exe_dump):
        return exe_dump
    return os.path.join(BUNDLE_DIR, "sendata_dump.txt")


CONFIG_PATH = get_user_config_path()
DUMP_PATH = get_dump_path()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("SYNOPWidget")


def is_port_active(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex((host, port)) == 0
    except Exception:
        return False


DEFAULT_POLLING_SETTINGS = {
    "mode": "dynamic",               # "dynamic" or "fixed"
    "window_before_mins": 15,        # start expecting N mins before synoptic hour
    "window_after_mins": 30,         # end expectation N mins after synoptic hour
    "active_interval_secs": 60,      # poll interval during expectation window
    "idle_interval_secs": 900,       # poll interval outside window / after late cutoff
    "fixed_interval_secs": 60,       # poll interval when mode == "fixed"
    "early_exit_on_complete": True,  # drop to idle as soon as all stations report
}

DEFAULT_UI_SETTINGS = {
    "opacity": 88,
    "sound_enabled": True,
    "notify_new_synop": True,
    "is_pinned": True,
    "is_compact": False,
    "window_x": None,
    "window_y": None,
    "capsule_x": None,
    "capsule_y": None,
}

DEFAULT_SYNC_CONFIG = {
    "enabled": True,
    "read_url": "https://raw.githubusercontent.com/Aman6390/synop-sanity-checker/main/shared_timestamps.json",
    "publish_url": "",               # Optional HTTP POST webhook or GitHub Contents API URL
    "publish_token": "",             # Optional Bearer / GitHub PAT (stored locally only)
    "auto_publish": True,
}


class TimestampSyncManager:
    """
    Records exact UTC first-seen timestamps when SYNOPs appear on AMSS,
    merges with a shared public JSON feed, and optionally publishes updates
    so all users of the software share past arrival timings.
    """

    def __init__(self):
        self.cache_path = get_app_data_file("seen_timestamps.json")
        self.config_path = get_app_data_file("sync_config.json")
        self.timestamps: Dict[str, Dict[str, Any]] = {}
        self.last_remote_fetch: Optional[datetime] = None
        self._lock = threading.Lock()
        self._load_cache()

    def load_config(self) -> Dict[str, Any]:
        cfg = dict(DEFAULT_SYNC_CONFIG)
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    cfg.update(json.load(f))
            except Exception as e:
                logger.warning(f"Failed loading sync config: {e}")
        return cfg

    def save_config(self, new_cfg: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.load_config()
        for k in DEFAULT_SYNC_CONFIG:
            if k in new_cfg:
                cfg[k] = new_cfg[k]
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception as e:
            logger.error(f"Failed saving sync config: {e}")
        return cfg

    def _load_cache(self) -> None:
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.timestamps = data.get("station_timestamps", {})
            except Exception as e:
                logger.warning(f"Failed loading timestamp cache: {e}")

    def _save_cache(self) -> None:
        try:
            payload = self.build_payload()
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed saving timestamp cache: {e}")

    def prune_old(self, now_utc: datetime) -> None:
        cutoff = now_utc - timedelta(hours=48)
        to_del = []
        for k, v in self.timestamps.items():
            try:
                dt = datetime.fromisoformat(v.get("first_seen_utc", ""))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt < cutoff:
                    to_del.append(k)
            except Exception:
                to_del.append(k)
        for k in to_del:
            del self.timestamps[k]

    def build_payload(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
            "station_timestamps": self.timestamps,
        }

    def fetch_remote(self, force: bool = False) -> None:
        cfg = self.load_config()
        if not cfg.get("enabled") or not cfg.get("read_url"):
            return
        now_utc = datetime.now(timezone.utc)
        if not force and self.last_remote_fetch and (now_utc - self.last_remote_fetch).total_seconds() < 45:
            return
        try:
            cache_bust = int(now_utc.timestamp() // 30)
            url = cfg["read_url"]
            sep = "&" if "?" in url else "?"
            resp = requests.get(f"{url}{sep}t={cache_bust}", headers={"Cache-Control": "no-cache"}, timeout=4)
            if resp.status_code == 200:
                remote_data = resp.json()
                remote_ts = remote_data.get("station_timestamps", {})
                with self._lock:
                    for k, v in remote_ts.items():
                        if k not in self.timestamps:
                            self.timestamps[k] = v
                self.last_remote_fetch = now_utc
        except Exception as e:
            logger.debug(f"Remote timestamp fetch skipped: {e}")

    def record_if_live(self, station_id: str, date_str: str, hour: str, slot_time: datetime, now_utc: datetime) -> Optional[Dict[str, Any]]:
        key = f"{station_id}_{date_str}_{hour}"
        with self._lock:
            if key in self.timestamps:
                return self.timestamps[key]
            # Only stamp live arrival if now_utc is within [-45m, +120m] of slot_time
            delta_mins = (now_utc - slot_time).total_seconds() / 60.0
            if -45 <= delta_mins <= 120:
                entry = {
                    "station_id": str(station_id),
                    "date_utc": date_str,
                    "hour": hour,
                    "first_seen_utc": now_utc.isoformat(),
                    "delta_minutes": round(delta_mins, 1),
                    "source": "amss_live_seen",
                }
                self.timestamps[key] = entry
                return entry
        return None

    def get_entry(self, station_id: str, date_str: str, hour: str) -> Optional[Dict[str, Any]]:
        key = f"{station_id}_{date_str}_{hour}"
        return self.timestamps.get(key)

    def publish_async(self) -> None:
        cfg = self.load_config()
        pub_url = (cfg.get("publish_url") or "").strip()
        if not cfg.get("enabled") or not pub_url:
            return

        def _worker():
            try:
                payload = self.build_payload()
                token = (cfg.get("publish_token") or "").strip()
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"

                # Support GitHub Contents API PUT (api.github.com/repos/.../contents/...)
                if "api.github.com/repos/" in pub_url and "/contents/" in pub_url:
                    sha = None
                    get_r = requests.get(pub_url, headers=headers, timeout=5)
                    if get_r.status_code == 200:
                        sha = get_r.json().get("sha")
                    content_b64 = base64.b64encode(json.dumps(payload, indent=2).encode("utf-8")).decode("ascii")
                    body = {
                        "message": f"Update shared SYNOP timestamps ({payload['updated_utc']})",
                        "content": content_b64,
                    }
                    if sha:
                        body["sha"] = sha
                    requests.put(pub_url, headers=headers, json=body, timeout=6)
                else:
                    requests.post(pub_url, headers=headers, json=payload, timeout=5)
            except Exception as e:
                logger.warning(f"Timestamp publish failed: {e}")

        threading.Thread(target=_worker, daemon=True).start()


class WidgetBackend:
    """Manages cached data fetching, parsing, dynamic polling, and SLA engine analysis."""

    def __init__(self):
        self.cached_data: Optional[Dict[str, Any]] = None
        self.last_fetch_time: Optional[datetime] = None
        self.last_source: str = "Uninitialized"
        self.fetcher = AMSSFetcher()
        self.sync_mgr = TimestampSyncManager()
        self.polling_cfg_path = get_app_data_file("polling_settings.json")
        self.ui_cfg_path = get_app_data_file("ui_settings.json")
        self._ui_cfg_lock = threading.RLock()

    def load_ui_settings(self) -> Dict[str, Any]:
        with self._ui_cfg_lock:
            cfg = dict(DEFAULT_UI_SETTINGS)
            if os.path.exists(self.ui_cfg_path):
                try:
                    with open(self.ui_cfg_path, "r", encoding="utf-8") as f:
                        cfg.update(json.load(f))
                except Exception as e:
                    logger.warning(f"Failed loading UI settings: {e}")
            return cfg

    def save_ui_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._ui_cfg_lock:
            cfg = self.load_ui_settings()
            for k in DEFAULT_UI_SETTINGS:
                if k in updates:
                    cfg[k] = updates[k]
            try:
                with open(self.ui_cfg_path, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
            except Exception as e:
                logger.error(f"Failed saving UI settings: {e}")
            return cfg

    def load_polling_settings(self) -> Dict[str, Any]:
        cfg = dict(DEFAULT_POLLING_SETTINGS)
        if os.path.exists(self.polling_cfg_path):
            try:
                with open(self.polling_cfg_path, "r", encoding="utf-8") as f:
                    cfg.update(json.load(f))
            except Exception as e:
                logger.warning(f"Failed loading polling settings: {e}")
        return cfg

    def save_polling_settings(self, new_cfg: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.load_polling_settings()
        for k in DEFAULT_POLLING_SETTINGS:
            if k in new_cfg:
                cfg[k] = new_cfg[k]
        try:
            with open(self.polling_cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception as e:
            logger.error(f"Failed saving polling settings: {e}")
        return cfg

    def compute_dynamic_window(
        self,
        now_utc: datetime,
        settings: Dict[str, Any],
        evaluated_stations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        before_m = int(settings.get("window_before_mins", 15))
        after_m = int(settings.get("window_after_mins", 30))
        active_secs = max(15, int(settings.get("active_interval_secs", 60)))
        idle_secs = max(60, int(settings.get("idle_interval_secs", 900)))
        fixed_secs = max(15, int(settings.get("fixed_interval_secs", 60)))
        mode = settings.get("mode", "dynamic")
        early_exit = bool(settings.get("early_exit_on_complete", True))

        synoptic_hours = [0, 3, 6, 9, 12, 15, 18, 21]
        candidates = []
        for day_offset in [-1, 0, 1]:
            base_date = (now_utc + timedelta(days=day_offset)).date()
            for h in synoptic_hours:
                obs_dt = datetime(base_date.year, base_date.month, base_date.day, h, 0, tzinfo=timezone.utc)
                w_start = obs_dt - timedelta(minutes=before_m)
                w_end = obs_dt + timedelta(minutes=after_m)
                candidates.append((obs_dt, w_start, w_end, f"{h:02d}00", f"{h:02d}Z"))

        in_expectation = False
        active_obs_dt: Optional[datetime] = None
        active_cycle_str = ""
        active_hour_key = ""
        mins_left = 0

        for obs_dt, w_start, w_end, h_key, h_lbl in candidates:
            if w_start <= now_utc <= w_end:
                in_expectation = True
                active_obs_dt = obs_dt
                active_cycle_str = h_lbl
                active_hour_key = h_key
                mins_left = max(0, int((w_end - now_utc).total_seconds() / 60))
                break

        # Next future expectation window (used to cap idle sleep so we wake up on time!)
        future_windows = [c for c in candidates if c[1] > now_utc]
        if future_windows:
            _, next_start, _, _, next_label = min(future_windows, key=lambda x: x[1])
            secs_to_next_start = max(1, int(math.ceil((next_start - now_utc).total_seconds())))
            capped_idle_secs = min(idle_secs, secs_to_next_start)
            next_start_iso = next_start.isoformat()
            next_start_epoch = int(next_start.timestamp())
        else:
            next_label = "00Z"
            capped_idle_secs = idle_secs
            next_start_iso = ""
            next_start_epoch = 0

        # Check if all stations requiring the active hour have already reported for this cycle date
        all_complete = False
        if in_expectation and evaluated_stations and active_obs_dt is not None and active_obs_dt.date() == now_utc.date():
            required_for_cycle = []
            for st in evaluated_stations:
                slot = next((sl for sl in st.get("slots", []) if sl.get("hour") == active_hour_key), None)
                if slot and slot.get("status") != "NOT_SCHEDULED":
                    required_for_cycle.append(slot.get("received", False))
            if required_for_cycle and all(required_for_cycle):
                all_complete = True

        if mode == "fixed":
            return {
                "mode": "fixed",
                "is_active": in_expectation,
                "is_expectation_window": in_expectation,
                "all_complete": all_complete,
                "cycle": active_cycle_str or "Fixed",
                "target_poll_seconds": fixed_secs,
                "next_window_start_iso": next_start_iso,
                "next_window_start_epoch": next_start_epoch,
                "status_text": f"Fixed Poll ({fixed_secs}s)" + (f" · {active_cycle_str}" if in_expectation else ""),
            }

        if in_expectation:
            if early_exit and all_complete:
                return {
                    "mode": "dynamic",
                    "is_active": False,
                    "is_expectation_window": False,
                    "all_complete": True,
                    "cycle": active_cycle_str,
                    "target_poll_seconds": capped_idle_secs,
                    "next_window_start_iso": next_start_iso,
                    "next_window_start_epoch": next_start_epoch,
                    "status_text": f"{active_cycle_str} Complete · Idle",
                }
            return {
                "mode": "dynamic",
                "is_active": True,
                "is_expectation_window": True,
                "all_complete": False,
                "cycle": active_cycle_str,
                "target_poll_seconds": active_secs,
                "next_window_start_iso": next_start_iso,
                "next_window_start_epoch": next_start_epoch,
                "status_text": f"Expecting {active_cycle_str} ({mins_left}m left)",
            }

        return {
            "mode": "dynamic",
            "is_active": False,
            "is_expectation_window": False,
            "all_complete": False,
            "cycle": next_label,
            "target_poll_seconds": capped_idle_secs,
            "next_window_start_iso": next_start_iso,
            "next_window_start_epoch": next_start_epoch,
            "status_text": f"Idle · Next {next_label}",
        }

    def load_stations_config(self) -> List[Dict[str, Any]]:
        target_path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else DEFAULT_CONFIG_PATH
        if os.path.exists(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    return json.load(f).get("stations", [])
            except Exception as e:
                logger.error(f"Error loading stations config from {target_path}: {e}")
        if target_path != DEFAULT_CONFIG_PATH and os.path.exists(DEFAULT_CONFIG_PATH):
            try:
                with open(DEFAULT_CONFIG_PATH, "r", encoding="utf-8") as f:
                    return json.load(f).get("stations", [])
            except Exception as e:
                logger.error(f"Error loading fallback stations config: {e}")
        return []

    def reorder_stations(self, new_order_ids: List[str]) -> bool:
        stations = self.load_stations_config()
        st_map = {str(s["id"]): s for s in stations}
        reordered = []
        for sid in new_order_ids:
            sid_str = str(sid)
            if sid_str in st_map:
                reordered.append(st_map[sid_str])
        for s in stations:
            if s not in reordered:
                reordered.append(s)
        try:
            target_path = get_user_config_path()
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with open(target_path, "w", encoding="utf-8") as f:
                json.dump({"stations": reordered}, f, indent=2)
            logger.info(f"Successfully persisted reordered stations to {target_path}.")
            return True
        except Exception as e:
            logger.error(f"Error saving reordered stations: {e}")
            return False

    def fetch_and_evaluate(self) -> Dict[str, Any]:
        raw_text = None
        source = "AMSS Delhi Live"
        now_utc = datetime.now(timezone.utc)
        polling_settings = self.load_polling_settings()
        stations = self.load_stations_config()

        try:
            raw_text = self.fetcher.fetch_live_data()
        except Exception as e:
            logger.warning(f"Live fetch failed ({e}); entering offline mode.")
            offline_ws = {
                "mode": polling_settings.get("mode", "dynamic"),
                "is_active": False,
                "is_expectation_window": False,
                "all_complete": False,
                "cycle": "Offline",
                "target_poll_seconds": 30,
                "status_text": "Offline · Retrying 30s",
            }
            if self.cached_data and self.cached_data.get("stations"):
                offline_payload = dict(self.cached_data)
                offline_payload.update({
                    "success": True,
                    "is_offline": True,
                    "source": "Offline (Last Cached)",
                    "window_status": offline_ws,
                    "polling_settings": polling_settings,
                    "ui_settings": self.load_ui_settings(),
                    "startup_enabled": is_startup_enabled(),
                    "late_alerts": [],
                })
                return offline_payload

            placeholder_stations = []
            for st_cfg in stations:
                st_id = st_cfg["id"]
                placeholder_stations.append({
                    "id": st_id,
                    "name": st_cfg.get("name", st_id),
                    "state": st_cfg.get("state", ""),
                    "required_count": len(st_cfg.get("required_hours", SYNOPTIC_HOURS)),
                    "overall_status": "OFFLINE",
                    "offline": True,
                    "counts": {"on_time": 0, "early": 0, "late": 0, "missing": 0},
                    "slots": [
                        {
                            "hour": h,
                            "label": f"{h[:2]}Z",
                            "status": "AWAITING",
                            "severity": "muted",
                            "badge_text": "Offline",
                            "received": False,
                            "transmission_count": 0,
                            "duplicate_type": "NONE",
                            "duplicate_badge": "",
                            "delta_minutes": None,
                            "filing_time": "",
                            "first_seen_time": "",
                            "first_seen_delta": None,
                            "raw_synop": "",
                            "reports": [],
                        }
                        for h in SYNOPTIC_HOURS
                    ],
                })

            sync_cfg = self.sync_mgr.load_config()
            return {
                "success": True,
                "is_offline": True,
                "source": "Offline (No Internet)",
                "total_bulletins": 0,
                "last_fetch_iso": now_utc.isoformat(),
                "window_status": offline_ws,
                "polling_settings": polling_settings,
                "ui_settings": self.load_ui_settings(),
                "startup_enabled": is_startup_enabled(),
                "sync_info": {
                    "enabled": sync_cfg.get("enabled", True),
                    "recorded_count": len(self.sync_mgr.timestamps),
                },
                "late_alerts": [],
                "metrics": {"total_stations": len(stations), "on_time_slots": 0, "late_slots": 0, "missing_slots": 0, "early_slots": 0},
                "stations": placeholder_stations,
            }

        if raw_text:
            parsed = GTSParser.parse_bulletin_stream(raw_text)
            date_str = now_utc.strftime("%Y-%m-%d")

            # Sync remote shared timestamps & prune old >48h entries
            self.sync_mgr.fetch_remote()
            self.sync_mgr.prune_old(now_utc)
            new_timestamps_recorded = False

            evaluated_stations = []
            total_on_time = 0
            total_late = 0
            total_missing = 0
            total_early = 0
            total_sanity_flags = 0
            late_alerts = []

            for st_cfg in stations:
                st_id = st_cfg["id"]
                st_synops = parsed["synops_by_station"].get(st_id, [])
                eval_res = SLAEngine.evaluate_station_timeliness(st_cfg, st_synops, now_utc)

                # Format slots for widget display
                slots_data = []
                for h in SYNOPTIC_HOURS:
                    slot = eval_res["slots"].get(h, {})
                    slot_status = slot.get("status", "NOT_SCHEDULED")
                    badge_text = slot.get("badge_text", "-")
                    is_received = slot.get("received", False)

                    # Record or lookup shared first-seen timestamp
                    slot_dt = now_utc.replace(hour=int(h[:2]), minute=0, second=0, microsecond=0)
                    ts_entry = self.sync_mgr.get_entry(st_id, date_str, h)
                    if is_received and source == "AMSS Delhi Live" and not ts_entry:
                        recorded = self.sync_mgr.record_if_live(st_id, date_str, h, slot_dt, now_utc)
                        if recorded:
                            ts_entry = recorded
                            new_timestamps_recorded = True

                    first_seen_time = ""
                    first_seen_delta = None
                    if ts_entry and ts_entry.get("first_seen_utc"):
                        try:
                            fs_dt = datetime.fromisoformat(ts_entry["first_seen_utc"])
                            first_seen_time = fs_dt.strftime("%H:%M:%S UTC")
                            first_seen_delta = ts_entry.get("delta_minutes")
                        except Exception:
                            pass

                    # Capture late / missing alerts
                    if slot_status in ("LATE", "VERY_LATE", "MISSING"):
                        late_alerts.append({
                            "station_id": st_id,
                            "station_name": st_cfg.get("name", st_id),
                            "hour": h,
                            "status": slot_status,
                            "badge_text": badge_text
                        })

                    # Format primary and all reports for drill-down
                    reports_list = []
                    for r in slot.get("reports", []):
                        reports_list.append({
                            "raw_text": r.get("raw_text", ""),
                            "timestamp": r.get("timestamp_str", ""),
                            "seq": r.get("bulletin_seq", ""),
                            "origin": r.get("bulletin_origin", ""),
                            "bulletin": r.get("bulletin_type", ""),
                            "is_primary": r.get("is_primary", False)
                        })

                    earliest_ht = (slot.get("earliest_report", {}) or {}).get("header_timestamp", "")
                    filing_time = f"{earliest_ht[2:4]}:{earliest_ht[4:6]} UTC" if len(earliest_ht) >= 6 else ""

                    slots_data.append({
                        "hour": h,
                        "label": f"{h[:2]}Z",
                        "status": slot_status,
                        "severity": slot.get("severity", "muted"),
                        "badge_text": badge_text,
                        "received": is_received,
                        "transmission_count": slot.get("transmission_count", 0),
                        "duplicate_type": slot.get("duplicate_type", "NONE"),
                        "duplicate_badge": slot.get("duplicate_badge", ""),
                        "delta_minutes": slot.get("delta_minutes"),
                        "filing_time": filing_time,
                        "first_seen_time": first_seen_time,
                        "first_seen_delta": first_seen_delta,
                        "raw_synop": slot.get("authoritative_synop", {}).get("raw_text", "") or (slot.get("primary_report", {}) or {}).get("raw_text", ""),
                        "reports": reports_list
                    })

                counts = eval_res.get("counts", {})
                sanity_flags = eval_res.get("sanity_flags", [])
                total_on_time += counts.get("on_time", 0)
                total_late += counts.get("late", 0)
                total_missing += counts.get("missing", 0)
                total_early += counts.get("early", 0)
                total_sanity_flags += len(sanity_flags)

                evaluated_stations.append({
                    "id": st_id,
                    "name": st_cfg.get("name", st_id),
                    "state": st_cfg.get("state", ""),
                    "required_count": len(st_cfg.get("required_hours", SYNOPTIC_HOURS)),
                    "overall_status": eval_res.get("overall_status", "ALL_NORMAL"),
                    "counts": counts,
                    "sanity_flags": sanity_flags,
                    "sanity_flag_count": len(sanity_flags),
                    "slots": slots_data,
                })

            if new_timestamps_recorded:
                self.sync_mgr._save_cache()
                sync_cfg = self.sync_mgr.load_config()
                if sync_cfg.get("auto_publish", True):
                    self.sync_mgr.publish_async()

            window_status = self.compute_dynamic_window(now_utc, polling_settings, evaluated_stations)
            self.last_fetch_time = now_utc
            self.last_source = source

            sync_cfg = self.sync_mgr.load_config()
            self.cached_data = {
                "success": True,
                "is_offline": False,
                "source": source,
                "total_bulletins": parsed.get("total_bulletins", 0),
                "last_fetch_iso": now_utc.isoformat(),
                "window_status": window_status,
                "polling_settings": polling_settings,
                "ui_settings": self.load_ui_settings(),
                "startup_enabled": is_startup_enabled(),
                "sync_info": {
                    "enabled": sync_cfg.get("enabled", True),
                    "read_url": sync_cfg.get("read_url", ""),
                    "publish_url": sync_cfg.get("publish_url", ""),
                    "has_token": bool(sync_cfg.get("publish_token")),
                    "auto_publish": sync_cfg.get("auto_publish", True),
                    "recorded_count": len(self.sync_mgr.timestamps),
                },
                "late_alerts": late_alerts,
                "metrics": {
                    "total_stations": len(stations),
                    "on_time_slots": total_on_time,
                    "late_slots": total_late,
                    "missing_slots": total_missing,
                    "early_slots": total_early,
                    "sanity_flags_total": total_sanity_flags,
                },
                "stations": evaluated_stations,
            }
            return self.cached_data

        return {
            "success": False,
            "source": source,
            "error": "No bulletin data available.",
            "window_status": get_synoptic_window_status(),
            "late_alerts": [],
            "metrics": {"total_stations": 0, "on_time_slots": 0, "late_slots": 0, "missing_slots": 0, "early_slots": 0},
            "stations": [],
        }


backend_instance = WidgetBackend()


# Win32 Window Positioning & Chrome Constants
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_ASYNCWINDOWPOS = 0x4000
HWND_TOP = 0
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SW_MINIMIZE = 6
SW_RESTORE = 9
ERROR_ALREADY_EXISTS = 183
WM_CLOSE = 0x0010
WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2
DARK_BORDER_BGR = 0x002A170F  # #0F172A in COLORREF BGR

# Define 64-bit safe SetWindowPos signature so HWND_TOPMOST (-1) / HWND_NOTOPMOST (-2) work properly
_SetWindowPos = windll.user32.SetWindowPos
_SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
]
_SetWindowPos.restype = wintypes.BOOL

_SendMessageW = windll.user32.SendMessageW
_SendMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
_SendMessageW.restype = ctypes.c_ssize_t

_PostMessageW = windll.user32.PostMessageW
_PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
_PostMessageW.restype = wintypes.BOOL

_CreateRoundRectRgn = windll.gdi32.CreateRoundRectRgn
_CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
_CreateRoundRectRgn.restype = wintypes.HRGN

_SetWindowRgn = windll.user32.SetWindowRgn
_SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
_SetWindowRgn.restype = ctypes.c_int

_widget_window: Optional[webview.Window] = None
_suppress_pos_save_until: float = 0.0
_instance_mutex: Optional[int] = None


STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_APP_NAME = "IMDSynopWidget"


def get_startup_command() -> str:
    """Returns the command line to launch this widget at Windows login."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pythonw if os.path.exists(pythonw) else sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def is_startup_enabled() -> bool:
    if os.name != "nt" or winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, STARTUP_APP_NAME)
            return bool(val)
    except FileNotFoundError:
        return False
    except Exception as e:
        logger.warning(f"Error checking startup registry key: {e}")
        return False


def set_startup_enabled(enabled: bool) -> bool:
    if os.name != "nt" or winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, STARTUP_APP_NAME, 0, winreg.REG_SZ, get_startup_command())
            else:
                try:
                    winreg.DeleteValue(key, STARTUP_APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception as e:
        logger.error(f"Error updating startup registry key: {e}")
        return False


def get_widget_hwnd() -> int:
    """Retrieve Win32 HWND safely for asynchronous window operations."""
    global _widget_window
    if _widget_window:
        try:
            import webview.platforms.winforms as wf
            inst = wf.BrowserView.instances.get(_widget_window.uid)
            if inst:
                return int(inst.Handle.ToInt64())
        except Exception:
            pass
    try:
        hwnd = windll.user32.FindWindowW(None, "IMD SYNOP SLA Widget")
        if hwnd:
            return hwnd
    except Exception:
        pass
    return 0


def apply_window_chrome() -> None:
    """Removes white DWM/WinForms frame border and applies rounded dark chrome + layered opacity."""
    if os.name != "nt":
        return
    if _widget_window:
        try:
            import webview.platforms.winforms as wf
            from System import Action
            from System.Drawing import Color
            inst = wf.BrowserView.instances.get(_widget_window.uid)
            if inst:
                def _style_form():
                    try:
                        inst.BackColor = Color.FromArgb(15, 23, 42)
                    except Exception:
                        pass
                inst.BeginInvoke(Action(_style_form))
        except Exception:
            pass
    hwnd = get_widget_hwnd()
    if hwnd:
        try:
            corner_pref = ctypes.c_int(DWMWCP_ROUND)
            windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_uint(DWMWA_WINDOW_CORNER_PREFERENCE),
                ctypes.byref(corner_pref),
                ctypes.sizeof(corner_pref),
            )
            border_col = ctypes.c_uint(DARK_BORDER_BGR)
            windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_uint(DWMWA_BORDER_COLOR),
                ctypes.byref(border_col),
                ctypes.sizeof(border_col),
            )
        except Exception as e:
            logger.debug(f"DwmSetWindowAttribute skipped: {e}")


def apply_capsule_region(is_capsule: bool, width_phys: Optional[int] = None, height_phys: Optional[int] = None) -> None:
    """Clips the Win32 HWND into a true stadium/capsule shape when minimized, or restores full corners."""
    if os.name != "nt":
        return
    hwnd = get_widget_hwnd()
    if not hwnd:
        return
    try:
        if is_capsule:
            w_phys = width_phys or 0
            h_phys = height_phys or 0
            if w_phys <= 0 or h_phys <= 0:
                rect = wintypes.RECT()
                if windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                    w_phys = max(1, rect.right - rect.left)
                    h_phys = max(1, rect.bottom - rect.top)
            if w_phys > 0 and h_phys > 0:
                hrgn = _CreateRoundRectRgn(0, 0, w_phys + 1, h_phys + 1, h_phys, h_phys)
                if hrgn:
                    _SetWindowRgn(wintypes.HWND(hwnd), hrgn, True)
        else:
            _SetWindowRgn(wintypes.HWND(hwnd), None, True)
    except Exception as e:
        logger.debug(f"apply_capsule_region skipped: {e}")


def get_mode_pos_keys(is_compact: bool) -> tuple[str, str]:
    """Returns the settings keys storing the window coordinates for compact vs full mode."""
    return ("capsule_x", "capsule_y") if is_compact else ("window_x", "window_y")


def get_current_window_pos() -> Optional[tuple[int, int]]:
    """Reads the current logical top-left position of the floating window."""
    if _widget_window:
        try:
            x, y = _widget_window.x, _widget_window.y
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) and x > -30000 and y > -30000:
                return int(round(x)), int(round(y))
        except Exception:
            pass
    if os.name == "nt":
        hwnd = get_widget_hwnd()
        if hwnd:
            try:
                rect = wintypes.RECT()
                if windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                    dpi = windll.user32.GetDpiForWindow(wintypes.HWND(hwnd))
                    scale = dpi / 96.0 if dpi else 1.0
                    if rect.left > -30000 and rect.top > -30000:
                        return int(round(rect.left / scale)), int(round(rect.top / scale))
            except Exception:
                pass
    return None


def resolve_target_position(ui: Dict[str, Any], is_compact: bool, target_w: int, target_h: int) -> tuple[int, int]:
    """Resolves and clamps saved (or default) window coordinates for compact vs full mode."""
    screens = []
    try:
        for s in (webview.screens or []):
            sx = int(getattr(s, "x", 0))
            sy = int(getattr(s, "y", 0))
            sw = int(getattr(s, "width", 1920))
            sh = int(getattr(s, "height", 1080))
            if sw > 0 and sh > 0:
                screens.append((sx, sy, sw, sh))
    except Exception:
        pass
    if not screens:
        screens = [(0, 0, 1920, 1080)]

    xk, yk = get_mode_pos_keys(is_compact)
    saved_x = ui.get(xk)
    saved_y = ui.get(yk)

    # One-time seamless migration for users upgrading with is_compact=True and legacy window_x/y only
    if is_compact and (not isinstance(saved_x, (int, float)) or not isinstance(saved_y, (int, float))):
        if ui.get("is_compact") and isinstance(ui.get("window_x"), (int, float)) and isinstance(ui.get("window_y"), (int, float)):
            saved_x = ui.get("window_x")
            saved_y = ui.get("window_y")

    if isinstance(saved_x, (int, float)) and isinstance(saved_y, (int, float)):
        raw_x = int(round(saved_x))
        raw_y = int(round(saved_y))
        cx = raw_x + target_w / 2.0
        cy = raw_y + target_h / 2.0
        best = screens[0]
        best_dist = float("inf")
        for sx, sy, sw, sh in screens:
            nx = max(sx, min(cx, sx + sw))
            ny = max(sy, min(cy, sy + sh))
            dist = (cx - nx) ** 2 + (cy - ny) ** 2
            if dist < best_dist:
                best_dist = dist
                best = (sx, sy, sw, sh)
        sx, sy, sw, sh = best
        pos_x = max(sx, min(raw_x, sx + max(0, sw - target_w)))
        pos_y = max(sy, min(raw_y, sy + max(0, sh - target_h)))
        return int(pos_x), int(pos_y)

    sx, sy, sw, sh = screens[0]
    default_x = sx + max(20, sw - target_w - 24)
    default_y = sy + max(20, sh - target_h - 54)
    return int(default_x), int(default_y)


def apply_window_geometry(
    target_w: int,
    target_h: int,
    is_capsule: bool,
    target_x: Optional[int] = None,
    target_y: Optional[int] = None,
) -> bool:
    """Moves/resizes the frameless WinForms window safely past default bounds and applies capsule clipping."""
    global _suppress_pos_save_until
    if os.name != "nt":
        return False
    _suppress_pos_save_until = time.monotonic() + 0.40
    if _widget_window:
        try:
            import webview.platforms.winforms as wf
            from System import Action
            from System.Drawing import Point, Size
            inst = wf.BrowserView.instances.get(_widget_window.uid)
            if inst:
                def _apply_size():
                    global _suppress_pos_save_until
                    _suppress_pos_save_until = time.monotonic() + 0.35
                    try:
                        hwnd = int(inst.Handle.ToInt64())
                        try:
                            dpi = windll.user32.GetDpiForWindow(wintypes.HWND(hwnd))
                            scale = dpi / 96.0 if dpi else 1.0
                        except Exception:
                            scale = 1.0
                        phys_w = max(1, int(round(target_w * scale)))
                        phys_h = max(1, int(round(target_h * scale)))
                        inst.MinimumSize = Size(1, 1)
                        if target_x is not None and target_y is not None:
                            phys_x = int(round(target_x * scale))
                            phys_y = int(round(target_y * scale))
                            inst.Location = Point(phys_x, phys_y)
                        inst.Size = Size(phys_w, phys_h)
                        apply_capsule_region(is_capsule, phys_w, phys_h)
                    except Exception as ex:
                        logger.warning(f"WinForms capsule resize error: {ex}")

                inst.BeginInvoke(Action(_apply_size))
                return True
        except Exception as e:
            logger.warning(f"WinForms BeginInvoke resize fallback: {e}")

    hwnd = get_widget_hwnd()
    if hwnd:
        try:
            flags = SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
            if target_x is None or target_y is None:
                flags |= SWP_NOMOVE
                tx, ty = 0, 0
            else:
                tx, ty = int(target_x), int(target_y)
            _SetWindowPos(wintypes.HWND(hwnd), 0, tx, ty, target_w, target_h, flags)
            apply_capsule_region(is_capsule, target_w, target_h)
            return True
        except Exception as ex:
            logger.warning(f"Win32 capsule resize error: {ex}")
    return False


def apply_topmost_state(topmost: bool, ensure_visible: bool = False) -> None:
    """Applies always-on-top z-order (and optionally un-minimizes/shows) on the floating window."""
    if os.name != "nt":
        return
    if _widget_window:
        try:
            import webview.platforms.winforms as wf
            from System import Action
            import System.Windows.Forms as WinForms
            inst = wf.BrowserView.instances.get(_widget_window.uid)
            if inst:
                def _apply_topmost():
                    try:
                        if ensure_visible:
                            if inst.WindowState == WinForms.FormWindowState.Minimized:
                                inst.WindowState = WinForms.FormWindowState.Normal
                            if not inst.Visible:
                                inst.Show()
                        inst.TopMost = bool(topmost)
                        if topmost:
                            inst.BringToFront()
                    except Exception as ex:
                        logger.debug(f"WinForms TopMost update skipped: {ex}")
                inst.BeginInvoke(Action(_apply_topmost))
        except Exception as e:
            logger.warning(f"WinForms BeginInvoke TopMost error: {e}")

    hwnd = get_widget_hwnd()
    if hwnd:
        try:
            target = HWND_TOPMOST if topmost else HWND_NOTOPMOST
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
            if ensure_visible:
                flags |= SWP_SHOWWINDOW
            threading.Thread(
                target=_SetWindowPos,
                args=(wintypes.HWND(hwnd), target, 0, 0, 0, 0, flags),
                daemon=True,
            ).start()
        except Exception as e:
            logger.warning(f"Win32 SetWindowPos error: {e}")


def focus_existing_instance(ui: Dict[str, Any]) -> bool:
    """Prevents duplicate WebView2 lock launches and surfaces any already-running instance."""
    global _instance_mutex
    if os.name != "nt":
        return False
    try:
        windll.kernel32.SetLastError(0)
        handle = windll.kernel32.CreateMutexW(None, False, "Local\\IMDSynopSLAWidgetSingleInstance")
        last_err = windll.kernel32.GetLastError()
        _instance_mutex = handle
        if last_err == ERROR_ALREADY_EXISTS:
            hwnd = windll.user32.FindWindowW(None, "IMD SYNOP SLA Widget")
            if hwnd:
                windll.user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
                want_top = bool(ui.get("is_compact") or ui.get("is_pinned", True))
                target = HWND_TOPMOST if want_top else HWND_TOP
                _SetWindowPos(
                    wintypes.HWND(hwnd),
                    target,
                    0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
                )
                windll.user32.SetForegroundWindow(wintypes.HWND(hwnd))
                return True
            if handle:
                windll.kernel32.CloseHandle(handle)
                _instance_mutex = None
    except Exception as e:
        logger.debug(f"Single-instance mutex check skipped: {e}")
    return False


class WidgetAPI:
    """JS API exposed to the frontend inside pywebview."""

    def __init__(self):
        ui = backend_instance.load_ui_settings()
        self.is_pinned: bool = bool(ui.get("is_pinned", True))
        self.is_compact: bool = bool(ui.get("is_compact", False))
        self.full_height: int = 470
        self.compact_height: int = 34
        self.width: int = 350
        self.compact_width: int = 122

    def get_data(self) -> str:
        """Called by Javascript on initialization and periodic refresh."""
        try:
            data = backend_instance.fetch_and_evaluate()
            return json.dumps(data)
        except Exception as e:
            logger.error(f"Error in get_data: {e}")
            return json.dumps({"success": False, "error": str(e)})

    def refresh_now(self) -> str:
        """Trigger an instant scrape and evaluation."""
        return self.get_data()

    def reorder_stations(self, new_order_ids_json: str) -> bool:
        """Saves a restructured station list order to stations_config.json."""
        try:
            order_ids = json.loads(new_order_ids_json)
            return backend_instance.reorder_stations(order_ids)
        except Exception as e:
            logger.error(f"Error in reorder_stations: {e}")
            return False

    def save_polling_settings(self, settings_json: str) -> str:
        """Persists user-configured dynamic/fixed polling parameters."""
        try:
            parsed = json.loads(settings_json)
            saved = backend_instance.save_polling_settings(parsed)
            return json.dumps({"success": True, "settings": saved})
        except Exception as e:
            logger.error(f"Error saving polling settings: {e}")
            return json.dumps({"success": False, "error": str(e)})

    def save_sync_config(self, sync_json: str) -> str:
        """Persists shared timestamp sync URL and optional publish settings."""
        try:
            parsed = json.loads(sync_json)
            saved = backend_instance.sync_mgr.save_config(parsed)
            return json.dumps({"success": True, "enabled": saved.get("enabled", True)})
        except Exception as e:
            logger.error(f"Error saving sync config: {e}")
            return json.dumps({"success": False, "error": str(e)})

    def export_timestamps_json(self) -> str:
        """Exports all recorded SYNOP arrival timestamps to shared_timestamps.json next to executable."""
        try:
            payload = backend_instance.sync_mgr.build_payload()
            out_path = os.path.join(EXE_DIR, "shared_timestamps.json")
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            return json.dumps({
                "success": True,
                "path": out_path,
                "count": len(payload.get("station_timestamps", {})),
                "json_text": json.dumps(payload, indent=2),
            })
        except Exception as e:
            logger.error(f"Error exporting timestamps JSON: {e}")
            return json.dumps({"success": False, "error": str(e)})

    def push_timestamps_now(self) -> str:
        """Manually triggers publishing timestamps JSON to the configured publish URL."""
        try:
            cfg = backend_instance.sync_mgr.load_config()
            if not (cfg.get("publish_url") or "").strip():
                return json.dumps({"success": False, "error": "No Publish URL configured in Settings."})
            backend_instance.sync_mgr.publish_async()
            return json.dumps({"success": True})
        except Exception as e:
            return json.dumps({"success": False, "error": str(e)})

    def get_startup_status(self) -> bool:
        """Checks whether the widget is registered to start at Windows boot."""
        return is_startup_enabled()

    def set_startup_enabled(self, enabled: bool) -> str:
        """Enables or disables launching the widget at Windows boot."""
        ok = set_startup_enabled(bool(enabled))
        return json.dumps({"success": ok, "enabled": is_startup_enabled()})

    def start_drag(self) -> None:
        """Initiates smooth native Win32 dragging from any grab area."""
        global _suppress_pos_save_until
        _suppress_pos_save_until = 0.0
        if _widget_window:
            try:
                import webview.platforms.winforms as wf
                from System import Action
                inst = wf.BrowserView.instances.get(_widget_window.uid)
                if inst:
                    def _do_drag():
                        try:
                            hwnd = int(inst.Handle.ToInt64())
                            windll.user32.ReleaseCapture()
                            _SendMessageW(wintypes.HWND(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, 0)
                        except Exception as ex:
                            logger.warning(f"Native drag failed: {ex}")
                    inst.BeginInvoke(Action(_do_drag))
                    return
            except Exception as e:
                logger.warning(f"WinForms drag dispatch error: {e}")
        hwnd = get_widget_hwnd()
        if hwnd:
            try:
                windll.user32.ReleaseCapture()
                _PostMessageW(wintypes.HWND(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, 0)
            except Exception:
                pass

    def set_opacity(self, percent: int, persist: bool = True) -> None:
        """Applies OS-level window translucency cleanly and persists it to disk."""
        pct = max(30, min(100, int(percent)))
        if persist:
            backend_instance.save_ui_settings({"opacity": pct})
        if os.name != "nt":
            return
        try:
            alpha = int(round((pct / 100.0) * 255))
            hwnd = get_widget_hwnd()
            if hwnd:
                style = windll.user32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE)
                if not (style & WS_EX_LAYERED):
                    windll.user32.SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, style | WS_EX_LAYERED)
                windll.user32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, alpha, LWA_ALPHA)
        except Exception as e:
            logger.debug(f"set_opacity skipped: {e}")

    def set_sound_enabled(self, enabled: bool) -> bool:
        """Persists late synop audio mute/unmute state to disk."""
        val = bool(enabled)
        backend_instance.save_ui_settings({"sound_enabled": val})
        return val

    def set_notify_new_synop(self, enabled: bool) -> bool:
        """Persists calm new-SYNOP arrival chime toggle to disk."""
        val = bool(enabled)
        backend_instance.save_ui_settings({"notify_new_synop": val})
        return val

    def toggle_pin(self) -> bool:
        """Toggles always-on-top behavior asynchronously without blocking the UI thread."""
        self.is_pinned = not self.is_pinned
        pinned = self.is_pinned
        backend_instance.save_ui_settings({"is_pinned": pinned})
        apply_topmost_state(bool(self.is_compact or pinned))
        return self.is_pinned

    def toggle_compact(self) -> bool:
        """Toggles between full 3x4 station box grid and floating pill/capsule mini-widget, preserving each mode's position."""
        was_compact = self.is_compact
        cur_pos = get_current_window_pos()
        if cur_pos is not None:
            xk_old, yk_old = get_mode_pos_keys(was_compact)
            backend_instance.save_ui_settings({xk_old: cur_pos[0], yk_old: cur_pos[1]})

        self.is_compact = not was_compact
        ui = backend_instance.save_ui_settings({"is_compact": self.is_compact})
        target_w = self.compact_width if self.is_compact else self.width
        target_h = self.compact_height if self.is_compact else self.full_height
        target_x, target_y = resolve_target_position(ui, self.is_compact, target_w, target_h)

        xk_new, yk_new = get_mode_pos_keys(self.is_compact)
        if ui.get(xk_new) is None or ui.get(yk_new) is None:
            backend_instance.save_ui_settings({xk_new: target_x, yk_new: target_y})

        apply_window_geometry(target_w, target_h, self.is_compact, target_x=target_x, target_y=target_y)
        apply_topmost_state(bool(self.is_compact or self.is_pinned), ensure_visible=True)
        return self.is_compact

    def open_dashboard(self) -> str:
        """Opens the full Streamlit web dashboard in the user's default browser."""
        streamlit_port = 8501
        url = f"http://localhost:{streamlit_port}"

        if not is_port_active(streamlit_port):
            py_exec = "python" if getattr(sys, "frozen", False) else sys.executable
            app_script = os.path.join(EXE_DIR, "streamlit_app.py")
            if not os.path.exists(app_script):
                app_script = os.path.join(BASE_DIR, "streamlit_app.py")

            if os.path.exists(app_script):
                logger.info("Streamlit server not detected on port 8501. Launching in background...")
                try:
                    cmd = [py_exec, "-m", "streamlit", "run", app_script, "--server.port", str(streamlit_port), "--server.headless", "true"]
                    subprocess.Popen(cmd, cwd=EXE_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                except Exception as e:
                    logger.warning(f"Could not launch streamlit subprocess: {e}")

        webbrowser.open(url)
        return "opened"

    def minimize(self) -> None:
        hwnd = get_widget_hwnd()
        if hwnd:
            try:
                threading.Thread(
                    target=windll.user32.ShowWindow,
                    args=(hwnd, SW_MINIMIZE),
                    daemon=True,
                ).start()
            except Exception:
                if _widget_window:
                    _widget_window.minimize()
        elif _widget_window:
            _widget_window.minimize()

    def close(self) -> None:
        global _widget_window
        if _widget_window:
            threading.Timer(0.1, _widget_window.destroy).start()


# -----------------------------------------------------------------------------
# Embedded HTML, Apple Design System CSS, and Reactive UI Script
# -----------------------------------------------------------------------------
WIDGET_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>IMD SYNOP SLA Widget</title>
<style>
  :root {
    --bg-glass-alpha: 0.88;
    --bg-glass: rgba(15, 23, 42, var(--bg-glass-alpha));
    --border-glass: rgba(255, 255, 255, 0.12);
    --text-primary: #F8FAFC;
    --text-secondary: #94A3B8;
    --text-muted: #64748B;
    --accent-emerald: #10B981;
    --accent-amber: #F59E0B;
    --accent-rose: #EF4444;
    --accent-sky: #38BDF8;
    --spring-easing: cubic-bezier(0.16, 1, 0.3, 1);
  }

  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
    user-select: none;
    -webkit-user-select: none;
  }

  body {
    background: #0F172A;
    color: var(--text-primary);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    overflow: hidden;
    height: 100vh;
    padding: 0;
  }

  .widget-card {
    background: #0F172A;
    border: 1px solid rgba(56, 189, 248, 0.18);
    border-radius: 10px;
    height: 100%;
    display: flex;
    flex-direction: column;
    transition: background 0.15s ease, border-radius 0.25s var(--spring-easing);
    position: relative;
    overflow: hidden;
  }

  /* Header & Draggable Region */
  .widget-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 10px 6px 10px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.07);
    cursor: grab;
  }

  .widget-header:active {
    cursor: grabbing;
  }

  .title-area {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .title-icon { font-size: 1.05rem; }

  .title-text {
    font-size: 0.82rem;
    font-weight: 700;
    letter-spacing: -0.01em;
    color: #FFFFFF;
  }

  .pulse-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background-color: var(--accent-emerald);
    box-shadow: 0 0 6px var(--accent-emerald);
    animation: livePulse 2s infinite var(--spring-easing);
  }

  @keyframes livePulse {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.4; transform: scale(0.85); }
  }

  .pulse-dot.offline {
    background-color: #64748B;
    box-shadow: 0 0 4px rgba(100, 116, 139, 0.5);
    animation: none;
  }

  .offline-banner {
    display: none;
    background: linear-gradient(90deg, rgba(71, 85, 105, 0.55), rgba(51, 65, 85, 0.45));
    border-bottom: 1px solid rgba(148, 163, 184, 0.35);
    padding: 4px 10px;
    font-size: 0.66rem;
    font-weight: 600;
    color: #E2E8F0;
    cursor: pointer;
    align-items: center;
    justify-content: space-between;
  }
  .offline-banner.show {
    display: flex;
  }

  .controls-area {
    display: flex;
    align-items: center;
    gap: 4px;
  }

  .btn-control {
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.1);
    color: var(--text-secondary);
    border-radius: 6px;
    width: 22px;
    height: 22px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 0.68rem;
    cursor: pointer;
    transition: all 0.15s var(--spring-easing);
  }

  .btn-control:hover {
    background: rgba(255, 255, 255, 0.18);
    color: #FFFFFF;
    transform: scale(1.08);
  }

  .btn-control:active {
    transform: scale(0.92);
  }

  .btn-control.active {
    background: rgba(56, 189, 248, 0.25);
    color: var(--accent-sky);
    border-color: rgba(56, 189, 248, 0.4);
  }

  .btn-control.alert-on {
    background: rgba(245, 158, 11, 0.25);
    color: var(--accent-amber);
    border-color: rgba(245, 158, 11, 0.4);
  }

  .btn-control.close:hover {
    background: rgba(239, 68, 68, 0.4);
    color: #FFFFFF;
    border-color: rgba(239, 68, 68, 0.6);
  }

  /* Live Clock & Scan Status Bar */
  .clock-section {
    padding: 6px 10px 5px 10px;
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    display: flex;
    align-items: baseline;
    justify-content: space-between;
  }

  .clock-utc {
    font-family: "SF Mono", Monaco, "Cascadia Code", monospace;
    font-size: 1.05rem;
    font-weight: 700;
    color: #FFFFFF;
    letter-spacing: -0.02em;
  }

  .clock-right {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .clock-ist {
    font-size: 0.72rem;
    font-weight: 600;
    color: var(--text-secondary);
  }

  .scan-pill {
    font-size: 0.60rem;
    font-family: monospace;
    color: var(--accent-sky);
    background: rgba(56, 189, 248, 0.12);
    padding: 1px 5px;
    border-radius: 4px;
    border: 1px solid rgba(56, 189, 248, 0.2);
    display: flex;
    align-items: center;
    gap: 4px;
  }

  .active-poll-spinner {
    display: none;
    width: 9px;
    height: 9px;
    border: 1.5px solid rgba(56, 189, 248, 0.28);
    border-top-color: #38BDF8;
    border-radius: 50%;
    animation: spin 1.1s linear infinite;
  }

  .active-poll-spinner.active {
    display: inline-block;
  }

  .active-poll-spinner.fetching {
    display: inline-block;
    border-top-color: #10B981;
    animation: spin 0.45s linear infinite;
  }

  .setting-subgrid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
    margin-top: 6px;
  }

  .setting-field {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .setting-field label {
    font-size: 0.58rem;
    color: var(--text-muted);
    font-weight: 600;
  }

  .setting-select, .setting-input {
    width: 100%;
    background: rgba(0, 0, 0, 0.35);
    border: 1px solid rgba(255, 255, 255, 0.14);
    color: #F8FAFC;
    border-radius: 5px;
    padding: 3px 5px;
    font-size: 0.62rem;
    outline: none;
  }

  .setting-select:focus, .setting-input:focus {
    border-color: var(--accent-sky);
  }

  .setting-check-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.62rem;
    color: var(--text-secondary);
    margin-top: 6px;
    cursor: pointer;
  }

  /* Active Alert Banner */
  .alert-banner {
    display: none;
    background: linear-gradient(90deg, rgba(239, 68, 68, 0.3), rgba(245, 158, 11, 0.25));
    border-bottom: 1px solid rgba(239, 68, 68, 0.4);
    padding: 4px 10px;
    font-size: 0.68rem;
    font-weight: 600;
    color: #FECACA;
    cursor: pointer;
    align-items: center;
    justify-content: space-between;
    animation: alertGlow 1.5s infinite alternate;
  }

  .alert-banner.show {
    display: flex;
  }

  @keyframes alertGlow {
    from { background-color: rgba(239, 68, 68, 0.2); }
    to { background-color: rgba(239, 68, 68, 0.4); }
  }

  /* Status Legend Header (replaces table column header for Box Grid) */
  .matrix-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 5px 10px;
    background: rgba(0, 0, 0, 0.22);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    font-size: 0.58rem;
    font-weight: 600;
    color: var(--text-muted);
  }

  .legend-title {
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: #CBD5E1;
  }

  .legend-pills {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .legend-item {
    display: flex;
    align-items: center;
    gap: 3px;
    font-size: 0.56rem;
    color: #CBD5E1;
    white-space: nowrap;
  }

  .legend-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    display: inline-block;
  }

  .dot-ok { background: #10B981; box-shadow: 0 0 5px rgba(16, 185, 129, 0.6); }
  .dot-wait { background: #38BDF8; box-shadow: 0 0 5px rgba(56, 189, 248, 0.7); animation: waitDotPulse 1.5s ease-in-out infinite; }
  .dot-early { background: #EAB308; box-shadow: 0 0 5px rgba(234, 179, 8, 0.6); }
  .dot-sanity { background: #F59E0B; box-shadow: 0 0 5px rgba(245, 158, 11, 0.7); }
  .dot-late { background: #F97316; box-shadow: 0 0 5px rgba(249, 115, 22, 0.6); }
  .dot-missing { background: #EF4444; box-shadow: 0 0 5px rgba(239, 68, 68, 0.6); }

  /* View Container (Matrix, Drilldown, Settings) */
  .view-panel {
    flex: 1;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    position: relative;
  }

  /* Box-Type 3x4 Grid (Zero Scrolling, All 12 Stations Visible) */
  .matrix-body {
    flex: 1;
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    grid-auto-rows: 1fr;
    gap: 6px;
    padding: 7px 8px;
    overflow: hidden;
  }

  .station-box {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    padding: 6px 7px;
    border-radius: 10px;
    cursor: pointer;
    position: relative;
    overflow: hidden;
    transition: transform 0.16s var(--spring-easing), box-shadow 0.16s ease, border-color 0.16s ease, background 0.16s ease;
    backdrop-filter: blur(8px);
  }

  .station-box:hover {
    transform: translateY(-2px) scale(1.02);
    z-index: 2;
  }

  .station-box:active {
    transform: scale(0.98);
  }

  @keyframes waitBorderGlow {
    0%, 100% { border-color: rgba(56, 189, 248, 0.42); }
    50% { border-color: rgba(56, 189, 248, 0.92); }
  }

  @keyframes waitSweep {
    0% { transform: translateX(-140%); }
    55%, 100% { transform: translateX(220%); }
  }

  @keyframes waitDotPulse {
    0%, 100% { transform: scale(1); opacity: 0.55; }
    50% { transform: scale(1.25); opacity: 1; }
  }

  /* Sky Cyan: Due & Waiting within 15m Grace Window */
  .station-box.box-wait {
    background: linear-gradient(145deg, rgba(14, 165, 233, 0.22), rgba(15, 23, 42, 0.65));
    border: 1px solid rgba(56, 189, 248, 0.62);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.14), 0 2px 10px rgba(14, 165, 233, 0.18);
    animation: waitBorderGlow 2.4s ease-in-out infinite;
  }
  .station-box.box-wait::after {
    content: "";
    position: absolute;
    inset: 0;
    width: 55%;
    background: linear-gradient(90deg, transparent, rgba(125, 211, 252, 0.16), transparent);
    animation: waitSweep 3.2s ease-in-out infinite;
    pointer-events: none;
  }
  .station-box.box-wait:hover {
    border-color: rgba(125, 211, 252, 0.95);
    box-shadow: 0 4px 14px rgba(56, 189, 248, 0.32);
  }

  /* Green: Everything OK */
  .station-box.box-ok {
    background: linear-gradient(145deg, rgba(16, 185, 129, 0.24), rgba(5, 150, 105, 0.12));
    border: 1px solid rgba(16, 185, 129, 0.52);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), 0 2px 8px rgba(16, 185, 129, 0.12);
  }
  .station-box.box-ok:hover {
    border-color: rgba(52, 211, 153, 0.85);
    box-shadow: 0 4px 12px rgba(16, 185, 129, 0.28);
  }

  /* Yellow: Early Synop */
  .station-box.box-early {
    background: linear-gradient(145deg, rgba(234, 179, 8, 0.26), rgba(161, 98, 7, 0.14));
    border: 1px solid rgba(234, 179, 8, 0.65);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), 0 2px 8px rgba(234, 179, 8, 0.15);
  }
  .station-box.box-early:hover {
    border-color: rgba(250, 204, 21, 0.9);
    box-shadow: 0 4px 12px rgba(234, 179, 8, 0.30);
  }

  /* Orange: Late Synop */
  .station-box.box-late {
    background: linear-gradient(145deg, rgba(249, 115, 22, 0.28), rgba(194, 65, 12, 0.15));
    border: 1px solid rgba(249, 115, 22, 0.70);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), 0 2px 8px rgba(249, 115, 22, 0.18);
  }
  .station-box.box-late:hover {
    border-color: rgba(251, 146, 60, 0.95);
    box-shadow: 0 4px 12px rgba(249, 115, 22, 0.35);
  }

  /* Red: Missing Synop */
  .station-box.box-missing {
    background: linear-gradient(145deg, rgba(239, 68, 68, 0.30), rgba(185, 28, 28, 0.16));
    border: 1px solid rgba(239, 68, 68, 0.75);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), 0 2px 10px rgba(239, 68, 68, 0.22);
  }
  .station-box.box-missing:hover {
    border-color: rgba(248, 113, 113, 0.95);
    box-shadow: 0 4px 14px rgba(239, 68, 68, 0.40);
  }

  /* Slate: Offline (No Internet) */
  .station-box.box-offline {
    background: linear-gradient(145deg, rgba(71, 85, 105, 0.24), rgba(30, 41, 59, 0.18));
    border: 1px solid rgba(148, 163, 184, 0.30);
    box-shadow: none;
  }

  /* Amber Accent: Sanity / Operator Header Mistake (e.g. 12Z sent at 03Z) */
  .station-box.box-sanity {
    background: linear-gradient(145deg, rgba(16, 185, 129, 0.14), rgba(245, 158, 11, 0.16));
    border: 1px solid rgba(245, 158, 11, 0.72);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), 0 2px 10px rgba(245, 158, 11, 0.18);
  }
  .station-box.box-sanity:hover {
    border-color: rgba(251, 191, 36, 0.95);
    box-shadow: 0 4px 12px rgba(245, 158, 11, 0.32);
  }

  .box-id-wrap {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    min-width: 0;
  }

  .box-sanity-pill {
    font-size: 0.50rem;
    font-weight: 800;
    line-height: 1.1;
    padding: 1px 3px;
    border-radius: 3px;
    background: rgba(245, 158, 11, 0.32);
    border: 1px solid rgba(251, 191, 36, 0.65);
    color: #FDE68A;
  }

  .box-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 3px;
  }

  .box-id {
    font-family: "SF Mono", Monaco, monospace;
    font-size: 0.58rem;
    font-weight: 700;
    color: rgba(255, 255, 255, 0.85);
    background: rgba(0, 0, 0, 0.26);
    padding: 1px 4px;
    border-radius: 4px;
    line-height: 1.15;
  }

  .box-status-tag {
    font-size: 0.52rem;
    font-weight: 800;
    letter-spacing: 0.03em;
    padding: 1px 4px;
    border-radius: 4px;
    text-transform: uppercase;
  }

  .tag-ok { background: rgba(16, 185, 129, 0.35); color: #A7F3D0; }
  .tag-wait {
    background: rgba(56, 189, 248, 0.25);
    color: #BAE6FD;
    display: inline-flex;
    align-items: center;
    gap: 3px;
  }
  .tag-wait-dot {
    width: 4px;
    height: 4px;
    border-radius: 50%;
    background: #7DD3FC;
    animation: waitDotPulse 1.5s ease-in-out infinite;
  }
  .tag-early { background: rgba(234, 179, 8, 0.35); color: #FEF08A; }
  .tag-sanity { background: rgba(245, 158, 11, 0.34); color: #FDE68A; border: 1px solid rgba(251, 191, 36, 0.45); }
  .tag-late { background: rgba(249, 115, 22, 0.38); color: #FED7AA; }
  .tag-missing { background: rgba(239, 68, 68, 0.40); color: #FECACA; }
  .tag-offline { background: rgba(100, 116, 139, 0.35); color: #CBD5E1; }

  .box-name {
    font-size: 0.72rem;
    font-weight: 700;
    color: #FFFFFF;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    margin: 2px 0;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.35);
  }

  .box-bottom {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 4px;
  }

  .box-dots {
    display: flex;
    align-items: center;
    gap: 2px;
  }

  .mini-slot {
    width: 5px;
    height: 5px;
    border-radius: 2px;
  }

  .ms-on-time { background: #34D399; }
  .ms-pending { background: #38BDF8; animation: waitDotPulse 1.5s ease-in-out infinite; }
  .ms-early { background: #FACC15; }
  .ms-late { background: #FB923C; }
  .ms-missing { background: #F87171; }
  .ms-awaiting { background: rgba(255, 255, 255, 0.22); }
  .ms-not-scheduled { background: rgba(255, 255, 255, 0.08); }

  .box-count {
    font-family: "SF Mono", Monaco, monospace;
    font-size: 0.54rem;
    font-weight: 600;
    color: rgba(255, 255, 255, 0.75);
  }

  /* Footer Action Bar */
  .widget-footer {
    padding: 6px 10px;
    border-top: 1px solid rgba(255, 255, 255, 0.07);
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: rgba(0, 0, 0, 0.2);
  }

  .btn-dashboard {
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    background: linear-gradient(135deg, #0284C7, #0369A1);
    color: #FFFFFF;
    border: none;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 0.70rem;
    font-weight: 600;
    cursor: pointer;
    box-shadow: 0 3px 10px rgba(2, 132, 199, 0.3);
    transition: all 0.15s var(--spring-easing);
  }

  .btn-dashboard:hover {
    transform: translateY(-1px);
    box-shadow: 0 4px 14px rgba(2, 132, 199, 0.45);
  }

  .btn-refresh {
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.1);
    color: var(--text-primary);
    border-radius: 7px;
    width: 26px;
    height: 26px;
    margin-left: 6px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 0.74rem;
    cursor: pointer;
    transition: all 0.15s;
  }

  .btn-refresh:hover {
    background: rgba(255, 255, 255, 0.18);
  }

  .rotating {
    animation: spin 0.8s linear infinite;
  }

  @keyframes spin { 100% { transform: rotate(360deg); } }

  /* --------------------------------------------------------------------------
     DRILL-DOWN VIEW (Station Synop Feed)
     -------------------------------------------------------------------------- */
  .drilldown-view {
    display: none;
    flex-direction: column;
    height: 100%;
    background: transparent;
  }

  .drilldown-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 10px;
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid rgba(255, 255, 255, 0.07);
  }

  .btn-back {
    display: flex;
    align-items: center;
    gap: 3px;
    background: rgba(56, 189, 248, 0.12);
    border: 1px solid rgba(56, 189, 248, 0.25);
    color: var(--accent-sky);
    border-radius: 6px;
    padding: 3px 6px;
    font-size: 0.68rem;
    font-weight: 600;
    cursor: pointer;
  }

  .btn-back:hover {
    background: rgba(56, 189, 248, 0.22);
  }

  .drilldown-title {
    font-size: 0.78rem;
    font-weight: 700;
    color: #FFFFFF;
    display: flex;
    align-items: center;
    gap: 5px;
  }

  .drilldown-feed {
    flex: 1;
    overflow-y: auto;
    padding: 6px 8px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .drilldown-feed::-webkit-scrollbar { width: 4px; }
  .drilldown-feed::-webkit-scrollbar-thumb {
    background: rgba(255, 255, 255, 0.15);
    border-radius: 4px;
  }

  .feed-card {
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 10px;
    padding: 7px 8px;
    transition: all 0.15s;
  }

  .feed-card:hover {
    background: rgba(255, 255, 255, 0.07);
    border-color: rgba(255, 255, 255, 0.12);
  }

  .feed-card-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 3px;
  }

  .feed-obs-time {
    display: flex;
    align-items: center;
    gap: 5px;
    font-size: 0.70rem;
    font-weight: 600;
    color: #FFFFFF;
  }

  .feed-hour-chip {
    background: #10B981;
    color: #FFFFFF;
    font-family: monospace;
    font-size: 0.60rem;
    font-weight: 700;
    padding: 1px 4px;
    border-radius: 4px;
  }

  .feed-status-badge {
    font-size: 0.58rem;
    font-weight: 700;
    padding: 1px 5px;
    border-radius: 9999px;
  }

  .badge-on-time { background: rgba(16, 185, 129, 0.18); color: #34D399; border: 1px solid rgba(16, 185, 129, 0.35); }
  .badge-wait { background: rgba(56, 189, 248, 0.20); color: #7DD3FC; border: 1px solid rgba(56, 189, 248, 0.45); }
  .badge-early { background: rgba(234, 179, 8, 0.20); color: #FACC15; border: 1px solid rgba(234, 179, 8, 0.45); }
  .badge-sanity { background: rgba(245, 158, 11, 0.22); color: #FCD34D; border: 1px solid rgba(251, 191, 36, 0.50); }
  .badge-late { background: rgba(249, 115, 22, 0.20); color: #FB923C; border: 1px solid rgba(249, 115, 22, 0.45); }
  .badge-missing { background: rgba(239, 68, 68, 0.22); color: #F87171; border: 1px solid rgba(239, 68, 68, 0.45); }
  .badge-awaiting { background: rgba(100, 116, 139, 0.2); color: #94A3B8; border: 1px solid rgba(100, 116, 139, 0.25); }

  .drilldown-summary {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 5px 10px;
    background: rgba(0, 0, 0, 0.22);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    font-size: 0.58rem;
    color: var(--text-muted);
  }

  .dd-stat-chips {
    display: flex;
    align-items: center;
    gap: 5px;
  }

  .dd-chip {
    padding: 1px 5px;
    border-radius: 4px;
    font-weight: 700;
    font-size: 0.56rem;
  }

  .feed-card.card-ok { border-left: 3px solid #10B981; }
  .feed-card.card-wait { border-left: 3px solid #38BDF8; }
  .feed-card.card-wait .feed-hour-chip { background: #0284C7; }
  .feed-card.card-early { border-left: 3px solid #EAB308; }
  .feed-card.card-early .feed-hour-chip { background: #CA8A04; }
  .feed-card.card-sanity {
    background: rgba(245, 158, 11, 0.09);
    border: 1px solid rgba(245, 158, 11, 0.35);
    border-left: 3px solid #F59E0B;
  }
  .feed-card.card-sanity .feed-hour-chip { background: #D97706; }
  .feed-card.card-late { border-left: 3px solid #F97316; }
  .feed-card.card-late .feed-hour-chip { background: #EA580C; }
  .feed-card.card-missing { border-left: 3px solid #EF4444; }
  .feed-card.card-missing .feed-hour-chip { background: #DC2626; }
  .feed-card.card-awaiting { border-left: 3px solid #64748B; }
  .feed-card.card-awaiting .feed-hour-chip { background: #475569; }

  .feed-meta-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.60rem;
    color: var(--text-muted);
    margin-bottom: 4px;
  }

  .feed-raw-text {
    background: rgba(0, 0, 0, 0.4);
    border: 1px solid rgba(255, 255, 255, 0.05);
    border-radius: 5px;
    padding: 4px 6px;
    font-family: "SF Mono", Monaco, "Cascadia Code", monospace;
    font-size: 0.64rem;
    color: #E2E8F0;
    word-break: break-all;
    line-height: 1.3;
  }

  /* --------------------------------------------------------------------------
     SETTINGS OVERLAY VIEW
     -------------------------------------------------------------------------- */
  .settings-view {
    display: none;
    flex-direction: column;
    height: 100%;
    padding: 10px;
    overflow-y: auto;
    background: rgba(15, 23, 42, 0.95);
  }

  .settings-view::-webkit-scrollbar { width: 4px; }
  .settings-view::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.15); border-radius: 4px; }

  .settings-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 10px;
    padding-bottom: 6px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.1);
  }

  .settings-heading {
    font-size: 0.85rem;
    font-weight: 700;
    color: #FFFFFF;
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .btn-done {
    background: rgba(56, 189, 248, 0.2);
    border: 1px solid rgba(56, 189, 248, 0.35);
    color: var(--accent-sky);
    border-radius: 6px;
    padding: 3px 10px;
    font-size: 0.70rem;
    font-weight: 600;
    cursor: pointer;
  }

  .setting-group {
    background: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 10px;
    padding: 8px 10px;
    margin-bottom: 8px;
  }

  .setting-label-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.70rem;
    font-weight: 600;
    color: #FFFFFF;
    margin-bottom: 6px;
  }

  .setting-val-tag {
    color: var(--accent-sky);
    font-family: monospace;
    font-size: 0.68rem;
  }

  .opacity-slider {
    width: 100%;
    accent-color: #38BDF8;
    cursor: pointer;
  }

  .timing-buttons {
    display: flex;
    gap: 4px;
    justify-content: space-between;
  }

  .btn-timing {
    flex: 1;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.08);
    color: var(--text-secondary);
    border-radius: 6px;
    padding: 4px 0;
    font-size: 0.64rem;
    font-weight: 600;
    cursor: pointer;
    text-align: center;
  }

  .btn-timing:hover { background: rgba(255, 255, 255, 0.12); color: #FFFFFF; }
  .btn-timing.active {
    background: rgba(56, 189, 248, 0.25);
    border-color: rgba(56, 189, 248, 0.45);
    color: var(--accent-sky);
  }

  .sort-actions {
    display: flex;
    gap: 4px;
    margin-bottom: 6px;
  }

  .btn-sort {
    flex: 1;
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.08);
    color: var(--text-secondary);
    border-radius: 5px;
    padding: 3px 0;
    font-size: 0.60rem;
    font-weight: 600;
    cursor: pointer;
    text-align: center;
  }

  .btn-sort:hover { background: rgba(255, 255, 255, 0.12); color: #FFFFFF; }

  .reorder-list {
    max-height: 120px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 3px;
    padding-right: 2px;
  }

  .reorder-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: rgba(0, 0, 0, 0.25);
    border: 1px solid rgba(255, 255, 255, 0.04);
    border-radius: 5px;
    padding: 2px 6px;
    font-size: 0.65rem;
  }

  .reorder-btns {
    display: flex;
    gap: 3px;
  }

  .btn-shift {
    background: rgba(255, 255, 255, 0.08);
    border: none;
    color: #FFFFFF;
    border-radius: 3px;
    width: 16px;
    height: 16px;
    font-size: 0.55rem;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .btn-shift:hover { background: rgba(56, 189, 248, 0.3); }

  .btn-save-order {
    width: 100%;
    margin-top: 6px;
    background: linear-gradient(135deg, #10B981, #059669);
    color: #FFFFFF;
    border: none;
    border-radius: 6px;
    padding: 5px;
    font-size: 0.68rem;
    font-weight: 600;
    cursor: pointer;
  }

  /* Compact Floating Capsule Mini-Widget (Matches Desktop Speed Meter Pill Size) */
  .mini-status-bar {
    display: none;
    align-items: center;
    justify-content: space-between;
    width: 100%;
    height: 100%;
    padding: 0 6px 0 10px;
    border-radius: 9999px;
    cursor: grab;
    font-size: 0.78rem;
    font-weight: 700;
    gap: 5px;
    transition: background 0.2s ease, border-color 0.2s ease;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.14);
  }

  .mini-status-bar:active {
    cursor: grabbing;
  }

  .capsule-left {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
  }

  .capsule-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
  }

  .mini-ok .capsule-dot { background: #10B981; box-shadow: 0 0 6px #10B981; }
  .mini-wait .capsule-dot { background: #38BDF8; box-shadow: 0 0 6px #38BDF8; animation: waitDotPulse 1.5s ease-in-out infinite; }
  .mini-early .capsule-dot { background: #FACC15; box-shadow: 0 0 6px #FACC15; }
  .mini-sanity .capsule-dot { background: #F59E0B; box-shadow: 0 0 6px #F59E0B; }
  .mini-late .capsule-dot { background: #F97316; box-shadow: 0 0 6px #F97316; }
  .mini-missing .capsule-dot { background: #EF4444; box-shadow: 0 0 6px #EF4444; animation: livePulse 1.2s infinite; }
  .mini-offline .capsule-dot { background: #94A3B8; box-shadow: none; }

  .capsule-label {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    letter-spacing: -0.01em;
    line-height: 1.1;
  }

  .capsule-right {
    display: flex;
    align-items: center;
    gap: 4px;
    flex-shrink: 0;
  }

  .capsule-meta {
    display: none;
  }

  .btn-capsule-expand {
    width: 20px;
    height: 20px;
    border-radius: 50%;
    border: 1px solid rgba(255, 255, 255, 0.18);
    background: rgba(255, 255, 255, 0.12);
    color: #FFFFFF;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: transform 0.15s var(--spring-easing), background 0.15s ease;
  }

  .btn-capsule-expand:hover {
    background: rgba(255, 255, 255, 0.22);
    transform: scale(1.08);
  }

  .mini-status-bar.mini-ok {
    background: linear-gradient(135deg, #064E3B, #0F292E);
    border: 1.5px solid rgba(16, 185, 129, 0.65);
    color: #A7F3D0;
  }
  .mini-status-bar.mini-wait {
    background: linear-gradient(135deg, #0C4A6E, #0F172A);
    border: 1.5px solid rgba(56, 189, 248, 0.72);
    color: #BAE6FD;
    animation: waitBorderGlow 2.4s ease-in-out infinite;
  }
  .mini-status-bar.mini-early {
    background: linear-gradient(135deg, #422006, #1F1A0E);
    border: 1.5px solid rgba(234, 179, 8, 0.72);
    color: #FEF08A;
  }
  .mini-status-bar.mini-sanity {
    background: linear-gradient(135deg, #451A03, #1E293B);
    border: 1.5px solid rgba(245, 158, 11, 0.78);
    color: #FDE68A;
  }
  .mini-status-bar.mini-late {
    background: linear-gradient(135deg, #431407, #22140E);
    border: 1.5px solid rgba(249, 115, 22, 0.75);
    color: #FED7AA;
  }
  .mini-status-bar.mini-missing {
    background: linear-gradient(135deg, #450A0A, #251015);
    border: 1.5px solid rgba(239, 68, 68, 0.80);
    color: #FECACA;
  }
  .mini-status-bar.mini-offline {
    background: linear-gradient(135deg, #1E293B, #0F172A);
    border: 1.5px solid rgba(148, 163, 184, 0.50);
    color: #E2E8F0;
  }

  @media (prefers-reduced-motion: reduce) {
    .station-box.box-wait,
    .station-box.box-wait::after,
    .tag-wait-dot,
    .ms-pending,
    .dot-wait,
    .mini-status-bar.mini-wait,
    .mini-wait .capsule-dot {
      animation: none !important;
    }
  }

  /* Compact Capsule Mode Adjustments */
  body.compact-mode {
    background: transparent !important;
  }

  body.compact-mode .widget-header,
  body.compact-mode .clock-section,
  body.compact-mode #viewMatrix,
  body.compact-mode #viewDrilldown,
  body.compact-mode #viewSettings,
  body.compact-mode .alert-banner,
  body.compact-mode .offline-banner {
    display: none !important;
  }

  body.compact-mode .mini-status-bar {
    display: flex !important;
  }

  body.compact-mode .widget-card {
    height: 100%;
    border-radius: 9999px !important;
    border: none !important;
    background: transparent !important;
  }
</style>
</head>
<body>

<div class="widget-card" id="widgetCard">
  <!-- Draggable Header -->
  <div class="widget-header pywebview-drag-region" onmousedown="startWindowDrag(event)">
    <div class="title-area">
      <span class="title-icon">🌤️</span>
      <span class="title-text">IMD SYNOP</span>
      <span class="pulse-dot" id="livePulseDot" title="Live Observation Active"></span>
    </div>
    <div class="controls-area">
      <button class="btn-control alert-on" id="btnSound" title="Toggle Late Synop Audio Alert" onclick="toggleSound()">🔔</button>
      <button class="btn-control" id="btnSettings" title="Widget Settings (Opacity, Scan, Ordering)" onclick="openSettings()">⚙️</button>
      <button class="btn-control active" id="btnPin" title="Toggle Always on Top" onclick="togglePin()">📌</button>
      <button class="btn-control" id="btnCompact" title="Minimize to Status Mini-Widget" onclick="toggleCompact()">🗕</button>
      <button class="btn-control close" title="Close Widget" onclick="closeWidget()">✕</button>
    </div>
  </div>

  <!-- Clock & Scan Status Bar (also draggable) -->
  <div class="clock-section" style="cursor: grab;" onmousedown="startWindowDrag(event)">
    <span class="clock-utc" id="clockUtc">--:--:-- UTC</span>
    <div class="clock-right">
      <span class="clock-ist" id="clockIst">--:--:-- IST</span>
      <span class="scan-pill" title="Dynamic Polling Status">
        <span class="active-poll-spinner" id="activePollSpinner" title="Synop Expectation Period Active"></span>
        <span id="scanCountdown">Scan: 1m</span>
      </span>
    </div>
  </div>

  <!-- Capsule Mini-Widget (visible when minimized to compact capsule mode) -->
  <div class="mini-status-bar mini-ok" id="miniStatusBar" onmousedown="startWindowDrag(event)" ondblclick="toggleCompact()" title="Drag to move · Double-click or press ⤢ to expand">
    <div class="capsule-left">
      <span class="capsule-dot"></span>
      <span class="capsule-label" id="miniStatusText">All OK</span>
    </div>
    <div class="capsule-right">
      <span class="capsule-meta" id="capsuleMeta">--</span>
      <button class="btn-capsule-expand" onclick="event.stopPropagation(); toggleCompact();" title="Expand Full Grid">
        <svg width="9" height="9" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="10 2 14 2 14 6"></polyline>
          <polyline points="6 14 2 14 2 10"></polyline>
          <line x1="14" y1="2" x2="9" y2="7"></line>
          <line x1="2" y1="14" x2="7" y2="9"></line>
        </svg>
      </button>
    </div>
  </div>

  <!-- Offline Banner (shown when internet / AMSS is unreachable) -->
  <div class="offline-banner" id="offlineBanner" onclick="triggerRefresh()" title="Click to retry connection">
    <span id="offlineBannerText">📡 No Internet · Reconnecting...</span>
    <span style="color: var(--accent-sky); font-weight: 700;">Retry ↻</span>
  </div>

  <!-- Alert Banner (shown when a station sends late synop) -->
  <div class="alert-banner" id="alertBanner" onclick="onAlertBannerClick()">
    <span id="alertBannerText">⚠️ Late Synop Detected</span>
    <div style="display: flex; align-items: center; gap: 6px;">
      <button onclick="acknowledgeAlert(event)" style="background: rgba(255,255,255,0.2); border: 1px solid rgba(255,255,255,0.35); color: #fff; border-radius: 4px; padding: 1px 6px; font-size: 0.62rem; font-weight: 700; cursor: pointer;" title="Silence alert tone">OK</button>
      <span>Inspect ›</span>
    </div>
  </div>

  <!-- 1. ZERO-SCROLL BOX GRID VIEW -->
  <div class="view-panel" id="viewMatrix">
    <div class="matrix-header">
      <span class="legend-title">Stations (12)</span>
      <div class="legend-pills" id="legendCounts">
        <span class="legend-item"><span class="legend-dot dot-ok"></span>OK</span>
        <span class="legend-item"><span class="legend-dot dot-early"></span>Early</span>
        <span class="legend-item"><span class="legend-dot dot-late"></span>Late</span>
        <span class="legend-item"><span class="legend-dot dot-missing"></span>Miss</span>
      </div>
    </div>
    <div class="matrix-body" id="matrixRows">
      <div style="grid-column: 1 / -1; text-align: center; color: var(--text-muted); padding: 40px; font-size: 0.75rem;">
        Ingesting bulletins...
      </div>
    </div>
    <div class="widget-footer">
      <button class="btn-dashboard" onclick="openDashboard()">
        <span>📊</span>
        <span>Open Web Dashboard</span>
      </button>
      <button class="btn-refresh" id="btnRefresh" title="Refresh Now" onclick="triggerRefresh()">🔄</button>
    </div>
  </div>

  <!-- 2. STATION DRILL-DOWN VIEW (All Relevant Information + Reverse Chronological Feed) -->
  <div class="view-panel drilldown-view" id="viewDrilldown">
    <div class="drilldown-header">
      <button class="btn-back" onclick="closeDrilldown()">‹ All Stations</button>
      <div class="drilldown-title">
        <span id="ddStCode">42027</span>
        <span id="ddStName">Srinagar</span>
      </div>
      <span class="feed-status-badge badge-on-time" id="ddStBadge">ALL NORMAL</span>
    </div>
    <div class="drilldown-summary" id="ddSummaryBar"></div>
    <div class="drilldown-feed" id="drilldownFeed"></div>
    <div class="widget-footer">
      <button class="btn-dashboard" onclick="copyLatestSynop()">
        <span>📋</span>
        <span>Copy Latest AAXX</span>
      </button>
      <button class="btn-refresh" title="Refresh Station" onclick="triggerRefresh()">🔄</button>
    </div>
  </div>

  <!-- 3. SETTINGS OVERLAY VIEW (Opacity, Scan Interval, Re-ordering) -->
  <div class="view-panel settings-view" id="viewSettings">
    <div class="settings-top">
      <span class="settings-heading">⚙️ Widget Preferences</span>
      <button class="btn-done" onclick="closeSettings()">‹ Done</button>
    </div>

    <!-- Opacity Level Changer -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Glass Opacity</span>
        <span class="setting-val-tag" id="opacityVal">88%</span>
      </div>
      <input type="range" class="opacity-slider" id="opacitySlider" min="30" max="100" value="88" oninput="changeOpacity(this.value)">
    </div>

    <!-- Dynamic Polling & Window Controls -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Polling Mode & Timing</span>
        <span class="setting-val-tag" id="timingVal">Dynamic</span>
      </div>
      <div class="timing-buttons" style="margin-bottom: 6px;">
        <div class="btn-timing active" id="modeDynamicBtn" onclick="setPollingMode('dynamic')">⚡ Auto Dynamic</div>
        <div class="btn-timing" id="modeFixedBtn" onclick="setPollingMode('fixed')">⏱️ Fixed</div>
      </div>

      <div id="dynamicControls">
        <div class="setting-subgrid">
          <div class="setting-field">
            <label>Window Start (Before)</label>
            <select class="setting-select" id="cfgBeforeMins" onchange="applyPollingSettings()">
              <option value="0">0m (At Synop)</option>
              <option value="5">-5m before</option>
              <option value="10">-10m before</option>
              <option value="15" selected>-15m before</option>
              <option value="30">-30m before</option>
            </select>
          </div>
          <div class="setting-field">
            <label>Window End (After)</label>
            <select class="setting-select" id="cfgAfterMins" onchange="applyPollingSettings()">
              <option value="15">+15m after</option>
              <option value="20">+20m after</option>
              <option value="30" selected>+30m after</option>
              <option value="45">+45m after</option>
              <option value="60">+60m after</option>
            </select>
          </div>
          <div class="setting-field">
            <label>Active Window Poll</label>
            <select class="setting-select" id="cfgActiveSecs" onchange="applyPollingSettings()">
              <option value="30">Every 30s</option>
              <option value="60" selected>Every 60s</option>
              <option value="90">Every 90s</option>
              <option value="120">Every 2m</option>
            </select>
          </div>
          <div class="setting-field">
            <label>Idle / Post-Late Poll</label>
            <select class="setting-select" id="cfgIdleSecs" onchange="applyPollingSettings()">
              <option value="300">Every 5m</option>
              <option value="600">Every 10m</option>
              <option value="900" selected>Every 15m</option>
              <option value="1800">Every 30m</option>
              <option value="3600">Every 60m</option>
            </select>
          </div>
        </div>
        <label class="setting-check-row">
          <span>Early-exit when all stations report</span>
          <input type="checkbox" id="cfgEarlyExit" checked onchange="applyPollingSettings()">
        </label>
      </div>

      <div id="fixedControls" style="display: none;">
        <div class="timing-buttons">
          <div class="btn-timing" onclick="changeFixedTiming(30, '30s')">30s</div>
          <div class="btn-timing active" onclick="changeFixedTiming(60, '1m')">1m</div>
          <div class="btn-timing" onclick="changeFixedTiming(120, '2m')">2m</div>
          <div class="btn-timing" onclick="changeFixedTiming(300, '5m')">5m</div>
          <div class="btn-timing" onclick="changeFixedTiming(600, '10m')">10m</div>
        </div>
      </div>
    </div>

    <!-- Shared Timestamps Sync (Cloud Feed + Local Cache) -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Shared Timestamps Sync</span>
        <span class="setting-val-tag" id="syncCountTag">0 saved</span>
      </div>
      <label class="setting-check-row" style="margin-top: 2px;">
        <span>Sync past arrival timings automatically</span>
        <input type="checkbox" id="cfgSyncEnabled" checked onchange="toggleSyncEnabled(this.checked)">
      </label>
      <div style="font-size: 0.62rem; color: var(--text-muted); margin-top: 4px;">
        Fetches shared station arrival times from the cloud feed and records live arrivals locally.
      </div>
    </div>

    <!-- Sound Alert Settings -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Sound Notifications</span>
        <div style="display: flex; gap: 4px;">
          <button class="btn-back" style="font-size: 0.58rem; padding: 1px 6px;" onclick="testCalmSound()">🎵 Test Calm</button>
          <button class="btn-back" style="font-size: 0.58rem; padding: 1px 6px;" onclick="testAlertSound()">🔊 Test Late</button>
        </div>
      </div>
      <label class="setting-check-row" style="margin-top: 2px;">
        <span>Calm chime when any new SYNOP arrives</span>
        <input type="checkbox" id="cfgNotifyNewSynop" checked onchange="toggleNotifyNewSynop(this.checked)">
      </label>
      <div style="font-size: 0.62rem; color: var(--text-muted); margin-top: 4px;">
        Plays a gentle harmonic tone for new arrivals and a repeating chime when a station is late/missing.
      </div>
    </div>

    <!-- Windows Boot Startup Setting -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Start at Windows Boot</span>
        <span class="setting-val-tag" id="startupStatusTag">Disabled</span>
      </div>
      <label class="setting-check-row" style="margin-top: 2px;">
        <span>Launch widget automatically on login</span>
        <input type="checkbox" id="cfgStartAtBoot" onchange="toggleStartAtBoot(this.checked)">
      </label>
    </div>

    <!-- Station Re-structuring -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Re-structure Station Order</span>
      </div>
      <div class="sort-actions">
        <div class="btn-sort" onclick="sortStations('attention')">⚠️ Attention First</div>
        <div class="btn-sort" onclick="sortStations('id')">🔢 By ID</div>
        <div class="btn-sort" onclick="sortStations('name')">🔤 By Name</div>
      </div>
      <div class="reorder-list" id="reorderList"></div>
      <button class="btn-save-order" onclick="saveStationOrder()">💾 Save & Persist Station Order</button>
    </div>
  </div>

</div>

<script>
  let isPinned = true;
  let isCompact = false;
  let isSoundEnabled = true;
  let currentScanSecs = 900;
  let scanRemainingSecs = 900;
  let hasHydratedTimer = false;
  let isIdleMode = false;
  let isExpectationWindow = false;
  let nextWindowStartMs = 0;
  let isOfflineMode = false;
  let scanTimerInterval = null;
  let lastData = null;
  let activeDrilldownId = null;
  let stationsOrder = [];

  function renderCountdownText() {
    const mins = Math.floor(Math.max(0, scanRemainingSecs) / 60);
    const secs = Math.max(0, scanRemainingSecs) % 60;
    const timeStr = mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
    const el = document.getElementById('scanCountdown');
    if (el) {
      if (isOfflineMode) el.innerText = `Retry ${timeStr}`;
      else el.innerText = isIdleMode ? `Idle ${timeStr}` : `Scan in ${timeStr}`;
    }
    const capMeta = document.getElementById('capsuleMeta');
    if (capMeta) {
      const shortTime = mins > 0 ? `${mins}m` : `${secs}s`;
      capMeta.innerText = isOfflineMode ? `↻${shortTime}` : shortTime;
    }
  }

  // --------------------------------------------------------------------------
  // Realtime Clocks & Scan Countdown
  // --------------------------------------------------------------------------
  function updateClocks() {
    const now = new Date();
    const utcHours = String(now.getUTCHours()).padStart(2, '0');
    const utcMins = String(now.getUTCMinutes()).padStart(2, '0');
    const utcSecs = String(now.getUTCSeconds()).padStart(2, '0');
    document.getElementById('clockUtc').innerText = `${utcHours}:${utcMins}:${utcSecs} UTC`;

    const istTime = new Date(now.getTime() + (5.5 * 60 * 60 * 1000));
    const istHours = String(istTime.getUTCHours()).padStart(2, '0');
    const istMins = String(istTime.getUTCMinutes()).padStart(2, '0');
    const istSecs = String(istTime.getUTCSeconds()).padStart(2, '0');
    document.getElementById('clockIst').innerText = `${istHours}:${istMins}:${istSecs} IST`;

    // Scan countdown (also wake up immediately if wall clock reaches next active window)
    if (hasHydratedTimer) {
      if (currentPollingMode === 'dynamic' && !isExpectationWindow && nextWindowStartMs > 0 && Date.now() >= nextWindowStartMs) {
        nextWindowStartMs = 0;
        scanRemainingSecs = currentScanSecs;
        loadData();
      } else {
        scanRemainingSecs--;
        if (scanRemainingSecs <= 0) {
          scanRemainingSecs = currentScanSecs;
          loadData();
        }
      }
      renderCountdownText();
    }
  }
  setInterval(updateClocks, 1000);
  updateClocks();

  // --------------------------------------------------------------------------
  // Web Audio Synthesizer (Calm Arrival Tone + Late Alert Chime)
  // --------------------------------------------------------------------------
  let alertLoopInterval = null;
  let currentAlertSig = null;
  let acknowledgedAlertSig = null;
  let isNotifyNewEnabled = true;
  let hasBaselineSync = false;
  const knownReceivedSlots = new Set();
  let sharedAudioCtx = null;

  function getAudioCtx() {
    if (!sharedAudioCtx) {
      sharedAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
    }
    if (sharedAudioCtx.state === 'suspended') {
      sharedAudioCtx.resume().catch(() => {});
    }
    return sharedAudioCtx;
  }

  function playCalmArrivalSound(force) {
    if (!force && (!isSoundEnabled || !isNotifyNewEnabled)) return;
    try {
      const ctx = getAudioCtx();
      const now = ctx.currentTime;
      // Soft soothing harmonic arpeggio (C5 -> G5 soft sine bloom)
      const notes = [
        { freq: 523.25, start: 0.0, dur: 0.42, peak: 0.075 },
        { freq: 783.99, start: 0.11, dur: 0.55, peak: 0.065 },
      ];
      notes.forEach(n => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(n.freq, now + n.start);
        gain.gain.setValueAtTime(0.0001, now + n.start);
        gain.gain.linearRampToValueAtTime(n.peak, now + n.start + 0.035);
        gain.gain.exponentialRampToValueAtTime(0.0005, now + n.start + n.dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + n.start);
        osc.stop(now + n.start + n.dur + 0.02);
      });
    } catch(e) {
      console.warn('Calm audio synthesis unavailable:', e);
    }
  }

  function playAlertSound() {
    if (!isSoundEnabled) return;
    try {
      const audioCtx = getAudioCtx();
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(587.33, audioCtx.currentTime); // D5
      osc.frequency.exponentialRampToValueAtTime(880, audioCtx.currentTime + 0.15); // A5
      gain.gain.setValueAtTime(0.22, audioCtx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.45);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start();
      osc.stop(audioCtx.currentTime + 0.45);
    } catch(e) {
      console.warn('Audio synthesis unavailable:', e);
    }
  }

  function startContinuousAlert() {
    if (!isSoundEnabled) return;
    if (alertLoopInterval) return; // already ringing
    playAlertSound();
    alertLoopInterval = setInterval(() => {
      if (!isSoundEnabled || currentAlertSig === acknowledgedAlertSig) {
        stopContinuousAlert();
        return;
      }
      playAlertSound();
    }, 2500);
  }

  function stopContinuousAlert() {
    if (alertLoopInterval) {
      clearInterval(alertLoopInterval);
      alertLoopInterval = null;
    }
  }

  function acknowledgeAlert(e) {
    if (e) e.stopPropagation();
    acknowledgedAlertSig = currentAlertSig;
    stopContinuousAlert();
  }

  function testAlertSound() {
    playAlertSound();
  }

  function testCalmSound() {
    playCalmArrivalSound(true);
  }

  async function toggleNotifyNewSynop(enabled) {
    isNotifyNewEnabled = Boolean(enabled);
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_notify_new_synop) {
      await window.pywebview.api.set_notify_new_synop(isNotifyNewEnabled);
    }
  }

  function applySoundUI(enabled) {
    isSoundEnabled = Boolean(enabled);
    const btn = document.getElementById('btnSound');
    if (!btn) return;
    if (isSoundEnabled) {
      btn.innerText = '🔔';
      btn.classList.add('alert-on');
      btn.title = 'Late Synop Audio Alert: ON';
      if (currentAlertSig && currentAlertSig !== acknowledgedAlertSig) {
        startContinuousAlert();
      }
    } else {
      btn.innerText = '🔕';
      btn.classList.remove('alert-on');
      btn.title = 'Late Synop Audio Alert: MUTED';
      stopContinuousAlert();
    }
  }

  function toggleSound() {
    applySoundUI(!isSoundEnabled);
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_sound_enabled) {
      window.pywebview.api.set_sound_enabled(isSoundEnabled);
    }
  }

  // --------------------------------------------------------------------------
  // Native Free Window Dragging & Opacity Level Changer
  // --------------------------------------------------------------------------
  function startWindowDrag(e) {
    if (e.button !== 0) return;
    if (e.target && e.target.closest('button, input, select, a, .scan-pill')) return;
    if (window.pywebview && window.pywebview.api && window.pywebview.api.start_drag) {
      window.pywebview.api.start_drag();
    }
  }

  function changeOpacity(val, skipPersist) {
    const num = parseInt(val, 10) || 88;
    const alpha = (num / 100).toFixed(2);
    document.documentElement.style.setProperty('--bg-glass-alpha', alpha);
    document.getElementById('opacityVal').innerText = `${num}%`;
    document.getElementById('opacitySlider').value = String(num);
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_opacity) {
      window.pywebview.api.set_opacity(num, !skipPersist);
    }
  }

  // --------------------------------------------------------------------------
  // Dynamic Polling & Shared Timestamp Sync Controls
  // --------------------------------------------------------------------------
  let currentPollingMode = 'dynamic';

  function hydratePollingAndSyncUI(data) {
    const ps = data.polling_settings || {};
    currentPollingMode = ps.mode || 'dynamic';
    document.getElementById('modeDynamicBtn').classList.toggle('active', currentPollingMode === 'dynamic');
    document.getElementById('modeFixedBtn').classList.toggle('active', currentPollingMode === 'fixed');
    document.getElementById('dynamicControls').style.display = currentPollingMode === 'dynamic' ? 'block' : 'none';
    document.getElementById('fixedControls').style.display = currentPollingMode === 'fixed' ? 'block' : 'none';

    if (ps.window_before_mins !== undefined) document.getElementById('cfgBeforeMins').value = String(ps.window_before_mins);
    if (ps.window_after_mins !== undefined) document.getElementById('cfgAfterMins').value = String(ps.window_after_mins);
    if (ps.active_interval_secs !== undefined) document.getElementById('cfgActiveSecs').value = String(ps.active_interval_secs);
    if (ps.idle_interval_secs !== undefined) document.getElementById('cfgIdleSecs').value = String(ps.idle_interval_secs);
    if (ps.early_exit_on_complete !== undefined) document.getElementById('cfgEarlyExit').checked = Boolean(ps.early_exit_on_complete);

    const fixedSecs = ps.fixed_interval_secs || 60;
    const fixedLbl = fixedSecs < 60 ? `${fixedSecs}s` : `${Math.floor(fixedSecs/60)}m`;
    document.querySelectorAll('#fixedControls .btn-timing').forEach(b => {
      b.classList.toggle('active', b.innerText === fixedLbl);
    });

    const ws = data.window_status || {};
    const targetSecs = ws.target_poll_seconds || 60;
    isOfflineMode = Boolean(data.is_offline);
    isExpectationWindow = Boolean(ws.is_expectation_window);
    isIdleMode = (!isOfflineMode && currentPollingMode === 'dynamic' && !isExpectationWindow);
    nextWindowStartMs = (ws.next_window_start_epoch || 0) * 1000;
    currentScanSecs = targetSecs;
    scanRemainingSecs = targetSecs;
    hasHydratedTimer = true;
    renderCountdownText();

    const timingTag = document.getElementById('timingVal');
    if (timingTag) {
      timingTag.innerText = ws.status_text || (currentPollingMode === 'dynamic' ? 'Dynamic' : fixedLbl);
    }

    // Top-right spinner during expectation period
    const spinner = document.getElementById('activePollSpinner');
    if (spinner) {
      spinner.classList.toggle('active', Boolean(ws.is_expectation_window));
      spinner.title = ws.status_text || 'Dynamic Polling Status';
    }

    // Hydrate Sync Info
    const si = data.sync_info || {};
    if (document.getElementById('cfgSyncEnabled')) {
      document.getElementById('cfgSyncEnabled').checked = Boolean(si.enabled !== false);
      document.getElementById('syncCountTag').innerText = `${si.recorded_count || 0} saved`;
    }

    // Hydrate Startup Setting
    if (data.startup_enabled !== undefined && document.getElementById('cfgStartAtBoot')) {
      const enabled = Boolean(data.startup_enabled);
      document.getElementById('cfgStartAtBoot').checked = enabled;
      const tag = document.getElementById('startupStatusTag');
      if (tag) tag.innerText = enabled ? 'Enabled' : 'Disabled';
    }

    // Hydrate Persistent UI Settings (Opacity, Sound, Pin, Compact)
    const ui = data.ui_settings || {};
    if (ui.opacity !== undefined) {
      changeOpacity(ui.opacity, true);
    }
    if (ui.sound_enabled !== undefined) {
      applySoundUI(Boolean(ui.sound_enabled));
    }
    if (ui.notify_new_synop !== undefined) {
      isNotifyNewEnabled = Boolean(ui.notify_new_synop);
      const notifyEl = document.getElementById('cfgNotifyNewSynop');
      if (notifyEl) notifyEl.checked = isNotifyNewEnabled;
    }
    if (ui.is_pinned !== undefined) {
      isPinned = Boolean(ui.is_pinned);
      const pinBtn = document.getElementById('btnPin');
      if (pinBtn) {
        pinBtn.classList.toggle('active', isPinned);
        pinBtn.innerText = isPinned ? '📌' : '📍';
      }
    }
    if (ui.is_compact !== undefined) {
      isCompact = Boolean(ui.is_compact);
      document.body.classList.toggle('compact-mode', isCompact);
      const cmpBtn = document.getElementById('btnCompact');
      if (cmpBtn) cmpBtn.innerText = isCompact ? '🗖' : '🗕';
    }
  }

  async function toggleStartAtBoot(enabled) {
    const tag = document.getElementById('startupStatusTag');
    if (window.pywebview && window.pywebview.api) {
      try {
        const res = JSON.parse(await window.pywebview.api.set_startup_enabled(Boolean(enabled)));
        const actual = Boolean(res.enabled);
        document.getElementById('cfgStartAtBoot').checked = actual;
        if (tag) tag.innerText = actual ? 'Enabled' : 'Disabled';
        if (!res.success) {
          alert('Could not update Windows Startup registry setting.');
        }
      } catch (e) {
        console.error('Startup toggle error:', e);
      }
    }
  }

  function setPollingMode(mode) {
    currentPollingMode = mode;
    document.getElementById('modeDynamicBtn').classList.toggle('active', mode === 'dynamic');
    document.getElementById('modeFixedBtn').classList.toggle('active', mode === 'fixed');
    document.getElementById('dynamicControls').style.display = mode === 'dynamic' ? 'block' : 'none';
    document.getElementById('fixedControls').style.display = mode === 'fixed' ? 'block' : 'none';
    applyPollingSettings();
  }

  async function applyPollingSettings() {
    const payload = {
      mode: currentPollingMode,
      window_before_mins: parseInt(document.getElementById('cfgBeforeMins').value, 10),
      window_after_mins: parseInt(document.getElementById('cfgAfterMins').value, 10),
      active_interval_secs: parseInt(document.getElementById('cfgActiveSecs').value, 10),
      idle_interval_secs: parseInt(document.getElementById('cfgIdleSecs').value, 10),
      early_exit_on_complete: document.getElementById('cfgEarlyExit').checked,
    };
    if (window.pywebview && window.pywebview.api) {
      await window.pywebview.api.save_polling_settings(JSON.stringify(payload));
      triggerRefresh();
    }
  }

  async function changeFixedTiming(secs, label) {
    document.querySelectorAll('#fixedControls .btn-timing').forEach(b => {
      b.classList.toggle('active', b.innerText === label);
    });
    currentScanSecs = secs;
    scanRemainingSecs = secs;
    if (window.pywebview && window.pywebview.api) {
      await window.pywebview.api.save_polling_settings(JSON.stringify({ mode: 'fixed', fixed_interval_secs: secs }));
      triggerRefresh();
    }
  }

  async function toggleSyncEnabled(enabled) {
    if (window.pywebview && window.pywebview.api) {
      await window.pywebview.api.save_sync_config(JSON.stringify({ enabled: Boolean(enabled) }));
      triggerRefresh();
    }
  }

  // --------------------------------------------------------------------------
  // Matrix Render & Late Alerts
  // --------------------------------------------------------------------------
  function renderData(data) {
    if (!data || !data.success) return;
    lastData = data;
    stationsOrder = (data.stations || []).map(s => s.id);
    hydratePollingAndSyncUI(data);

    const isOffline = Boolean(data.is_offline);
    const pulseDot = document.getElementById('livePulseDot');
    if (pulseDot) {
      pulseDot.classList.toggle('offline', isOffline);
      pulseDot.title = isOffline ? 'Offline - No Internet Connection' : 'Live Observation Active';
    }

    const offlineBanner = document.getElementById('offlineBanner');
    const offlineBannerText = document.getElementById('offlineBannerText');
    if (offlineBanner) {
      offlineBanner.classList.toggle('show', isOffline);
      if (isOffline && offlineBannerText) {
        offlineBannerText.innerText = data.source === 'Offline (Last Cached)'
          ? '📡 No Internet · Showing Last Cached Data'
          : '📡 No Internet · Waiting to Connect';
      }
    }

    // Check Late Alerts (suppressed while offline so disconnected net never triggers fake late alerts)
    const alerts = isOffline ? [] : (data.late_alerts || []);
    const banner = document.getElementById('alertBanner');
    const bannerText = document.getElementById('alertBannerText');
    let urgentRinging = false;

    if (alerts.length > 0) {
      const topAlert = alerts[0];
      currentAlertSig = alerts.map(a => `${a.station_id}:${a.hour}:${a.status}`).join('|');
      bannerText.innerText = `⚠️ ${topAlert.station_name} sent Late Synop (${topAlert.hour.slice(0,2)}Z)`;
      banner.classList.add('show');
      if (currentAlertSig !== acknowledgedAlertSig) {
        urgentRinging = true;
        startContinuousAlert();
      }
    } else {
      currentAlertSig = null;
      acknowledgedAlertSig = null;
      stopContinuousAlert();
      banner.classList.remove('show');
    }

    // Detect newly received SYNOPs and play calm arrival tone (only when online)
    if (!isOffline) {
      let newlyReceivedCount = 0;
      const currentReceivedKeys = new Set();
      (data.stations || []).forEach(st => {
        (st.slots || []).forEach(slot => {
          if (slot.received) {
            const slotKey = `${st.id}_${slot.hour}`;
            currentReceivedKeys.add(slotKey);
            if (hasBaselineSync && !knownReceivedSlots.has(slotKey)) {
              newlyReceivedCount++;
            }
            knownReceivedSlots.add(slotKey);
          }
        });
      });
      for (const oldKey of knownReceivedSlots) {
        if (!currentReceivedKeys.has(oldKey)) {
          knownReceivedSlots.delete(oldKey);
        }
      }
      if (!hasBaselineSync) {
        hasBaselineSync = true;
      } else if (newlyReceivedCount > 0 && !urgentRinging) {
        playCalmArrivalSound(false);
      }
    }

    // Render Station Boxes (3x4 Grid)
    const rowsEl = document.getElementById('matrixRows');
    if (!data.stations || data.stations.length === 0) {
      rowsEl.innerHTML = '<div style="grid-column: 1 / -1; text-align: center; color: var(--text-muted); padding: 30px;">No station data available.</div>';
      return;
    }

    let okStations = 0, earlyStations = 0, pendingStations = 0, lateStations = 0, missingStations = 0, sanityStations = 0;
    let boxesHtml = '';

    const escHtml = (v) => String(v || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

    data.stations.forEach(st => {
      const slots = st.slots || [];
      const sanityFlags = (!st.offline && !isOffline) ? (st.sanity_flags || []) : [];
      const hasSanityFlag = sanityFlags.length > 0;
      let onTimeCount = 0, earlyCount = 0, pendingCount = 0, lateCount = 0, missingCount = 0, expectedCount = 0;
      let dotsHtml = '';

      slots.forEach(slot => {
        let dotCls = 'ms-awaiting';
        if (slot.status === 'ON_TIME') { onTimeCount++; expectedCount++; dotCls = 'ms-on-time'; }
        else if (slot.status === 'EARLY') { earlyCount++; expectedCount++; dotCls = 'ms-early'; }
        else if (slot.status === 'PENDING_GRACE') { pendingCount++; expectedCount++; dotCls = isOffline ? 'ms-awaiting' : 'ms-pending'; }
        else if (slot.status === 'LATE' || slot.status === 'VERY_LATE' || slot.status === 'LATE_OVERDUE') { lateCount++; expectedCount++; dotCls = 'ms-late'; }
        else if (slot.status === 'MISSING') { missingCount++; expectedCount++; dotCls = 'ms-missing'; }
        else if (slot.status === 'NOT_SCHEDULED') { dotCls = 'ms-not-scheduled'; }

        dotsHtml += `<span class="mini-slot ${dotCls}" title="${slot.hour.slice(0,2)}Z: ${escHtml(slot.badge_text)}"></span>`;
      });

      let boxCls = 'box-ok';
      let tagCls = 'tag-ok';
      let tagText = 'OK';
      if (hasSanityFlag) sanityStations++;

      if (st.offline) {
        boxCls = 'box-offline';
        tagCls = 'tag-offline';
        tagText = 'OFFLINE';
      } else if (missingCount > 0) {
        boxCls = 'box-missing';
        tagCls = 'tag-missing';
        tagText = `${missingCount} MISS`;
        missingStations++;
      } else if (lateCount > 0) {
        boxCls = 'box-late';
        tagCls = 'tag-late';
        tagText = `${lateCount} LATE`;
        lateStations++;
      } else if (pendingCount > 0 && !isOffline) {
        boxCls = 'box-wait';
        tagCls = 'tag-wait';
        tagText = '<span class="tag-wait-dot"></span>WAIT';
        pendingStations++;
      } else if (hasSanityFlag) {
        boxCls = 'box-sanity';
        tagCls = 'tag-sanity';
        tagText = sanityFlags.length > 1 ? `⚠ ${sanityFlags.length} TYPO` : '⚠ TYPO';
      } else if (earlyCount > 0) {
        boxCls = 'box-early';
        tagCls = 'tag-early';
        tagText = `${earlyCount} EARLY`;
        earlyStations++;
      } else {
        okStations++;
      }

      const receivedTotal = onTimeCount + earlyCount + lateCount;
      const countText = st.offline ? '--' : (expectedCount > 0 ? `${receivedTotal}/${expectedCount}` : '0/0');
      const sanityMsg = hasSanityFlag ? sanityFlags.map(f => f.message).join(' | ') : '';
      const boxTitle = hasSanityFlag
        ? `${st.name} (${st.id}) - ⚠ ${sanityMsg}`
        : `${st.name} (${st.id}) - Click for details`;
      const showMiniSanityPill = hasSanityFlag && boxCls !== 'box-sanity';
      const sanityPillHtml = showMiniSanityPill
        ? `<span class="box-sanity-pill" title="${escHtml(sanityMsg)}">⚠</span>`
        : '';

      boxesHtml += `
        <div class="station-box ${boxCls}" onclick="openDrilldown('${st.id}')" title="${escHtml(boxTitle)}">
          <div class="box-top">
            <span class="box-id-wrap">
              <span class="box-id">${st.id}</span>
              ${sanityPillHtml}
            </span>
            <span class="box-status-tag ${tagCls}">${tagText}</span>
          </div>
          <div class="box-name">${escHtml(st.name)}</div>
          <div class="box-bottom">
            <div class="box-dots">${dotsHtml}</div>
            <span class="box-count">${countText}</span>
          </div>
        </div>
      `;
    });

    rowsEl.innerHTML = boxesHtml;

    const legendEl = document.getElementById('legendCounts');
    if (legendEl) {
      if (isOffline && data.stations.every(s => s.offline)) {
        legendEl.innerHTML = `<span class="legend-item" style="color:#94A3B8;">📡 Offline · Waiting for Network</span>`;
      } else {
        const secondSlot = pendingStations > 0
          ? `<span class="legend-item"><span class="legend-dot dot-wait"></span>${pendingStations} Wait</span>`
          : (sanityStations > 0
            ? `<span class="legend-item"><span class="legend-dot dot-sanity"></span>${sanityStations} Typo</span>`
            : `<span class="legend-item"><span class="legend-dot dot-early"></span>${earlyStations} Early</span>`);
        legendEl.innerHTML = `
          <span class="legend-item"><span class="legend-dot dot-ok"></span>${okStations} OK</span>
          ${secondSlot}
          ${pendingStations > 0 && sanityStations > 0 ? `<span class="legend-item"><span class="legend-dot dot-sanity"></span>${sanityStations} Typo</span>` : ''}
          ${pendingStations > 0 && earlyStations > 0 && sanityStations === 0 ? `<span class="legend-item"><span class="legend-dot dot-early"></span>${earlyStations} Early</span>` : ''}
          <span class="legend-item"><span class="legend-dot dot-late"></span>${lateStations} Late</span>
          <span class="legend-item"><span class="legend-dot dot-missing"></span>${missingStations} Miss</span>
        `;
      }
    }

    // Update Mini-Widget Capsule Bar (shown when minimized)
    const miniBar = document.getElementById('miniStatusBar');
    const miniText = document.getElementById('miniStatusText');
    if (miniBar && miniText) {
      miniBar.classList.remove('mini-ok', 'mini-wait', 'mini-sanity', 'mini-early', 'mini-late', 'mini-missing', 'mini-offline');
      if (isOffline) {
        miniBar.classList.add('mini-offline');
        miniText.innerText = 'Offline';
      } else if (missingStations > 0) {
        miniBar.classList.add('mini-missing');
        miniText.innerText = `${missingStations} Miss`;
      } else if (lateStations > 0) {
        miniBar.classList.add('mini-late');
        miniText.innerText = `${lateStations} Late`;
      } else if (pendingStations > 0) {
        miniBar.classList.add('mini-wait');
        miniText.innerText = `${pendingStations} Wait`;
      } else if (sanityStations > 0) {
        miniBar.classList.add('mini-sanity');
        miniText.innerText = `${sanityStations} Typo`;
      } else if (earlyStations > 0) {
        miniBar.classList.add('mini-early');
        miniText.innerText = `${earlyStations} Early`;
      } else {
        miniBar.classList.add('mini-ok');
        miniText.innerText = 'All OK';
      }
    }

    // Refresh drilldown if active
    if (activeDrilldownId) {
      renderDrilldown(activeDrilldownId);
    }
  }

  // --------------------------------------------------------------------------
  // Station Drill-Down (Reverse Chronological Synop History)
  // --------------------------------------------------------------------------
  function openDrilldown(stationId) {
    activeDrilldownId = stationId;
    renderDrilldown(stationId);
    document.getElementById('viewMatrix').style.display = 'none';
    document.getElementById('viewSettings').style.display = 'none';
    document.getElementById('viewDrilldown').style.display = 'flex';
    const feedEl = document.getElementById('drilldownFeed');
    if (feedEl) feedEl.scrollTop = 0;
  }

  function closeDrilldown() {
    activeDrilldownId = null;
    document.getElementById('viewDrilldown').style.display = 'none';
    document.getElementById('viewSettings').style.display = 'none';
    document.getElementById('viewMatrix').style.display = 'flex';
  }

  function onAlertBannerClick() {
    acknowledgeAlert();
    if (lastData && lastData.late_alerts && lastData.late_alerts.length > 0) {
      openDrilldown(lastData.late_alerts[0].station_id);
    }
  }

  function renderDrilldown(stationId) {
    if (!lastData || !lastData.stations) return;
    const st = lastData.stations.find(s => String(s.id) === String(stationId));
    if (!st) return;

    const slots = st.slots || [];
    const sanityFlags = st.sanity_flags || [];
    const escHtml = (v) => String(v || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    let onTimeCount = 0, earlyCount = 0, pendingCount = 0, lateCount = 0, missingCount = 0;
    slots.forEach(slot => {
      if (slot.status === 'ON_TIME') onTimeCount++;
      else if (slot.status === 'EARLY') earlyCount++;
      else if (slot.status === 'PENDING_GRACE') pendingCount++;
      else if (slot.status === 'LATE' || slot.status === 'VERY_LATE' || slot.status === 'LATE_OVERDUE') lateCount++;
      else if (slot.status === 'MISSING') missingCount++;
    });

    document.getElementById('ddStCode').innerText = st.id;
    document.getElementById('ddStName').innerText = st.name;

    const badgeEl = document.getElementById('ddStBadge');
    if (missingCount > 0) {
      badgeEl.innerText = `${missingCount} MISSING`;
      badgeEl.className = 'feed-status-badge badge-missing';
    } else if (lateCount > 0) {
      badgeEl.innerText = `${lateCount} LATE`;
      badgeEl.className = 'feed-status-badge badge-late';
    } else if (pendingCount > 0 && !isOfflineMode) {
      badgeEl.innerText = `${pendingCount} WAITING`;
      badgeEl.className = 'feed-status-badge badge-wait';
    } else if (sanityFlags.length > 0 && !isOfflineMode) {
      badgeEl.innerText = `⚠ ${sanityFlags.length} TYPO`;
      badgeEl.className = 'feed-status-badge badge-sanity';
    } else if (earlyCount > 0) {
      badgeEl.innerText = `${earlyCount} EARLY`;
      badgeEl.className = 'feed-status-badge badge-early';
    } else {
      badgeEl.innerText = 'ALL NORMAL';
      badgeEl.className = 'feed-status-badge badge-on-time';
    }

    const summaryEl = document.getElementById('ddSummaryBar');
    if (summaryEl) {
      summaryEl.innerHTML = `
        <div class="dd-stat-chips">
          <span class="dd-chip badge-on-time">${onTimeCount} OK</span>
          ${pendingCount > 0 ? `<span class="dd-chip badge-wait">${pendingCount} Wait</span>` : ''}
          ${sanityFlags.length > 0 ? `<span class="dd-chip badge-sanity">⚠ ${sanityFlags.length} Typo</span>` : ''}
          <span class="dd-chip badge-early">${earlyCount} Early</span>
          <span class="dd-chip badge-late">${lateCount} Late</span>
          <span class="dd-chip badge-missing">${missingCount} Miss</span>
        </div>
        <span>${lastData.source || 'Live'}</span>
      `;
    }

    const feedEl = document.getElementById('drilldownFeed');
    let feedHtml = '';

    sanityFlags.forEach(flag => {
      const bltTag = [flag.bulletin_id, flag.seq_num ? `Seq ${flag.seq_num}` : ''].filter(Boolean).join(' · ') || 'AMSS GTS';
      feedHtml += `
        <div class="feed-card card-sanity">
          <div class="feed-card-top">
            <div class="feed-obs-time">
              <span class="feed-hour-chip">⚠ ${escHtml(flag.label || 'SYN')}</span>
              <span>Sanity Mistake (${escHtml(flag.header_timestamp || '')})</span>
            </div>
            <span class="feed-status-badge badge-sanity">EXCLUDED FROM SLA</span>
          </div>
          <div class="feed-meta-row" style="gap: 8px; align-items: flex-start;">
            <span style="color:#FDE68A; font-weight:600;">${escHtml(flag.message)}</span>
            <span style="color: var(--accent-sky); font-weight: 600; white-space: nowrap; flex-shrink: 0;">${escHtml(bltTag)}</span>
          </div>
          <div class="feed-raw-text">${escHtml(flag.raw_text)}</div>
        </div>
      `;
    });

    // Reverse chronological order: 21Z -> 18Z -> 15Z -> 12Z -> 09Z -> 06Z -> 03Z -> 00Z
    const reversedSlots = [...slots].reverse();

    reversedSlots.forEach(slot => {
      let badgeClass = 'badge-awaiting';
      let cardClass = 'card-awaiting';
      if (slot.status === 'ON_TIME') { badgeClass = 'badge-on-time'; cardClass = 'card-ok'; }
      else if (slot.status === 'EARLY') { badgeClass = 'badge-early'; cardClass = 'card-early'; }
      else if (slot.status === 'PENDING_GRACE') { badgeClass = isOfflineMode ? 'badge-awaiting' : 'badge-wait'; cardClass = isOfflineMode ? 'card-awaiting' : 'card-wait'; }
      else if (slot.status === 'LATE' || slot.status === 'VERY_LATE' || slot.status === 'LATE_OVERDUE') { badgeClass = 'badge-late'; cardClass = 'card-late'; }
      else if (slot.status === 'MISSING') { badgeClass = 'badge-missing'; cardClass = 'card-missing'; }

      const transLabel = slot.duplicate_badge || (slot.transmission_count > 1 ? `Collective Echo (${slot.transmission_count})` : 'Single Transmission');
      const rawSynop = slot.raw_synop || (slot.received ? 'SYNOP received but text unavailable.' : 'Pending observation window.');
      let timingInfo = 'Awaiting schedule';
      if (slot.received) {
        if (slot.first_seen_time) {
          const fsDelta = (slot.first_seen_delta !== null && slot.first_seen_delta !== undefined)
            ? ` (${slot.first_seen_delta >= 0 ? '+' : ''}${slot.first_seen_delta}m)`
            : '';
          timingInfo = `Seen ${slot.first_seen_time}${fsDelta}`;
        } else {
          const deltaStr = (slot.delta_minutes !== null && slot.delta_minutes !== undefined)
            ? ` (${slot.delta_minutes >= 0 ? '+' : ''}${slot.delta_minutes}m)`
            : '';
          timingInfo = slot.filing_time ? `Filed ${slot.filing_time}${deltaStr}` : `Transmissions: ${slot.transmission_count}${deltaStr}`;
        }
      } else if (slot.status === 'PENDING_GRACE') {
        timingInfo = 'Due now · awaiting SYNOP in 15m grace window';
      } else if (slot.status === 'LATE_OVERDUE') {
        timingInfo = 'Overdue · +15m grace window passed';
      } else if (slot.status === 'MISSING') {
        timingInfo = 'Not received within +30m SLA';
      }

      feedHtml += `
        <div class="feed-card ${cardClass}">
          <div class="feed-card-top">
            <div class="feed-obs-time">
              <span class="feed-hour-chip">${slot.label}</span>
              <span>${slot.hour.slice(0,2)}:00 UTC</span>
            </div>
            <span class="feed-status-badge ${badgeClass}">${slot.badge_text}</span>
          </div>
          <div class="feed-meta-row">
            <span>${timingInfo}</span>
            <span style="color: var(--accent-sky); font-weight: 600;">${transLabel}</span>
          </div>
          <div class="feed-raw-text">${rawSynop}</div>
        </div>
      `;
    });

    feedEl.innerHTML = feedHtml;
  }

  function copyLatestSynop() {
    if (!activeDrilldownId || !lastData) return;
    const st = lastData.stations.find(s => String(s.id) === String(activeDrilldownId));
    if (!st) return;
    const receivedSlot = [...(st.slots || [])].reverse().find(s => s.received && s.raw_synop);
    if (receivedSlot && receivedSlot.raw_synop) {
      navigator.clipboard.writeText(receivedSlot.raw_synop);
      alert('Latest AAXX copied to clipboard!');
    } else {
      alert('No received AAXX report available to copy.');
    }
  }

  // --------------------------------------------------------------------------
  // Settings Overlay & Station Re-ordering
  // --------------------------------------------------------------------------
  function openSettings() {
    document.getElementById('viewMatrix').style.display = 'none';
    document.getElementById('viewDrilldown').style.display = 'none';
    document.getElementById('viewSettings').style.display = 'flex';
    renderReorderList();
  }

  function closeSettings() {
    document.getElementById('viewSettings').style.display = 'none';
    if (activeDrilldownId) {
      document.getElementById('viewDrilldown').style.display = 'flex';
    } else {
      document.getElementById('viewMatrix').style.display = 'flex';
    }
  }

  function renderReorderList() {
    const listEl = document.getElementById('reorderList');
    if (!lastData || !lastData.stations) return;

    let html = '';
    stationsOrder.forEach((sid, idx) => {
      const st = lastData.stations.find(s => String(s.id) === String(sid));
      if (!st) return;
      html += `
        <div class="reorder-item">
          <span><strong>${st.id}</strong> ${st.name}</span>
          <div class="reorder-btns">
            <button class="btn-shift" onclick="moveStation(${idx}, -1)" ${idx === 0 ? 'disabled' : ''}>▲</button>
            <button class="btn-shift" onclick="moveStation(${idx}, 1)" ${idx === stationsOrder.length - 1 ? 'disabled' : ''}>▼</button>
          </div>
        </div>
      `;
    });
    listEl.innerHTML = html;
  }

  function moveStation(idx, dir) {
    const newIdx = idx + dir;
    if (newIdx < 0 || newIdx >= stationsOrder.length) return;
    const temp = stationsOrder[idx];
    stationsOrder[idx] = stationsOrder[newIdx];
    stationsOrder[newIdx] = temp;
    renderReorderList();
  }

  function sortStations(mode) {
    if (!lastData || !lastData.stations) return;
    if (mode === 'id') {
      stationsOrder.sort((a, b) => a.localeCompare(b));
    } else if (mode === 'name') {
      stationsOrder.sort((a, b) => {
        const sa = lastData.stations.find(s => s.id === a);
        const sb = lastData.stations.find(s => s.id === b);
        return (sa ? sa.name : '').localeCompare(sb ? sb.name : '');
      });
    } else if (mode === 'attention') {
      stationsOrder.sort((a, b) => {
        const sa = lastData.stations.find(s => s.id === a);
        const sb = lastData.stations.find(s => s.id === b);
        const aAlert = sa && (sa.slots || []).some(s => s.status === 'LATE' || s.status === 'MISSING');
        const bAlert = sb && (sb.slots || []).some(s => s.status === 'LATE' || s.status === 'MISSING');
        return (bAlert ? 1 : 0) - (aAlert ? 1 : 0);
      });
    }
    renderReorderList();
  }

  async function saveStationOrder() {
    if (window.pywebview && window.pywebview.api) {
      try {
        const res = await window.pywebview.api.reorder_stations(JSON.stringify(stationsOrder));
        if (res) {
          alert('Station order persisted successfully!');
          triggerRefresh();
        } else {
          alert('Failed to persist station order.');
        }
      } catch(e) {
        console.error(e);
      }
    }
  }

  // --------------------------------------------------------------------------
  // Python Bridge Actions
  // --------------------------------------------------------------------------
  async function loadData() {
    const spinner = document.getElementById('activePollSpinner');
    if (spinner) spinner.classList.add('fetching');
    if (window.pywebview && window.pywebview.api) {
      try {
        const raw = await window.pywebview.api.get_data();
        const data = JSON.parse(raw);
        renderData(data);
      } catch (e) {
        console.error('Failed to load data:', e);
      }
    }
    if (spinner) spinner.classList.remove('fetching');
  }

  async function triggerRefresh() {
    const btn = document.getElementById('btnRefresh');
    const spinner = document.getElementById('activePollSpinner');
    btn.classList.add('rotating');
    if (spinner) spinner.classList.add('fetching');
    scanRemainingSecs = currentScanSecs;
    if (window.pywebview && window.pywebview.api) {
      try {
        const raw = await window.pywebview.api.refresh_now();
        const data = JSON.parse(raw);
        renderData(data);
      } catch (e) {
        console.error('Refresh error:', e);
      }
    }
    setTimeout(() => {
      btn.classList.remove('rotating');
      if (spinner) spinner.classList.remove('fetching');
    }, 600);
  }

  async function togglePin() {
    if (window.pywebview && window.pywebview.api) {
      isPinned = await window.pywebview.api.toggle_pin();
      const btn = document.getElementById('btnPin');
      if (isPinned) {
        btn.classList.add('active');
        btn.innerText = '📌';
      } else {
        btn.classList.remove('active');
        btn.innerText = '📍';
      }
    }
  }

  async function toggleCompact() {
    if (window.pywebview && window.pywebview.api) {
      isCompact = await window.pywebview.api.toggle_compact();
      document.body.classList.toggle('compact-mode', isCompact);
      const btn = document.getElementById('btnCompact');
      btn.innerText = isCompact ? '🗖' : '🗕';
    }
  }

  function openDashboard() {
    if (window.pywebview && window.pywebview.api) {
      window.pywebview.api.open_dashboard();
    }
  }

  function closeWidget() {
    if (window.pywebview && window.pywebview.api) {
      window.pywebview.api.close();
    }
  }

  window.addEventListener('pywebviewready', () => {
    loadData();
  });
</script>

</body>
</html>
"""


def main():
    global _widget_window
    ui = backend_instance.load_ui_settings()
    if focus_existing_instance(ui):
        return

    api = WidgetAPI()

    widget_w = api.compact_width if api.is_compact else api.width
    widget_h = api.compact_height if api.is_compact else api.full_height
    pos_x, pos_y = resolve_target_position(ui, api.is_compact, widget_w, widget_h)

    xk_init, yk_init = get_mode_pos_keys(api.is_compact)
    if ui.get(xk_init) is None or ui.get(yk_init) is None:
        backend_instance.save_ui_settings({xk_init: pos_x, yk_init: pos_y})

    _widget_window = webview.create_window(
        title="IMD SYNOP SLA Widget",
        html=WIDGET_HTML,
        js_api=api,
        width=widget_w,
        height=widget_h,
        min_size=(60, 24),
        x=pos_x,
        y=pos_y,
        resizable=False,
        frameless=True,
        easy_drag=False,
        shadow=False,
        on_top=bool(api.is_compact or api.is_pinned),
        transparent=False,
        background_color="#0F172A",
    )

    def _save_pos(*args):
        if time.monotonic() < _suppress_pos_save_until:
            return
        try:
            if len(args) >= 2 and isinstance(args[0], (int, float)) and isinstance(args[1], (int, float)):
                x, y = int(round(args[0])), int(round(args[1]))
            else:
                pos = get_current_window_pos()
                if pos is None:
                    return
                x, y = pos
            if x > -30000 and y > -30000:
                xk, yk = get_mode_pos_keys(api.is_compact)
                backend_instance.save_ui_settings({xk: x, yk: y})
        except Exception:
            pass

    _widget_window.events.moved += _save_pos
    _widget_window.events.closing += _save_pos

    def _apply_initial_window_state(*_args):
        target_w = api.compact_width if api.is_compact else api.width
        target_h = api.compact_height if api.is_compact else api.full_height
        for _ in range(40):
            if get_widget_hwnd():
                break
            time.sleep(0.05)
        apply_window_chrome()
        apply_window_geometry(target_w, target_h, api.is_compact, target_x=pos_x, target_y=pos_y)
        apply_topmost_state(bool(api.is_compact or api.is_pinned), ensure_visible=True)
        api.set_opacity(ui.get("opacity", 88), persist=False)

    _widget_window.events.shown += lambda *_args: threading.Thread(
        target=_apply_initial_window_state, daemon=True
    ).start()

    webview.start(
        func=_apply_initial_window_state,
        private_mode=False,
        storage_path=get_app_data_file("webview_storage"),
        debug=False,
    )


if __name__ == "__main__":
    main()
