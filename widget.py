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
import re
import sys
import math
import stat
import time
import json
import base64
import hashlib
import socket
import logging
import tempfile
import threading
import subprocess
import webbrowser
import ctypes
from ctypes import windll, wintypes
from urllib.parse import urlparse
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
    resolve_slot_datetime,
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


def _atomic_write_json(path: str, data: Any) -> None:
    """Atomically persists JSON to disk using a same-directory temporary file and os.replace."""
    parent_dir = os.path.dirname(os.path.abspath(path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent_dir or None)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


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

APP_VERSION = "1.3.5"
GITHUB_REPO = "Aman6390/synop-sanity-checker"
GITHUB_RELEASE_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
SHARE_APP_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
SHARE_APP_TEXT = (
    "IMD SYNOP Monitor — Real-time WMO AAXX & SLA widget for Windows: "
    f"{SHARE_APP_URL}"
)

VALID_THEMES = ("dark", "light", "glass", "minimal")

DEFAULT_UI_SETTINGS = {
    "opacity": 88,
    "theme": "dark",
    "sound_enabled": True,
    "notify_new_synop": True,
    "auto_check_updates": True,
    "auto_install_updates": True,
    "is_pinned": True,
    "is_compact": False,
    "window_x": None,
    "window_y": None,
    "capsule_x": None,
    "capsule_y": None,
    "capsule_auto_shrink": True,
    "acknowledged_box_issues": {"date_utc": "", "keys": []},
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

    Note: If `publish_token` is configured, it is persisted locally in `sync_config.json`
    in plaintext with restrictive file permissions (0600 on POSIX); avoid sharing that file.
    """

    MAX_REMOTE_BYTES = 2 * 1024 * 1024  # 2 MB cap on remote sync JSON payload

    @staticmethod
    def _is_https_url(url: Any) -> bool:
        return isinstance(url, str) and url.strip().lower().startswith("https://")

    @staticmethod
    def _is_valid_sync_entry(key: Any, entry: Any) -> bool:
        if not isinstance(key, str) or not key.strip() or not isinstance(entry, dict):
            return False
        station_id = entry.get("station_id")
        if not isinstance(station_id, str) or not re.fullmatch(r"\d{4,6}", station_id.strip()):
            return False
        hour = entry.get("hour")
        if not isinstance(hour, str) or hour not in SYNOPTIC_HOURS:
            return False
        first_seen = entry.get("first_seen_utc")
        if not isinstance(first_seen, str) or not first_seen.strip():
            return False
        try:
            datetime.fromisoformat(first_seen)
        except ValueError:
            return False
        return True

    @classmethod
    def _parse_limited_json(cls, resp: Any) -> Any:
        headers = getattr(resp, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            raw_len = headers.get("Content-Length") or headers.get("content-length")
            if raw_len is not None and str(raw_len).strip().isdigit():
                if int(str(raw_len).strip()) > cls.MAX_REMOTE_BYTES:
                    raise ValueError(f"Remote sync response exceeds {cls.MAX_REMOTE_BYTES} byte limit")

        if isinstance(resp, requests.Response):
            chunks: List[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > cls.MAX_REMOTE_BYTES:
                    raise ValueError(f"Remote sync response exceeds {cls.MAX_REMOTE_BYTES} byte limit")
                chunks.append(chunk)
            return json.loads(b"".join(chunks).decode("utf-8"))

        raw_content = getattr(resp, "content", None)
        if isinstance(raw_content, (bytes, bytearray)):
            if len(raw_content) > cls.MAX_REMOTE_BYTES:
                raise ValueError(f"Remote sync response exceeds {cls.MAX_REMOTE_BYTES} byte limit")
            return json.loads(raw_content.decode("utf-8"))

        raw_text = getattr(resp, "text", None)
        if isinstance(raw_text, str):
            if len(raw_text.encode("utf-8")) > cls.MAX_REMOTE_BYTES:
                raise ValueError(f"Remote sync response exceeds {cls.MAX_REMOTE_BYTES} byte limit")
            return json.loads(raw_text)

        return resp.json()

    def __init__(self):
        self.cache_path = get_app_data_file("seen_timestamps.json")
        self.config_path = get_app_data_file("sync_config.json")
        self.timestamps: Dict[str, Dict[str, Any]] = {}
        self.last_remote_fetch: Optional[datetime] = None
        self._lock = threading.RLock()
        self._cfg_lock = threading.RLock()
        self._load_cache()

    def load_config(self) -> Dict[str, Any]:
        with self._cfg_lock:
            cfg = dict(DEFAULT_SYNC_CONFIG)
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        cfg.update(json.load(f))
                except Exception as e:
                    logger.warning(f"Failed loading sync config: {e}")
            return cfg

    def save_config(self, new_cfg: Dict[str, Any]) -> Dict[str, Any]:
        with self._cfg_lock:
            cfg = self.load_config()
            for url_key in ("read_url", "publish_url"):
                if url_key in new_cfg:
                    val = (new_cfg[url_key] or "").strip() if isinstance(new_cfg[url_key], str) else ""
                    if val and not self._is_https_url(val):
                        raise ValueError(f"{url_key} must start with https://")
            for k in DEFAULT_SYNC_CONFIG:
                if k in new_cfg:
                    cfg[k] = new_cfg[k]
            try:
                _atomic_write_json(self.config_path, cfg)
                try:
                    os.chmod(self.config_path, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
                if (cfg.get("publish_token") or "").strip():
                    logger.warning(
                        "publish_token is stored in plaintext in %s; protect local user profile access.",
                        os.path.basename(self.config_path),
                    )
            except Exception as e:
                logger.error("Failed saving sync config: %s", type(e).__name__)
            return cfg

    def _load_cache(self) -> None:
        with self._lock:
            if os.path.exists(self.cache_path):
                try:
                    with open(self.cache_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        self.timestamps = dict(data.get("station_timestamps", {}))
                except Exception as e:
                    logger.warning(f"Failed loading timestamp cache: {e}")

    def _save_cache(self) -> None:
        try:
            payload = self.build_payload()
            _atomic_write_json(self.cache_path, payload)
        except Exception as e:
            logger.warning(f"Failed saving timestamp cache: {e}")

    def prune_old(self, now_utc: datetime) -> None:
        cutoff = now_utc - timedelta(hours=48)
        with self._lock:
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
        with self._lock:
            ts_copy = {k: dict(v) for k, v in self.timestamps.items()}
        return {
            "schema_version": 1,
            "updated_utc": datetime.now(timezone.utc).isoformat(),
            "station_timestamps": ts_copy,
        }

    def get_recorded_count(self) -> int:
        with self._lock:
            return len(self.timestamps)

    def fetch_remote(self, force: bool = False) -> None:
        cfg = self.load_config()
        url = (cfg.get("read_url") or "").strip() if isinstance(cfg.get("read_url"), str) else ""
        if not cfg.get("enabled") or not url:
            return
        if not self._is_https_url(url):
            logger.warning("Remote timestamp fetch skipped: read_url must use https://")
            return
        now_utc = datetime.now(timezone.utc)
        if not force and self.last_remote_fetch and (now_utc - self.last_remote_fetch).total_seconds() < 45:
            return
        try:
            cache_bust = int(now_utc.timestamp() // 30)
            sep = "&" if "?" in url else "?"
            resp = requests.get(
                f"{url}{sep}t={cache_bust}",
                headers={"Cache-Control": "no-cache"},
                timeout=4,
                stream=True,
            )
            try:
                if resp.status_code == 200:
                    remote_data = self._parse_limited_json(resp)
                    if not isinstance(remote_data, dict):
                        raise ValueError("Remote sync JSON root must be an object")
                    remote_ts = remote_data.get("station_timestamps")
                    if not isinstance(remote_ts, dict):
                        raise ValueError("Remote sync JSON missing station_timestamps object")
                    with self._lock:
                        for k, v in remote_ts.items():
                            if not self._is_valid_sync_entry(k, v):
                                continue
                            existing = self.timestamps.get(k)
                            if existing is None or (
                                v.get("verified_live") is True and not self.is_verified_live_entry(existing)
                            ):
                                self.timestamps[k] = dict(v)
                    self.last_remote_fetch = now_utc
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
        except Exception as e:
            logger.debug(f"Remote timestamp fetch skipped: {e}")

    def is_verified_live_entry(self, entry: Optional[Dict[str, Any]]) -> bool:
        """
        Returns True only when a timestamp reflects a real live arrival (observed
        transitioning from unreceived->received or collected right at the cycle),
        filtering out late startup backfills and delayed batch cron snapshots.
        """
        if not isinstance(entry, dict) or not entry.get("first_seen_utc"):
            return False
        if entry.get("verified_live") is False:
            return False

        source = str(entry.get("source") or "")
        if source in ("github_actions_snapshot", "amss_retroactive"):
            return False
        if source == "amss_live_transition":
            return True

        try:
            delta = float(entry.get("delta_minutes"))
        except (TypeError, ValueError):
            return entry.get("verified_live") is True and source != "github_actions_live"

        if source == "amss_live_seen":
            return delta <= 5.0

        if source == "github_actions_live":
            if delta <= 15.0:
                return True
            date_u = str(entry.get("date_utc") or "")
            hr = str(entry.get("hour") or "")
            fs_raw = str(entry.get("first_seen_utc") or "")
            try:
                fs_dt = datetime.fromisoformat(fs_raw)
                if fs_dt.tzinfo is None:
                    fs_dt = fs_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return False
            self_sid = str(entry.get("station_id") or "")
            same_batch = 0
            total_for_slot = 0
            has_snapshot_in_batch = False
            saw_self = False
            with self._lock:
                for other in self.timestamps.values():
                    if not isinstance(other, dict):
                        continue
                    if str(other.get("date_utc") or "") == date_u and str(other.get("hour") or "") == hr:
                        total_for_slot += 1
                        if self_sid and str(other.get("station_id") or "") == self_sid:
                            saw_self = True
                        try:
                            o_dt = datetime.fromisoformat(str(other.get("first_seen_utc") or ""))
                            if o_dt.tzinfo is None:
                                o_dt = o_dt.replace(tzinfo=timezone.utc)
                            if abs((o_dt - fs_dt).total_seconds()) <= 2.0:
                                same_batch += 1
                                o_src = str(other.get("source") or "")
                                if o_src == "github_actions_snapshot" or other.get("verified_live") is False:
                                    has_snapshot_in_batch = True
                        except ValueError:
                            continue
            if not saw_self:
                total_for_slot += 1
                same_batch += 1
            # Reject delayed batch cron runs (>15m) where >=3 stations share one timestamp,
            # a snapshot sits in the same batch, or >=2 stations form the entire slot batch.
            if has_snapshot_in_batch or same_batch >= 3 or (same_batch >= 2 and same_batch == total_for_slot):
                return False
            return True

        if entry.get("verified_live") is True:
            return True
        return delta <= 15.0

    def record_if_live(
        self,
        station_id: str,
        date_str: str,
        hour: str,
        slot_time: datetime,
        now_utc: datetime,
        header_timestamp: str = "",
        is_live_transition: bool = False,
    ) -> Optional[Dict[str, Any]]:
        key = f"{station_id}_{date_str}_{hour}"
        with self._lock:
            existing = self.timestamps.get(key)
            if existing is not None:
                if self.is_verified_live_entry(existing):
                    return existing
                if not is_live_transition:
                    return None
            # Only stamp live arrival if:
            # 1) we actively observed it transition from unreceived->received (within [-45m, +120m]), OR
            # 2) on an initial poll, we are within [-45m, +5m] right around the synoptic hour.
            delta_mins = (now_utc - slot_time).total_seconds() / 60.0
            if not (-45 <= delta_mins <= 120):
                return None
            if not is_live_transition and delta_mins > 5.0:
                return None
            entry = {
                "station_id": str(station_id),
                "date_utc": date_str,
                "hour": hour,
                "header_timestamp": header_timestamp,
                "first_seen_utc": now_utc.isoformat(),
                "delta_minutes": round(delta_mins, 1),
                "verified_live": True,
                "source": "amss_live_transition" if is_live_transition else "amss_live_seen",
            }
            self.timestamps[key] = entry
            return entry

    def get_entry(self, station_id: str, date_str: str, hour: str) -> Optional[Dict[str, Any]]:
        key = f"{station_id}_{date_str}_{hour}"
        with self._lock:
            entry = self.timestamps.get(key)
            return dict(entry) if entry is not None else None

    def publish_async(self) -> None:
        cfg = self.load_config()
        pub_url = (cfg.get("publish_url") or "").strip() if isinstance(cfg.get("publish_url"), str) else ""
        if not cfg.get("enabled") or not pub_url:
            return
        if not self._is_https_url(pub_url):
            logger.warning("Timestamp publish skipped: publish_url must use https://")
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
        self.update_mgr = UpdateManager()
        self.polling_cfg_path = get_app_data_file("polling_settings.json")
        self.ui_cfg_path = get_app_data_file("ui_settings.json")
        self._ui_cfg_lock = threading.RLock()
        self._poll_cfg_lock = threading.RLock()
        self._stations_cfg_lock = threading.RLock()
        self._fetch_lock = threading.Lock()
        self._observed_unreceived_slots: set = set()

    def load_ui_settings(self) -> Dict[str, Any]:
        with self._ui_cfg_lock:
            cfg = dict(DEFAULT_UI_SETTINGS)
            if os.path.exists(self.ui_cfg_path):
                try:
                    with open(self.ui_cfg_path, "r", encoding="utf-8") as f:
                        cfg.update(json.load(f))
                except Exception as e:
                    logger.warning(f"Failed loading UI settings: {e}")
            today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            ack = cfg.get("acknowledged_box_issues")
            if isinstance(ack, dict) and str(ack.get("date_utc") or "") == today_utc and isinstance(ack.get("keys"), list):
                cfg["acknowledged_box_issues"] = {
                    "date_utc": today_utc,
                    "keys": sorted({str(k) for k in ack["keys"] if isinstance(k, str) and k}),
                }
            else:
                cfg["acknowledged_box_issues"] = {"date_utc": today_utc, "keys": []}
            return cfg

    def save_ui_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._ui_cfg_lock:
            cfg = self.load_ui_settings()
            for k in DEFAULT_UI_SETTINGS:
                if k in updates:
                    cfg[k] = updates[k]
            try:
                _atomic_write_json(self.ui_cfg_path, cfg)
            except Exception as e:
                logger.error(f"Failed saving UI settings: {e}")
            return cfg

    def load_polling_settings(self) -> Dict[str, Any]:
        with self._poll_cfg_lock:
            cfg = dict(DEFAULT_POLLING_SETTINGS)
            if os.path.exists(self.polling_cfg_path):
                try:
                    with open(self.polling_cfg_path, "r", encoding="utf-8") as f:
                        cfg.update(json.load(f))
                except Exception as e:
                    logger.warning(f"Failed loading polling settings: {e}")
            return cfg

    def save_polling_settings(self, new_cfg: Dict[str, Any]) -> Dict[str, Any]:
        with self._poll_cfg_lock:
            cfg = self.load_polling_settings()
            for k in DEFAULT_POLLING_SETTINGS:
                if k in new_cfg:
                    cfg[k] = new_cfg[k]
            try:
                _atomic_write_json(self.polling_cfg_path, cfg)
            except Exception as e:
                logger.error(f"Failed saving polling settings: {e}")
            return cfg

    def compute_dynamic_window(
        self,
        now_utc: datetime,
        settings: Dict[str, Any],
        evaluated_stations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return get_synoptic_window_status(
            now_utc=now_utc,
            window_before_mins=int(settings.get("window_before_mins", 15)),
            window_after_mins=int(settings.get("window_after_mins", 30)),
            active_interval_secs=int(settings.get("active_interval_secs", 60)),
            idle_interval_secs=int(settings.get("idle_interval_secs", 900)),
            fixed_interval_secs=int(settings.get("fixed_interval_secs", 60)),
            mode=settings.get("mode", "dynamic"),
            early_exit_on_complete=bool(settings.get("early_exit_on_complete", True)),
            evaluated_stations=evaluated_stations,
            short_cycle_labels=True,
        )

    @staticmethod
    def _reconcile_legacy_station_metadata(stations: List[Dict[str, Any]]) -> bool:
        """
        Migrates exact legacy station metadata values in-place while preserving
        user-defined station order and custom station renames.
        """
        changed = False
        for st in stations:
            if not isinstance(st, dict):
                continue
            sid = str(st.get("id", ""))
            if sid == "42046" and st.get("name") == "Banihal":
                st["name"] = "Kukernag"
                changed = True
            if sid == "42034" and st.get("state") in ("Jammu and Kashmir", "Jammu & Kashmir"):
                st["state"] = "Ladakh"
                changed = True
            if st.get("state") == "Jammu and Kashmir":
                st["state"] = "Jammu & Kashmir"
                changed = True
        return changed

    def load_stations_config(self) -> List[Dict[str, Any]]:
        with self._stations_cfg_lock:
            user_path = get_user_config_path()
            target_path = user_path if os.path.exists(user_path) else DEFAULT_CONFIG_PATH
            if os.path.exists(target_path):
                try:
                    with open(target_path, "r", encoding="utf-8") as f:
                        stations = json.load(f).get("stations", [])
                    if target_path == user_path and self._reconcile_legacy_station_metadata(stations):
                        try:
                            _atomic_write_json(user_path, {"stations": stations})
                        except Exception as save_err:
                            logger.warning(f"Could not persist migrated stations config: {save_err}")
                    return stations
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
        with self._stations_cfg_lock:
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
                _atomic_write_json(target_path, {"stations": reordered})
                logger.info(f"Successfully persisted reordered stations to {target_path}.")
                return True
            except Exception as e:
                logger.error(f"Error saving reordered stations: {e}")
                return False

    def fetch_and_evaluate(self) -> Dict[str, Any]:
        with self._fetch_lock:
            return self._fetch_and_evaluate_locked()

    def _fetch_and_evaluate_locked(self) -> Dict[str, Any]:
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
                self.last_source = "Offline (Last Cached)"
                offline_payload = dict(self.cached_data)
                offline_payload.update({
                    "success": True,
                    "is_offline": True,
                    "source": "Offline (Last Cached)",
                    "app_version": APP_VERSION,
                    "share_url": SHARE_APP_URL,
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

            self.last_source = "Offline (No Internet)"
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
                    "recorded_count": self.sync_mgr.get_recorded_count(),
                },
                "late_alerts": [],
                "metrics": {"total_stations": len(stations), "on_time_slots": 0, "late_slots": 0, "missing_slots": 0, "early_slots": 0},
                "stations": placeholder_stations,
            }

        if raw_text:
            parsed = GTSParser.parse_bulletin_stream(raw_text, ref_utc=now_utc)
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

            prev_fetch_recent = (
                self.last_fetch_time is not None
                and (now_utc - self.last_fetch_time).total_seconds() <= 20 * 60
            )
            if not prev_fetch_recent:
                self._observed_unreceived_slots.clear()

            for st_cfg in stations:
                st_id = st_cfg["id"]
                st_synops = parsed["synops_by_station"].get(st_id, [])

                observed_arrivals: Dict[str, Dict[str, Any]] = {}
                for h in SYNOPTIC_HOURS:
                    cand_entry = self.sync_mgr.get_entry(st_id, date_str, h)
                    if cand_entry and self.sync_mgr.is_verified_live_entry(cand_entry):
                        observed_arrivals[h] = dict(cand_entry)
                        observed_arrivals[h]["verified_live"] = True

                eval_res = SLAEngine.evaluate_station_timeliness(
                    st_cfg,
                    st_synops,
                    now_utc,
                    observed_arrivals=observed_arrivals,
                )

                # Record live transitions / near-hour arrivals and re-evaluate if a late arrival was just observed
                newly_stamped_late = False
                for h in SYNOPTIC_HOURS:
                    slot = eval_res["slots"].get(h, {})
                    slot_dt = resolve_slot_datetime(now_utc, h)
                    live_date_str = slot_dt.strftime("%Y-%m-%d")
                    live_slot = (
                        (eval_res.get("next_day_00z") or {})
                        if (h == "0000" and slot_dt.date() > now_utc.date())
                        else slot
                    )
                    live_earliest = (live_slot.get("earliest_report") or {}) if live_slot else {}
                    live_obs_day = live_earliest.get("observation_day")
                    slot_key = (st_id, live_date_str, h)

                    if not live_slot.get("received"):
                        is_premidnight_next_00z = (h == "0000" and slot_dt.date() > now_utc.date())
                        if source == "AMSS Delhi Live" and (
                            is_premidnight_next_00z
                            or slot.get("status") in ("AWAITING", "PENDING_GRACE", "LATE_OVERDUE", "MISSING")
                        ):
                            self._observed_unreceived_slots.add(slot_key)
                        continue

                    if (
                        source == "AMSS Delhi Live"
                        and live_obs_day
                        and str(live_obs_day).isdigit()
                        and str(live_obs_day).zfill(2) == f"{slot_dt.day:02d}"
                    ):
                        was_unreceived = prev_fetch_recent and (slot_key in self._observed_unreceived_slots)
                        self._observed_unreceived_slots.discard(slot_key)
                        recorded = self.sync_mgr.record_if_live(
                            st_id,
                            live_date_str,
                            h,
                            slot_dt,
                            now_utc,
                            header_timestamp=live_earliest.get("header_timestamp", ""),
                            is_live_transition=was_unreceived,
                        )
                        if recorded:
                            new_timestamps_recorded = True
                            if live_date_str == date_str and recorded.get("verified_live"):
                                observed_arrivals[h] = dict(recorded)
                                if (recorded.get("delta_minutes") or 0) > 15.0:
                                    newly_stamped_late = True

                if newly_stamped_late:
                    eval_res = SLAEngine.evaluate_station_timeliness(
                        st_cfg,
                        st_synops,
                        now_utc,
                        observed_arrivals=observed_arrivals,
                    )

                # Format slots for widget display
                slots_data = []
                for h in SYNOPTIC_HOURS:
                    slot = eval_res["slots"].get(h, {})
                    slot_status = slot.get("status", "NOT_SCHEDULED")
                    badge_text = slot.get("badge_text", "-")
                    is_received = slot.get("received", False)

                    ts_entry = self.sync_mgr.get_entry(st_id, date_str, h)
                    first_seen_time = ""
                    first_seen_delta = None
                    if ts_entry and ts_entry.get("first_seen_utc") and self.sync_mgr.is_verified_live_entry(ts_entry):
                        try:
                            fs_dt = datetime.fromisoformat(ts_entry["first_seen_utc"])
                            first_seen_time = fs_dt.strftime("%H:%M:%S UTC")
                            first_seen_delta = ts_entry.get("delta_minutes")
                        except Exception:
                            pass

                    # Capture late / overdue / missing alerts
                    if slot_status in ("LATE", "VERY_LATE", "LATE_OVERDUE", "MISSING"):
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
                            "timestamp": r.get("header_timestamp", ""),
                            "seq": r.get("seq_num", ""),
                            "origin": r.get("originating_center", ""),
                            "bulletin": r.get("bulletin_id", ""),
                            "is_primary": bool(r.get("is_primary", False)),
                            "is_collective": bool(r.get("is_collective", False)),
                            "is_correction": bool(r.get("is_correction", False)),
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
                        "raw_synop": (slot.get("primary_report") or {}).get("raw_text", ""),
                        "reports": reports_list
                    })

                counts = eval_res.get("counts", {})
                sanity_flags = eval_res.get("sanity_flags", [])
                total_on_time += counts.get("on_time", 0)
                total_late += counts.get("late", 0)
                total_missing += counts.get("missing", 0)
                total_early += counts.get("early", 0)
                total_sanity_flags += len(sanity_flags)

                nd_meta = eval_res.get("next_day_00z")
                nd_ui = None
                if nd_meta and nd_meta.get("received"):
                    nd_primary = nd_meta.get("primary_report") or {}
                    nd_earliest = nd_meta.get("earliest_report") or {}
                    nd_ht = nd_earliest.get("header_timestamp", "")
                    nd_ui = {
                        "date_utc": nd_meta.get("date_utc", ""),
                        "delta_minutes": nd_meta.get("delta_minutes"),
                        "filing_time": f"{nd_ht[2:4]}:{nd_ht[4:6]} UTC" if len(nd_ht) >= 6 else "",
                        "raw_synop": nd_primary.get("raw_text", ""),
                    }

                evaluated_stations.append({
                    "id": st_id,
                    "name": st_cfg.get("name", st_id),
                    "state": st_cfg.get("state", ""),
                    "required_count": len(st_cfg.get("required_hours", SYNOPTIC_HOURS)),
                    "overall_status": eval_res.get("overall_status", "ALL_NORMAL"),
                    "overall_severity": eval_res.get("overall_severity", "green"),
                    "ui_priority": eval_res.get("ui_priority", "ok"),
                    "counts": counts,
                    "sanity_flags": sanity_flags,
                    "sanity_flag_count": len(sanity_flags),
                    "next_day_00z": nd_ui,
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
                "app_version": APP_VERSION,
                "share_url": SHARE_APP_URL,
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
                    "recorded_count": self.sync_mgr.get_recorded_count(),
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
            "app_version": APP_VERSION,
            "share_url": SHARE_APP_URL,
            "error": "No bulletin data available.",
            "window_status": get_synoptic_window_status(),
            "late_alerts": [],
            "metrics": {"total_stations": 0, "on_time_slots": 0, "late_slots": 0, "missing_slots": 0, "early_slots": 0},
            "stations": [],
        }


class UpdateManager:
    """Checks GitHub Releases over HTTPS, verifies SHA-256, and performs safe atomic Windows EXE updates."""

    MAX_RELEASE_JSON_BYTES = 512 * 1024
    MAX_CHECKSUM_BYTES = 64 * 1024
    MAX_BINARY_BYTES = 150 * 1024 * 1024
    MIN_BINARY_BYTES = 1 * 1024 * 1024
    CHECK_COOLDOWN_SECS = 60
    ALLOWED_HOSTS = {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }

    def __init__(self):
        self.state_path = get_app_data_file("update_state.json")
        self.updates_dir = get_app_data_file("updates")
        self._lock = threading.RLock()
        self.last_result: Optional[Dict[str, Any]] = None
        self._staged_exe: str = ""
        self._staged_sha256: str = ""
        self._staged_size: int = 0

    @staticmethod
    def parse_version(tag: Any) -> tuple:
        if not isinstance(tag, str):
            return ()
        cleaned = tag.strip().lstrip("vV")
        if not cleaned:
            return ()
        core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
        parts = core.split(".")
        nums = []
        for p in parts:
            if not p.isdigit():
                return ()
            nums.append(int(p))
        while len(nums) < 3:
            nums.append(0)
        return tuple(nums)

    @classmethod
    def is_newer_version(cls, remote_tag: str, current_version: str = APP_VERSION) -> bool:
        rem = cls.parse_version(remote_tag)
        cur = cls.parse_version(current_version)
        if not rem or not cur:
            return False
        return rem > cur

    @classmethod
    def is_allowed_https_url(cls, url: Any) -> bool:
        if not isinstance(url, str):
            return False
        u = url.strip()
        if not u.lower().startswith("https://"):
            return False
        try:
            parsed = urlparse(u)
        except Exception:
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        return host in cls.ALLOWED_HOSTS or host.endswith(".githubusercontent.com")

    @staticmethod
    def extract_sha256_from_text(text: str, asset_name: str = "IMD-SYNOP-Widget.exe") -> str:
        if not isinstance(text, str) or not text.strip():
            return ""
        lines = text.splitlines()
        # Prefer explicit match mentioning the asset name
        for line in lines:
            if asset_name.lower() in line.lower():
                m = re.search(r"\b([a-fA-F0-9]{64})\b", line)
                if m:
                    return m.group(1).lower()
        # Fallback: sha256:<hex> or standalone 64-hex hash
        m_pref = re.search(r"sha256\s*[:=]\s*([a-fA-F0-9]{64})\b", text, re.IGNORECASE)
        if m_pref:
            return m_pref.group(1).lower()
        if len(lines) <= 2:
            m_plain = re.search(r"\b([a-fA-F0-9]{64})\b", text)
            if m_plain:
                return m_plain.group(1).lower()
        return ""

    @classmethod
    def _read_limited_bytes(cls, resp: Any, limit: int) -> bytes:
        headers = getattr(resp, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            raw_len = headers.get("Content-Length") or headers.get("content-length")
            if raw_len is not None and str(raw_len).strip().isdigit():
                if int(str(raw_len).strip()) > limit:
                    raise ValueError(f"Response exceeds {limit} byte limit")
        if hasattr(resp, "iter_content"):
            chunks: List[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    raise ValueError(f"Response exceeds {limit} byte limit")
                chunks.append(chunk)
            return b"".join(chunks)
        raw_content = getattr(resp, "content", None)
        if isinstance(raw_content, (bytes, bytearray)):
            if len(raw_content) > limit:
                raise ValueError(f"Response exceeds {limit} byte limit")
            return bytes(raw_content)
        raw_text = getattr(resp, "text", None)
        if isinstance(raw_text, str):
            raw_b = raw_text.encode("utf-8")
            if len(raw_b) > limit:
                raise ValueError(f"Response exceeds {limit} byte limit")
            return raw_b
        return b""

    def _load_state(self) -> Dict[str, Any]:
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
        return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        try:
            _atomic_write_json(self.state_path, state)
        except Exception as e:
            logger.debug(f"Failed saving update state: {e}")

    def _check_via_release_redirect(self, now_utc: datetime) -> Optional[Dict[str, Any]]:
        """Rate-limit-free fallback using github.com/releases/latest 302 Location redirect."""
        try:
            resp = requests.get(
                SHARE_APP_URL,
                headers={"User-Agent": f"IMD-SYNOP-Widget/{APP_VERSION}"},
                timeout=10,
                allow_redirects=False,
            )
            try:
                loc = str(getattr(resp, "headers", {}).get("Location") or getattr(resp, "headers", {}).get("location") or "").strip()
                status_code = getattr(resp, "status_code", 0)
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
            if status_code not in (301, 302, 303, 307, 308) or "/releases/tag/" not in loc:
                return None
            tag_name = loc.rstrip("/").split("/releases/tag/")[-1].strip()
            if not tag_name:
                return None
            latest_ver = tag_name.lstrip("vV") or APP_VERSION
            is_newer = self.is_newer_version(tag_name, APP_VERSION)
            download_url = f"https://github.com/{GITHUB_REPO}/releases/download/{tag_name}/IMD-SYNOP-Widget.exe"
            expected_sha256 = ""
            if is_newer:
                cs_url = f"{download_url}.sha256"
                try:
                    cs_resp = requests.get(cs_url, headers={"User-Agent": f"IMD-SYNOP-Widget/{APP_VERSION}"}, timeout=5, stream=True)
                    try:
                        if cs_resp.status_code == 200:
                            cs_text = self._read_limited_bytes(cs_resp, self.MAX_CHECKSUM_BYTES).decode("utf-8", errors="replace")
                            expected_sha256 = self.extract_sha256_from_text(cs_text, "IMD-SYNOP-Widget.exe")
                    finally:
                        c_fn = getattr(cs_resp, "close", None)
                        if callable(c_fn):
                            c_fn()
                except Exception:
                    pass
            res = {
                "success": True,
                "status": "update_available" if is_newer else "up_to_date",
                "current_version": APP_VERSION,
                "latest_version": latest_ver,
                "tag_name": tag_name,
                "update_available": is_newer,
                "is_frozen": bool(getattr(sys, "frozen", False)),
                "download_url": download_url,
                "asset_name": "IMD-SYNOP-Widget.exe",
                "asset_size": 0,
                "expected_sha256": expected_sha256,
                "release_url": f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}",
                "release_notes": "",
                "checked_at_utc": now_utc.isoformat(),
            }
            self.last_result = dict(res)
            self._save_state({"checked_at_utc": now_utc.isoformat(), "last_result": res})
            return res
        except Exception:
            return None

    def check_for_updates(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            now_utc = datetime.now(timezone.utc)
            state = self._load_state()
            cached_res = state.get("last_result")
            cached_etag = str(state.get("etag") or "").strip()
            if not force:
                last_ts = state.get("checked_at_utc")
                if (
                    isinstance(cached_res, dict)
                    and cached_res.get("current_version") == APP_VERSION
                    and isinstance(last_ts, str)
                ):
                    try:
                        prev_dt = datetime.fromisoformat(last_ts)
                        if prev_dt.tzinfo is None:
                            prev_dt = prev_dt.replace(tzinfo=timezone.utc)
                        if (now_utc - prev_dt).total_seconds() < self.CHECK_COOLDOWN_SECS:
                            self.last_result = dict(cached_res)
                            return dict(cached_res)
                    except ValueError:
                        pass

            headers = {
                "Accept": "application/vnd.github+json",
                "User-Agent": f"IMD-SYNOP-Widget/{APP_VERSION}",
            }
            if cached_etag and isinstance(cached_res, dict) and cached_res.get("current_version") == APP_VERSION:
                headers["If-None-Match"] = cached_etag

            resp = None
            last_req_err: Optional[Exception] = None
            for _attempt in range(2):
                try:
                    resp = requests.get(
                        GITHUB_RELEASE_API_URL,
                        headers=headers,
                        timeout=(10, 12),
                        stream=True,
                    )
                    last_req_err = None
                    break
                except Exception as e:
                    last_req_err = e

            if resp is None:
                fallback_res = self._check_via_release_redirect(now_utc)
                if fallback_res is not None:
                    return fallback_res
                if isinstance(last_req_err, requests.exceptions.Timeout):
                    err_msg = "Update server timed out. Check your internet connection and click Check Now to retry."
                elif isinstance(last_req_err, requests.exceptions.ConnectionError):
                    err_msg = "Could not reach GitHub update server. Check your internet connection and retry."
                else:
                    err_msg = f"Could not reach update server ({type(last_req_err).__name__})."
                return {
                    "success": False,
                    "status": "error",
                    "current_version": APP_VERSION,
                    "update_available": False,
                    "is_frozen": bool(getattr(sys, "frozen", False)),
                    "release_url": SHARE_APP_URL,
                    "error": err_msg,
                }

            new_etag = ""
            try:
                resp_headers = getattr(resp, "headers", None)
                if resp_headers is not None and hasattr(resp_headers, "get"):
                    new_etag = str(resp_headers.get("ETag") or resp_headers.get("etag") or "").strip()

                if resp.status_code == 304 and isinstance(cached_res, dict):
                    refreshed = dict(cached_res)
                    refreshed["checked_at_utc"] = now_utc.isoformat()
                    refreshed["is_frozen"] = bool(getattr(sys, "frozen", False))
                    self.last_result = dict(refreshed)
                    self._save_state({
                        "checked_at_utc": now_utc.isoformat(),
                        "etag": cached_etag,
                        "last_result": refreshed,
                    })
                    return refreshed

                if resp.status_code in (403, 429):
                    fallback_res = self._check_via_release_redirect(now_utc)
                    if fallback_res is not None:
                        return fallback_res

                if resp.status_code == 404:
                    res = {
                        "success": True,
                        "status": "no_releases",
                        "current_version": APP_VERSION,
                        "latest_version": APP_VERSION,
                        "tag_name": f"v{APP_VERSION}",
                        "update_available": False,
                        "is_frozen": bool(getattr(sys, "frozen", False)),
                        "download_url": "",
                        "asset_name": "",
                        "asset_size": 0,
                        "expected_sha256": "",
                        "release_url": SHARE_APP_URL,
                        "release_notes": "",
                        "checked_at_utc": now_utc.isoformat(),
                    }
                    self.last_result = dict(res)
                    self._save_state({"checked_at_utc": now_utc.isoformat(), "etag": new_etag, "last_result": res})
                    return res

                if resp.status_code != 200:
                    return {
                        "success": False,
                        "status": "error",
                        "current_version": APP_VERSION,
                        "update_available": False,
                        "is_frozen": bool(getattr(sys, "frozen", False)),
                        "release_url": SHARE_APP_URL,
                        "error": f"Update check returned HTTP {resp.status_code}",
                    }

                raw_bytes = self._read_limited_bytes(resp, self.MAX_RELEASE_JSON_BYTES)
                release = json.loads(raw_bytes.decode("utf-8"))
            except Exception as e:
                return {
                    "success": False,
                    "status": "error",
                    "current_version": APP_VERSION,
                    "update_available": False,
                    "is_frozen": bool(getattr(sys, "frozen", False)),
                    "release_url": SHARE_APP_URL,
                    "error": f"Invalid release metadata: {e}",
                }
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()

            tag_name = str(release.get("tag_name") or "").strip()
            latest_ver = tag_name.lstrip("vV") or APP_VERSION
            release_html_url = str(release.get("html_url") or SHARE_APP_URL).strip()
            if not self.is_allowed_https_url(release_html_url):
                release_html_url = SHARE_APP_URL
            release_notes = str(release.get("body") or "").strip()

            assets = release.get("assets") if isinstance(release.get("assets"), list) else []
            exe_asset = None
            checksum_asset = None
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                name = str(asset.get("name") or "")
                lower = name.lower()
                if lower == "imd-synop-widget.exe" or (exe_asset is None and lower.endswith(".exe")):
                    exe_asset = asset
                elif lower.endswith(".sha256") or lower == "checksums.txt":
                    checksum_asset = asset

            download_url = ""
            asset_name = ""
            asset_size = 0
            expected_sha256 = ""
            if exe_asset is not None:
                cand_url = str(exe_asset.get("browser_download_url") or "").strip()
                if self.is_allowed_https_url(cand_url):
                    download_url = cand_url
                    asset_name = str(exe_asset.get("name") or "IMD-SYNOP-Widget.exe")
                    asset_size = int(exe_asset.get("size") or 0)
                digest_val = str(exe_asset.get("digest") or "").strip()
                if digest_val.lower().startswith("sha256:"):
                    cand_hex = digest_val.split(":", 1)[1].strip()
                    if re.fullmatch(r"[a-fA-F0-9]{64}", cand_hex):
                        expected_sha256 = cand_hex.lower()

            if not expected_sha256 and checksum_asset is not None:
                cs_url = str(checksum_asset.get("browser_download_url") or "").strip()
                if self.is_allowed_https_url(cs_url):
                    try:
                        cs_resp = requests.get(cs_url, headers={"User-Agent": f"IMD-SYNOP-Widget/{APP_VERSION}"}, timeout=5, stream=True)
                        try:
                            if cs_resp.status_code == 200:
                                cs_text = self._read_limited_bytes(cs_resp, self.MAX_CHECKSUM_BYTES).decode("utf-8", errors="replace")
                                expected_sha256 = self.extract_sha256_from_text(cs_text, asset_name or "IMD-SYNOP-Widget.exe")
                        finally:
                            c_fn = getattr(cs_resp, "close", None)
                            if callable(c_fn):
                                c_fn()
                    except Exception:
                        pass

            if not expected_sha256 and release_notes:
                expected_sha256 = self.extract_sha256_from_text(release_notes, asset_name or "IMD-SYNOP-Widget.exe")

            is_newer = self.is_newer_version(tag_name, APP_VERSION)
            res = {
                "success": True,
                "status": "update_available" if is_newer else "up_to_date",
                "current_version": APP_VERSION,
                "latest_version": latest_ver,
                "tag_name": tag_name,
                "update_available": is_newer,
                "is_frozen": bool(getattr(sys, "frozen", False)),
                "download_url": download_url,
                "asset_name": asset_name,
                "asset_size": asset_size,
                "expected_sha256": expected_sha256,
                "release_url": release_html_url,
                "release_notes": release_notes[:400],
                "checked_at_utc": now_utc.isoformat(),
            }
            self.last_result = dict(res)
            self._save_state({"checked_at_utc": now_utc.isoformat(), "etag": new_etag, "last_result": res})
            return res

    def _build_windows_updater_script(self, pid: int, staged_exe: str, target_exe: str) -> str:
        backup_exe = f"{target_exe}.bak"
        target_dir = os.path.dirname(os.path.abspath(target_exe)) or "."
        return (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "SRC={staged_exe}"\r\n'
            f'set "DST={target_exe}"\r\n'
            f'set "BAK={backup_exe}"\r\n'
            'set "PYINSTALLER_RESET_ENVIRONMENT=1"\r\n'
            'set "_PYI_PARENT_PROCESS_LEVEL="\r\n'
            'set "_PYI_APPLICATION_HOME_DIR="\r\n'
            'set "_PYI_ARCHIVE_FILE="\r\n'
            'set "_PYI_SPLASH_IPC="\r\n'
            'set "_MEIPASS="\r\n'
            'set "_MEIPASS2="\r\n'
            "ping -n 4 127.0.0.1 >NUL\r\n"
            "for /L %%i in (1,1,30) do (\r\n"
            '  if exist "%BAK%" del /F /Q "%BAK%" >NUL 2>&1\r\n'
            '  if exist "%DST%" (\r\n'
            '    move /Y "%DST%" "%BAK%" >NUL 2>&1\r\n'
            "    if not errorlevel 1 goto copy_new\r\n"
            "  ) else (\r\n"
            "    goto copy_new\r\n"
            "  )\r\n"
            "  ping -n 2 127.0.0.1 >NUL\r\n"
            ")\r\n"
            'del /F /Q "%~f0" >NUL 2>&1\r\n'
            "exit /b 1\r\n"
            ":copy_new\r\n"
            'copy /Y "%SRC%" "%DST%" >NUL 2>&1\r\n'
            "if errorlevel 1 (\r\n"
            '  if exist "%BAK%" move /Y "%BAK%" "%DST%" >NUL 2>&1\r\n'
            '  del /F /Q "%~f0" >NUL 2>&1\r\n'
            "  exit /b 1\r\n"
            ")\r\n"
            'del /F /Q "%SRC%" >NUL 2>&1\r\n'
            'if exist "%BAK%" del /F /Q "%BAK%" >NUL 2>&1\r\n'
            f'start "" /D "{target_dir}" "%DST%"\r\n'
            'del /F /Q "%~f0" >NUL 2>&1\r\n'
        )

    def stage_update(self, download_url: str = "", expected_sha256: str = "") -> Dict[str, Any]:
        """Downloads and verifies a Windows EXE update to disk without restarting yet."""
        with self._lock:
            is_frozen = bool(getattr(sys, "frozen", False))
            last = self.last_result or {}
            target_url = (download_url or last.get("download_url") or "").strip()
            sha_expected = (expected_sha256 or last.get("expected_sha256") or "").strip().lower()
            release_url = str(last.get("release_url") or SHARE_APP_URL)

            if not is_frozen:
                return {
                    "success": False,
                    "mode": "source",
                    "status": "source_mode",
                    "release_url": release_url,
                    "error": "Running from Python source; update via git pull or download the release EXE.",
                }

            if os.name != "nt":
                return {
                    "success": False,
                    "status": "unsupported_os",
                    "release_url": release_url,
                    "error": "Self-update is only supported on Windows EXE builds.",
                }

            if not self.is_allowed_https_url(target_url):
                return {
                    "success": False,
                    "status": "invalid_url",
                    "release_url": release_url,
                    "error": "No valid HTTPS release asset URL found.",
                }

            os.makedirs(self.updates_dir, exist_ok=True)
            staged_exe = os.path.abspath(os.path.join(self.updates_dir, "IMD-SYNOP-Widget.new.exe"))

            # Reuse already-staged verified binary if SHA-256 matches
            if sha_expected and os.path.exists(staged_exe):
                try:
                    h_existing = hashlib.sha256()
                    sz_existing = 0
                    hdr_existing = b""
                    with open(staged_exe, "rb") as ef:
                        while True:
                            buf = ef.read(65536)
                            if not buf:
                                break
                            if not hdr_existing:
                                hdr_existing = buf[:2]
                            sz_existing += len(buf)
                            h_existing.update(buf)
                    if sz_existing >= self.MIN_BINARY_BYTES and hdr_existing == b"MZ" and h_existing.hexdigest().lower() == sha_expected:
                        self._staged_exe = staged_exe
                        self._staged_sha256 = sha_expected
                        self._staged_size = sz_existing
                        return {
                            "success": True,
                            "status": "staged",
                            "sha256": sha_expected,
                            "size": sz_existing,
                        }
                except Exception:
                    pass

            if os.path.exists(staged_exe):
                try:
                    os.remove(staged_exe)
                except OSError:
                    pass

            try:
                resp = requests.get(
                    target_url,
                    headers={"User-Agent": f"IMD-SYNOP-Widget/{APP_VERSION}"},
                    timeout=30,
                    stream=True,
                )
            except Exception as e:
                return {"success": False, "status": "download_failed", "error": f"Download failed: {e}"}

            hasher = hashlib.sha256()
            total_bytes = 0
            first_chunk = b""
            try:
                if resp.status_code != 200:
                    return {
                        "success": False,
                        "status": "download_failed",
                        "error": f"Download returned HTTP {resp.status_code}",
                    }
                headers = getattr(resp, "headers", None)
                if headers is not None and hasattr(headers, "get"):
                    raw_len = headers.get("Content-Length") or headers.get("content-length")
                    if raw_len is not None and str(raw_len).strip().isdigit():
                        if int(str(raw_len).strip()) > self.MAX_BINARY_BYTES:
                            return {"success": False, "status": "too_large", "error": "Update binary exceeds 150 MB safety cap."}

                with open(staged_exe, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        if not first_chunk:
                            first_chunk = chunk[:2]
                        total_bytes += len(chunk)
                        if total_bytes > self.MAX_BINARY_BYTES:
                            raise ValueError("Update binary exceeds 150 MB safety cap")
                        hasher.update(chunk)
                        f.write(chunk)
            except Exception as e:
                if os.path.exists(staged_exe):
                    try:
                        os.remove(staged_exe)
                    except OSError:
                        pass
                return {"success": False, "status": "download_failed", "error": str(e)}
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()

            if total_bytes < self.MIN_BINARY_BYTES or first_chunk != b"MZ":
                if os.path.exists(staged_exe):
                    try:
                        os.remove(staged_exe)
                    except OSError:
                        pass
                return {
                    "success": False,
                    "status": "invalid_binary",
                    "error": "Downloaded file is not a valid Windows executable.",
                }

            actual_sha256 = hasher.hexdigest().lower()
            if sha_expected and actual_sha256 != sha_expected:
                if os.path.exists(staged_exe):
                    try:
                        os.remove(staged_exe)
                    except OSError:
                        pass
                return {
                    "success": False,
                    "status": "checksum_mismatch",
                    "error": "SHA-256 verification failed; update aborted.",
                }

            self._staged_exe = staged_exe
            self._staged_sha256 = actual_sha256
            self._staged_size = total_bytes
            return {
                "success": True,
                "status": "staged",
                "sha256": actual_sha256,
                "size": total_bytes,
            }

    def apply_staged_update(self) -> Dict[str, Any]:
        """Swaps the verified staged EXE over the current executable and relaunches."""
        with self._lock:
            staged_exe = self._staged_exe or os.path.abspath(os.path.join(self.updates_dir, "IMD-SYNOP-Widget.new.exe"))
            if not getattr(sys, "frozen", False) or os.name != "nt" or not os.path.exists(staged_exe):
                return {"success": False, "status": "not_staged", "error": "No staged update ready."}

            target_exe = os.path.abspath(sys.executable)
            updater_cmd = os.path.abspath(os.path.join(self.updates_dir, "apply_update.cmd"))
            script_text = self._build_windows_updater_script(os.getpid(), staged_exe, target_exe)
            with open(updater_cmd, "w", encoding="utf-8") as f:
                f.write(script_text)

            # Use CREATE_NO_WINDOW without DETACHED_PROCESS so cmd.exe and child commands never spawn visible consoles.
            # Strip PyInstaller onefile env vars so the relaunched EXE unpacks cleanly instead of reusing the exiting _MEI dir.
            clean_env = os.environ.copy()
            for pyi_var in (
                "_PYI_PARENT_PROCESS_LEVEL",
                "_PYI_APPLICATION_HOME_DIR",
                "_PYI_ARCHIVE_FILE",
                "_PYI_SPLASH_IPC",
                "_MEIPASS",
                "_MEIPASS2",
            ):
                clean_env.pop(pyi_var, None)
            clean_env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
            startupinfo.wShowWindow = 0
            subprocess.Popen(
                ["cmd.exe", "/c", updater_cmd],
                cwd=self.updates_dir,
                env=clean_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=startupinfo,
                creationflags=creation_flags,
                close_fds=True,
            )

            def _force_exit():
                os._exit(0)

            def _exit_for_update():
                global _widget_window, _instance_mutex
                _window_closing.set()
                _stop_taskbar_watchdog()
                threading.Timer(1.5, _force_exit).start()
                try:
                    if _instance_mutex and _CloseHandle is not None:
                        _CloseHandle(_instance_mutex)
                        _instance_mutex = None
                except Exception:
                    pass
                try:
                    if _widget_window is not None:
                        _widget_window.destroy()
                except Exception:
                    pass
                os._exit(0)

            threading.Timer(0.25, _exit_for_update).start()
            return {
                "success": True,
                "status": "applying",
                "sha256": self._staged_sha256,
                "size": self._staged_size,
            }

    def download_and_apply_update(self, download_url: str = "", expected_sha256: str = "") -> Dict[str, Any]:
        staged = self.stage_update(download_url=download_url, expected_sha256=expected_sha256)
        if not staged.get("success"):
            return staged
        return self.apply_staged_update()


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
SW_SHOWNOACTIVATE = 4
SW_RESTORE = 9
GW_HWNDPREV = 3
ERROR_ALREADY_EXISTS = 183
WM_CLOSE = 0x0010
WM_CANCELMODE = 0x001F
WM_NCLBUTTONDOWN = 0x00A1
WM_LBUTTONUP = 0x0202
HTCAPTION = 2
VK_LBUTTON = 0x01
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2
DARK_BORDER_BGR = 0x001A1614  # #14161A in COLORREF BGR
LIGHT_BORDER_BGR = 0x00E8E2DC  # #DCE2E8 in COLORREF BGR
GLASS_BORDER_BGR = 0x004A3424  # #24344A in COLORREF BGR
MINIMAL_BORDER_BGR = 0x000E0C0B  # #0B0C0E in COLORREF BGR
MONITOR_DEFAULTTONEAREST = 2
MDT_EFFECTIVE_DPI = 0
TASKBAR_WINDOW_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd")


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except Exception:
        _dwmapi = None
    try:
        _shcore = ctypes.WinDLL("shcore", use_last_error=True)
    except Exception:
        _shcore = None

    _CreateMutexW = _kernel32.CreateMutexW
    _CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _CreateMutexW.restype = wintypes.HANDLE

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _FindWindowW = _user32.FindWindowW
    _FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _FindWindowW.restype = wintypes.HWND

    _ShowWindow = _user32.ShowWindow
    _ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _ShowWindow.restype = wintypes.BOOL

    _SetForegroundWindow = _user32.SetForegroundWindow
    _SetForegroundWindow.argtypes = [wintypes.HWND]
    _SetForegroundWindow.restype = wintypes.BOOL

    _GetWindowLongPtrW = _user32.GetWindowLongPtrW
    _GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _GetWindowLongPtrW.restype = ctypes.c_ssize_t

    _SetWindowLongPtrW = _user32.SetWindowLongPtrW
    _SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    _SetWindowLongPtrW.restype = ctypes.c_ssize_t

    _SetLayeredWindowAttributes = _user32.SetLayeredWindowAttributes
    _SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
    _SetLayeredWindowAttributes.restype = wintypes.BOOL

    _GetDpiForWindow = _user32.GetDpiForWindow
    _GetDpiForWindow.argtypes = [wintypes.HWND]
    _GetDpiForWindow.restype = wintypes.UINT

    _GetWindowRect = _user32.GetWindowRect
    _GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _GetWindowRect.restype = wintypes.BOOL

    _MonitorFromPoint = _user32.MonitorFromPoint
    _MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    _MonitorFromPoint.restype = wintypes.HMONITOR

    _MonitorFromWindow = _user32.MonitorFromWindow
    _MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _MonitorFromWindow.restype = wintypes.HMONITOR

    _GetMonitorInfoW = _user32.GetMonitorInfoW
    _GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
    _GetMonitorInfoW.restype = wintypes.BOOL

    _GetWindow = _user32.GetWindow
    _GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
    _GetWindow.restype = wintypes.HWND

    _GetClassNameW = _user32.GetClassNameW
    _GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _GetClassNameW.restype = ctypes.c_int

    _GetForegroundWindow = _user32.GetForegroundWindow
    _GetForegroundWindow.argtypes = []
    _GetForegroundWindow.restype = wintypes.HWND

    _IsIconic = _user32.IsIconic
    _IsIconic.argtypes = [wintypes.HWND]
    _IsIconic.restype = wintypes.BOOL

    _IsWindowVisible = _user32.IsWindowVisible
    _IsWindowVisible.argtypes = [wintypes.HWND]
    _IsWindowVisible.restype = wintypes.BOOL

    _ReleaseCapture = _user32.ReleaseCapture
    _ReleaseCapture.argtypes = []
    _ReleaseCapture.restype = wintypes.BOOL

    _GetAsyncKeyState = _user32.GetAsyncKeyState
    _GetAsyncKeyState.argtypes = [ctypes.c_int]
    _GetAsyncKeyState.restype = ctypes.c_short

    _GetCursorPos = _user32.GetCursorPos
    _GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _GetCursorPos.restype = wintypes.BOOL

    _GetFocus = _user32.GetFocus
    _GetFocus.argtypes = []
    _GetFocus.restype = wintypes.HWND

    _WindowFromPoint = _user32.WindowFromPoint
    _WindowFromPoint.argtypes = [wintypes.POINT]
    _WindowFromPoint.restype = wintypes.HWND

    _SetWindowPos = _user32.SetWindowPos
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

    _SendMessageW = _user32.SendMessageW
    _SendMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    _SendMessageW.restype = ctypes.c_ssize_t

    _PostMessageW = _user32.PostMessageW
    _PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    _PostMessageW.restype = wintypes.BOOL

    _CreateRoundRectRgn = _gdi32.CreateRoundRectRgn
    _CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    _CreateRoundRectRgn.restype = wintypes.HRGN

    _DeleteObject = _gdi32.DeleteObject
    _DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _DeleteObject.restype = wintypes.BOOL

    _SetWindowRgn = _user32.SetWindowRgn
    _SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    _SetWindowRgn.restype = ctypes.c_int

    if _dwmapi is not None:
        _DwmSetWindowAttribute = _dwmapi.DwmSetWindowAttribute
        _DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        _DwmSetWindowAttribute.restype = ctypes.c_long
    else:
        _DwmSetWindowAttribute = None

    if _shcore is not None:
        _GetDpiForMonitor = _shcore.GetDpiForMonitor
        _GetDpiForMonitor.argtypes = [
            wintypes.HMONITOR,
            ctypes.c_int,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT),
        ]
        _GetDpiForMonitor.restype = ctypes.c_long
    else:
        _GetDpiForMonitor = None
else:
    _kernel32 = _user32 = _gdi32 = _dwmapi = _shcore = None
    _CreateMutexW = _CloseHandle = _FindWindowW = _ShowWindow = _SetForegroundWindow = None
    _GetWindowLongPtrW = _SetWindowLongPtrW = _SetLayeredWindowAttributes = None
    _GetDpiForWindow = _GetWindowRect = _MonitorFromPoint = _MonitorFromWindow = _GetMonitorInfoW = _ReleaseCapture = None
    _GetWindow = _GetClassNameW = _GetForegroundWindow = _IsIconic = _IsWindowVisible = None
    _GetAsyncKeyState = _GetCursorPos = _GetFocus = _WindowFromPoint = None
    _SetWindowPos = _SendMessageW = _PostMessageW = _CreateRoundRectRgn = _DeleteObject = _SetWindowRgn = None
    _DwmSetWindowAttribute = _GetDpiForMonitor = None

_widget_window: Optional[webview.Window] = None
_suppress_pos_save_until: float = 0.0
_instance_mutex: Optional[int] = None
_mode_lock = threading.RLock()
_mode_transition_seq: int = 0
_is_compact_mode: bool = False
_window_closing = threading.Event()
_taskbar_watchdog_timer: Any = None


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


def get_dpi_scale_for_hwnd(hwnd: int) -> float:
    """Returns the DPI scale factor for a Win32 HWND (defaults to 1.0)."""
    if os.name == "nt" and hwnd and _GetDpiForWindow is not None:
        try:
            dpi = _GetDpiForWindow(wintypes.HWND(hwnd))
            if dpi:
                return dpi / 96.0
        except Exception:
            pass
    return 1.0


def get_dpi_scale_for_point(x_phys: int, y_phys: int, fallback_hwnd: int = 0) -> float:
    """Queries effective monitor DPI scale at physical screen point (x_phys, y_phys)."""
    if os.name == "nt" and _MonitorFromPoint is not None and _GetDpiForMonitor is not None:
        try:
            hmon = _MonitorFromPoint(wintypes.POINT(int(x_phys), int(y_phys)), MONITOR_DEFAULTTONEAREST)
            if hmon:
                dpi_x = wintypes.UINT(0)
                dpi_y = wintypes.UINT(0)
                hr = _GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
                if hr == 0 and dpi_x.value:
                    return dpi_x.value / 96.0
        except Exception:
            pass
    return get_dpi_scale_for_hwnd(fallback_hwnd)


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
    if os.name == "nt" and _FindWindowW is not None:
        try:
            hwnd = _FindWindowW(None, "IMD SYNOP SLA Widget")
            if hwnd:
                return int(hwnd)
        except Exception:
            pass
    return 0


def apply_window_chrome(theme: Optional[str] = None) -> None:
    """Removes white DWM/WinForms frame border and applies rounded theme-matched chrome."""
    if os.name != "nt":
        return
    if theme is None:
        try:
            theme = str(backend_instance.load_ui_settings().get("theme", "dark")).lower()
        except Exception:
            theme = "dark"
    if theme not in VALID_THEMES:
        theme = "dark"

    if theme == "light":
        rgb = (244, 246, 250)
        border_bgr = LIGHT_BORDER_BGR
    elif theme == "glass":
        rgb = (18, 26, 44)
        border_bgr = GLASS_BORDER_BGR
    elif theme == "minimal":
        rgb = (11, 12, 14)
        border_bgr = MINIMAL_BORDER_BGR
    else:
        rgb = (20, 22, 26)
        border_bgr = DARK_BORDER_BGR

    if _widget_window:
        try:
            import webview.platforms.winforms as wf
            from System import Action
            from System.Drawing import Color
            inst = wf.BrowserView.instances.get(_widget_window.uid)
            if inst:
                def _style_form():
                    try:
                        inst.BackColor = Color.FromArgb(*rgb)
                        inst.ShowInTaskbar = True
                    except Exception:
                        pass
                inst.BeginInvoke(Action(_style_form))
        except Exception:
            pass
    hwnd = get_widget_hwnd()
    ensure_taskbar_appwindow_style(hwnd)
    if hwnd and _DwmSetWindowAttribute is not None:
        try:
            corner_pref = ctypes.c_int(DWMWCP_ROUND)
            _DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(DWMWA_WINDOW_CORNER_PREFERENCE),
                ctypes.byref(corner_pref),
                ctypes.sizeof(corner_pref),
            )
            border_col = wintypes.DWORD(border_bgr)
            _DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(DWMWA_BORDER_COLOR),
                ctypes.byref(border_col),
                ctypes.sizeof(border_col),
            )
        except Exception as e:
            logger.debug(f"DwmSetWindowAttribute skipped: {e}")


def apply_capsule_region(is_capsule: bool, width_phys: Optional[int] = None, height_phys: Optional[int] = None) -> None:
    """Clips the Win32 HWND into a true stadium/capsule shape when minimized, or restores full corners."""
    if os.name != "nt" or _SetWindowRgn is None:
        return
    hwnd = get_widget_hwnd()
    if not hwnd:
        return
    try:
        if is_capsule:
            w_phys = width_phys or 0
            h_phys = height_phys or 0
            if (w_phys <= 0 or h_phys <= 0) and _GetWindowRect is not None:
                rect = wintypes.RECT()
                if _GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                    w_phys = max(1, rect.right - rect.left)
                    h_phys = max(1, rect.bottom - rect.top)
            if w_phys > 0 and h_phys > 0 and _CreateRoundRectRgn is not None:
                hrgn = _CreateRoundRectRgn(0, 0, w_phys + 1, h_phys + 1, h_phys, h_phys)
                if hrgn:
                    if _SetWindowRgn(wintypes.HWND(hwnd), hrgn, True) == 0 and _DeleteObject is not None:
                        _DeleteObject(hrgn)
        else:
            _SetWindowRgn(wintypes.HWND(hwnd), None, True)
    except Exception as e:
        logger.debug(f"apply_capsule_region skipped: {e}")


def get_mode_pos_keys(is_compact: bool) -> tuple[str, str]:
    """Returns the settings keys storing the window coordinates for compact vs full mode."""
    return ("capsule_x", "capsule_y") if is_compact else ("window_x", "window_y")


def get_current_window_pos() -> Optional[tuple[int, int]]:
    """Reads the current top-left position in physical screen pixels (Windows) or logical coords."""
    if os.name == "nt" and _GetWindowRect is not None:
        hwnd = get_widget_hwnd()
        if hwnd:
            try:
                rect = wintypes.RECT()
                if _GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                    if rect.left > -30000 and rect.top > -30000:
                        return int(rect.left), int(rect.top)
            except Exception:
                pass
    if _widget_window:
        try:
            x, y = _widget_window.x, _widget_window.y
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) and x > -30000 and y > -30000:
                return int(round(x)), int(round(y))
        except Exception:
            pass
    return None


def _get_monitor_screens() -> list[tuple[int, int, int, int]]:
    screens = []
    try:
        for s in (webview.screens or []):
            s_scale = float(getattr(s, "scale", 1.0) or 1.0) if os.name == "nt" else 1.0
            sx = int(round(float(getattr(s, "x", 0)) * s_scale))
            sy = int(round(float(getattr(s, "y", 0)) * s_scale))
            sw = int(round(float(getattr(s, "width", 1920)) * s_scale))
            sh = int(round(float(getattr(s, "height", 1080)) * s_scale))
            if sw > 0 and sh > 0:
                screens.append((sx, sy, sw, sh))
    except Exception:
        pass
    return screens or [(0, 0, 1920, 1080)]


def _pick_monitor_for_point(cx: float, cy: float, screens: list[tuple[int, int, int, int]]) -> tuple[int, int, int, int]:
    best = screens[0]
    best_dist = float("inf")
    for sx, sy, sw, sh in screens:
        nx = max(sx, min(cx, sx + sw))
        ny = max(sy, min(cy, sy + sh))
        dist = (cx - nx) ** 2 + (cy - ny) ** 2
        if dist < best_dist:
            best_dist = dist
            best = (sx, sy, sw, sh)
    return best


def resolve_capsule_transition_position(
    cur_pos: tuple[int, int],
    cur_w: int,
    cur_h: int,
    next_w: int,
    next_h: int,
) -> tuple[int, int]:
    """Anchors capsule hover expand/shrink to the nearest horizontal & vertical screen edges."""
    cur_x, cur_y = int(round(cur_pos[0])), int(round(cur_pos[1]))
    scale = get_dpi_scale_for_point(cur_x, cur_y, get_widget_hwnd()) if os.name == "nt" else 1.0
    cur_pw = max(1, int(round(cur_w * scale)))
    cur_ph = max(1, int(round(cur_h * scale)))
    next_pw = max(1, int(round(next_w * scale)))
    next_ph = max(1, int(round(next_h * scale)))

    cx = cur_x + cur_pw / 2.0
    cy = cur_y + cur_ph / 2.0
    sx, sy, sw, sh = _pick_monitor_for_point(cx, cy, _get_monitor_screens())

    next_x = (cur_x + cur_pw - next_pw) if cx >= (sx + sw / 2.0) else cur_x
    next_y = (cur_y + cur_ph - next_ph) if cy >= (sy + sh / 2.0) else cur_y
    next_x = max(sx, min(next_x, sx + max(0, sw - next_pw)))
    next_y = max(sy, min(next_y, sy + max(0, sh - next_ph)))
    return int(next_x), int(next_y)


def resolve_target_position(ui: Dict[str, Any], is_compact: bool, target_w: int, target_h: int) -> tuple[int, int]:
    """Resolves and clamps saved (or default) window coordinates in physical screen pixels."""
    screens = _get_monitor_screens()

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
        scale = get_dpi_scale_for_point(raw_x, raw_y, get_widget_hwnd()) if os.name == "nt" else 1.0
        phys_w = max(1, int(round(target_w * scale)))
        phys_h = max(1, int(round(target_h * scale)))
        sx, sy, sw, sh = _pick_monitor_for_point(raw_x + phys_w / 2.0, raw_y + phys_h / 2.0, screens)
        pos_x = max(sx, min(raw_x, sx + max(0, sw - phys_w)))
        pos_y = max(sy, min(raw_y, sy + max(0, sh - phys_h)))
        return int(pos_x), int(pos_y)

    sx, sy, sw, sh = screens[0]
    scale = get_dpi_scale_for_point(sx, sy, get_widget_hwnd()) if os.name == "nt" else 1.0
    phys_w = max(1, int(round(target_w * scale)))
    phys_h = max(1, int(round(target_h * scale)))
    default_x = sx + max(20, sw - phys_w - 24)
    default_y = sy + max(20, sh - phys_h - 54)
    return int(default_x), int(default_y)


def apply_window_geometry(
    target_w: int,
    target_h: int,
    is_capsule: bool,
    target_x: Optional[int] = None,
    target_y: Optional[int] = None,
) -> bool:
    """Moves/resizes window using physical screen coordinates (target_x, target_y) and DPI-scaled logical size."""
    global _suppress_pos_save_until
    if os.name != "nt":
        return False
    _suppress_pos_save_until = time.monotonic() + 0.50
    if _widget_window:
        try:
            import webview.platforms.winforms as wf
            from System import Action
            from System.Drawing import Point, Size
            inst = wf.BrowserView.instances.get(_widget_window.uid)
            if inst:
                def _apply_size():
                    global _suppress_pos_save_until
                    _suppress_pos_save_until = time.monotonic() + 0.45
                    try:
                        hwnd = int(inst.Handle.ToInt64())
                        inst.MinimumSize = Size(1, 1)
                        if target_x is not None and target_y is not None:
                            inst.Location = Point(int(target_x), int(target_y))
                            scale = get_dpi_scale_for_point(int(target_x), int(target_y), hwnd)
                        else:
                            scale = get_dpi_scale_for_hwnd(hwnd)
                        phys_w = max(1, int(round(target_w * scale)))
                        phys_h = max(1, int(round(target_h * scale)))
                        inst.Size = Size(phys_w, phys_h)
                        apply_capsule_region(is_capsule, phys_w, phys_h)
                    except Exception as ex:
                        logger.warning(f"WinForms capsule resize error: {ex}")

                inst.BeginInvoke(Action(_apply_size))
                return True
        except Exception as e:
            logger.warning(f"WinForms BeginInvoke resize fallback: {e}")

    hwnd = get_widget_hwnd()
    if hwnd and _SetWindowPos is not None:
        try:
            flags = SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
            if target_x is None or target_y is None:
                flags |= SWP_NOMOVE
                tx, ty = 0, 0
                scale = get_dpi_scale_for_hwnd(hwnd)
            else:
                tx, ty = int(target_x), int(target_y)
                scale = get_dpi_scale_for_point(tx, ty, hwnd)
            phys_w = max(1, int(round(target_w * scale)))
            phys_h = max(1, int(round(target_h * scale)))
            _SetWindowPos(wintypes.HWND(hwnd), 0, tx, ty, phys_w, phys_h, flags)
            apply_capsule_region(is_capsule, phys_w, phys_h)
            return True
        except Exception as ex:
            logger.warning(f"Win32 capsule resize error: {ex}")
    return False


def ensure_taskbar_appwindow_style(hwnd: int) -> None:
    """Ensures the window keeps WS_EX_APPWINDOW (and never WS_EX_TOOLWINDOW) so it stays in the taskbar."""
    if os.name != "nt" or not hwnd or _GetWindowLongPtrW is None or _SetWindowLongPtrW is None:
        return
    try:
        ex_style = int(_GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE))
        desired = (ex_style | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW
        if desired != ex_style:
            _SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, desired)
    except Exception as e:
        logger.debug(f"ensure_taskbar_appwindow_style skipped: {e}")


def is_fullscreen_app_on_monitor(hwnd: int) -> bool:
    """Returns True when an unrelated foreground app fills the monitor containing hwnd."""
    if (
        os.name != "nt"
        or not hwnd
        or _GetForegroundWindow is None
        or _GetWindowRect is None
        or _MonitorFromWindow is None
        or _GetMonitorInfoW is None
    ):
        return False
    try:
        fg = int(_GetForegroundWindow() or 0)
        if not fg or fg == hwnd:
            return False
        if _GetClassNameW is not None:
            cls_buf = ctypes.create_unicode_buffer(64)
            if _GetClassNameW(wintypes.HWND(fg), cls_buf, 64) > 0:
                if cls_buf.value in (
                    "Progman",
                    "WorkerW",
                    "Shell_TrayWnd",
                    "Shell_SecondaryTrayWnd",
                    "TaskListThumbnailWnd",
                    "NotifyIconOverflowWindow",
                ):
                    return False
        fg_rect = wintypes.RECT()
        if not _GetWindowRect(wintypes.HWND(fg), ctypes.byref(fg_rect)):
            return False
        hmon_widget = _MonitorFromWindow(wintypes.HWND(hwnd), MONITOR_DEFAULTTONEAREST)
        hmon_fg = _MonitorFromWindow(wintypes.HWND(fg), MONITOR_DEFAULTTONEAREST)
        if not hmon_widget or not hmon_fg or hmon_widget != hmon_fg:
            return False
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not _GetMonitorInfoW(hmon_widget, ctypes.byref(mi)):
            return False
        mr = mi.rcMonitor
        return (
            fg_rect.left <= mr.left
            and fg_rect.top <= mr.top
            and fg_rect.right >= mr.right
            and fg_rect.bottom >= mr.bottom
        )
    except Exception:
        return False


def is_taskbar_above_hwnd(hwnd: int) -> bool:
    """Returns True if Windows Shell taskbar window(s) sit higher in z-order than hwnd."""
    if os.name != "nt" or not hwnd or _GetWindow is None or _GetClassNameW is None:
        return False
    try:
        cur = _GetWindow(wintypes.HWND(hwnd), GW_HWNDPREV)
        buf = ctypes.create_unicode_buffer(64)
        steps = 0
        while cur and steps < 128:
            if _GetClassNameW(cur, buf, 64) > 0 and buf.value in TASKBAR_WINDOW_CLASSES:
                return True
            cur = _GetWindow(cur, GW_HWNDPREV)
            steps += 1
    except Exception:
        pass
    return False


def ensure_capsule_above_taskbar(force: bool = False) -> bool:
    """Keeps the minimized capsule visible above the Windows taskbar without stealing focus."""
    if os.name != "nt" or not _is_compact_mode or _window_closing.is_set():
        return False
    hwnd = get_widget_hwnd()
    if not hwnd or _SetWindowPos is None:
        return False
    if is_fullscreen_app_on_monitor(hwnd):
        return False

    ensure_taskbar_appwindow_style(hwnd)

    needs_restore = False
    if _IsIconic is not None and _IsIconic(wintypes.HWND(hwnd)):
        needs_restore = True
    elif _IsWindowVisible is not None and not _IsWindowVisible(wintypes.HWND(hwnd)):
        needs_restore = True

    if needs_restore and _ShowWindow is not None:
        _ShowWindow(wintypes.HWND(hwnd), SW_SHOWNOACTIVATE)
        apply_capsule_region(True)

    lost_topmost = False
    if _GetWindowLongPtrW is not None:
        ex_style = int(_GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE))
        if not (ex_style & WS_EX_TOPMOST):
            lost_topmost = True

    if force or needs_restore or lost_topmost or is_taskbar_above_hwnd(hwnd):
        _SetWindowPos(
            wintypes.HWND(hwnd),
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        return True
    return False


def _stop_taskbar_watchdog() -> None:
    """Stops the WinForms taskbar z-order watchdog timer during shutdown."""
    global _taskbar_watchdog_timer
    timer = _taskbar_watchdog_timer
    _taskbar_watchdog_timer = None
    if timer is not None:
        try:
            timer.Stop()
            timer.Dispose()
        except Exception:
            pass


def _start_taskbar_watchdog() -> None:
    """Starts a lightweight UI-thread timer that keeps compact capsule above the taskbar."""
    global _taskbar_watchdog_timer
    if os.name != "nt" or not _widget_window or _window_closing.is_set():
        return
    try:
        import webview.platforms.winforms as wf
        from System import Action, EventHandler
        import System.Windows.Forms as WinForms
        inst = wf.BrowserView.instances.get(_widget_window.uid)
        if not inst:
            return

        def _init_timer():
            global _taskbar_watchdog_timer
            try:
                if _taskbar_watchdog_timer is not None or _window_closing.is_set():
                    return
                timer = WinForms.Timer()
                timer.Interval = 200

                def _on_tick(_sender, _args):
                    ensure_capsule_above_taskbar(force=False)

                timer.Tick += EventHandler(_on_tick)
                timer.Start()
                _taskbar_watchdog_timer = timer
            except Exception as ex:
                logger.debug(f"Taskbar watchdog init skipped: {ex}")

        inst.BeginInvoke(Action(_init_timer))
    except Exception as ex:
        logger.debug(f"Taskbar watchdog setup skipped: {ex}")


def apply_topmost_state(topmost: bool, ensure_visible: bool = False) -> None:
    """Applies always-on-top z-order (and optionally un-minimizes/shows) on the floating window."""
    if os.name != "nt" or _window_closing.is_set():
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
                        hwnd_form = int(inst.Handle.ToInt64())
                        inst.ShowInTaskbar = True
                        ensure_taskbar_appwindow_style(hwnd_form)
                        if ensure_visible:
                            if inst.WindowState == WinForms.FormWindowState.Minimized:
                                if _ShowWindow is not None and hwnd_form:
                                    _ShowWindow(wintypes.HWND(hwnd_form), SW_SHOWNOACTIVATE)
                                else:
                                    inst.WindowState = WinForms.FormWindowState.Normal
                            if not inst.Visible:
                                if _ShowWindow is not None and hwnd_form:
                                    _ShowWindow(wintypes.HWND(hwnd_form), SW_SHOWNOACTIVATE)
                                else:
                                    inst.Show()
                        inst.TopMost = bool(topmost)
                        if topmost:
                            inst.BringToFront()
                        if _SetWindowPos is not None and hwnd_form:
                            target = HWND_TOPMOST if topmost else HWND_NOTOPMOST
                            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                            if ensure_visible:
                                flags |= SWP_SHOWWINDOW
                            _SetWindowPos(wintypes.HWND(hwnd_form), target, 0, 0, 0, 0, flags)
                    except Exception as ex:
                        logger.debug(f"WinForms TopMost update skipped: {ex}")
                inst.BeginInvoke(Action(_apply_topmost))
                return
        except Exception as e:
            logger.warning(f"WinForms BeginInvoke TopMost error: {e}")

    hwnd = get_widget_hwnd()
    if hwnd and _SetWindowPos is not None:
        try:
            ensure_taskbar_appwindow_style(hwnd)
            target = HWND_TOPMOST if topmost else HWND_NOTOPMOST
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
            if ensure_visible:
                flags |= SWP_SHOWWINDOW
            _SetWindowPos(wintypes.HWND(hwnd), target, 0, 0, 0, 0, flags)
        except Exception as e:
            logger.warning(f"Win32 SetWindowPos error: {e}")


def focus_existing_instance(ui: Dict[str, Any], find_timeout: float = 2.0) -> bool:
    """Prevents duplicate WebView2 lock launches and surfaces any already-running instance."""
    global _instance_mutex
    if os.name != "nt" or _CreateMutexW is None:
        return False
    try:
        ctypes.set_last_error(0)
        handle = _CreateMutexW(None, False, "Local\\IMDSynopSLAWidgetSingleInstance")
        last_err = ctypes.get_last_error()
        if last_err == ERROR_ALREADY_EXISTS:
            if handle and _CloseHandle is not None:
                _CloseHandle(handle)
            hwnd = 0
            deadline = time.monotonic() + max(0.0, find_timeout)
            while time.monotonic() < deadline and _FindWindowW is not None:
                hwnd = _FindWindowW(None, "IMD SYNOP SLA Widget")
                if hwnd:
                    break
                time.sleep(0.1)
            if hwnd and _ShowWindow is not None and _SetWindowPos is not None and _SetForegroundWindow is not None:
                _ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
                want_top = bool(ui.get("is_compact") or ui.get("is_pinned", True))
                target = HWND_TOPMOST if want_top else HWND_TOP
                _SetWindowPos(
                    wintypes.HWND(hwnd),
                    target,
                    0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
                )
                _SetForegroundWindow(wintypes.HWND(hwnd))
            return True
        _instance_mutex = handle
    except Exception as e:
        logger.debug(f"Single-instance mutex check skipped: {e}")
    return False


class WidgetAPI:
    """JS API exposed to the frontend inside pywebview."""

    def __init__(self):
        ui = backend_instance.load_ui_settings()
        self.is_pinned: bool = bool(ui.get("is_pinned", True))
        self.is_compact: bool = bool(ui.get("is_compact", False))
        self.capsule_auto_shrink: bool = bool(ui.get("capsule_auto_shrink", True))
        self.is_capsule_expanded: bool = False
        self.full_height: int = 432
        self.compact_height: int = 38
        self.width: int = 350
        self.compact_width: int = 310
        self.micro_width: int = 134
        self.micro_height: int = 32

    def current_capsule_size(self) -> tuple[int, int]:
        if not self.capsule_auto_shrink or self.is_capsule_expanded:
            return self.compact_width, self.compact_height
        return self.micro_width, self.micro_height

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

        def _notify_drag_end() -> None:
            if _widget_window is not None:
                try:
                    _widget_window.evaluate_js("window.__onNativeDragEnd && window.__onNativeDragEnd()")
                except Exception:
                    pass

        if _widget_window:
            try:
                import webview.platforms.winforms as wf
                from System import Action
                inst = wf.BrowserView.instances.get(_widget_window.uid)
                if inst:
                    def _do_drag():
                        child_hwnd = 0
                        try:
                            if _GetAsyncKeyState is not None and not (_GetAsyncKeyState(VK_LBUTTON) & 0x8000):
                                return
                            hwnd = int(inst.Handle.ToInt64())
                            lparam = 0
                            if _GetCursorPos is not None:
                                pt = wintypes.POINT()
                                if _GetCursorPos(ctypes.byref(pt)):
                                    lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
                                    if _WindowFromPoint is not None:
                                        child_hwnd = int(_WindowFromPoint(pt) or 0)
                            if not child_hwnd and _GetFocus is not None:
                                child_hwnd = int(_GetFocus() or 0)
                            if _ReleaseCapture is not None:
                                _ReleaseCapture()
                            _SendMessageW(wintypes.HWND(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, lparam)
                        except Exception as ex:
                            logger.warning(f"Native drag failed: {ex}")
                        finally:
                            if _ReleaseCapture is not None:
                                try:
                                    _ReleaseCapture()
                                except Exception:
                                    pass
                            if child_hwnd and _PostMessageW is not None:
                                try:
                                    _PostMessageW(wintypes.HWND(child_hwnd), WM_CANCELMODE, 0, 0)
                                    _PostMessageW(wintypes.HWND(child_hwnd), WM_LBUTTONUP, 0, -1)
                                except Exception:
                                    pass
                            ensure_capsule_above_taskbar(force=True)
                            threading.Thread(target=_notify_drag_end, daemon=True).start()
                    inst.BeginInvoke(Action(_do_drag))
                    return
            except Exception as e:
                logger.warning(f"WinForms drag dispatch error: {e}")
        hwnd = get_widget_hwnd()
        if hwnd and _PostMessageW is not None:
            try:
                if _GetAsyncKeyState is not None and not (_GetAsyncKeyState(VK_LBUTTON) & 0x8000):
                    return
                lparam = 0
                if _GetCursorPos is not None:
                    pt = wintypes.POINT()
                    if _GetCursorPos(ctypes.byref(pt)):
                        lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
                if _ReleaseCapture is not None:
                    _ReleaseCapture()
                _PostMessageW(wintypes.HWND(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, lparam)
            except Exception:
                pass

    def set_opacity(self, percent: int, persist: bool = True) -> None:
        """Applies OS-level window translucency cleanly and persists it to disk."""
        pct = max(30, min(100, int(percent)))
        if persist:
            backend_instance.save_ui_settings({"opacity": pct})
        if os.name != "nt" or _GetWindowLongPtrW is None or _SetWindowLongPtrW is None or _SetLayeredWindowAttributes is None:
            return
        try:
            alpha = int(round((pct / 100.0) * 255))
            hwnd = get_widget_hwnd()
            if hwnd:
                style = _GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE)
                if not (style & WS_EX_LAYERED):
                    _SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, style | WS_EX_LAYERED)
                _SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, alpha, LWA_ALPHA)
        except Exception as e:
            logger.debug(f"set_opacity skipped: {e}")

    def set_theme(self, theme: str) -> str:
        """Validates, applies, and persists widget visual theme ('dark', 'light', or 'glass')."""
        val = str(theme or "dark").strip().lower()
        if val not in VALID_THEMES:
            val = "dark"
        backend_instance.save_ui_settings({"theme": val})
        apply_window_chrome(val)
        return val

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

    def set_acknowledged_box_issues(self, payload_json: str) -> str:
        """Persists acknowledged station box issue keys for the current UTC day."""
        try:
            parsed = json.loads(payload_json or "{}")
            today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            req_date = str(parsed.get("date_utc") or "").strip() or today_utc
            raw_keys = parsed.get("keys") if req_date == today_utc and isinstance(parsed.get("keys"), list) else []
            cleaned = {
                "date_utc": today_utc,
                "keys": sorted({str(k) for k in raw_keys if isinstance(k, str) and k.strip()})[:500],
            }
            backend_instance.save_ui_settings({"acknowledged_box_issues": cleaned})
            return json.dumps({"success": True, "acknowledged_box_issues": cleaned})
        except Exception as e:
            logger.error(f"Error saving acknowledged box issues: {e}")
            return json.dumps({"success": False, "error": str(e)})

    def toggle_pin(self) -> bool:
        """Toggles always-on-top behavior asynchronously without blocking the UI thread."""
        self.is_pinned = not self.is_pinned
        pinned = self.is_pinned
        backend_instance.save_ui_settings({"is_pinned": pinned})
        apply_topmost_state(bool(self.is_compact or pinned))
        return self.is_pinned

    def set_capsule_expanded(self, expanded: bool) -> bool:
        """Expands/shrinks the compact capsule between Micro and Regular sizes while preserving screen-edge anchoring."""
        global _suppress_pos_save_until, _mode_transition_seq
        with _mode_lock:
            if not self.is_compact:
                self.is_capsule_expanded = False
                return False
            want = True if not self.capsule_auto_shrink else bool(expanded)
            if want == self.is_capsule_expanded:
                return self.is_capsule_expanded
            old_w, old_h = self.current_capsule_size()
            self.is_capsule_expanded = want
            new_w, new_h = self.current_capsule_size()
            _mode_transition_seq += 1
            _suppress_pos_save_until = time.monotonic() + 0.60
            cur_pos = get_current_window_pos()
            if cur_pos is not None:
                next_x, next_y = resolve_capsule_transition_position(cur_pos, old_w, old_h, new_w, new_h)
            else:
                ui = backend_instance.load_ui_settings()
                next_x, next_y = resolve_target_position(ui, True, new_w, new_h)
            apply_window_geometry(new_w, new_h, True, target_x=next_x, target_y=next_y)
            ensure_capsule_above_taskbar(force=False)
            return self.is_capsule_expanded

    def set_capsule_auto_shrink(self, enabled: bool) -> bool:
        """Persists idle micro-capsule auto-shrink preference and updates active capsule size."""
        global _suppress_pos_save_until, _mode_transition_seq
        val = bool(enabled)
        with _mode_lock:
            old_w, old_h = self.current_capsule_size()
            self.capsule_auto_shrink = val
            backend_instance.save_ui_settings({"capsule_auto_shrink": val})
            if self.is_compact:
                self.is_capsule_expanded = not val
                new_w, new_h = self.current_capsule_size()
                if (new_w, new_h) != (old_w, old_h):
                    _mode_transition_seq += 1
                    _suppress_pos_save_until = time.monotonic() + 0.60
                    cur_pos = get_current_window_pos()
                    if cur_pos is not None:
                        next_x, next_y = resolve_capsule_transition_position(cur_pos, old_w, old_h, new_w, new_h)
                    else:
                        ui = backend_instance.load_ui_settings()
                        next_x, next_y = resolve_target_position(ui, True, new_w, new_h)
                    apply_window_geometry(new_w, new_h, True, target_x=next_x, target_y=next_y)
                    ensure_capsule_above_taskbar(force=False)
        return self.capsule_auto_shrink

    def toggle_compact(self) -> bool:
        """Toggles between full 3x4 station box grid and floating pill/capsule mini-widget, preserving each mode's position."""
        global _suppress_pos_save_until, _mode_transition_seq, _is_compact_mode
        with _mode_lock:
            _mode_transition_seq += 1
            _suppress_pos_save_until = time.monotonic() + 0.60
            was_compact = self.is_compact
            cur_pos = get_current_window_pos()
            if cur_pos is not None:
                save_x, save_y = cur_pos
                if was_compact and self.capsule_auto_shrink and self.is_capsule_expanded:
                    save_x, save_y = resolve_capsule_transition_position(
                        cur_pos,
                        self.compact_width,
                        self.compact_height,
                        self.micro_width,
                        self.micro_height,
                    )
                xk_old, yk_old = get_mode_pos_keys(was_compact)
                backend_instance.save_ui_settings({xk_old: save_x, yk_old: save_y})

            self.is_compact = not was_compact
            self.is_capsule_expanded = False
            _is_compact_mode = self.is_compact
            ui = backend_instance.save_ui_settings({"is_compact": self.is_compact})
            if self.is_compact:
                target_w, target_h = self.current_capsule_size()
            else:
                target_w, target_h = self.width, self.full_height
            target_x, target_y = resolve_target_position(ui, self.is_compact, target_w, target_h)

            xk_new, yk_new = get_mode_pos_keys(self.is_compact)
            if ui.get(xk_new) is None or ui.get(yk_new) is None:
                backend_instance.save_ui_settings({xk_new: target_x, yk_new: target_y})

            apply_window_geometry(target_w, target_h, self.is_compact, target_x=target_x, target_y=target_y)
            apply_topmost_state(bool(self.is_compact or self.is_pinned), ensure_visible=True)
            if self.is_compact:
                ensure_capsule_above_taskbar(force=True)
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

            if not os.path.exists(app_script):
                msg = "Dashboard script (streamlit_app.py) not found."
                logger.warning(msg)
                return json.dumps({"success": False, "status": "missing_script", "error": msg})

            logger.info("Streamlit server not detected on port 8501. Launching in background...")
            try:
                cmd = [py_exec, "-m", "streamlit", "run", app_script, "--server.port", str(streamlit_port), "--server.headless", "true"]
                subprocess.Popen(cmd, cwd=EXE_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            except Exception as e:
                msg = f"Could not launch Streamlit dashboard: {e}"
                logger.warning(msg)
                return json.dumps({"success": False, "status": "launch_failed", "error": msg})

        webbrowser.open(url)
        return json.dumps({"success": True, "status": "opened", "url": url})

    def check_for_updates(self, force: bool = False) -> str:
        """Checks GitHub Releases for a newer widget version."""
        return json.dumps(backend_instance.update_mgr.check_for_updates(force=bool(force)))

    def install_update(self, download_url: str = "", expected_sha256: str = "") -> str:
        """Downloads, SHA-256 verifies, and applies a Windows EXE OTA update."""
        return json.dumps(
            backend_instance.update_mgr.download_and_apply_update(
                download_url=download_url,
                expected_sha256=expected_sha256,
            )
        )

    def stage_update(self, download_url: str = "", expected_sha256: str = "") -> str:
        """Downloads and SHA-256 verifies an update in the background without restarting yet."""
        return json.dumps(
            backend_instance.update_mgr.stage_update(
                download_url=download_url,
                expected_sha256=expected_sha256,
            )
        )

    def apply_staged_update(self) -> str:
        """Applies a previously staged update and relaunches the widget."""
        return json.dumps(backend_instance.update_mgr.apply_staged_update())

    def set_auto_check_updates(self, enabled: bool) -> bool:
        """Persists automatic startup & periodic update-check preference."""
        val = bool(enabled)
        backend_instance.save_ui_settings({"auto_check_updates": val})
        return val

    def set_auto_install_updates(self, enabled: bool) -> bool:
        """Persists automatic background update-install preference."""
        val = bool(enabled)
        backend_instance.save_ui_settings({"auto_install_updates": val})
        return val

    def get_share_info(self) -> str:
        """Returns share URL and invite message for sharing the app with friends."""
        return json.dumps({
            "version": APP_VERSION,
            "url": SHARE_APP_URL,
            "message": SHARE_APP_TEXT,
        })

    def open_external_url(self, url: str) -> str:
        """Opens an allowlisted GitHub HTTPS URL in the default browser."""
        cand = (url or "").strip()
        if not cand:
            cand = SHARE_APP_URL
        if not UpdateManager.is_allowed_https_url(cand):
            return json.dumps({"success": False, "error": "URL not permitted."})
        try:
            parsed = urlparse(cand)
            if (parsed.hostname or "").lower() == "github.com" and not parsed.path.lower().startswith(f"/{GITHUB_REPO.lower()}"):
                return json.dumps({"success": False, "error": "URL not permitted."})
        except Exception:
            return json.dumps({"success": False, "error": "Invalid URL."})
        webbrowser.open(cand)
        return json.dumps({"success": True, "url": cand})

    def close(self) -> None:
        global _widget_window
        _window_closing.set()
        _stop_taskbar_watchdog()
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
<link rel="icon" href="data:,">
<title>IMD SYNOP SLA Widget</title>
<style>
  :root {
    color-scheme: dark;
    --bg-glass-alpha: 0.88;
    --bg-canvas: #14161A;
    --bg-glass: rgba(20, 22, 26, var(--bg-glass-alpha));
    --border-glass: rgba(255, 255, 255, 0.10);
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

  button:focus-visible,
  input:focus-visible,
  select:focus-visible {
    outline: 1.5px solid rgba(56, 189, 248, 0.80);
    outline-offset: 1px;
  }

  body {
    background: #14161A;
    color: var(--text-primary);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    overflow: hidden;
    height: 100vh;
    padding: 0;
    -webkit-font-smoothing: antialiased;
  }

  .widget-card {
    background: #14161A;
    border: 1px solid rgba(255, 255, 255, 0.10);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08);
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
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    cursor: grab;
  }

  body.is-dragging .widget-header,
  body.is-dragging .clock-section,
  body.is-dragging .mini-status-bar {
    cursor: grabbing !important;
  }

  .title-area {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .title-icon {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    color: #94A3B8;
  }

  .title-text {
    font-size: 0.80rem;
    font-weight: 700;
    letter-spacing: -0.01em;
    color: #F8FAFC;
  }

  .pulse-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background-color: var(--accent-emerald);
    box-shadow: 0 0 6px rgba(16, 185, 129, 0.7);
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
    background: rgba(255, 255, 255, 0.05);
    border-bottom: 1px solid rgba(255, 255, 255, 0.10);
    padding: 4px 10px;
    font-size: 0.65rem;
    font-weight: 600;
    color: #CBD5E1;
    cursor: pointer;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }
  .offline-banner.show {
    display: flex;
  }

  .banner-lead {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    min-width: 0;
    overflow: hidden;
  }

  .banner-lead > span {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .controls-area {
    display: flex;
    align-items: center;
    gap: 2px;
  }

  .controls-divider {
    width: 1px;
    height: 12px;
    background: rgba(255, 255, 255, 0.10);
    margin: 0 2px;
    flex-shrink: 0;
  }

  .btn-control {
    background: transparent;
    border: 1px solid transparent;
    color: var(--text-secondary);
    border-radius: 6px;
    width: 24px;
    height: 24px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease, transform 0.12s var(--spring-easing);
  }

  .btn-control:hover {
    background: rgba(255, 255, 255, 0.10);
    color: #F8FAFC;
  }

  .btn-control:active {
    transform: scale(0.92);
  }

  .btn-control.active {
    background: rgba(56, 189, 248, 0.14);
    color: var(--accent-sky);
    border-color: rgba(56, 189, 248, 0.25);
  }

  .btn-control.alert-on {
    background: rgba(245, 158, 11, 0.14);
    color: var(--accent-amber);
    border-color: rgba(245, 158, 11, 0.25);
  }

  .btn-control.close:hover {
    background: rgba(239, 68, 68, 0.22);
    color: #FCA5A5;
    border-color: rgba(239, 68, 68, 0.35);
  }

  /* Icon state toggles inside header buttons */
  #btnSound .icon-sound-on { display: none; }
  #btnSound .icon-sound-off { display: block; }
  #btnSound.alert-on .icon-sound-on { display: block; }
  #btnSound.alert-on .icon-sound-off { display: none; }

  #btnPin .icon-pin-on { display: none; }
  #btnPin .icon-pin-off { display: block; }
  #btnPin.active .icon-pin-on { display: block; }
  #btnPin.active .icon-pin-off { display: none; }

  #btnCompact .icon-expand { display: none; }
  #btnCompact .icon-collapse { display: block; }
  #btnCompact.compact-active .icon-expand { display: block; }
  #btnCompact.compact-active .icon-collapse { display: none; }

  /* Live Clock & Scan Status Bar */
  .clock-section {
    padding: 5px 10px 5px 10px;
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }

  .clock-utc {
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    font-size: 0.96rem;
    font-weight: 700;
    color: #F8FAFC;
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .clock-utc .clock-hhmm {
    font-weight: 700;
    color: #F8FAFC;
  }

  .clock-utc .clock-ss {
    font-size: 0.76em;
    font-weight: 500;
    color: var(--text-secondary);
    margin-left: 1px;
  }

  .clock-right {
    display: flex;
    align-items: center;
    gap: 5px;
    flex-shrink: 0;
  }

  .clock-ist {
    font-size: 0.68rem;
    font-weight: 600;
    color: var(--text-secondary);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .scan-pill {
    font-size: 0.59rem;
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    font-variant-numeric: tabular-nums;
    color: var(--text-secondary);
    background: rgba(255, 255, 255, 0.06);
    padding: 2px 6px;
    border-radius: 5px;
    border: 1px solid rgba(255, 255, 255, 0.09);
    display: flex;
    align-items: center;
    gap: 4px;
    cursor: default;
    white-space: nowrap;
    transition: border-color 0.2s ease, background 0.2s ease, color 0.2s ease;
  }

  .btn-scan-refresh {
    width: 20px;
    height: 20px;
    border-radius: 5px;
    border: 1px solid rgba(255, 255, 255, 0.10);
    background: rgba(255, 255, 255, 0.06);
    color: var(--text-secondary);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    flex-shrink: 0;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease, transform 0.15s var(--spring-easing);
  }

  .btn-scan-refresh:hover {
    background: rgba(255, 255, 255, 0.13);
    border-color: rgba(255, 255, 255, 0.20);
    color: #FFFFFF;
  }

  .btn-scan-refresh:active {
    transform: scale(0.93);
  }

  .btn-scan-refresh.rotating svg {
    animation: spin 0.8s linear infinite;
  }

  .scan-pill.window-active {
    background: rgba(56, 189, 248, 0.10);
    border-color: rgba(56, 189, 248, 0.28);
    color: #BAE6FD;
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
    color-scheme: dark;
  }

  .setting-select option {
    background: #1C1F24;
    color: #F8FAFC;
  }

  .setting-select:focus, .setting-input:focus {
    border-color: var(--accent-sky);
  }

  .setting-check-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.63rem;
    color: var(--text-secondary);
    margin-top: 6px;
    cursor: pointer;
    gap: 8px;
  }

  /* Active Alert Banner */
  .alert-banner {
    display: none;
    background: linear-gradient(90deg, rgba(239, 68, 68, 0.24), rgba(245, 158, 11, 0.16));
    border-bottom: 1px solid rgba(239, 68, 68, 0.35);
    padding: 4px 10px;
    font-size: 0.67rem;
    font-weight: 600;
    color: #FECACA;
    cursor: pointer;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    animation: alertGlow 1.8s infinite alternate;
  }

  .alert-banner.show {
    display: flex;
  }

  .btn-alert-ok {
    background: rgba(255, 255, 255, 0.16);
    border: 1px solid rgba(255, 255, 255, 0.28);
    color: #FFFFFF;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 0.61rem;
    font-weight: 700;
    cursor: pointer;
    transition: background 0.15s ease, transform 0.12s var(--spring-easing);
  }
  .btn-alert-ok:hover {
    background: rgba(255, 255, 255, 0.26);
  }
  .btn-alert-ok:active {
    transform: scale(0.94);
  }

  @keyframes alertGlow {
    from { background-color: rgba(239, 68, 68, 0.16); }
    to { background-color: rgba(239, 68, 68, 0.28); }
  }

  /* OTA Update Banner */
  .update-banner {
    display: none;
    background: rgba(56, 189, 248, 0.10);
    border-bottom: 1px solid rgba(56, 189, 248, 0.22);
    padding: 4px 10px;
    font-size: 0.65rem;
    font-weight: 600;
    color: #BAE6FD;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }

  .update-banner.show {
    display: flex;
  }

  .btn-update-cta {
    background: rgba(56, 189, 248, 0.22);
    border: 1px solid rgba(56, 189, 248, 0.42);
    color: #E0F2FE;
    border-radius: 5px;
    padding: 1px 7px;
    font-size: 0.61rem;
    font-weight: 700;
    cursor: pointer;
    transition: background 0.15s ease;
  }

  .btn-update-cta:hover {
    background: rgba(56, 189, 248, 0.34);
  }

  .btn-update-cta:disabled {
    opacity: 0.55;
    cursor: default;
  }

  .btn-banner-dismiss {
    background: transparent;
    border: none;
    color: rgba(186, 230, 253, 0.7);
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 2px;
    border-radius: 4px;
  }

  .btn-banner-dismiss:hover {
    color: #FFFFFF;
    background: rgba(255, 255, 255, 0.10);
  }

  .setting-action-row {
    display: flex;
    gap: 6px;
    margin-top: 6px;
  }

  .setting-action-btn {
    flex: 1;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.11);
    color: #E2E8F0;
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 0.62rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  }

  .setting-action-btn:hover {
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.20);
    color: #FFFFFF;
  }

  .setting-action-btn:disabled {
    opacity: 0.55;
    cursor: default;
  }

  .setting-action-btn.primary {
    background: rgba(56, 189, 248, 0.16);
    border-color: rgba(56, 189, 248, 0.36);
    color: #BAE6FD;
  }

  .setting-action-btn.primary:hover:not(:disabled) {
    background: rgba(56, 189, 248, 0.26);
    border-color: rgba(56, 189, 248, 0.52);
    color: #E0F2FE;
  }

  .share-url-pill {
    margin-top: 5px;
    background: rgba(0, 0, 0, 0.28);
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 5px;
    padding: 4px 6px;
    font-family: "SF Mono", Monaco, Consolas, monospace;
    font-size: 0.58rem;
    color: #94A3B8;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    user-select: text;
    -webkit-user-select: text;
  }

  /* Status Legend Header (replaces table column header for Box Grid) */
  .matrix-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    padding: 4px 10px;
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    font-size: 0.57rem;
    font-weight: 600;
    color: var(--text-muted);
    flex-shrink: 0;
  }

  .matrix-title-group {
    display: flex;
    align-items: center;
    gap: 5px;
    flex-shrink: 0;
  }

  .legend-title {
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: #94A3B8;
    white-space: nowrap;
    flex-shrink: 0;
  }

  .btn-reset-colors {
    display: none;
    align-items: center;
    gap: 3px;
    padding: 1px 6px;
    border-radius: 4px;
    border: 1px solid rgba(255, 255, 255, 0.14);
    background: rgba(255, 255, 255, 0.06);
    color: #CBD5E1;
    font-size: 0.52rem;
    font-weight: 700;
    letter-spacing: 0.02em;
    cursor: pointer;
    white-space: nowrap;
    flex-shrink: 0;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease, transform 0.12s var(--spring-easing);
  }

  .btn-reset-colors:hover {
    background: rgba(16, 185, 129, 0.18);
    border-color: rgba(16, 185, 129, 0.45);
    color: #A7F3D0;
  }

  .btn-reset-colors:active {
    transform: scale(0.95);
  }

  .btn-dd-reset {
    display: none;
    align-items: center;
    justify-content: center;
    gap: 4px;
    height: 28px;
    padding: 0 9px;
    margin-left: 6px;
    border-radius: 7px;
    border: 1px solid rgba(16, 185, 129, 0.32);
    background: rgba(16, 185, 129, 0.14);
    color: #A7F3D0;
    font-size: 0.65rem;
    font-weight: 600;
    cursor: pointer;
    white-space: nowrap;
    flex-shrink: 0;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }

  .btn-dd-reset:hover {
    background: rgba(16, 185, 129, 0.24);
    border-color: rgba(16, 185, 129, 0.50);
    color: #ECFDF5;
  }

  .legend-pills {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 5px;
    min-width: 0;
    overflow: hidden;
  }

  .legend-item {
    display: flex;
    align-items: center;
    gap: 3px;
    font-size: 0.55rem;
    color: #94A3B8;
    white-space: nowrap;
  }

  .legend-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    display: inline-block;
  }

  .dot-ok { background: #10B981; box-shadow: 0 0 4px rgba(16, 185, 129, 0.55); }
  .dot-wait { background: #38BDF8; box-shadow: 0 0 5px rgba(56, 189, 248, 0.65); animation: waitDotPulse 1.5s ease-in-out infinite; }
  .dot-early { background: #EAB308; box-shadow: 0 0 4px rgba(234, 179, 8, 0.55); }
  .dot-sanity { background: #F59E0B; box-shadow: 0 0 4px rgba(245, 158, 11, 0.60); }
  .dot-late { background: #F97316; box-shadow: 0 0 4px rgba(249, 115, 22, 0.55); }
  .dot-missing { background: #EF4444; box-shadow: 0 0 4px rgba(239, 68, 68, 0.60); }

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
    gap: 5px;
    padding: 6px 8px;
    overflow: hidden;
    min-height: 0;
  }

  .matrix-loading {
    grid-column: 1 / -1;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    color: var(--text-muted);
    font-size: 0.74rem;
    font-weight: 500;
  }

  .matrix-loading-spinner {
    width: 13px;
    height: 13px;
    border: 1.8px solid rgba(56, 189, 248, 0.25);
    border-top-color: #38BDF8;
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
  }

  .station-box {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    padding: 5px 7px;
    border-radius: 9px;
    cursor: pointer;
    position: relative;
    overflow: hidden;
    min-height: 0;
    transition: transform 0.16s var(--spring-easing), box-shadow 0.16s ease, border-color 0.16s ease, background 0.16s ease;
  }

  .station-box:hover {
    transform: translateY(-1px);
    z-index: 2;
  }

  .station-box:active {
    transform: scale(0.98);
  }

  @keyframes waitBorderGlow {
    0%, 100% { border-color: rgba(56, 189, 248, 0.36); }
    50% { border-color: rgba(56, 189, 248, 0.78); }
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
    background: linear-gradient(145deg, rgba(14, 165, 233, 0.15), rgba(20, 22, 26, 0.55));
    border: 1px solid rgba(56, 189, 248, 0.48);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.10), 0 2px 8px rgba(14, 165, 233, 0.12);
    animation: waitBorderGlow 2.4s ease-in-out infinite;
  }
  .station-box.box-wait::after {
    content: "";
    position: absolute;
    inset: 0;
    width: 55%;
    background: linear-gradient(90deg, transparent, rgba(125, 211, 252, 0.12), transparent);
    animation: waitSweep 3.2s ease-in-out infinite;
    pointer-events: none;
  }
  .station-box.box-wait:hover {
    border-color: rgba(125, 211, 252, 0.85);
    box-shadow: 0 4px 12px rgba(56, 189, 248, 0.22);
  }

  /* Neutral Dark Glass: Everything OK (Quiet OK Tiles) */
  .station-box.box-ok {
    background: rgba(255, 255, 255, 0.045);
    border: 1px solid rgba(255, 255, 255, 0.085);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.07);
  }
  .station-box.box-ok:hover {
    background: rgba(255, 255, 255, 0.068);
    border-color: rgba(255, 255, 255, 0.18);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.10), 0 4px 10px rgba(0, 0, 0, 0.25);
  }

  /* Warm Amber Glass: Early Synop */
  .station-box.box-early {
    background: linear-gradient(145deg, rgba(234, 179, 8, 0.16), rgba(161, 98, 7, 0.07));
    border: 1px solid rgba(234, 179, 8, 0.50);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.09), 0 2px 8px rgba(234, 179, 8, 0.10);
  }
  .station-box.box-early:hover {
    border-color: rgba(250, 204, 21, 0.82);
    box-shadow: 0 4px 12px rgba(234, 179, 8, 0.20);
  }

  /* Burnt Orange Glass: Late Synop */
  .station-box.box-late {
    background: linear-gradient(145deg, rgba(249, 115, 22, 0.20), rgba(194, 65, 12, 0.09));
    border: 1px solid rgba(249, 115, 22, 0.58);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.09), 0 2px 8px rgba(249, 115, 22, 0.14);
  }
  .station-box.box-late:hover {
    border-color: rgba(251, 146, 60, 0.88);
    box-shadow: 0 4px 12px rgba(249, 115, 22, 0.26);
  }

  /* Deep Crimson Glass: Missing Synop */
  .station-box.box-missing {
    background: linear-gradient(145deg, rgba(239, 68, 68, 0.24), rgba(153, 27, 27, 0.12));
    border: 1px solid rgba(239, 68, 68, 0.66);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.10), 0 2px 10px rgba(239, 68, 68, 0.18);
  }
  .station-box.box-missing:hover {
    border-color: rgba(248, 113, 113, 0.90);
    box-shadow: 0 4px 14px rgba(239, 68, 68, 0.30);
  }

  /* Muted Neutral Slate: Offline (No Internet) */
  .station-box.box-offline {
    background: rgba(255, 255, 255, 0.025);
    border: 1px solid rgba(255, 255, 255, 0.06);
    box-shadow: none;
    opacity: 0.78;
  }

  /* Warm Amber Glass: Sanity / Operator Header Mistake */
  .station-box.box-sanity {
    background: linear-gradient(145deg, rgba(245, 158, 11, 0.18), rgba(180, 83, 9, 0.08));
    border: 1px solid rgba(245, 158, 11, 0.56);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.09), 0 2px 8px rgba(245, 158, 11, 0.12);
  }
  .station-box.box-sanity:hover {
    border-color: rgba(251, 191, 36, 0.86);
    box-shadow: 0 4px 12px rgba(245, 158, 11, 0.22);
  }

  .box-id-wrap {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    min-width: 0;
    overflow: hidden;
  }

  .box-sanity-pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 1px 3px;
    border-radius: 3px;
    background: rgba(245, 158, 11, 0.24);
    border: 1px solid rgba(251, 191, 36, 0.55);
    color: #FDE68A;
    line-height: 1;
    flex-shrink: 0;
  }

  .box-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 3px;
    min-width: 0;
    flex-shrink: 0;
  }

  .box-id {
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    font-size: 0.62rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: #94A3B8;
    line-height: 1.15;
    white-space: nowrap;
  }

  .box-status-tag {
    font-size: 0.55rem;
    font-weight: 700;
    letter-spacing: 0.03em;
    padding: 1px 4px;
    border-radius: 4px;
    text-transform: uppercase;
    display: inline-flex;
    align-items: center;
    gap: 2.5px;
    line-height: 1.15;
    white-space: nowrap;
    flex-shrink: 0;
  }

  .tag-ok-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: #10B981;
    box-shadow: 0 0 6px rgba(16, 185, 129, 0.45);
    display: inline-block;
    flex-shrink: 0;
  }

  .tag-wait {
    background: rgba(56, 189, 248, 0.20);
    color: #BAE6FD;
  }
  .tag-wait-dot {
    width: 4px;
    height: 4px;
    border-radius: 50%;
    background: #7DD3FC;
    animation: waitDotPulse 1.5s ease-in-out infinite;
  }
  .tag-early { background: rgba(234, 179, 8, 0.26); color: #FEF08A; }
  .tag-sanity { background: rgba(245, 158, 11, 0.26); color: #FDE68A; border: 1px solid rgba(251, 191, 36, 0.35); }
  .tag-late { background: rgba(249, 115, 22, 0.28); color: #FED7AA; }
  .tag-missing { background: rgba(239, 68, 68, 0.32); color: #FECACA; }
  .tag-offline { background: rgba(148, 163, 184, 0.18); color: #94A3B8; }

  .box-name {
    font-size: 0.77rem;
    font-weight: 600;
    color: #F8FAFC;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    margin: 1px 0;
    line-height: 1.22;
    flex-shrink: 0;
    letter-spacing: -0.005em;
  }

  .box-bottom {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 4px;
    flex-shrink: 0;
  }

  .box-dots {
    display: flex;
    align-items: center;
    gap: 2.5px;
  }

  .mini-slot {
    width: 4px;
    height: 7px;
    border-radius: 2px;
  }

  .ms-on-time { background: #10B981; }
  .ms-pending { background: #38BDF8; animation: waitDotPulse 1.5s ease-in-out infinite; }
  .ms-early { background: #EAB308; }
  .ms-late { background: #F97316; }
  .ms-missing { background: #EF4444; }
  .ms-awaiting { background: rgba(255, 255, 255, 0.16); }
  .ms-not-scheduled { background: rgba(255, 255, 255, 0.06); }

  .box-count {
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    font-size: 0.62rem;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
    color: rgba(255, 255, 255, 0.65);
  }

  /* Footer Action Bar */
  .widget-footer {
    padding: 6px 10px;
    border-top: 1px solid rgba(255, 255, 255, 0.06);
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: rgba(0, 0, 0, 0.18);
  }

  .btn-dashboard {
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    background: rgba(255, 255, 255, 0.07);
    color: #E2E8F0;
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 7px;
    padding: 5px 10px;
    height: 28px;
    font-size: 0.70rem;
    font-weight: 600;
    cursor: pointer;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.06);
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease, transform 0.15s var(--spring-easing);
  }

  .btn-dashboard:hover {
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.18);
    color: #FFFFFF;
    transform: translateY(-1px);
  }

  .btn-dashboard:active {
    transform: scale(0.98);
  }

  .btn-refresh {
    background: rgba(255, 255, 255, 0.07);
    border: 1px solid rgba(255, 255, 255, 0.11);
    color: #CBD5E1;
    border-radius: 7px;
    width: 28px;
    height: 28px;
    margin-left: 6px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.06);
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }

  .btn-refresh:hover {
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.18);
    color: #FFFFFF;
  }

  .btn-refresh.rotating svg {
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
    gap: 6px;
    padding: 7px 10px;
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    flex-shrink: 0;
  }

  .btn-back {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    background: rgba(255, 255, 255, 0.07);
    border: 1px solid rgba(255, 255, 255, 0.11);
    color: #E2E8F0;
    border-radius: 6px;
    padding: 3px 7px;
    font-size: 0.66rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }

  .btn-back:hover {
    background: rgba(255, 255, 255, 0.13);
    border-color: rgba(255, 255, 255, 0.18);
    color: #FFFFFF;
  }

  .drilldown-title {
    font-size: 0.78rem;
    font-weight: 700;
    color: #F8FAFC;
    display: flex;
    align-items: center;
    gap: 5px;
    min-width: 0;
    overflow: hidden;
  }

  .drilldown-title #ddStCode {
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    color: var(--text-secondary);
    font-size: 0.72rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    flex-shrink: 0;
  }

  .drilldown-title #ddStName {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .drilldown-feed {
    flex: 1;
    overflow-y: auto;
    padding: 6px 8px;
    display: flex;
    flex-direction: column;
    gap: 5px;
  }

  .drilldown-feed::-webkit-scrollbar { width: 4px; }
  .drilldown-feed::-webkit-scrollbar-thumb {
    background: rgba(255, 255, 255, 0.15);
    border-radius: 4px;
  }

  .feed-card {
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 9px;
    padding: 7px 8px;
    transition: background 0.15s ease, border-color 0.15s ease;
  }

  .feed-card:hover {
    background: rgba(255, 255, 255, 0.065);
    border-color: rgba(255, 255, 255, 0.12);
  }

  .feed-card.feed-card-compact {
    padding: 5px 8px;
    background: rgba(255, 255, 255, 0.02);
    border-color: rgba(255, 255, 255, 0.05);
  }

  .feed-card.feed-card-compact .feed-card-top {
    margin-bottom: 0;
  }

  .feed-card-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 3px;
    gap: 6px;
  }

  .feed-obs-time {
    display: flex;
    align-items: center;
    gap: 5px;
    font-size: 0.70rem;
    font-weight: 600;
    color: #F8FAFC;
  }

  .feed-hour-chip {
    background: #10B981;
    color: #FFFFFF;
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    font-size: 0.60rem;
    font-weight: 700;
    padding: 1px 5px;
    border-radius: 4px;
    display: inline-flex;
    align-items: center;
    gap: 3px;
  }

  .feed-status-badge {
    font-size: 0.58rem;
    font-weight: 700;
    padding: 1px 6px;
    border-radius: 9999px;
    display: inline-flex;
    align-items: center;
    gap: 3px;
    white-space: nowrap;
    flex-shrink: 0;
  }

  .badge-on-time { background: rgba(16, 185, 129, 0.16); color: #34D399; border: 1px solid rgba(16, 185, 129, 0.32); }
  .badge-wait { background: rgba(56, 189, 248, 0.18); color: #7DD3FC; border: 1px solid rgba(56, 189, 248, 0.40); }
  .badge-early { background: rgba(234, 179, 8, 0.18); color: #FACC15; border: 1px solid rgba(234, 179, 8, 0.40); }
  .badge-sanity { background: rgba(245, 158, 11, 0.20); color: #FCD34D; border: 1px solid rgba(251, 191, 36, 0.45); }
  .badge-late { background: rgba(249, 115, 22, 0.18); color: #FB923C; border: 1px solid rgba(249, 115, 22, 0.40); }
  .badge-missing { background: rgba(239, 68, 68, 0.20); color: #F87171; border: 1px solid rgba(239, 68, 68, 0.42); }
  .badge-awaiting { background: rgba(255, 255, 255, 0.06); color: #94A3B8; border: 1px solid rgba(255, 255, 255, 0.10); }

  .drilldown-summary {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 5px 10px;
    background: rgba(255, 255, 255, 0.02);
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    font-size: 0.58rem;
    color: var(--text-muted);
  }

  .dd-stat-chips {
    display: flex;
    align-items: center;
    gap: 5px;
    flex-wrap: wrap;
  }

  .dd-chip {
    padding: 1px 5px;
    border-radius: 4px;
    font-weight: 700;
    font-size: 0.56rem;
    display: inline-flex;
    align-items: center;
    gap: 3px;
  }

  .feed-card.card-ok { border-left: 3px solid #10B981; }
  .feed-card.card-wait { border-left: 3px solid #38BDF8; }
  .feed-card.card-wait .feed-hour-chip { background: #0284C7; }
  .feed-card.card-early { border-left: 3px solid #EAB308; }
  .feed-card.card-early .feed-hour-chip { background: #CA8A04; }
  .feed-card.card-sanity {
    background: rgba(245, 158, 11, 0.08);
    border: 1px solid rgba(245, 158, 11, 0.30);
    border-left: 3px solid #F59E0B;
  }
  .feed-card.card-sanity .feed-hour-chip { background: #D97706; }
  .feed-card.card-late { border-left: 3px solid #F97316; }
  .feed-card.card-late .feed-hour-chip { background: #EA580C; }
  .feed-card.card-missing { border-left: 3px solid #EF4444; }
  .feed-card.card-missing .feed-hour-chip { background: #DC2626; }
  .feed-card.card-awaiting { border-left: 3px solid rgba(148, 163, 184, 0.45); }
  .feed-card.card-awaiting .feed-hour-chip { background: #334155; color: #CBD5E1; }

  .feed-meta-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.60rem;
    color: var(--text-muted);
    margin-bottom: 4px;
  }

  .feed-raw-text {
    background: rgba(0, 0, 0, 0.36);
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 5px;
    padding: 5px 6px;
    font-family: "SF Mono", Monaco, "Cascadia Code", Consolas, monospace;
    font-size: 0.64rem;
    color: #E2E8F0;
    word-break: normal;
    overflow-wrap: break-word;
    line-height: 1.35;
    user-select: text;
    -webkit-user-select: text;
    cursor: text;
  }

  .feed-card.card-unreceived .feed-raw-text {
    color: var(--text-muted);
    font-style: italic;
    font-family: inherit;
    font-size: 0.62rem;
    user-select: none;
    -webkit-user-select: none;
    cursor: default;
  }

  /* --------------------------------------------------------------------------
     SETTINGS OVERLAY VIEW
     -------------------------------------------------------------------------- */
  .settings-view {
    display: none;
    flex-direction: column;
    height: 100%;
    padding: 0;
    overflow: hidden;
    min-height: 0;
    background: #14161A;
  }

  .settings-scroll {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 8px 10px 10px 10px;
  }

  .settings-scroll::-webkit-scrollbar { width: 4px; }
  .settings-scroll::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.15); border-radius: 4px; }

  .settings-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 10px 7px 10px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    background: rgba(20, 22, 26, 0.96);
    flex-shrink: 0;
  }

  .settings-heading {
    font-size: 0.82rem;
    font-weight: 700;
    color: #F8FAFC;
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .settings-eyebrow {
    font-size: 0.56rem;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--text-muted);
    margin: 4px 2px 5px 2px;
  }

  .settings-top-actions {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .btn-settings-share {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 24px;
    height: 22px;
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.12);
    color: #CBD5E1;
    border-radius: 6px;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }

  .btn-settings-share:hover {
    background: rgba(255, 255, 255, 0.14);
    border-color: rgba(255, 255, 255, 0.20);
    color: #FFFFFF;
  }

  .btn-done {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.12);
    color: #F8FAFC;
    border-radius: 6px;
    padding: 3px 9px;
    font-size: 0.68rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  }

  .btn-done:hover {
    background: rgba(255, 255, 255, 0.14);
    border-color: rgba(255, 255, 255, 0.20);
  }

  .setting-group {
    background: rgba(255, 255, 255, 0.035);
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 10px;
    padding: 8px 10px;
    margin-bottom: 7px;
  }

  .setting-label-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.70rem;
    font-weight: 600;
    color: #F8FAFC;
    margin-bottom: 6px;
  }

  .setting-val-tag {
    color: var(--accent-sky);
    font-family: "SF Mono", Monaco, Consolas, monospace;
    font-size: 0.66rem;
    font-variant-numeric: tabular-nums;
  }

  .opacity-slider {
    -webkit-appearance: none;
    appearance: none;
    width: 100%;
    height: 4px;
    border-radius: 9999px;
    background: rgba(255, 255, 255, 0.15);
    outline: none;
    cursor: pointer;
    margin: 4px 0 2px 0;
  }

  .opacity-slider::-webkit-slider-thumb {
    -webkit-appearance: none;
    appearance: none;
    width: 13px;
    height: 13px;
    border-radius: 50%;
    background: #F8FAFC;
    border: 1px solid rgba(0, 0, 0, 0.20);
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.45);
    cursor: pointer;
    transition: transform 0.12s ease;
  }

  .opacity-slider::-webkit-slider-thumb:hover {
    transform: scale(1.1);
  }

  .settings-view input[type="checkbox"] {
    -webkit-appearance: none;
    appearance: none;
    width: 28px;
    height: 16px;
    border-radius: 9999px;
    background: rgba(255, 255, 255, 0.16);
    border: 1px solid rgba(255, 255, 255, 0.14);
    position: relative;
    cursor: pointer;
    flex-shrink: 0;
    outline: none;
    transition: background 0.16s ease, border-color 0.16s ease;
  }

  .settings-view input[type="checkbox"]::after {
    content: "";
    position: absolute;
    top: 1px;
    left: 1px;
    width: 12px;
    height: 12px;
    border-radius: 50%;
    background: #F8FAFC;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
    transition: transform 0.22s var(--spring-easing), width 0.15s ease;
  }

  .settings-view input[type="checkbox"]:active::after {
    width: 14px;
  }

  .settings-view input[type="checkbox"]:checked {
    background: #10B981;
    border-color: rgba(16, 185, 129, 0.75);
  }

  .settings-view input[type="checkbox"]:checked::after {
    transform: translateX(12px);
  }

  .settings-view input[type="checkbox"]:checked:active::after {
    transform: translateX(10px);
  }

  .timing-buttons {
    display: flex;
    gap: 4px;
    justify-content: space-between;
  }

  .btn-timing {
    flex: 1;
    background: rgba(255, 255, 255, 0.055);
    border: 1px solid rgba(255, 255, 255, 0.08);
    color: var(--text-secondary);
    border-radius: 6px;
    padding: 4px 0;
    font-size: 0.64rem;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease;
  }

  .btn-timing:hover { background: rgba(255, 255, 255, 0.10); color: #F8FAFC; }
  .btn-timing.active {
    background: rgba(56, 189, 248, 0.18);
    border-color: rgba(56, 189, 248, 0.38);
    color: var(--accent-sky);
  }

  .sort-actions {
    display: flex;
    gap: 4px;
    margin-bottom: 6px;
  }

  .btn-sort {
    flex: 1;
    background: rgba(255, 255, 255, 0.055);
    border: 1px solid rgba(255, 255, 255, 0.08);
    color: var(--text-secondary);
    border-radius: 5px;
    padding: 4px 0;
    font-size: 0.60rem;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    transition: background 0.15s ease, color 0.15s ease;
  }

  .btn-sort:hover { background: rgba(255, 255, 255, 0.10); color: #F8FAFC; }

  .reorder-list {
    max-height: 120px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 3px;
    padding-right: 2px;
  }
  .reorder-list::-webkit-scrollbar { width: 4px; }
  .reorder-list::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.15); border-radius: 4px; }

  .reorder-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: rgba(0, 0, 0, 0.25);
    border: 1px solid rgba(255, 255, 255, 0.05);
    border-radius: 5px;
    padding: 3px 6px;
    font-size: 0.65rem;
  }

  .reorder-btns {
    display: flex;
    gap: 3px;
  }

  .btn-shift {
    background: rgba(255, 255, 255, 0.08);
    border: none;
    color: #E2E8F0;
    border-radius: 4px;
    width: 18px;
    height: 18px;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .btn-shift:hover:not(:disabled) { background: rgba(255, 255, 255, 0.16); color: #FFFFFF; }
  .btn-shift:disabled { opacity: 0.35; cursor: default; }

  .btn-save-order {
    width: 100%;
    margin-top: 6px;
    background: rgba(16, 185, 129, 0.18);
    color: #A7F3D0;
    border: 1px solid rgba(16, 185, 129, 0.38);
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 0.68rem;
    font-weight: 600;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }

  .btn-save-order:hover {
    background: rgba(16, 185, 129, 0.28);
    border-color: rgba(16, 185, 129, 0.55);
    color: #ECFDF5;
  }

  /* Compact Floating Capsule Mini-Widget (Hybrid B+D: Completion Ring + 12 Micro-LEDs + Cycle/UTC + Scan Ring) */
  .mini-status-bar {
    display: none;
    align-items: center;
    justify-content: space-between;
    width: 100%;
    height: 100%;
    padding: 0 7px 0 9px;
    border-radius: 9999px;
    cursor: grab;
    font-size: 0.74rem;
    font-weight: 600;
    gap: 7px;
    transition: background 0.2s ease, border-color 0.2s ease;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08);
    overflow: hidden;
  }

  .capsule-left {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    flex-shrink: 0;
  }

  .capsule-ring-wrap {
    position: relative;
    width: 20px;
    height: 20px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .capsule-comp-ring {
    width: 20px;
    height: 20px;
    transform: rotate(-90deg);
    transform-origin: 50% 50%;
  }

  @keyframes capsuleRingSpin {
    from { transform: rotate(-90deg); }
    to { transform: rotate(270deg); }
  }

  /* Rotate ring ONLY when actively waiting for incoming SYNOPs */
  .mini-status-bar.mini-wait .capsule-comp-ring {
    animation: capsuleRingSpin 1.45s linear infinite;
  }

  .capsule-comp-track {
    fill: none;
    stroke: rgba(255, 255, 255, 0.12);
    stroke-width: 2.2;
  }

  .capsule-comp-arc {
    fill: none;
    stroke: #10B981;
    stroke-width: 2.2;
    stroke-linecap: round;
    transition: stroke-dashoffset 0.35s ease, stroke 0.25s ease;
  }

  .mini-ok .capsule-comp-arc { stroke: #10B981; }
  .mini-wait .capsule-comp-arc { stroke: #38BDF8; }
  .mini-early .capsule-comp-arc { stroke: #EAB308; }
  .mini-sanity .capsule-comp-arc { stroke: #F59E0B; }
  .mini-late .capsule-comp-arc { stroke: #F97316; }
  .mini-missing .capsule-comp-arc { stroke: #EF4444; }
  .mini-offline .capsule-comp-arc { stroke: #94A3B8; }

  .capsule-dot {
    position: absolute;
    width: 6px;
    height: 6px;
    border-radius: 50%;
    flex-shrink: 0;
  }

  .mini-ok .capsule-dot { background: #10B981; box-shadow: 0 0 6px rgba(16, 185, 129, 0.75); }
  .mini-wait .capsule-dot { background: #38BDF8; box-shadow: 0 0 6px #38BDF8; animation: waitDotPulse 1.5s ease-in-out infinite; }
  .mini-early .capsule-dot { background: #EAB308; box-shadow: 0 0 6px #EAB308; }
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

  .capsule-ratio {
    font-size: 0.67rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: rgba(248, 250, 252, 0.60);
    white-space: nowrap;
    line-height: 1.1;
  }

  .capsule-divider {
    width: 1px;
    height: 15px;
    background: rgba(255, 255, 255, 0.12);
    flex-shrink: 0;
  }

  .capsule-leds {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 2.5px;
    flex: 1;
    min-width: 0;
  }

  .capsule-led {
    width: 3px;
    height: 12px;
    border-radius: 999px;
    transition: background 0.25s ease, box-shadow 0.25s ease, transform 0.15s ease;
    cursor: pointer;
  }

  .capsule-led:hover {
    transform: scaleY(1.18);
  }

  .capsule-led.led-ok { background: #10B981; box-shadow: 0 0 4px rgba(16, 185, 129, 0.45); }
  .capsule-led.led-wait { background: #38BDF8; box-shadow: 0 0 5px rgba(56, 189, 248, 0.72); animation: waitDotPulse 1.5s ease-in-out infinite; }
  .capsule-led.led-early { background: #EAB308; box-shadow: 0 0 4px rgba(234, 179, 8, 0.55); }
  .capsule-led.led-sanity { background: #F59E0B; box-shadow: 0 0 4px rgba(245, 158, 11, 0.60); }
  .capsule-led.led-late { background: #F97316; box-shadow: 0 0 5px rgba(249, 115, 22, 0.65); }
  .capsule-led.led-missing { background: #EF4444; box-shadow: 0 0 5px rgba(239, 68, 68, 0.75); animation: livePulse 1.2s infinite; }
  .capsule-led.led-offline { background: rgba(148, 163, 184, 0.45); box-shadow: none; }

  .capsule-right {
    display: flex;
    align-items: center;
    gap: 5px;
    flex-shrink: 0;
  }

  .capsule-meta {
    display: none;
  }

  .capsule-cycle {
    display: none;
  }

  .capsule-ist {
    font-size: 0.67rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: rgba(248, 250, 252, 0.72);
    white-space: nowrap;
    letter-spacing: -0.01em;
    line-height: 1.1;
  }

  .mini-status-bar.is-micro {
    justify-content: center;
    padding: 0 10px;
    gap: 0;
  }

  .mini-status-bar.is-micro .capsule-divider,
  .mini-status-bar.is-micro .capsule-leds,
  .mini-status-bar.is-micro .capsule-right {
    display: none !important;
  }

  .mini-status-bar.is-micro .capsule-left {
    gap: 5px;
  }

  .mini-status-bar.is-micro.has-update .capsule-ring-wrap::after {
    content: "";
    position: absolute;
    top: -1px;
    right: -1px;
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: #38BDF8;
    border: 1.5px solid #14161A;
    box-shadow: 0 0 5px rgba(56, 189, 248, 0.85);
  }

  .capsule-expand-wrap {
    position: relative;
    width: 24px;
    height: 24px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .capsule-scan-ring {
    position: absolute;
    inset: 0;
    width: 24px;
    height: 24px;
    transform: rotate(-90deg);
    pointer-events: none;
  }

  .capsule-scan-track {
    fill: none;
    stroke: rgba(255, 255, 255, 0.10);
    stroke-width: 1.8;
  }

  .capsule-scan-arc {
    fill: none;
    stroke: rgba(56, 189, 248, 0.82);
    stroke-width: 1.8;
    stroke-linecap: round;
    transition: stroke-dashoffset 0.35s linear, stroke 0.25s ease;
  }

  .mini-offline .capsule-scan-arc {
    stroke: rgba(148, 163, 184, 0.55);
  }

  .btn-capsule-expand {
    width: 20px;
    height: 20px;
    border-radius: 50%;
    border: 1px solid transparent;
    background: transparent;
    color: rgba(255, 255, 255, 0.72);
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    position: relative;
    z-index: 1;
    transition: transform 0.15s var(--spring-easing), background 0.15s ease, color 0.15s ease;
  }

  .mini-status-bar.has-update .btn-capsule-expand svg {
    transform: translate(-1px, 1px);
  }

  .mini-status-bar.has-update .btn-capsule-expand::after {
    content: "";
    position: absolute;
    top: 0px;
    right: 0px;
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: #38BDF8;
    border: 1.5px solid #14161A;
    box-shadow: 0 0 5px rgba(56, 189, 248, 0.85);
  }

  .btn-capsule-expand:hover {
    background: rgba(255, 255, 255, 0.14);
    color: #FFFFFF;
    transform: scale(1.06);
  }

  .mini-status-bar.mini-ok {
    background: #14161A;
    border: 1px solid rgba(255, 255, 255, 0.14);
    color: #F8FAFC;
  }
  .mini-status-bar.mini-wait {
    background: linear-gradient(135deg, #12212E, #14161A);
    border: 1px solid rgba(56, 189, 248, 0.50);
    color: #BAE6FD;
    animation: waitBorderGlow 2.4s ease-in-out infinite;
  }
  .mini-status-bar.mini-early {
    background: linear-gradient(135deg, #252010, #14161A);
    border: 1px solid rgba(234, 179, 8, 0.50);
    color: #FEF08A;
  }
  .mini-status-bar.mini-sanity {
    background: linear-gradient(135deg, #281B0E, #14161A);
    border: 1px solid rgba(245, 158, 11, 0.55);
    color: #FDE68A;
  }
  .mini-status-bar.mini-late {
    background: linear-gradient(135deg, #2B170F, #14161A);
    border: 1px solid rgba(249, 115, 22, 0.55);
    color: #FED7AA;
  }
  .mini-status-bar.mini-missing {
    background: linear-gradient(135deg, #2C1215, #14161A);
    border: 1px solid rgba(239, 68, 68, 0.60);
    color: #FECACA;
  }
  .mini-status-bar.mini-offline {
    background: #1A1D23;
    border: 1px solid rgba(148, 163, 184, 0.30);
    color: #CBD5E1;
  }

  @media (prefers-reduced-motion: reduce) {
    .station-box.box-wait,
    .station-box.box-wait::after,
    .tag-wait-dot,
    .ms-pending,
    .dot-wait,
    .mini-status-bar.mini-wait,
    .mini-wait .capsule-dot,
    .mini-status-bar.mini-wait .capsule-comp-ring,
    .capsule-led.led-wait,
    .capsule-led.led-missing {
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
  body.compact-mode .update-banner,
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
    box-shadow: none !important;
    background: transparent !important;
  }

  .widget-toast {
    position: absolute;
    left: 12px;
    right: 12px;
    bottom: 42px;
    z-index: 50;
    padding: 6px 10px;
    border-radius: 9px;
    background: rgba(20, 22, 26, 0.96);
    border: 1px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 8px 20px rgba(0, 0, 0, 0.50);
    color: #F8FAFC;
    font-size: 0.65rem;
    font-weight: 600;
    text-align: center;
    pointer-events: none;
    opacity: 0;
    transform: translateY(8px) scale(0.97);
    transition: opacity 0.2s var(--spring-easing), transform 0.22s var(--spring-easing);
  }
  .widget-toast.show {
    opacity: 1;
    transform: translateY(0) scale(1);
  }
  .widget-toast.toast-error {
    border-color: rgba(239, 68, 68, 0.55);
    color: #FECACA;
  }
  .widget-toast.toast-success {
    border-color: rgba(16, 185, 129, 0.50);
    color: #A7F3D0;
  }
  body.compact-mode .widget-toast {
    display: none !important;
  }

  /* Theme Segmented Selector */
  .theme-segmented {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 4px;
    padding: 3px;
    border-radius: 8px;
    background: rgba(0, 0, 0, 0.28);
    border: 1px solid rgba(255, 255, 255, 0.08);
  }
  .btn-theme-opt {
    background: transparent;
    border: 1px solid transparent;
    color: var(--text-secondary);
    border-radius: 6px;
    padding: 4px 4px;
    font-size: 0.62rem;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    transition: background 0.16s ease, color 0.16s ease, border-color 0.16s ease, transform 0.12s var(--spring-easing), box-shadow 0.16s ease;
  }
  .btn-theme-opt:hover {
    color: var(--text-primary);
    background: rgba(255, 255, 255, 0.06);
  }
  .btn-theme-opt:active {
    transform: scale(0.96);
  }
  .btn-theme-opt.active {
    background: rgba(56, 189, 248, 0.20);
    border-color: rgba(56, 189, 248, 0.42);
    color: #BAE6FD;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.25);
  }

  /* --------------------------------------------------------------------------
     LIGHT THEME (Apple Porcelain Light)
     -------------------------------------------------------------------------- */
  body[data-theme="light"] {
    color-scheme: light;
    --bg-canvas: #F4F6FA;
    --text-primary: #0F172A;
    --text-secondary: #475569;
    --text-muted: #64748B;
    --accent-sky: #0284C7;
    background: #F4F6FA;
    color: var(--text-primary);
  }
  body[data-theme="light"] .widget-card {
    background: linear-gradient(180deg, #FFFFFF 0%, #F4F6FA 100%);
    border-color: rgba(15, 23, 42, 0.12);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.95), 0 6px 20px rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .widget-header {
    background: rgba(255, 255, 255, 0.78);
    border-bottom-color: rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .title-icon,
  body[data-theme="light"] .clock-ist { color: #475569; }
  body[data-theme="light"] .title-text,
  body[data-theme="light"] .clock-utc,
  body[data-theme="light"] .clock-utc .clock-hhmm { color: #0F172A; }
  body[data-theme="light"] .clock-utc .clock-ss { color: #64748B; }
  body[data-theme="light"] .controls-divider { background: rgba(15, 23, 42, 0.12); }
  body[data-theme="light"] .btn-control { color: #475569; }
  body[data-theme="light"] .btn-control:hover {
    background: rgba(15, 23, 42, 0.07);
    color: #0F172A;
  }
  body[data-theme="light"] .btn-control.active {
    background: rgba(2, 132, 199, 0.12);
    color: #0284C7;
    border-color: rgba(2, 132, 199, 0.28);
  }
  body[data-theme="light"] .btn-control.alert-on {
    background: rgba(217, 119, 6, 0.12);
    color: #B45309;
    border-color: rgba(217, 119, 6, 0.28);
  }
  body[data-theme="light"] .btn-control.close:hover {
    background: rgba(239, 68, 68, 0.14);
    color: #DC2626;
    border-color: rgba(239, 68, 68, 0.30);
  }
  body[data-theme="light"] .clock-section,
  body[data-theme="light"] .matrix-header,
  body[data-theme="light"] .drilldown-header,
  body[data-theme="light"] .drilldown-summary {
    background: rgba(15, 23, 42, 0.03);
    border-bottom-color: rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .scan-pill,
  body[data-theme="light"] .btn-scan-refresh {
    background: rgba(15, 23, 42, 0.05);
    border-color: rgba(15, 23, 42, 0.10);
    color: #334155;
  }
  body[data-theme="light"] .btn-scan-refresh:hover {
    background: rgba(15, 23, 42, 0.11);
    border-color: rgba(15, 23, 42, 0.18);
    color: #0F172A;
  }
  body[data-theme="light"] .btn-reset-colors {
    background: rgba(15, 23, 42, 0.06);
    border-color: rgba(15, 23, 42, 0.14);
    color: #334155;
  }
  body[data-theme="light"] .btn-reset-colors:hover {
    background: rgba(16, 185, 129, 0.14);
    border-color: rgba(16, 185, 129, 0.42);
    color: #047857;
  }
  body[data-theme="light"] .btn-dd-reset {
    background: rgba(16, 185, 129, 0.12);
    border-color: rgba(16, 185, 129, 0.35);
    color: #047857;
  }
  body[data-theme="light"] .btn-dd-reset:hover {
    background: rgba(16, 185, 129, 0.20);
    color: #065F46;
  }
  body[data-theme="light"] .scan-pill.window-active {
    background: rgba(14, 165, 233, 0.13);
    border-color: rgba(2, 132, 199, 0.35);
    color: #0369A1;
  }
  body[data-theme="light"] .offline-banner {
    background: rgba(15, 23, 42, 0.05);
    border-bottom-color: rgba(15, 23, 42, 0.10);
    color: #334155;
  }
  body[data-theme="light"] .alert-banner {
    background: linear-gradient(90deg, rgba(239, 68, 68, 0.14), rgba(245, 158, 11, 0.12));
    border-bottom-color: rgba(220, 38, 38, 0.28);
    color: #991B1B;
    animation: none;
  }
  body[data-theme="light"] .btn-alert-ok {
    background: rgba(185, 28, 28, 0.12);
    border-color: rgba(185, 28, 28, 0.28);
    color: #7F1D1D;
  }
  body[data-theme="light"] .btn-alert-ok:hover { background: rgba(185, 28, 28, 0.20); }
  body[data-theme="light"] .update-banner {
    background: rgba(14, 165, 233, 0.12);
    border-bottom-color: rgba(2, 132, 199, 0.25);
    color: #075985;
  }
  body[data-theme="light"] .btn-update-cta {
    background: #0284C7;
    border-color: #0369A1;
    color: #FFFFFF;
  }
  body[data-theme="light"] .btn-banner-dismiss { color: #0369A1; }
  body[data-theme="light"] .btn-banner-dismiss:hover { background: rgba(2, 132, 199, 0.12); color: #0C4A6E; }
  body[data-theme="light"] .legend-title,
  body[data-theme="light"] .legend-item { color: #475569; }
  body[data-theme="light"] .station-box.box-ok {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.09);
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.06);
  }
  body[data-theme="light"] .station-box.box-ok:hover {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.18);
    box-shadow: 0 4px 10px rgba(15, 23, 42, 0.09);
  }
  body[data-theme="light"] .station-box.box-wait {
    background: linear-gradient(145deg, rgba(14, 165, 233, 0.14), rgba(255, 255, 255, 0.96));
    border-color: rgba(2, 132, 199, 0.45);
    box-shadow: 0 2px 8px rgba(14, 165, 233, 0.12);
  }
  body[data-theme="light"] .station-box.box-early {
    background: linear-gradient(145deg, rgba(234, 179, 8, 0.16), rgba(255, 255, 255, 0.96));
    border-color: rgba(202, 138, 4, 0.48);
  }
  body[data-theme="light"] .station-box.box-sanity {
    background: linear-gradient(145deg, rgba(245, 158, 11, 0.17), rgba(255, 255, 255, 0.96));
    border-color: rgba(217, 119, 6, 0.48);
  }
  body[data-theme="light"] .station-box.box-late {
    background: linear-gradient(145deg, rgba(249, 115, 22, 0.15), rgba(255, 255, 255, 0.96));
    border-color: rgba(234, 88, 12, 0.48);
  }
  body[data-theme="light"] .station-box.box-missing {
    background: linear-gradient(145deg, rgba(239, 68, 68, 0.15), rgba(255, 255, 255, 0.96));
    border-color: rgba(220, 38, 38, 0.50);
  }
  body[data-theme="light"] .station-box.box-offline {
    background: rgba(15, 23, 42, 0.03);
    border-color: rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .box-id { color: #64748B; }
  body[data-theme="light"] .box-name { color: #0F172A; }
  body[data-theme="light"] .box-count { color: #475569; }
  body[data-theme="light"] .ms-awaiting { background: rgba(15, 23, 42, 0.16); }
  body[data-theme="light"] .ms-not-scheduled { background: rgba(15, 23, 42, 0.06); }
  body[data-theme="light"] .tag-wait { background: rgba(14, 165, 233, 0.15); color: #0369A1; }
  body[data-theme="light"] .tag-early { background: rgba(234, 179, 8, 0.22); color: #854D0E; }
  body[data-theme="light"] .tag-sanity { background: rgba(245, 158, 11, 0.20); color: #92400E; border-color: rgba(217, 119, 6, 0.35); }
  body[data-theme="light"] .tag-late { background: rgba(249, 115, 22, 0.18); color: #9A3412; }
  body[data-theme="light"] .tag-missing { background: rgba(239, 68, 68, 0.18); color: #991B1B; }
  body[data-theme="light"] .tag-offline { background: rgba(15, 23, 42, 0.08); color: #475569; }
  body[data-theme="light"] .box-sanity-pill { background: rgba(245, 158, 11, 0.18); border-color: rgba(217, 119, 6, 0.45); color: #92400E; }
  body[data-theme="light"] .widget-footer {
    background: rgba(255, 255, 255, 0.85);
    border-top-color: rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .btn-dashboard,
  body[data-theme="light"] .btn-refresh,
  body[data-theme="light"] .btn-back,
  body[data-theme="light"] .btn-settings-share,
  body[data-theme="light"] .btn-done {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.12);
    color: #1E293B;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.05);
  }
  body[data-theme="light"] .btn-dashboard:hover,
  body[data-theme="light"] .btn-refresh:hover,
  body[data-theme="light"] .btn-back:hover,
  body[data-theme="light"] .btn-settings-share:hover,
  body[data-theme="light"] .btn-done:hover {
    background: #F1F5F9;
    border-color: rgba(15, 23, 42, 0.20);
    color: #0F172A;
  }
  body[data-theme="light"] .drilldown-title,
  body[data-theme="light"] .feed-obs-time,
  body[data-theme="light"] .settings-heading,
  body[data-theme="light"] .setting-label-row { color: #0F172A; }
  body[data-theme="light"] .feed-card {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.09);
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  body[data-theme="light"] .feed-card.feed-card-compact {
    background: rgba(255, 255, 255, 0.72);
    border-color: rgba(15, 23, 42, 0.07);
  }
  body[data-theme="light"] .feed-raw-text {
    background: #F1F5F9;
    border-color: rgba(15, 23, 42, 0.08);
    color: #0F172A;
  }
  body[data-theme="light"] .badge-on-time { background: rgba(16, 185, 129, 0.14); color: #047857; border-color: rgba(16, 185, 129, 0.35); }
  body[data-theme="light"] .badge-wait { background: rgba(14, 165, 233, 0.14); color: #0369A1; border-color: rgba(2, 132, 199, 0.35); }
  body[data-theme="light"] .badge-early { background: rgba(234, 179, 8, 0.18); color: #854D0E; border-color: rgba(202, 138, 4, 0.38); }
  body[data-theme="light"] .badge-sanity { background: rgba(245, 158, 11, 0.18); color: #92400E; border-color: rgba(217, 119, 6, 0.40); }
  body[data-theme="light"] .badge-late { background: rgba(249, 115, 22, 0.16); color: #C2410C; border-color: rgba(234, 88, 12, 0.36); }
  body[data-theme="light"] .badge-missing { background: rgba(239, 68, 68, 0.16); color: #B91C1C; border-color: rgba(220, 38, 38, 0.38); }
  body[data-theme="light"] .badge-awaiting { background: rgba(15, 23, 42, 0.06); color: #475569; border-color: rgba(15, 23, 42, 0.12); }
  body[data-theme="light"] .settings-view { background: #F4F6FA; }
  body[data-theme="light"] .settings-top {
    background: rgba(255, 255, 255, 0.90);
    border-bottom-color: rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .setting-group {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.09);
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  body[data-theme="light"] .theme-segmented {
    background: #E2E8F0;
    border-color: rgba(15, 23, 42, 0.08);
  }
  body[data-theme="light"] .btn-theme-opt { color: #475569; }
  body[data-theme="light"] .btn-theme-opt:hover { background: rgba(255, 255, 255, 0.55); color: #0F172A; }
  body[data-theme="light"] .btn-theme-opt.active {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.10);
    color: #0284C7;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.12);
  }
  body[data-theme="light"] .setting-select,
  body[data-theme="light"] .setting-input {
    background: #F8FAFC;
    border-color: rgba(15, 23, 42, 0.15);
    color: #0F172A;
    color-scheme: light;
  }
  body[data-theme="light"] .setting-select option { background: #FFFFFF; color: #0F172A; }
  body[data-theme="light"] .settings-view input[type="checkbox"] {
    background: rgba(15, 23, 42, 0.18);
    border-color: rgba(15, 23, 42, 0.15);
  }
  body[data-theme="light"] .btn-timing,
  body[data-theme="light"] .btn-sort,
  body[data-theme="light"] .setting-action-btn {
    background: #F1F5F9;
    border-color: rgba(15, 23, 42, 0.10);
    color: #334155;
  }
  body[data-theme="light"] .btn-timing:hover,
  body[data-theme="light"] .btn-sort:hover,
  body[data-theme="light"] .setting-action-btn:hover {
    background: #E2E8F0;
    color: #0F172A;
  }
  body[data-theme="light"] .btn-timing.active,
  body[data-theme="light"] .setting-action-btn.primary {
    background: rgba(2, 132, 199, 0.13);
    border-color: rgba(2, 132, 199, 0.35);
    color: #0369A1;
  }
  body[data-theme="light"] .reorder-item {
    background: #F8FAFC;
    border-color: rgba(15, 23, 42, 0.08);
    color: #0F172A;
  }
  body[data-theme="light"] .btn-shift {
    background: #E2E8F0;
    color: #1E293B;
  }
  body[data-theme="light"] .btn-save-order {
    background: rgba(16, 185, 129, 0.14);
    border-color: rgba(16, 185, 129, 0.35);
    color: #047857;
  }
  body[data-theme="light"] .share-url-pill {
    background: #F1F5F9;
    border-color: rgba(15, 23, 42, 0.10);
    color: #475569;
  }
  body[data-theme="light"] .drilldown-feed::-webkit-scrollbar-thumb,
  body[data-theme="light"] .settings-scroll::-webkit-scrollbar-thumb,
  body[data-theme="light"] .reorder-list::-webkit-scrollbar-thumb {
    background: rgba(15, 23, 42, 0.18);
  }
  body[data-theme="light"] .mini-status-bar.mini-ok {
    background: #FFFFFF;
    border-color: rgba(15, 23, 42, 0.14);
    color: #0F172A;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.95);
  }
  body[data-theme="light"] .mini-status-bar.mini-wait {
    background: linear-gradient(135deg, #E0F2FE, #FFFFFF);
    border-color: rgba(2, 132, 199, 0.45);
    color: #0369A1;
  }
  body[data-theme="light"] .mini-status-bar.mini-early {
    background: linear-gradient(135deg, #FEF9C3, #FFFFFF);
    border-color: rgba(202, 138, 4, 0.45);
    color: #854D0E;
  }
  body[data-theme="light"] .mini-status-bar.mini-sanity {
    background: linear-gradient(135deg, #FEF3C7, #FFFFFF);
    border-color: rgba(217, 119, 6, 0.48);
    color: #92400E;
  }
  body[data-theme="light"] .mini-status-bar.mini-late {
    background: linear-gradient(135deg, #FFEDD5, #FFFFFF);
    border-color: rgba(234, 88, 12, 0.48);
    color: #9A3412;
  }
  body[data-theme="light"] .mini-status-bar.mini-missing {
    background: linear-gradient(135deg, #FEE2E2, #FFFFFF);
    border-color: rgba(220, 38, 38, 0.52);
    color: #991B1B;
  }
  body[data-theme="light"] .mini-status-bar.mini-offline {
    background: #F1F5F9;
    border-color: rgba(100, 116, 139, 0.32);
    color: #475569;
  }
  body[data-theme="light"] .btn-capsule-expand { color: #475569; }
  body[data-theme="light"] .btn-capsule-expand:hover { background: rgba(15, 23, 42, 0.08); color: #0F172A; }
  body[data-theme="light"] .mini-status-bar.has-update .btn-capsule-expand::after { border-color: #FFFFFF; }
  body[data-theme="light"] .capsule-ratio { color: rgba(15, 23, 42, 0.65); }
  body[data-theme="light"] .capsule-ist { color: rgba(15, 23, 42, 0.74); }
  body[data-theme="light"] .capsule-divider { background: rgba(15, 23, 42, 0.14); }
  body[data-theme="light"] .capsule-comp-track,
  body[data-theme="light"] .capsule-scan-track { stroke: rgba(15, 23, 42, 0.12); }
  body[data-theme="light"] .capsule-scan-arc { stroke: rgba(2, 132, 199, 0.85); }
  body[data-theme="light"] .widget-toast {
    background: rgba(255, 255, 255, 0.96);
    border-color: rgba(15, 23, 42, 0.14);
    box-shadow: 0 8px 20px rgba(15, 23, 42, 0.14);
    color: #0F172A;
  }
  body[data-theme="light"] .widget-toast.toast-error { border-color: rgba(220, 38, 38, 0.45); color: #B91C1C; }
  body[data-theme="light"] .widget-toast.toast-success { border-color: rgba(16, 185, 129, 0.45); color: #047857; }

  /* --------------------------------------------------------------------------
     APPLE GLASSMORPHISM THEME (Liquid Frosted Glass)
     -------------------------------------------------------------------------- */
  body[data-theme="glass"] {
    background:
      radial-gradient(circle at 14% 8%, rgba(56, 189, 248, 0.28), transparent 46%),
      radial-gradient(circle at 86% 90%, rgba(129, 140, 248, 0.24), transparent 50%),
      linear-gradient(155deg, #0E172A 0%, #16243E 52%, #0C1424 100%);
  }
  body[data-theme="glass"] .widget-card {
    background: linear-gradient(160deg, rgba(255, 255, 255, 0.13) 0%, rgba(255, 255, 255, 0.04) 45%, rgba(15, 23, 42, 0.26) 100%);
    backdrop-filter: blur(24px) saturate(185%);
    -webkit-backdrop-filter: blur(24px) saturate(185%);
    border-color: rgba(255, 255, 255, 0.22);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.30), inset 0 -1px 0 rgba(255, 255, 255, 0.06);
  }
  body[data-theme="glass"] .widget-header {
    background: rgba(255, 255, 255, 0.06);
    border-bottom-color: rgba(255, 255, 255, 0.14);
  }
  body[data-theme="glass"] .clock-section,
  body[data-theme="glass"] .matrix-header,
  body[data-theme="glass"] .drilldown-header,
  body[data-theme="glass"] .drilldown-summary {
    background: rgba(255, 255, 255, 0.035);
    border-bottom-color: rgba(255, 255, 255, 0.11);
  }
  body[data-theme="glass"] .scan-pill,
  body[data-theme="glass"] .btn-scan-refresh {
    background: rgba(255, 255, 255, 0.10);
    border-color: rgba(255, 255, 255, 0.18);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.18);
  }
  body[data-theme="glass"] .btn-scan-refresh:hover {
    background: rgba(255, 255, 255, 0.18);
    border-color: rgba(255, 255, 255, 0.28);
    color: #FFFFFF;
  }
  body[data-theme="glass"] .station-box {
    backdrop-filter: blur(12px) saturate(160%);
    -webkit-backdrop-filter: blur(12px) saturate(160%);
  }
  body[data-theme="glass"] .station-box.box-ok {
    background: linear-gradient(155deg, rgba(255, 255, 255, 0.12), rgba(255, 255, 255, 0.04));
    border-color: rgba(255, 255, 255, 0.18);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.26), 0 4px 14px rgba(2, 6, 23, 0.22);
  }
  body[data-theme="glass"] .station-box.box-ok:hover {
    background: linear-gradient(155deg, rgba(255, 255, 255, 0.17), rgba(255, 255, 255, 0.07));
    border-color: rgba(255, 255, 255, 0.30);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.34), 0 6px 16px rgba(2, 6, 23, 0.30);
  }
  body[data-theme="glass"] .station-box.box-wait {
    background: linear-gradient(145deg, rgba(56, 189, 248, 0.22), rgba(14, 165, 233, 0.08));
    border-color: rgba(125, 211, 252, 0.52);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.28), 0 4px 14px rgba(14, 165, 233, 0.18);
  }
  body[data-theme="glass"] .station-box.box-early {
    background: linear-gradient(145deg, rgba(250, 204, 21, 0.22), rgba(161, 98, 7, 0.10));
    border-color: rgba(250, 204, 21, 0.50);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.24), 0 4px 12px rgba(234, 179, 8, 0.16);
  }
  body[data-theme="glass"] .station-box.box-sanity {
    background: linear-gradient(145deg, rgba(251, 191, 36, 0.24), rgba(180, 83, 9, 0.11));
    border-color: rgba(251, 191, 36, 0.56);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.24), 0 4px 12px rgba(245, 158, 11, 0.18);
  }
  body[data-theme="glass"] .station-box.box-late {
    background: linear-gradient(145deg, rgba(251, 146, 60, 0.26), rgba(194, 65, 12, 0.12));
    border-color: rgba(251, 146, 60, 0.58);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.24), 0 4px 14px rgba(249, 115, 22, 0.20);
  }
  body[data-theme="glass"] .station-box.box-missing {
    background: linear-gradient(145deg, rgba(248, 113, 113, 0.28), rgba(153, 27, 27, 0.14));
    border-color: rgba(248, 113, 113, 0.65);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.24), 0 4px 14px rgba(239, 68, 68, 0.24);
  }
  body[data-theme="glass"] .widget-footer {
    background: rgba(15, 23, 42, 0.26);
    border-top-color: rgba(255, 255, 255, 0.13);
  }
  body[data-theme="glass"] .btn-dashboard,
  body[data-theme="glass"] .btn-refresh,
  body[data-theme="glass"] .btn-back,
  body[data-theme="glass"] .btn-settings-share,
  body[data-theme="glass"] .btn-done {
    background: rgba(255, 255, 255, 0.11);
    border-color: rgba(255, 255, 255, 0.20);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.20);
  }
  body[data-theme="glass"] .btn-dashboard:hover,
  body[data-theme="glass"] .btn-refresh:hover,
  body[data-theme="glass"] .btn-back:hover,
  body[data-theme="glass"] .btn-settings-share:hover,
  body[data-theme="glass"] .btn-done:hover {
    background: rgba(255, 255, 255, 0.18);
    border-color: rgba(255, 255, 255, 0.30);
  }
  body[data-theme="glass"] .settings-view {
    background: transparent;
  }
  body[data-theme="glass"] .settings-top {
    background: rgba(15, 23, 42, 0.42);
    border-bottom-color: rgba(255, 255, 255, 0.14);
    backdrop-filter: blur(18px);
  }
  body[data-theme="glass"] .setting-group,
  body[data-theme="glass"] .feed-card {
    background: rgba(255, 255, 255, 0.08);
    border-color: rgba(255, 255, 255, 0.16);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.18);
    backdrop-filter: blur(14px);
  }
  body[data-theme="glass"] .theme-segmented {
    background: rgba(15, 23, 42, 0.36);
    border-color: rgba(255, 255, 255, 0.16);
  }
  body[data-theme="glass"] .btn-theme-opt.active {
    background: rgba(255, 255, 255, 0.20);
    border-color: rgba(255, 255, 255, 0.36);
    color: #FFFFFF;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.30), 0 2px 8px rgba(2, 6, 23, 0.24);
  }
  body[data-theme="glass"] .mini-status-bar.mini-ok {
    background: linear-gradient(135deg, rgba(30, 41, 59, 0.88), rgba(15, 23, 42, 0.92));
    border-color: rgba(255, 255, 255, 0.24);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.26);
  }
  body[data-theme="glass"] .widget-toast {
    background: rgba(15, 23, 42, 0.86);
    border-color: rgba(255, 255, 255, 0.24);
    backdrop-filter: blur(16px);
  }

  /* --------------------------------------------------------------------------
     ULTRA-MINIMALIST THEME (Pure Station Information Only)
     -------------------------------------------------------------------------- */
  body[data-theme="minimal"] {
    --bg-canvas: #0B0C0E;
    --text-primary: #F1F5F9;
    --text-secondary: #94A3B8;
    --text-muted: #64748B;
    background: #0B0C0E;
  }
  body[data-theme="minimal"] .widget-card {
    background: #0B0C0E;
    border: 1px solid rgba(255, 255, 255, 0.07);
    box-shadow: none;
    border-radius: 8px;
  }
  /* Strip all non-station chrome: title, cloud icon, live dot, clocks, scan pill, legend, banners, footer */
  body[data-theme="minimal"] .title-area,
  body[data-theme="minimal"] .controls-divider,
  body[data-theme="minimal"] .clock-section,
  body[data-theme="minimal"] .matrix-header,
  body[data-theme="minimal"] .offline-banner,
  body[data-theme="minimal"] .alert-banner,
  body[data-theme="minimal"] .update-banner,
  body[data-theme="minimal"] #viewMatrix .widget-footer,
  body[data-theme="minimal"] .station-box.box-wait::after {
    display: none !important;
  }
  /* Whisper-quiet drag strip at top; controls stay unobtrusive until hover */
  body[data-theme="minimal"] .widget-header {
    padding: 3px 6px 0 6px;
    border-bottom: none;
    min-height: 18px;
    justify-content: flex-end;
  }
  body[data-theme="minimal"] .controls-area {
    opacity: 0.16;
    transition: opacity 0.16s ease;
  }
  body[data-theme="minimal"] .widget-card:hover .controls-area,
  body[data-theme="minimal"] .controls-area:focus-within {
    opacity: 0.92;
  }
  body[data-theme="minimal"] .btn-control {
    width: 18px;
    height: 18px;
    border-radius: 4px;
    color: #94A3B8;
  }
  body[data-theme="minimal"] .btn-control.active,
  body[data-theme="minimal"] .btn-control.alert-on {
    background: transparent;
    border-color: transparent;
  }
  /* Pure 12-row typographic station matrix */
  body[data-theme="minimal"] .matrix-body {
    grid-template-columns: 1fr;
    grid-auto-rows: 1fr;
    gap: 0;
    padding: 2px 10px 8px 10px;
  }
  body[data-theme="minimal"] .station-box {
    flex-direction: row;
    align-items: center;
    gap: 8px;
    padding: 0 4px;
    border: none !important;
    border-bottom: 1px solid rgba(255, 255, 255, 0.05) !important;
    border-radius: 0;
    background: transparent !important;
    box-shadow: none !important;
    animation: none !important;
    transform: none !important;
  }
  body[data-theme="minimal"] .station-box:last-child {
    border-bottom: none !important;
  }
  body[data-theme="minimal"] .station-box:hover {
    background: rgba(255, 255, 255, 0.03) !important;
  }
  body[data-theme="minimal"] .box-top,
  body[data-theme="minimal"] .box-bottom {
    display: contents;
  }
  body[data-theme="minimal"] .box-name {
    order: 1;
    flex: 1;
    min-width: 0;
    font-size: 0.77rem;
    font-weight: 500;
    color: #F1F5F9;
    margin: 0;
  }
  body[data-theme="minimal"] .box-id-wrap {
    order: 2;
    flex-shrink: 0;
    width: 48px;
    justify-content: flex-end;
  }
  body[data-theme="minimal"] .box-id {
    font-size: 0.62rem;
    color: #64748B;
  }
  body[data-theme="minimal"] .box-sanity-pill {
    background: transparent;
    border: none;
    padding: 0;
    color: #FBBF24;
  }
  body[data-theme="minimal"] .box-dots {
    order: 3;
    flex-shrink: 0;
    gap: 2px;
  }
  body[data-theme="minimal"] .mini-slot {
    width: 3px;
    height: 9px;
    border-radius: 1px;
  }
  body[data-theme="minimal"] .ms-pending {
    animation: none;
  }
  body[data-theme="minimal"] .box-count {
    order: 4;
    width: 24px;
    text-align: right;
    font-size: 0.62rem;
    color: #64748B;
    flex-shrink: 0;
  }
  body[data-theme="minimal"] .tag-ok-dot {
    order: 5;
    width: 5px;
    height: 5px;
    margin-left: 41px;
    margin-right: 2px;
    box-shadow: none;
  }
  body[data-theme="minimal"] .box-status-tag {
    order: 5;
    width: 48px;
    justify-content: flex-end;
    background: transparent !important;
    border: none !important;
    padding: 0;
    font-size: 0.58rem;
    letter-spacing: 0.02em;
  }
  body[data-theme="minimal"] .tag-wait { color: #38BDF8; }
  body[data-theme="minimal"] .tag-wait-dot { display: none; }
  body[data-theme="minimal"] .tag-early { color: #FACC15; }
  body[data-theme="minimal"] .tag-sanity { color: #FBBF24; }
  body[data-theme="minimal"] .tag-late { color: #FB923C; }
  body[data-theme="minimal"] .tag-missing { color: #F87171; }
  body[data-theme="minimal"] .tag-offline { color: #64748B; }
  /* Minimalist Drilldown & Settings & Capsule */
  body[data-theme="minimal"] .drilldown-header,
  body[data-theme="minimal"] .drilldown-summary,
  body[data-theme="minimal"] .settings-top {
    background: #0B0C0E;
    border-bottom-color: rgba(255, 255, 255, 0.06);
  }
  body[data-theme="minimal"] .drilldown-summary > span:last-child {
    display: none;
  }
  body[data-theme="minimal"] .feed-card {
    background: transparent;
    border: none;
    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 0;
    padding: 6px 6px 6px 8px;
  }
  body[data-theme="minimal"] .feed-raw-text {
    background: transparent;
    border: none;
    padding: 2px 0 0 0;
    color: #CBD5E1;
  }
  body[data-theme="minimal"] #viewDrilldown .widget-footer {
    background: #0B0C0E;
    border-top-color: rgba(255, 255, 255, 0.06);
  }
  body[data-theme="minimal"] .settings-view {
    background: #0B0C0E;
  }
  body[data-theme="minimal"] .setting-group {
    background: rgba(255, 255, 255, 0.02);
    border-color: rgba(255, 255, 255, 0.06);
  }
  body[data-theme="minimal"] .mini-status-bar {
    background: #0B0C0E !important;
    box-shadow: none !important;
    animation: none !important;
  }
  body[data-theme="minimal"] .mini-status-bar .capsule-dot,
  body[data-theme="minimal"] .mini-status-bar .capsule-led {
    box-shadow: none !important;
  }
  body[data-theme="minimal"] .mini-status-bar .capsule-dot {
    animation: none !important;
  }
</style>
</head>
<body>

<div class="widget-card" id="widgetCard">
  <!-- Draggable Header -->
  <div class="widget-header" onmousedown="startWindowDrag(event)">
    <div class="title-area">
      <span class="title-icon" aria-hidden="true">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"></path>
        </svg>
      </span>
      <span class="title-text">IMD SYNOP</span>
      <span class="pulse-dot" id="livePulseDot" title="Live Observation Active"></span>
    </div>
    <div class="controls-area">
      <button class="btn-control alert-on" id="btnSound" title="Toggle Late Synop Audio Alert" aria-label="Toggle Late Synop Audio Alert" onclick="toggleSound()">
        <svg class="icon-sound-on" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"></path>
          <path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"></path>
        </svg>
        <svg class="icon-sound-off" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M8.7 3A6 6 0 0 1 18 8a21.3 21.3 0 0 0 .6 5"></path>
          <path d="M17 17H3s3-2 3-9a4.67 4.67 0 0 1 .3-1.7"></path>
          <path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"></path>
          <line x1="2" y1="2" x2="22" y2="22"></line>
        </svg>
      </button>
      <button class="btn-control" id="btnSettings" title="Widget Settings (Opacity, Scan, Ordering)" aria-label="Widget Settings" onclick="toggleSettings()">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"></path>
          <circle cx="12" cy="12" r="3"></circle>
        </svg>
      </button>
      <button class="btn-control active" id="btnPin" title="Toggle Always on Top" aria-label="Toggle Always on Top" onclick="togglePin()">
        <svg class="icon-pin-on" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <line x1="12" y1="17" x2="12" y2="22"></line>
          <path d="M5 17h14v-1.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6h1a2 2 0 0 0 0-4H8a2 2 0 0 0 0 4h1v4.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24Z"></path>
        </svg>
        <svg class="icon-pin-off" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <line x1="2" y1="2" x2="22" y2="22"></line>
          <line x1="12" y1="17" x2="12" y2="22"></line>
          <path d="M9 9v1.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V17h12"></path>
          <path d="M15 9.34V6h1a2 2 0 0 0 0-4H7.89"></path>
        </svg>
      </button>
      <button class="btn-control" id="btnCompact" title="Minimize to Status Mini-Widget" aria-label="Minimize to Status Mini-Widget" onclick="toggleCompact()">
        <svg class="icon-collapse" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="4 14 10 14 10 20"></polyline>
          <polyline points="20 10 14 10 14 4"></polyline>
          <line x1="14" y1="10" x2="21" y2="3"></line>
          <line x1="3" y1="21" x2="10" y2="14"></line>
        </svg>
        <svg class="icon-expand" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="15 3 21 3 21 9"></polyline>
          <polyline points="9 21 3 21 3 15"></polyline>
          <line x1="21" y1="3" x2="14" y2="10"></line>
          <line x1="3" y1="21" x2="10" y2="14"></line>
        </svg>
      </button>
      <span class="controls-divider" aria-hidden="true"></span>
      <button class="btn-control close" title="Close Widget" aria-label="Close Widget" onclick="closeWidget()">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <line x1="18" y1="6" x2="6" y2="18"></line>
          <line x1="6" y1="6" x2="18" y2="18"></line>
        </svg>
      </button>
    </div>
  </div>

  <!-- Clock & Scan Status Bar (also draggable) -->
  <div class="clock-section" style="cursor: grab;" onmousedown="startWindowDrag(event)">
    <span class="clock-utc" id="clockUtc"><span class="clock-hhmm">--:--</span><span class="clock-ss">:-- UTC</span></span>
    <div class="clock-right">
      <span class="clock-ist" id="clockIst">--:--:-- IST</span>
      <span class="scan-pill" title="Dynamic Polling Status">
        <span class="active-poll-spinner" id="activePollSpinner" title="Synop Expectation Period Active"></span>
        <span id="scanCountdown">Scan: 1m</span>
      </span>
      <button class="btn-scan-refresh" id="btnRefresh" title="Refresh Now" aria-label="Refresh Now" onclick="triggerRefresh()">
        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"></path>
          <path d="M21 3v5h-5"></path>
          <path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"></path>
          <path d="M8 16H3v5"></path>
        </svg>
      </button>
    </div>
  </div>

  <!-- Capsule Mini-Widget (visible when minimized to compact capsule mode) -->
  <div class="mini-status-bar mini-ok" id="miniStatusBar" onmousedown="startWindowDrag(event)" ondblclick="toggleCompact()" title="Drag to move · Double-click or click expand">
    <div class="capsule-left">
      <span class="capsule-ring-wrap">
        <svg class="capsule-comp-ring" viewBox="0 0 20 20" aria-hidden="true">
          <circle class="capsule-comp-track" cx="10" cy="10" r="8"></circle>
          <circle class="capsule-comp-arc" id="capsuleCompArc" cx="10" cy="10" r="8" stroke-dasharray="50.265" stroke-dashoffset="0"></circle>
        </svg>
        <span class="capsule-dot"></span>
      </span>
      <span class="capsule-label" id="miniStatusText">All OK</span>
      <span class="capsule-ratio" id="capsuleRatio">--/--</span>
    </div>
    <span class="capsule-divider" aria-hidden="true"></span>
    <div class="capsule-leds" id="capsuleLeds" aria-label="Station Status Indicators"></div>
    <span class="capsule-divider" aria-hidden="true"></span>
    <div class="capsule-right">
      <span class="capsule-cycle" id="capsuleCycle" aria-hidden="true">--Z</span>
      <span class="capsule-ist" id="capsuleIst">--:-- IST</span>
      <span class="capsule-meta" id="capsuleMeta">--</span>
      <span class="capsule-expand-wrap">
        <svg class="capsule-scan-ring" viewBox="0 0 24 24" aria-hidden="true">
          <circle class="capsule-scan-track" cx="12" cy="12" r="10"></circle>
          <circle class="capsule-scan-arc" id="capsuleScanArc" cx="12" cy="12" r="10" stroke-dasharray="62.832" stroke-dashoffset="0"></circle>
        </svg>
        <button class="btn-capsule-expand" id="btnCapsuleExpand" onclick="event.stopPropagation(); toggleCompact();" title="Expand Full Grid" aria-label="Expand Full Grid">
          <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="15 3 21 3 21 9"></polyline>
            <polyline points="9 21 3 21 3 15"></polyline>
            <line x1="21" y1="3" x2="14" y2="10"></line>
            <line x1="3" y1="21" x2="10" y2="14"></line>
          </svg>
        </button>
      </span>
    </div>
  </div>

  <!-- Offline Banner (shown when internet / AMSS is unreachable) -->
  <div class="offline-banner" id="offlineBanner" onclick="triggerRefresh()" title="Click to retry connection">
    <span class="banner-lead">
      <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;">
        <line x1="2" y1="2" x2="22" y2="22"></line>
        <path d="M8.5 16.5a5 5 0 0 1 7 0"></path>
        <path d="M2 8.82a15 15 0 0 1 4.17-2.65"></path>
        <path d="M10.66 5c4.01-.36 8.14.9 11.34 3.76"></path>
        <path d="M16.85 11.25a10 10 0 0 1 2.22 1.68"></path>
        <path d="M5 13a10 10 0 0 1 5.24-2.76"></path>
        <line x1="12" y1="20" x2="12.01" y2="20"></line>
      </svg>
      <span id="offlineBannerText">No Internet · Reconnecting...</span>
    </span>
    <span style="color: var(--accent-sky); font-weight: 700; display: inline-flex; align-items: center; gap: 3px; flex-shrink: 0;">
      <span>Retry</span>
      <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"></path>
        <path d="M21 3v5h-5"></path>
        <path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"></path>
        <path d="M8 16H3v5"></path>
      </svg>
    </span>
  </div>

  <!-- Alert Banner (shown when a station sends late synop) -->
  <div class="alert-banner" id="alertBanner" onclick="onAlertBannerClick()">
    <span class="banner-lead">
      <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;">
        <path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path>
        <line x1="12" y1="9" x2="12" y2="13"></line>
        <line x1="12" y1="17" x2="12.01" y2="17"></line>
      </svg>
      <span id="alertBannerText">Late Synop Detected</span>
    </span>
    <div style="display: flex; align-items: center; gap: 6px; flex-shrink: 0;">
      <button class="btn-alert-ok" onclick="acknowledgeAlert(event)" title="Silence alert tone">OK</button>
      <span style="display:inline-flex;align-items:center;gap:2px;">Inspect
        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"></polyline></svg>
      </span>
    </div>
  </div>

  <!-- OTA Update Banner (shown when a newer GitHub Release is available) -->
  <div class="update-banner" id="updateBanner">
    <span class="banner-lead">
      <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;">
        <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
        <polyline points="7 10 12 15 17 10"></polyline>
        <line x1="12" y1="15" x2="12" y2="3"></line>
      </svg>
      <span id="updateBannerText">Update available</span>
    </span>
    <div style="display: flex; align-items: center; gap: 4px; flex-shrink: 0;">
      <button class="btn-update-cta" id="btnBannerUpdate" onclick="installUpdateNow()">Update</button>
      <button class="btn-banner-dismiss" onclick="dismissUpdateBanner()" title="Dismiss">
        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <line x1="18" y1="6" x2="6" y2="18"></line>
          <line x1="6" y1="6" x2="18" y2="18"></line>
        </svg>
      </button>
    </div>
  </div>

  <!-- 1. ZERO-SCROLL BOX GRID VIEW -->
  <div class="view-panel" id="viewMatrix">
    <div class="matrix-header">
      <div class="matrix-title-group">
        <span class="legend-title">Stations (12)</span>
        <button class="btn-reset-colors" id="btnResetColors" onclick="resetBoxColors()" title="Reset orange/red station box colors to OK (keeps dot streak)" aria-label="Reset station box colors">
          <svg width="9" height="9" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="20 6 9 17 4 12"></polyline>
          </svg>
          <span>Reset</span>
        </button>
      </div>
      <div class="legend-pills" id="legendCounts">
        <span class="legend-item"><span class="legend-dot dot-ok"></span>OK</span>
        <span class="legend-item"><span class="legend-dot dot-early"></span>Early</span>
        <span class="legend-item"><span class="legend-dot dot-late"></span>Late</span>
        <span class="legend-item"><span class="legend-dot dot-missing"></span>Miss</span>
      </div>
    </div>
    <div class="matrix-body" id="matrixRows">
      <div class="matrix-loading">
        <span class="matrix-loading-spinner" aria-hidden="true"></span>
        <span>Ingesting bulletins...</span>
      </div>
    </div>
  </div>

  <!-- 2. STATION DRILL-DOWN VIEW (All Relevant Information + Reverse Chronological Feed) -->
  <div class="view-panel drilldown-view" id="viewDrilldown">
    <div class="drilldown-header">
      <button class="btn-back" onclick="closeDrilldown()">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"></polyline></svg>
        <span>All Stations</span>
      </button>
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
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect>
          <path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path>
        </svg>
        <span>Copy Latest AAXX</span>
      </button>
      <button class="btn-dd-reset" id="btnResetStationColor" onclick="resetBoxColors(activeDrilldownId)" title="Reset this station box color to OK (keeps dot streak)" aria-label="Reset station box color">
        <span>Reset Color</span>
      </button>
      <button class="btn-refresh" title="Refresh Station" aria-label="Refresh Station" onclick="triggerRefresh()">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"></path>
          <path d="M21 3v5h-5"></path>
          <path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"></path>
          <path d="M8 16H3v5"></path>
        </svg>
      </button>
    </div>
  </div>

  <!-- 3. SETTINGS OVERLAY VIEW (Opacity, Scan Interval, Re-ordering) -->
  <div class="view-panel settings-view" id="viewSettings">
    <div class="settings-top">
      <span class="settings-heading">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="color: var(--text-secondary);">
          <path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"></path>
          <circle cx="12" cy="12" r="3"></circle>
        </svg>
        <span>Widget Preferences</span>
      </span>
      <div class="settings-top-actions">
        <button class="btn-settings-share" id="btnShare" title="Share with Friends" aria-label="Share with Friends" onclick="shareWithFriends()">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="18" cy="5" r="3"></circle>
            <circle cx="6" cy="12" r="3"></circle>
            <circle cx="18" cy="19" r="3"></circle>
            <line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line>
            <line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line>
          </svg>
        </button>
        <button class="btn-done" onclick="closeSettings()">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"></polyline></svg>
          <span>Done</span>
        </button>
      </div>
    </div>

    <div class="settings-scroll" id="settingsScroll">
    <div class="settings-eyebrow">APPEARANCE &amp; ALERTS</div>

    <!-- Theme Switcher -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Theme</span>
        <span class="setting-val-tag" id="themeVal">Dark</span>
      </div>
      <div class="theme-segmented" role="group" aria-label="Widget Theme">
        <button type="button" class="btn-theme-opt active" data-theme-opt="dark" onclick="changeTheme('dark')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"></path>
          </svg>
          <span>Dark</span>
        </button>
        <button type="button" class="btn-theme-opt" data-theme-opt="light" onclick="changeTheme('light')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="4"></circle>
            <path d="M12 2v2"></path><path d="M12 20v2"></path>
            <path d="m4.93 4.93 1.41 1.41"></path><path d="m17.66 17.66 1.41 1.41"></path>
            <path d="M2 12h2"></path><path d="M20 12h2"></path>
            <path d="m6.34 17.66-1.41 1.41"></path><path d="m19.07 4.93-1.41 1.41"></path>
          </svg>
          <span>Light</span>
        </button>
        <button type="button" class="btn-theme-opt" data-theme-opt="glass" onclick="changeTheme('glass')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="m12 3-1.912 5.813a2 2 0 0 1-1.275 1.275L3 12l5.813 1.912a2 2 0 0 1 1.275 1.275L12 21l1.912-5.813a2 2 0 0 1 1.275-1.275L21 12l-5.813-1.912a2 2 0 0 1-1.275-1.275L12 3Z"></path>
          </svg>
          <span>Apple Glass</span>
        </button>
        <button type="button" class="btn-theme-opt" data-theme-opt="minimal" onclick="changeTheme('minimal')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <line x1="4" y1="7" x2="20" y2="7"></line>
            <line x1="4" y1="12" x2="20" y2="12"></line>
            <line x1="4" y1="17" x2="14" y2="17"></line>
          </svg>
          <span>Minimal</span>
        </button>
      </div>
    </div>

    <!-- Opacity Level Changer -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Glass Opacity</span>
        <span class="setting-val-tag" id="opacityVal">88%</span>
      </div>
      <input type="range" class="opacity-slider" id="opacitySlider" min="30" max="100" value="88" oninput="changeOpacity(this.value)">
    </div>

    <!-- Sound Alert Settings -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Sound Notifications</span>
        <div style="display: flex; gap: 4px;">
          <button class="btn-back" style="font-size: 0.58rem; padding: 2px 6px;" onclick="testCalmSound()">
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
              <path d="M9 18V5l12-2v13"></path>
              <circle cx="6" cy="18" r="3"></circle>
              <circle cx="18" cy="16" r="3"></circle>
            </svg>
            <span>Test Calm</span>
          </button>
          <button class="btn-back" style="font-size: 0.58rem; padding: 2px 6px;" onclick="testAlertSound()">
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
              <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>
              <path d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>
              <path d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>
            </svg>
            <span>Test Late</span>
          </button>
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

    <!-- Floating Capsule Auto-Shrink -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Floating Capsule</span>
      </div>
      <label class="setting-check-row" style="margin-top: 2px;">
        <span>Auto-shrink capsule when idle</span>
        <input type="checkbox" id="cfgCapsuleAutoShrink" checked onchange="toggleCapsuleAutoShrink(this.checked)">
      </label>
      <div style="font-size: 0.62rem; color: var(--text-muted); margin-top: 4px;">
        Shrinks to a micro status pill when idle and expands on hover or active alerts.
      </div>
    </div>

    <div class="settings-eyebrow">POLLING &amp; SYNC</div>

    <!-- Dynamic Polling & Window Controls -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Polling Mode &amp; Timing</span>
        <span class="setting-val-tag" id="timingVal">Dynamic</span>
      </div>
      <div class="timing-buttons" style="margin-bottom: 6px;">
        <button type="button" class="btn-timing active" id="modeDynamicBtn" onclick="setPollingMode('dynamic')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon>
          </svg>
          <span>Auto Dynamic</span>
        </button>
        <button type="button" class="btn-timing" id="modeFixedBtn" onclick="setPollingMode('fixed')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="10"></circle>
            <polyline points="12 6 12 12 16 14"></polyline>
          </svg>
          <span>Fixed</span>
        </button>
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
          <button type="button" class="btn-timing" onclick="changeFixedTiming(30, '30s')">30s</button>
          <button type="button" class="btn-timing active" onclick="changeFixedTiming(60, '1m')">1m</button>
          <button type="button" class="btn-timing" onclick="changeFixedTiming(120, '2m')">2m</button>
          <button type="button" class="btn-timing" onclick="changeFixedTiming(300, '5m')">5m</button>
          <button type="button" class="btn-timing" onclick="changeFixedTiming(600, '10m')">10m</button>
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

    <div class="settings-eyebrow">STATION ORDER</div>

    <!-- Station Re-structuring -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Re-structure Station Order</span>
      </div>
      <div class="sort-actions">
        <button type="button" class="btn-sort" onclick="sortStations('attention')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path>
            <line x1="12" y1="9" x2="12" y2="13"></line>
            <line x1="12" y1="17" x2="12.01" y2="17"></line>
          </svg>
          <span>Attention First</span>
        </button>
        <button type="button" class="btn-sort" onclick="sortStations('id')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <line x1="4" y1="9" x2="20" y2="9"></line>
            <line x1="4" y1="15" x2="20" y2="15"></line>
            <line x1="10" y1="3" x2="8" y2="21"></line>
            <line x1="16" y1="3" x2="14" y2="21"></line>
          </svg>
          <span>By ID</span>
        </button>
        <button type="button" class="btn-sort" onclick="sortStations('name')">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="4 7 4 4 20 4 20 7"></polyline>
            <line x1="9" y1="20" x2="15" y2="20"></line>
            <line x1="12" y1="4" x2="12" y2="20"></line>
          </svg>
          <span>By Name</span>
        </button>
      </div>
      <div class="reorder-list" id="reorderList"></div>
      <button class="btn-save-order" onclick="saveStationOrder()">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="20 6 9 17 4 12"></polyline>
        </svg>
        <span>Save &amp; Persist Station Order</span>
      </button>
    </div>

    <div class="settings-eyebrow">UPDATES &amp; SHARING</div>

    <!-- OTA Updates -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>App Updates (OTA)</span>
        <span class="setting-val-tag" id="appVersionTag">v1.2.9</span>
      </div>
      <div id="updateStatusText" style="font-size: 0.62rem; color: var(--text-secondary);">
        Check GitHub Releases for the latest Windows build.
      </div>
      <label class="setting-check-row">
        <span>Auto-check for updates on launch</span>
        <input type="checkbox" id="cfgAutoUpdate" checked onchange="toggleAutoCheckUpdates(this.checked)">
      </label>
      <label class="setting-check-row">
        <span>Auto-install updates when ready</span>
        <input type="checkbox" id="cfgAutoInstallUpdate" checked onchange="toggleAutoInstallUpdates(this.checked)">
      </label>
      <div class="setting-action-row">
        <button class="setting-action-btn" id="btnCheckUpdates" onclick="checkUpdatesNow()">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"></path>
            <path d="M21 3v5h-5"></path>
            <path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"></path>
            <path d="M8 16H3v5"></path>
          </svg>
          <span>Check Now</span>
        </button>
        <button class="setting-action-btn primary" id="btnInstallUpdate" style="display: none;" onclick="installUpdateNow()">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
            <polyline points="7 10 12 15 17 10"></polyline>
            <line x1="12" y1="15" x2="12" y2="3"></line>
          </svg>
          <span>Install Update</span>
        </button>
      </div>
    </div>

    <!-- Share with Friends -->
    <div class="setting-group">
      <div class="setting-label-row">
        <span>Share with Friends</span>
      </div>
      <div style="font-size: 0.62rem; color: var(--text-muted);">
        Share the download link with fellow meteorological observers.
      </div>
      <div class="share-url-pill" id="shareUrlPreview">https://github.com/Aman6390/synop-sanity-checker/releases/latest</div>
      <div class="setting-action-row">
        <button class="setting-action-btn primary" onclick="shareWithFriends()">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect>
            <path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path>
          </svg>
          <span>Copy Invite Link</span>
        </button>
        <button class="setting-action-btn" onclick="openSharePage()">
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>
            <polyline points="15 3 21 3 21 9"></polyline>
            <line x1="10" y1="14" x2="21" y2="3"></line>
          </svg>
          <span>Open Page</span>
        </button>
      </div>
    </div>
    </div>
  </div>

  <div class="widget-toast" id="widgetToast" role="status" aria-live="polite"></div>
</div>

<script>
  function escHtml(v) {
    return String(v ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  const ICON_WARN_10 = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>';
  const ICON_WIFI_OFF_11 = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><line x1="2" y1="2" x2="22" y2="22"></line><path d="M8.5 16.5a5 5 0 0 1 7 0"></path><path d="M2 8.82a15 15 0 0 1 4.17-2.65"></path><path d="M10.66 5c4.01-.36 8.14.9 11.34 3.76"></path><path d="M16.85 11.25a10 10 0 0 1 2.22 1.68"></path><path d="M5 13a10 10 0 0 1 5.24-2.76"></path><line x1="12" y1="20" x2="12.01" y2="20"></line></svg>';
  const ICON_CHEVRON_UP = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="18 15 12 9 6 15"></polyline></svg>';
  const ICON_CHEVRON_DOWN = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>';

  let isPinned = true;
  let isCompact = false;
  let isSoundEnabled = true;
  let currentScanSecs = 900;
  let nextScanEpochMs = 0;
  let hasHydratedTimer = false;
  let isIdleMode = false;
  let isExpectationWindow = false;
  let nextWindowStartMs = 0;
  let isOfflineMode = false;
  let scanTimerInterval = null;
  let lastData = null;
  let activeDrilldownId = null;
  let isSettingsOpen = false;
  let stationsOrder = [];
  let toastTimer = null;
  let autoCheckUpdatesEnabled = true;
  let autoInstallUpdatesEnabled = true;
  let latestUpdateInfo = null;
  let dismissedUpdateTag = null;
  let stagedUpdateTag = null;
  let autoInstallTimer = null;
  let autoInstallCountdown = 0;
  let wasOfflineForUpdate = false;
  let isCheckingUpdates = false;
  let isInstallingUpdate = false;
  let shareAppUrl = 'https://github.com/Aman6390/synop-sanity-checker/releases/latest';
  let shareAppMessage = 'IMD SYNOP Monitor — Real-time WMO AAXX & SLA widget for Windows: ' + shareAppUrl;
  let acknowledgedBoxDateUtc = '';
  let acknowledgedBoxKeys = new Set();
  let capsuleAutoShrink = true;
  let isCapsuleHovered = false;
  let hasCapsuleAlertExpand = false;
  let isCapsuleExpanded = false;
  let capsuleCollapseTimer = null;

  function shouldCapsuleBeExpanded() {
    if (!isCompact) return false;
    if (!capsuleAutoShrink) return true;
    return Boolean(
      hasCapsuleAlertExpand
      || isCapsuleHovered
      || document.body.classList.contains('is-dragging')
    );
  }

  function applyCapsuleExpandState(forceSync = false) {
    const wantExpanded = shouldCapsuleBeExpanded();
    const bar = document.getElementById('miniStatusBar');
    if (bar) {
      bar.classList.toggle('is-micro', isCompact && !wantExpanded);
    }
    if (!isCompact) {
      isCapsuleExpanded = false;
      return;
    }
    if (!forceSync && wantExpanded === isCapsuleExpanded) return;
    isCapsuleExpanded = wantExpanded;
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_capsule_expanded) {
      window.pywebview.api.set_capsule_expanded(Boolean(wantExpanded)).catch(() => {});
    }
  }

  async function toggleCapsuleAutoShrink(enabled) {
    capsuleAutoShrink = Boolean(enabled);
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_capsule_auto_shrink) {
      try {
        capsuleAutoShrink = Boolean(await window.pywebview.api.set_capsule_auto_shrink(capsuleAutoShrink));
      } catch (e) {}
    }
    applyCapsuleExpandState(true);
  }

  function getCurrentUtcDateStr() {
    if (lastData && typeof lastData.last_fetch_iso === 'string' && lastData.last_fetch_iso.length >= 10) {
      return lastData.last_fetch_iso.slice(0, 10);
    }
    return new Date().toISOString().slice(0, 10);
  }

  function getSlotIssueKey(stationId, slot) {
    if (!slot) return '';
    if (slot.status === 'MISSING' || slot.status === 'LATE' || slot.status === 'VERY_LATE' || slot.status === 'LATE_OVERDUE') {
      return `slot:${stationId}:${slot.hour}`;
    }
    if (slot.status === 'EARLY') {
      return `early:${stationId}:${slot.hour}`;
    }
    return '';
  }

  function getSanityIssueKey(stationId, flag) {
    if (!flag) return '';
    return `sanity:${stationId}:${flag.code || ''}:${flag.header_timestamp || ''}:${flag.message || ''}`;
  }

  function collectActiveIssueKeysForStation(st) {
    const keys = [];
    if (!st || st.offline || isOfflineMode) return keys;
    (st.slots || []).forEach(slot => {
      const k = getSlotIssueKey(st.id, slot);
      if (k && !acknowledgedBoxKeys.has(k)) keys.push(k);
    });
    (st.sanity_flags || []).forEach(flag => {
      const k = getSanityIssueKey(st.id, flag);
      if (k && !acknowledgedBoxKeys.has(k)) keys.push(k);
    });
    return keys;
  }

  async function resetBoxColors(stationId = null) {
    if (!lastData || !lastData.stations) return;
    const todayUtc = getCurrentUtcDateStr();
    if (acknowledgedBoxDateUtc !== todayUtc) {
      acknowledgedBoxDateUtc = todayUtc;
      acknowledgedBoxKeys.clear();
    }
    let added = 0;
    lastData.stations.forEach(st => {
      if (stationId !== null && String(st.id) !== String(stationId)) return;
      collectActiveIssueKeysForStation(st).forEach(k => {
        if (!acknowledgedBoxKeys.has(k)) {
          acknowledgedBoxKeys.add(k);
          added++;
        }
      });
    });
    if (added === 0) return;

    acknowledgeAlert();
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_acknowledged_box_issues) {
      try {
        await window.pywebview.api.set_acknowledged_box_issues(
          JSON.stringify({ date_utc: todayUtc, keys: Array.from(acknowledgedBoxKeys) })
        );
      } catch (e) {
        console.warn('Could not persist box color reset:', e);
      }
    }
    renderData(lastData);
    showToast(stationId !== null ? 'Station box color reset (dot streak preserved).' : 'Station box colors reset (dot streak preserved).');
  }

  function showToast(message, isError = false) {
    const el = document.getElementById('widgetToast');
    if (!el) return;
    el.innerText = message;
    el.classList.remove('toast-error', 'toast-success', 'show');
    el.classList.add(isError ? 'toast-error' : 'toast-success');
    void el.offsetWidth;
    el.classList.add('show');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.classList.remove('show');
    }, 2400);
  }

  function getRemainingScanSecs() {
    if (nextScanEpochMs > 0) {
      return Math.max(0, Math.ceil((nextScanEpochMs - Date.now()) / 1000));
    }
    return Math.max(0, currentScanSecs);
  }

  function renderCountdownText() {
    const remainingSecs = getRemainingScanSecs();
    const mins = Math.floor(remainingSecs / 60);
    const secs = remainingSecs % 60;
    const timeStr = mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
    const el = document.getElementById('scanCountdown');
    if (el) {
      if (isOfflineMode) el.innerText = `Retry ${timeStr}`;
      else el.innerText = isIdleMode ? `Idle ${timeStr}` : `Scan in ${timeStr}`;
    }
    const capMeta = document.getElementById('capsuleMeta');
    if (capMeta) {
      const shortTime = mins > 0 ? `${mins}m` : `${secs}s`;
      capMeta.innerText = isOfflineMode ? `Off ${shortTime}` : shortTime;
    }
    const scanArc = document.getElementById('capsuleScanArc');
    if (scanArc) {
      const circ = 62.832;
      const total = Math.max(1, currentScanSecs || 60);
      const frac = Math.max(0.04, Math.min(1, remainingSecs / total));
      scanArc.setAttribute('stroke-dasharray', String(circ));
      scanArc.setAttribute('stroke-dashoffset', ((1 - frac) * circ).toFixed(2));
    }
    const expandBtn = document.getElementById('btnCapsuleExpand');
    if (expandBtn) {
      const prefix = isOfflineMode ? 'Retry' : 'Next scan';
      expandBtn.title = `Expand Full Grid · ${prefix} in ${timeStr}`;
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
    const clockUtcEl = document.getElementById('clockUtc');
    if (clockUtcEl) {
      clockUtcEl.innerHTML = `<span class="clock-hhmm">${utcHours}:${utcMins}</span><span class="clock-ss">:${utcSecs} UTC</span>`;
    }

    const istTime = new Date(now.getTime() + (5.5 * 60 * 60 * 1000));
    const istHours = String(istTime.getUTCHours()).padStart(2, '0');
    const istMins = String(istTime.getUTCMinutes()).padStart(2, '0');
    const istSecs = String(istTime.getUTCSeconds()).padStart(2, '0');
    document.getElementById('clockIst').innerText = `${istHours}:${istMins}:${istSecs} IST`;
    const capIstEl = document.getElementById('capsuleIst');
    if (capIstEl) {
      capIstEl.innerText = `${istHours}:${istMins} IST`;
    }

    // Scan countdown using absolute nextScanEpochMs so sleep/resume wakes immediately on schedule
    if (hasHydratedTimer) {
      const nowMs = Date.now();
      if (currentPollingMode === 'dynamic' && !isExpectationWindow && nextWindowStartMs > 0 && nowMs >= nextWindowStartMs) {
        nextWindowStartMs = 0;
        nextScanEpochMs = nowMs + currentScanSecs * 1000;
        loadData();
      } else if (nextScanEpochMs > 0 && nowMs >= nextScanEpochMs) {
        nextScanEpochMs = nowMs + currentScanSecs * 1000;
        loadData();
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
  let activeAlertKeys = new Set();
  const acknowledgedAlertKeys = new Set();
  let isNotifyNewEnabled = true;
  let hasBaselineSync = false;
  const knownReceivedSlots = new Set();
  let sharedAudioCtx = null;

  function hasUnacknowledgedAlerts() {
    for (const k of activeAlertKeys) {
      if (!acknowledgedAlertKeys.has(k)) return true;
    }
    return false;
  }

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

  function playAlertSound(force = false) {
    if (!force && !isSoundEnabled) return;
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
    if (!isSoundEnabled || !hasUnacknowledgedAlerts()) return;
    if (alertLoopInterval) return; // already ringing
    playAlertSound();
    alertLoopInterval = setInterval(() => {
      if (!isSoundEnabled || !hasUnacknowledgedAlerts()) {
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
    for (const k of activeAlertKeys) {
      acknowledgedAlertKeys.add(k);
    }
    stopContinuousAlert();
  }

  function testAlertSound() {
    playAlertSound(true);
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
      btn.classList.add('alert-on');
      btn.title = 'Late Synop Audio Alert: ON';
      if (hasUnacknowledgedAlerts()) {
        startContinuousAlert();
      }
    } else {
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
  let _dragPending = null;

  function __onNativeDragEnd() {
    document.body.classList.remove('is-dragging');
    if (_dragPending) {
      _dragPending.cleanup();
      _dragPending = null;
    }
    setTimeout(() => {
      const bar = document.getElementById('miniStatusBar');
      if (bar && !bar.matches(':hover')) {
        isCapsuleHovered = false;
      }
      applyCapsuleExpandState();
    }, 80);
  }
  window.__onNativeDragEnd = __onNativeDragEnd;

  function startWindowDrag(e) {
    if (e.button !== 0) return;
    if (e.target && e.target.closest('button, input, select, a, .scan-pill')) return;
    if (_dragPending) {
      _dragPending.cleanup();
      _dragPending = null;
    }
    const startX = e.screenX;
    const startY = e.screenY;

    const cleanup = () => {
      window.removeEventListener('mousemove', onMove, true);
      window.removeEventListener('mouseup', onUp, true);
      window.removeEventListener('pointerup', onUp, true);
      window.removeEventListener('pointercancel', onUp, true);
      window.removeEventListener('blur', onUp);
      document.body.classList.remove('is-dragging');
    };

    const onUp = () => {
      cleanup();
      _dragPending = null;
    };

    const onMove = (ev) => {
      if ((ev.buttons & 1) === 0) {
        onUp();
        return;
      }
      if (Math.abs(ev.screenX - startX) >= 3 || Math.abs(ev.screenY - startY) >= 3) {
        cleanup();
        _dragPending = null;
        if (window.pywebview && window.pywebview.api && window.pywebview.api.start_drag) {
          window.pywebview.api.start_drag();
        }
      }
    };

    _dragPending = { cleanup };
    document.body.classList.add('is-dragging');
    window.addEventListener('mousemove', onMove, true);
    window.addEventListener('mouseup', onUp, true);
    window.addEventListener('pointerup', onUp, true);
    window.addEventListener('pointercancel', onUp, true);
    window.addEventListener('blur', onUp);
  }

  let currentTheme = 'dark';
  const THEME_LABELS = { dark: 'Dark', light: 'Light', glass: 'Apple Glass', minimal: 'Ultra Minimal' };

  function applyThemeUI(theme, skipPersist) {
    const t = (theme === 'light' || theme === 'glass' || theme === 'minimal') ? theme : 'dark';
    currentTheme = t;
    document.body.setAttribute('data-theme', t);
    const valTag = document.getElementById('themeVal');
    if (valTag) valTag.innerText = THEME_LABELS[t] || 'Dark';
    document.querySelectorAll('.btn-theme-opt[data-theme-opt]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.themeOpt === t);
    });
    const slider = document.getElementById('opacitySlider');
    if (slider) changeOpacity(slider.value, true);
    if (!skipPersist && window.pywebview && window.pywebview.api && window.pywebview.api.set_theme) {
      window.pywebview.api.set_theme(t);
    }
  }

  function changeTheme(theme) {
    applyThemeUI(theme, false);
  }

  function changeOpacity(val, skipPersist) {
    const num = Math.max(30, Math.min(100, parseInt(val, 10) || 88));
    const alpha = (num / 100).toFixed(2);
    document.documentElement.style.setProperty('--bg-glass-alpha', alpha);
    document.getElementById('opacityVal').innerText = `${num}%`;
    const slider = document.getElementById('opacitySlider');
    slider.value = String(num);
    const fillPct = Math.round(((num - 30) / 70) * 100);
    const fillCol = currentTheme === 'light' ? 'rgba(2, 132, 199, 0.78)' : 'rgba(56, 189, 248, 0.78)';
    const trackCol = currentTheme === 'light' ? 'rgba(15, 23, 42, 0.14)' : 'rgba(255, 255, 255, 0.16)';
    slider.style.background = `linear-gradient(to right, ${fillCol} 0%, ${fillCol} ${fillPct}%, ${trackCol} ${fillPct}%, ${trackCol} 100%)`;
    if (!skipPersist && window.pywebview && window.pywebview.api && window.pywebview.api.set_opacity) {
      window.pywebview.api.set_opacity(num, true);
    }
  }

  // --------------------------------------------------------------------------
  // Dynamic Polling & Shared Timestamp Sync Controls
  // --------------------------------------------------------------------------
  let currentPollingMode = 'dynamic';

  function hydratePollingAndSyncUI(data) {
    const ps = data.polling_settings || {};
    const fixedSecs = ps.fixed_interval_secs || 60;
    const fixedLbl = fixedSecs < 60 ? `${fixedSecs}s` : `${Math.floor(fixedSecs/60)}m`;

    if (!isSettingsOpen) {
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

      document.querySelectorAll('#fixedControls .btn-timing').forEach(b => {
        b.classList.toggle('active', b.innerText === fixedLbl);
      });
    }

    const ws = data.window_status || {};
    const targetSecs = ws.target_poll_seconds || 60;
    isOfflineMode = Boolean(data.is_offline);
    isExpectationWindow = Boolean(ws.is_expectation_window);
    isIdleMode = (!isOfflineMode && currentPollingMode === 'dynamic' && !isExpectationWindow);
    nextWindowStartMs = (ws.next_window_start_epoch || 0) * 1000;
    currentScanSecs = targetSecs;
    nextScanEpochMs = Date.now() + targetSecs * 1000;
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
    const scanPill = spinner ? spinner.closest('.scan-pill') : null;
    if (scanPill) {
      scanPill.classList.toggle('window-active', Boolean(ws.is_expectation_window) && !isOfflineMode);
    }

    // Hydrate Sync Info
    const si = data.sync_info || {};
    if (document.getElementById('syncCountTag')) {
      if (!isSettingsOpen && document.getElementById('cfgSyncEnabled')) {
        document.getElementById('cfgSyncEnabled').checked = Boolean(si.enabled !== false);
      }
      document.getElementById('syncCountTag').innerText = `${si.recorded_count || 0} saved`;
    }

    // Hydrate Startup Setting
    if (!isSettingsOpen && data.startup_enabled !== undefined && document.getElementById('cfgStartAtBoot')) {
      const enabled = Boolean(data.startup_enabled);
      document.getElementById('cfgStartAtBoot').checked = enabled;
      const tag = document.getElementById('startupStatusTag');
      if (tag) tag.innerText = enabled ? 'Enabled' : 'Disabled';
    }

    // Hydrate Persistent UI Settings (Theme, Opacity, Sound, Pin, Compact, Box Resets)
    const ui = data.ui_settings || {};
    const todayUtc = getCurrentUtcDateStr();
    const ackObj = ui.acknowledged_box_issues;
    if (ackObj && ackObj.date_utc === todayUtc && Array.isArray(ackObj.keys)) {
      acknowledgedBoxDateUtc = todayUtc;
      acknowledgedBoxKeys = new Set(ackObj.keys.map(String));
    } else if (acknowledgedBoxDateUtc !== todayUtc) {
      acknowledgedBoxDateUtc = todayUtc;
      acknowledgedBoxKeys = new Set();
    }
    if (!isSettingsOpen && ui.theme !== undefined) {
      applyThemeUI(ui.theme, true);
    }
    if (!isSettingsOpen && ui.opacity !== undefined) {
      changeOpacity(ui.opacity, true);
    }
    if (ui.sound_enabled !== undefined) {
      applySoundUI(Boolean(ui.sound_enabled));
    }
    if (!isSettingsOpen && ui.notify_new_synop !== undefined) {
      isNotifyNewEnabled = Boolean(ui.notify_new_synop);
      const notifyEl = document.getElementById('cfgNotifyNewSynop');
      if (notifyEl) notifyEl.checked = isNotifyNewEnabled;
    }
    if (!isSettingsOpen && ui.auto_check_updates !== undefined) {
      autoCheckUpdatesEnabled = Boolean(ui.auto_check_updates);
      const updEl = document.getElementById('cfgAutoUpdate');
      if (updEl) updEl.checked = autoCheckUpdatesEnabled;
    }
    if (!isSettingsOpen && ui.auto_install_updates !== undefined) {
      autoInstallUpdatesEnabled = Boolean(ui.auto_install_updates);
      const instEl = document.getElementById('cfgAutoInstallUpdate');
      if (instEl) instEl.checked = autoInstallUpdatesEnabled;
    }
    if (data.app_version && document.getElementById('appVersionTag')) {
      document.getElementById('appVersionTag').innerText = `v${data.app_version}`;
    }
    if (data.share_url && document.getElementById('shareUrlPreview')) {
      shareAppUrl = data.share_url;
      document.getElementById('shareUrlPreview').innerText = shareAppUrl;
    }
    if (ui.is_pinned !== undefined) {
      isPinned = Boolean(ui.is_pinned);
      const pinBtn = document.getElementById('btnPin');
      if (pinBtn) {
        pinBtn.classList.toggle('active', isPinned);
        pinBtn.title = isPinned ? 'Always on Top: ON' : 'Always on Top: OFF';
      }
    }
    if (ui.is_compact !== undefined) {
      isCompact = Boolean(ui.is_compact);
      document.body.classList.toggle('compact-mode', isCompact);
      const cmpBtn = document.getElementById('btnCompact');
      if (cmpBtn) {
        cmpBtn.classList.toggle('compact-active', isCompact);
        cmpBtn.title = isCompact ? 'Expand Full Grid' : 'Minimize to Status Mini-Widget';
      }
    }
    if (!isSettingsOpen && ui.capsule_auto_shrink !== undefined) {
      capsuleAutoShrink = Boolean(ui.capsule_auto_shrink);
      const shrinkEl = document.getElementById('cfgCapsuleAutoShrink');
      if (shrinkEl) shrinkEl.checked = capsuleAutoShrink;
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
          showToast('Could not update Windows Startup registry setting.', true);
        }
      } catch (e) {
        console.error('Startup toggle error:', e);
        showToast('Could not update Windows Startup registry setting.', true);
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
    nextScanEpochMs = Date.now() + secs * 1000;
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
    if (!isSettingsOpen || stationsOrder.length === 0) {
      stationsOrder = (data.stations || []).map(s => s.id);
    }
    hydratePollingAndSyncUI(data);

    const isOffline = Boolean(data.is_offline);
    if (wasOfflineForUpdate && !isOffline && autoCheckUpdatesEnabled) {
      setTimeout(() => checkUpdatesNow(true), 2000);
    }
    wasOfflineForUpdate = isOffline;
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
          ? 'No Internet · Showing Last Cached Data'
          : 'No Internet · Waiting to Connect';
      }
    }

    // Check Late Alerts (suppressed while offline or acknowledged via Reset Colors)
    const rawAlerts = isOffline ? [] : (data.late_alerts || []);
    const alerts = rawAlerts.filter(a => !acknowledgedBoxKeys.has(`slot:${a.station_id}:${a.hour}`));
    const banner = document.getElementById('alertBanner');
    const bannerText = document.getElementById('alertBannerText');
    let urgentRinging = false;

    if (alerts.length > 0) {
      const topAlert = alerts[0];
      const nextKeys = new Set(alerts.map(a => `${a.station_id}:${a.hour}:${a.status}`));
      for (const oldKey of acknowledgedAlertKeys) {
        if (!nextKeys.has(oldKey)) {
          acknowledgedAlertKeys.delete(oldKey);
        }
      }
      activeAlertKeys = nextKeys;

      const name = topAlert.station_name || topAlert.station_id;
      const hh = String(topAlert.hour || '').slice(0, 2);
      let msg = `${name} sent Late Synop (${hh}Z)`;
      if (topAlert.status === 'MISSING') {
        msg = `${name} (${hh}Z) Missing`;
      } else if (topAlert.status === 'LATE_OVERDUE') {
        msg = `${name} (${hh}Z) Overdue`;
      }
      if (alerts.length > 1) {
        msg += ` +${alerts.length - 1} more`;
      }
      bannerText.innerText = msg;
      banner.classList.add('show');

      if (hasUnacknowledgedAlerts()) {
        urgentRinging = true;
        startContinuousAlert();
      } else {
        stopContinuousAlert();
      }
    } else {
      activeAlertKeys.clear();
      acknowledgedAlertKeys.clear();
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

    let okStations = 0, earlyStations = 0, pendingStations = 0, lateStations = 0, missingStations = 0, sanityStations = 0, offlineStations = 0;
    let boxesHtml = '';
    let ledsHtml = '';

    data.stations.forEach(st => {
      const slots = st.slots || [];
      const sanityFlags = (!st.offline && !isOffline) ? (st.sanity_flags || []) : [];
      const activeSanityFlags = sanityFlags.filter(f => !acknowledgedBoxKeys.has(getSanityIssueKey(st.id, f)));
      const hasSanityFlag = activeSanityFlags.length > 0;
      let onTimeCount = 0, earlyCount = 0, pendingCount = 0, lateCount = 0, missingCount = 0, expectedCount = 0;
      let activeEarlyCount = 0, activeLateCount = 0, activeMissingCount = 0;
      let dotsHtml = '';

      slots.forEach(slot => {
        let dotCls = 'ms-awaiting';
        const issueKey = getSlotIssueKey(st.id, slot);
        const isAcked = Boolean(issueKey && acknowledgedBoxKeys.has(issueKey));
        if (slot.status === 'ON_TIME') { onTimeCount++; expectedCount++; dotCls = 'ms-on-time'; }
        else if (slot.status === 'EARLY') {
          earlyCount++; expectedCount++; dotCls = 'ms-early';
          if (!isAcked) activeEarlyCount++;
        }
        else if (slot.status === 'PENDING_GRACE') { pendingCount++; expectedCount++; dotCls = isOffline ? 'ms-awaiting' : 'ms-pending'; }
        else if (slot.status === 'LATE' || slot.status === 'VERY_LATE' || slot.status === 'LATE_OVERDUE') {
          lateCount++; expectedCount++; dotCls = 'ms-late';
          if (!isAcked) activeLateCount++;
        }
        else if (slot.status === 'MISSING') {
          missingCount++; expectedCount++; dotCls = 'ms-missing';
          if (!isAcked) activeMissingCount++;
        }
        else if (slot.status === 'NOT_SCHEDULED') { dotCls = 'ms-not-scheduled'; }

        const hrLabel = escHtml((slot.hour || '').slice(0, 2));
        dotsHtml += `<span class="mini-slot ${dotCls}" title="${hrLabel}Z: ${escHtml(slot.badge_text)}"></span>`;
      });

      let boxCls = 'box-ok';
      let ledCls = 'led-ok';
      let ledLabel = 'OK';
      let tagCls = 'tag-ok';
      let tagText = 'OK';
      if (hasSanityFlag) sanityStations++;

      if (st.offline) {
        boxCls = 'box-offline';
        ledCls = 'led-offline';
        ledLabel = 'Offline';
        tagCls = 'tag-offline';
        tagText = 'OFFLINE';
        offlineStations++;
      } else if (activeMissingCount > 0) {
        boxCls = 'box-missing';
        ledCls = 'led-missing';
        ledLabel = `${activeMissingCount} Missing`;
        tagCls = 'tag-missing';
        tagText = `${activeMissingCount} MISS`;
        missingStations++;
      } else if (activeLateCount > 0) {
        boxCls = 'box-late';
        ledCls = 'led-late';
        ledLabel = `${activeLateCount} Late`;
        tagCls = 'tag-late';
        tagText = `${activeLateCount} LATE`;
        lateStations++;
      } else if (pendingCount > 0 && !isOffline) {
        boxCls = 'box-wait';
        ledCls = 'led-wait';
        ledLabel = `${pendingCount} Waiting`;
        tagCls = 'tag-wait';
        tagText = '<span class="tag-wait-dot"></span>WAIT';
        pendingStations++;
      } else if (hasSanityFlag) {
        boxCls = 'box-sanity';
        ledCls = 'led-sanity';
        ledLabel = activeSanityFlags.length > 1 ? `${activeSanityFlags.length} Typos` : 'Typo';
        tagCls = 'tag-sanity';
        tagText = activeSanityFlags.length > 1 ? `${ICON_WARN_10}<span>${activeSanityFlags.length} TYPO</span>` : `${ICON_WARN_10}<span>TYPO</span>`;
      } else if (activeEarlyCount > 0 && onTimeCount === 0) {
        boxCls = 'box-early';
        ledCls = 'led-early';
        ledLabel = `${activeEarlyCount} Early`;
        tagCls = 'tag-early';
        tagText = `${activeEarlyCount} EARLY`;
        earlyStations++;
      } else {
        okStations++;
      }

      const ledTitle = `${st.name} (${st.id}): ${ledLabel} · Double-click to inspect`;
      ledsHtml += `<span class="capsule-led ${ledCls}" data-station-id="${escHtml(st.id)}" title="${escHtml(ledTitle)}"></span>`;

      const receivedTotal = onTimeCount + earlyCount + lateCount;
      const countText = st.offline ? '--' : (expectedCount > 0 ? `${receivedTotal}/${expectedCount}` : '0/0');
      const sanityMsg = hasSanityFlag ? activeSanityFlags.map(f => f.message).join(' | ') : '';
      const boxTitle = hasSanityFlag
        ? `${st.name} (${st.id}) - [Typo] ${sanityMsg}`
        : `${st.name} (${st.id}) - Click for details`;
      const showMiniSanityPill = hasSanityFlag && boxCls !== 'box-sanity';
      const sanityPillHtml = showMiniSanityPill
        ? `<span class="box-sanity-pill" title="${escHtml(sanityMsg)}">${ICON_WARN_10}</span>`
        : '';
      const statusHtml = boxCls === 'box-ok'
        ? '<span class="tag-ok-dot" title="All cycles on time"></span>'
        : `<span class="box-status-tag ${tagCls}">${tagText}</span>`;

      boxesHtml += `
        <div class="station-box ${boxCls}" data-station-id="${escHtml(st.id)}" title="${escHtml(boxTitle)}">
          <div class="box-top">
            <span class="box-id-wrap">
              <span class="box-id">${escHtml(st.id)}</span>
              ${sanityPillHtml}
            </span>
            ${statusHtml}
          </div>
          <div class="box-name">${escHtml(st.name)}</div>
          <div class="box-bottom">
            <div class="box-dots">${dotsHtml}</div>
            <span class="box-count">${escHtml(countText)}</span>
          </div>
        </div>
      `;
    });

    rowsEl.innerHTML = boxesHtml;

    const legendEl = document.getElementById('legendCounts');
    if (legendEl) {
      if (isOffline && data.stations.every(s => s.offline)) {
        legendEl.innerHTML = `<span class="legend-item" style="color:#94A3B8;">${ICON_WIFI_OFF_11}<span>Offline · Waiting for Network</span></span>`;
      } else {
        const hasIssueTags = pendingStations > 0 || sanityStations > 0 || earlyStations > 0 || lateStations > 0 || missingStations > 0;
        const legendParts = [
          `<span class="legend-item"><span class="legend-dot dot-ok"></span>${okStations} OK</span>`,
        ];
        if (pendingStations > 0) legendParts.push(`<span class="legend-item"><span class="legend-dot dot-wait"></span>${pendingStations} Wait</span>`);
        if (sanityStations > 0) legendParts.push(`<span class="legend-item"><span class="legend-dot dot-sanity"></span>${sanityStations} Typo</span>`);
        if (earlyStations > 0 || !hasIssueTags) legendParts.push(`<span class="legend-item"><span class="legend-dot dot-early"></span>${earlyStations} Early</span>`);
        if (lateStations > 0 || !hasIssueTags) legendParts.push(`<span class="legend-item"><span class="legend-dot dot-late"></span>${lateStations} Late</span>`);
        if (missingStations > 0 || !hasIssueTags) legendParts.push(`<span class="legend-item"><span class="legend-dot dot-missing"></span>${missingStations} Miss</span>`);
        legendEl.innerHTML = legendParts.join('');
      }
    }

    const resetBtn = document.getElementById('btnResetColors');
    if (resetBtn) {
      const hasStickyColors = !isOffline && (missingStations > 0 || lateStations > 0 || sanityStations > 0 || earlyStations > 0);
      resetBtn.style.display = hasStickyColors ? 'inline-flex' : 'none';
    }

    // Update Mini-Widget Capsule Bar (shown when minimized)
    const miniBar = document.getElementById('miniStatusBar');
    const miniText = document.getElementById('miniStatusText');
    const capRatio = document.getElementById('capsuleRatio');
    const capLeds = document.getElementById('capsuleLeds');
    const capCycle = document.getElementById('capsuleCycle');
    const capArc = document.getElementById('capsuleCompArc');
    const totalStationsCount = (data.stations || []).length;
    const healthyStationsCount = Math.max(0, totalStationsCount - (missingStations + lateStations + pendingStations + offlineStations));

    if (capLeds) {
      capLeds.innerHTML = ledsHtml;
    }
    if (capRatio) {
      capRatio.innerText = isOffline && offlineStations === totalStationsCount
        ? `--/${totalStationsCount}`
        : `${healthyStationsCount}/${totalStationsCount}`;
    }
    if (capCycle) {
      const ws = data.window_status || {};
      const cycleRaw = String(ws.cycle || '').trim();
      if (/^[0-9]{2}Z$/i.test(cycleRaw)) {
        capCycle.innerText = cycleRaw.toUpperCase();
      } else {
        const now = new Date();
        const slotHr = String(Math.floor(now.getUTCHours() / 3) * 3).padStart(2, '0');
        capCycle.innerText = `${slotHr}Z`;
      }
    }
    if (miniBar && miniText) {
      miniBar.classList.remove('mini-ok', 'mini-wait', 'mini-sanity', 'mini-early', 'mini-late', 'mini-missing', 'mini-offline');
      let stateCls = 'mini-ok';
      if (isOffline) {
        stateCls = 'mini-offline';
        miniText.innerText = 'Offline';
      } else if (missingStations > 0) {
        stateCls = 'mini-missing';
        miniText.innerText = `${missingStations} Miss`;
      } else if (lateStations > 0) {
        stateCls = 'mini-late';
        miniText.innerText = `${lateStations} Late`;
      } else if (pendingStations > 0) {
        stateCls = 'mini-wait';
        miniText.innerText = `${pendingStations} Wait`;
      } else if (sanityStations > 0) {
        stateCls = 'mini-sanity';
        miniText.innerText = `${sanityStations} Typo`;
      } else if (earlyStations > 0) {
        stateCls = 'mini-early';
        miniText.innerText = `${earlyStations} Early`;
      } else {
        stateCls = 'mini-ok';
        miniText.innerText = 'All OK';
      }
      miniBar.classList.add(stateCls);
      hasCapsuleAlertExpand = !isOffline && (missingStations > 0 || lateStations > 0 || sanityStations > 0);
      applyCapsuleExpandState();

      if (capArc) {
        const circ = 50.265;
        let frac = totalStationsCount > 0 ? (healthyStationsCount / totalStationsCount) : 1;
        if (stateCls === 'mini-wait') {
          // Always keep a clean arc gap while rotating in sky-blue Wait state
          frac = Math.max(0.28, Math.min(0.80, frac));
        } else if (stateCls === 'mini-offline') {
          frac = 0.28;
        } else {
          frac = Math.max(0.08, Math.min(1, frac));
        }
        capArc.setAttribute('stroke-dasharray', String(circ));
        capArc.setAttribute('stroke-dashoffset', ((1 - frac) * circ).toFixed(2));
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
    const ddResetBtn = document.getElementById('btnResetStationColor');
    if (ddResetBtn) {
      ddResetBtn.style.display = collectActiveIssueKeysForStation(st).length > 0 ? 'inline-flex' : 'none';
    }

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
      badgeEl.innerHTML = `${ICON_WARN_10}<span>${sanityFlags.length} TYPO</span>`;
      badgeEl.className = 'feed-status-badge badge-sanity';
    } else if (earlyCount > 0 && onTimeCount === 0) {
      badgeEl.innerText = `${earlyCount} EARLY`;
      badgeEl.className = 'feed-status-badge badge-early';
    } else {
      badgeEl.innerText = 'ALL NORMAL';
      badgeEl.className = 'feed-status-badge badge-on-time';
    }

    const summaryEl = document.getElementById('ddSummaryBar');
    if (summaryEl) {
      const hasNonOk = pendingCount > 0 || sanityFlags.length > 0 || earlyCount > 0 || lateCount > 0 || missingCount > 0;
      const chipsHtml = [
        (onTimeCount > 0 || !hasNonOk) ? `<span class="dd-chip badge-on-time">${onTimeCount} OK</span>` : '',
        pendingCount > 0 ? `<span class="dd-chip badge-wait">${pendingCount} Wait</span>` : '',
        sanityFlags.length > 0 ? `<span class="dd-chip badge-sanity">${ICON_WARN_10}<span>${sanityFlags.length} Typo</span></span>` : '',
        earlyCount > 0 ? `<span class="dd-chip badge-early">${earlyCount} Early</span>` : '',
        lateCount > 0 ? `<span class="dd-chip badge-late">${lateCount} Late</span>` : '',
        missingCount > 0 ? `<span class="dd-chip badge-missing">${missingCount} Miss</span>` : '',
      ].filter(Boolean).join('');
      summaryEl.innerHTML = `
        <div class="dd-stat-chips">${chipsHtml}</div>
        <span>${escHtml(lastData.source || 'Live')}</span>
      `;
    }

    const feedEl = document.getElementById('drilldownFeed');
    let feedHtml = '';

    if (st.next_day_00z && st.next_day_00z.raw_synop) {
      const nd = st.next_day_00z;
      const ndDelta = (nd.delta_minutes !== null && nd.delta_minutes !== undefined)
        ? ` (${nd.delta_minutes >= 0 ? '+' : ''}${nd.delta_minutes}m)`
        : '';
      const ndTiming = nd.filing_time ? `Filed ${nd.filing_time}${ndDelta}` : `Pre-midnight early 00Z${ndDelta}`;
      feedHtml += `
        <div class="feed-card card-early">
          <div class="feed-card-top">
            <div class="feed-obs-time">
              <span class="feed-hour-chip">00Z</span>
              <span>${escHtml(nd.date_utc || 'Next Day')} 00:00 UTC (Early)</span>
            </div>
            <span class="feed-status-badge badge-early">EARLY 00Z</span>
          </div>
          <div class="feed-meta-row">
            <span>${escHtml(ndTiming)}</span>
            <span style="color: var(--accent-sky); font-weight: 600;">Next Cycle</span>
          </div>
          <div class="feed-raw-text">${escHtml(nd.raw_synop)}</div>
        </div>
      `;
    }

    sanityFlags.forEach(flag => {
      const bltTag = [flag.bulletin_id, flag.seq_num ? `Seq ${flag.seq_num}` : ''].filter(Boolean).join(' · ') || 'AMSS GTS';
      feedHtml += `
        <div class="feed-card card-sanity">
          <div class="feed-card-top">
            <div class="feed-obs-time">
              <span class="feed-hour-chip">${ICON_WARN_10}<span>${escHtml(flag.label || 'SYN')}</span></span>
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

      const transLabel = slot.received
        ? (slot.duplicate_badge || (slot.transmission_count > 1 ? `Collective Echo (${slot.transmission_count})` : 'Single Transmission'))
        : (slot.status === 'PENDING_GRACE' ? 'Grace Window' : (slot.status === 'MISSING' ? 'Missed SLA' : (slot.status === 'LATE_OVERDUE' ? 'SLA Overdue' : 'Scheduled')));
      const transColor = slot.received ? 'var(--accent-sky)' : 'var(--text-muted)';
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

      const isSlimAwaiting = !slot.received && (slot.status === 'AWAITING' || slot.status === 'NOT_SCHEDULED');
      if (isSlimAwaiting) {
        feedHtml += `
          <div class="feed-card feed-card-compact ${cardClass}">
            <div class="feed-card-top">
              <div class="feed-obs-time">
                <span class="feed-hour-chip">${escHtml(slot.label)}</span>
                <span>${escHtml((slot.hour || '').slice(0,2))}:00 UTC</span>
              </div>
              <span class="feed-status-badge ${badgeClass}">${escHtml(slot.badge_text)}</span>
            </div>
          </div>
        `;
      } else {
        const unreceivedCls = slot.received ? '' : ' card-unreceived';
        feedHtml += `
          <div class="feed-card ${cardClass}${unreceivedCls}">
            <div class="feed-card-top">
              <div class="feed-obs-time">
                <span class="feed-hour-chip">${escHtml(slot.label)}</span>
                <span>${escHtml((slot.hour || '').slice(0,2))}:00 UTC</span>
              </div>
              <span class="feed-status-badge ${badgeClass}">${escHtml(slot.badge_text)}</span>
            </div>
            <div class="feed-meta-row">
              <span>${escHtml(timingInfo)}</span>
              <span style="color: ${transColor}; font-weight: 600;">${escHtml(transLabel)}</span>
            </div>
            <div class="feed-raw-text">${escHtml(rawSynop)}</div>
          </div>
        `;
      }
    });

    feedEl.innerHTML = feedHtml;
  }

  async function copyLatestSynop() {
    if (!activeDrilldownId || !lastData) return;
    const st = lastData.stations.find(s => String(s.id) === String(activeDrilldownId));
    if (!st) return;
    const receivedSlot = [...(st.slots || [])].reverse().find(s => s.received && s.raw_synop);
    if (!receivedSlot || !receivedSlot.raw_synop) {
      showToast('No received AAXX report available to copy.', true);
      return;
    }
    const text = receivedSlot.raw_synop;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        showToast('Latest AAXX copied to clipboard!');
        return;
      }
      throw new Error('Clipboard API unavailable');
    } catch (err) {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        const ok = document.execCommand('copy');
        document.body.removeChild(ta);
        if (ok) {
          showToast('Latest AAXX copied to clipboard!');
        } else {
          showToast('Failed to copy AAXX to clipboard.', true);
        }
      } catch (fallbackErr) {
        console.error('Clipboard copy failed:', err, fallbackErr);
        showToast('Failed to copy AAXX to clipboard.', true);
      }
    }
  }

  // --------------------------------------------------------------------------
  // Settings Overlay & Station Re-ordering
  // --------------------------------------------------------------------------
  function toggleSettings() {
    if (isSettingsOpen) {
      closeSettings();
    } else {
      openSettings();
    }
  }

  function openSettings() {
    isSettingsOpen = true;
    const btn = document.getElementById('btnSettings');
    if (btn) btn.classList.add('active');
    document.getElementById('viewMatrix').style.display = 'none';
    document.getElementById('viewDrilldown').style.display = 'none';
    document.getElementById('viewSettings').style.display = 'flex';
    const scrollEl = document.getElementById('settingsScroll');
    if (scrollEl) scrollEl.scrollTop = 0;
    renderReorderList();
  }

  function closeSettings() {
    isSettingsOpen = false;
    const btn = document.getElementById('btnSettings');
    if (btn) btn.classList.remove('active');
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
          <span><strong>${escHtml(st.id)}</strong> ${escHtml(st.name)}</span>
          <div class="reorder-btns">
            <button class="btn-shift" data-idx="${idx}" data-dir="-1" title="Move Up" ${idx === 0 ? 'disabled' : ''}>${ICON_CHEVRON_UP}</button>
            <button class="btn-shift" data-idx="${idx}" data-dir="1" title="Move Down" ${idx === stationsOrder.length - 1 ? 'disabled' : ''}>${ICON_CHEVRON_DOWN}</button>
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
        const alertStatuses = new Set(['LATE', 'VERY_LATE', 'LATE_OVERDUE', 'MISSING']);
        const aAlert = sa && (sa.slots || []).some(s => alertStatuses.has(s.status));
        const bAlert = sb && (sb.slots || []).some(s => alertStatuses.has(s.status));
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
          showToast('Station order persisted successfully!');
          triggerRefresh();
        } else {
          showToast('Failed to persist station order.', true);
        }
      } catch(e) {
        console.error(e);
        showToast('Failed to persist station order.', true);
      }
    }
  }

  // --------------------------------------------------------------------------
  // Python Bridge Actions
  // --------------------------------------------------------------------------
  let isFetchingData = false;

  async function loadData() {
    if (isFetchingData) return;
    isFetchingData = true;
    const spinner = document.getElementById('activePollSpinner');
    if (spinner) spinner.classList.add('fetching');
    try {
      if (window.pywebview && window.pywebview.api) {
        const raw = await window.pywebview.api.get_data();
        const data = JSON.parse(raw);
        renderData(data);
      }
    } catch (e) {
      console.error('Failed to load data:', e);
    } finally {
      isFetchingData = false;
      if (spinner) spinner.classList.remove('fetching');
    }
  }

  async function triggerRefresh() {
    if (isFetchingData) return;
    isFetchingData = true;
    const btn = document.getElementById('btnRefresh');
    const spinner = document.getElementById('activePollSpinner');
    btn.classList.add('rotating');
    if (spinner) spinner.classList.add('fetching');
    nextScanEpochMs = Date.now() + currentScanSecs * 1000;
    try {
      if (window.pywebview && window.pywebview.api) {
        const raw = await window.pywebview.api.refresh_now();
        const data = JSON.parse(raw);
        renderData(data);
      }
    } catch (e) {
      console.error('Refresh error:', e);
    } finally {
      isFetchingData = false;
      setTimeout(() => {
        btn.classList.remove('rotating');
        if (spinner) spinner.classList.remove('fetching');
      }, 600);
    }
  }

  async function togglePin() {
    if (window.pywebview && window.pywebview.api) {
      isPinned = await window.pywebview.api.toggle_pin();
      const btn = document.getElementById('btnPin');
      if (btn) {
        btn.classList.toggle('active', isPinned);
        btn.title = isPinned ? 'Always on Top: ON' : 'Always on Top: OFF';
      }
    }
  }

  async function toggleCompact() {
    if (capsuleCollapseTimer) {
      clearTimeout(capsuleCollapseTimer);
      capsuleCollapseTimer = null;
    }
    isCapsuleHovered = false;
    if (window.pywebview && window.pywebview.api) {
      isCompact = await window.pywebview.api.toggle_compact();
      isCapsuleExpanded = isCompact && !capsuleAutoShrink;
      document.body.classList.toggle('compact-mode', isCompact);
      const btn = document.getElementById('btnCompact');
      if (btn) {
        btn.classList.toggle('compact-active', isCompact);
        btn.title = isCompact ? 'Expand Full Grid' : 'Minimize to Status Mini-Widget';
      }
      applyCapsuleExpandState();
    }
  }

  function closeWidget() {
    if (window.pywebview && window.pywebview.api) {
      window.pywebview.api.close();
    }
  }

  // --------------------------------------------------------------------------
  // OTA Updates & Share with Friends
  // --------------------------------------------------------------------------
  function cancelAutoInstallCountdown() {
    if (autoInstallTimer) {
      clearInterval(autoInstallTimer);
      autoInstallTimer = null;
    }
    autoInstallCountdown = 0;
  }

  function applyUpdateStateUI(res) {
    if (!res) return;
    latestUpdateInfo = res;
    const verTag = document.getElementById('appVersionTag');
    if (verTag && res.current_version) {
      verTag.innerText = `v${res.current_version}`;
    }
    const statusEl = document.getElementById('updateStatusText');
    const installBtn = document.getElementById('btnInstallUpdate');
    const banner = document.getElementById('updateBanner');
    const bannerText = document.getElementById('updateBannerText');
    const miniBar = document.getElementById('miniStatusBar');

    if (res.update_available) {
      const verLabel = res.tag_name || `v${res.latest_version}`;
      const isStaged = Boolean(stagedUpdateTag && stagedUpdateTag === verLabel);
      if (miniBar) {
        miniBar.classList.add('has-update');
        miniBar.title = `Update ${verLabel} available · Double-click or click expand`;
      }
      if (statusEl) {
        if (isStaged) {
          statusEl.innerText = `Update ${verLabel} downloaded & verified. Ready to restart.`;
        } else {
          statusEl.innerText = res.is_frozen
            ? `Update ${verLabel} ready to install.`
            : `Update ${verLabel} available on GitHub Releases.`;
        }
        statusEl.style.color = '#7DD3FC';
      }
      if (installBtn) {
        installBtn.style.display = 'inline-flex';
        const span = installBtn.querySelector('span');
        if (span) span.innerText = isStaged ? `Restart & Install ${verLabel}` : (res.is_frozen ? `Install ${verLabel}` : `Download ${verLabel}`);
      }
      if (banner && dismissedUpdateTag !== verLabel && !autoInstallTimer) {
        if (bannerText) bannerText.innerText = isStaged ? `Update ${verLabel} ready` : `Update ${verLabel} available`;
        const bCta = document.getElementById('btnBannerUpdate');
        if (bCta) bCta.innerText = isStaged ? 'Restart' : (res.is_frozen ? 'Update' : 'Get');
        banner.classList.add('show');
      }
    } else {
      cancelAutoInstallCountdown();
      if (miniBar) {
        miniBar.classList.remove('has-update');
        miniBar.title = 'Drag to move · Double-click or click expand';
      }
      if (banner) banner.classList.remove('show');
      if (installBtn) installBtn.style.display = 'none';
      if (statusEl) {
        if (res.status === 'no_releases') {
          statusEl.innerText = `Up to date (v${res.current_version} · no public releases yet).`;
          statusEl.style.color = 'var(--text-secondary)';
        } else if (res.success) {
          statusEl.innerText = `Up to date (v${res.current_version} is latest).`;
          statusEl.style.color = '#34D399';
        } else {
          statusEl.innerText = res.error || 'Could not check for updates.';
          statusEl.style.color = '#FCA5A5';
        }
      }
    }
  }

  async function triggerAutoStageAndCountdown(res) {
    if (!res || !res.update_available || !res.is_frozen || !res.download_url) return;
    const verLabel = res.tag_name || `v${res.latest_version}`;
    if (dismissedUpdateTag === verLabel || isInstallingUpdate) return;
    if (!(window.pywebview && window.pywebview.api && window.pywebview.api.stage_update)) return;

    const statusEl = document.getElementById('updateStatusText');
    if (statusEl) {
      statusEl.innerText = `Downloading ${verLabel} in background...`;
      statusEl.style.color = '#7DD3FC';
    }
    try {
      const stageRaw = await window.pywebview.api.stage_update(res.download_url, res.expected_sha256 || '');
      const stageRes = JSON.parse(stageRaw);
      if (!stageRes.success) {
        applyUpdateStateUI(res);
        if (statusEl) {
          statusEl.innerText = stageRes.error || 'Background update download failed.';
          statusEl.style.color = '#FCA5A5';
        }
        return;
      }
      stagedUpdateTag = verLabel;
      applyUpdateStateUI(res);
      if (dismissedUpdateTag === verLabel || !autoInstallUpdatesEnabled) return;

      cancelAutoInstallCountdown();
      autoInstallCountdown = 8;
      const banner = document.getElementById('updateBanner');
      const bannerText = document.getElementById('updateBannerText');
      const bCta = document.getElementById('btnBannerUpdate');
      if (banner && bannerText && bCta) {
        bannerText.innerText = `Applying ${verLabel} in ${autoInstallCountdown}s`;
        bCta.innerText = 'Now';
        banner.classList.add('show');
      }
      autoInstallTimer = setInterval(async () => {
        autoInstallCountdown -= 1;
        if (autoInstallCountdown <= 0) {
          cancelAutoInstallCountdown();
          if (window.pywebview && window.pywebview.api && window.pywebview.api.apply_staged_update) {
            await window.pywebview.api.apply_staged_update();
          }
          return;
        }
        if (bannerText) bannerText.innerText = `Applying ${verLabel} in ${autoInstallCountdown}s`;
      }, 1000);
    } catch (e) {
      console.warn('Background update staging skipped:', e);
      applyUpdateStateUI(res);
      if (statusEl) {
        statusEl.innerText = 'Background update download failed. Click Install to retry.';
        statusEl.style.color = '#FCA5A5';
      }
    }
  }

  async function checkUpdatesNow(isStartup = false) {
    if (isCheckingUpdates) return;
    if (!(window.pywebview && window.pywebview.api && window.pywebview.api.check_for_updates)) return;
    isCheckingUpdates = true;
    const btn = document.getElementById('btnCheckUpdates');
    const statusEl = document.getElementById('updateStatusText');
    if (btn && !isStartup) btn.disabled = true;
    if (statusEl && !isStartup) {
      statusEl.innerText = 'Checking GitHub Releases...';
      statusEl.style.color = 'var(--text-secondary)';
    }
    try {
      const raw = await window.pywebview.api.check_for_updates(!isStartup);
      const res = JSON.parse(raw);
      applyUpdateStateUI(res);
      if (isStartup && res.update_available && res.is_frozen && autoInstallUpdatesEnabled) {
        triggerAutoStageAndCountdown(res);
      } else if (!isStartup) {
        if (res.update_available) {
          showToast(`Update ${res.tag_name || ''} available!`);
        } else if (res.success) {
          showToast('You are on the latest version.');
        } else {
          showToast(res.error || 'Update check failed.', true);
        }
      }
    } catch (e) {
      console.error('Update check failed:', e);
      if (!isStartup) showToast('Could not check for updates.', true);
    } finally {
      isCheckingUpdates = false;
      if (btn) btn.disabled = false;
    }
  }

  async function installUpdateNow() {
    if (isInstallingUpdate) return;
    if (!(window.pywebview && window.pywebview.api && window.pywebview.api.install_update)) return;
    cancelAutoInstallCountdown();
    const dlUrl = (latestUpdateInfo && latestUpdateInfo.download_url) || '';
    const sha = (latestUpdateInfo && latestUpdateInfo.expected_sha256) || '';
    const relUrl = (latestUpdateInfo && latestUpdateInfo.release_url) || shareAppUrl;
    const verLabel = (latestUpdateInfo && (latestUpdateInfo.tag_name || `v${latestUpdateInfo.latest_version}`)) || '';

    if (latestUpdateInfo && !latestUpdateInfo.is_frozen) {
      if (window.pywebview.api.open_external_url) {
        await window.pywebview.api.open_external_url(relUrl);
        showToast('Opened GitHub Releases page.');
      }
      return;
    }

    isInstallingUpdate = true;
    const btn = document.getElementById('btnInstallUpdate');
    const bCta = document.getElementById('btnBannerUpdate');
    const statusEl = document.getElementById('updateStatusText');
    if (btn) btn.disabled = true;
    if (bCta) { bCta.disabled = true; bCta.innerText = 'Updating...'; }
    if (statusEl) {
      statusEl.innerText = stagedUpdateTag === verLabel
        ? 'Applying verified update...'
        : 'Downloading & verifying SHA-256...';
      statusEl.style.color = '#7DD3FC';
    }
    try {
      let raw;
      if (stagedUpdateTag && stagedUpdateTag === verLabel && window.pywebview.api.apply_staged_update) {
        raw = await window.pywebview.api.apply_staged_update();
      } else {
        raw = await window.pywebview.api.install_update(dlUrl, sha);
      }
      const res = JSON.parse(raw);
      if (res.success) {
        showToast('Update verified! Restarting widget...');
      } else if (res.mode === 'source' && window.pywebview.api.open_external_url) {
        await window.pywebview.api.open_external_url(res.release_url || relUrl);
        showToast('Opened release page (running from source).');
      } else {
        showToast(res.error || 'Update failed.', true);
        if (statusEl) {
          statusEl.innerText = res.error || 'Update failed.';
          statusEl.style.color = '#FCA5A5';
        }
      }
    } catch (e) {
      console.error('Install update failed:', e);
      showToast('Update installation failed.', true);
    } finally {
      isInstallingUpdate = false;
      if (btn) btn.disabled = false;
      if (bCta) { bCta.disabled = false; bCta.innerText = 'Update'; }
    }
  }

  function dismissUpdateBanner() {
    cancelAutoInstallCountdown();
    if (latestUpdateInfo) {
      dismissedUpdateTag = latestUpdateInfo.tag_name || `v${latestUpdateInfo.latest_version}` || 'dismissed';
    } else {
      dismissedUpdateTag = 'dismissed';
    }
    const banner = document.getElementById('updateBanner');
    if (banner) banner.classList.remove('show');
    if (latestUpdateInfo) applyUpdateStateUI(latestUpdateInfo);
  }

  async function toggleAutoCheckUpdates(enabled) {
    autoCheckUpdatesEnabled = Boolean(enabled);
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_auto_check_updates) {
      await window.pywebview.api.set_auto_check_updates(autoCheckUpdatesEnabled);
    }
  }

  async function toggleAutoInstallUpdates(enabled) {
    autoInstallUpdatesEnabled = Boolean(enabled);
    if (!autoInstallUpdatesEnabled) {
      cancelAutoInstallCountdown();
    }
    if (window.pywebview && window.pywebview.api && window.pywebview.api.set_auto_install_updates) {
      await window.pywebview.api.set_auto_install_updates(autoInstallUpdatesEnabled);
    }
  }

  async function copyTextSafe(text) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
      throw new Error('Clipboard API unavailable');
    } catch (err) {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        const ok = document.execCommand('copy');
        document.body.removeChild(ta);
        return Boolean(ok);
      } catch (e) {
        return false;
      }
    }
  }

  async function shareWithFriends() {
    let msg = shareAppMessage;
    if (window.pywebview && window.pywebview.api && window.pywebview.api.get_share_info) {
      try {
        const info = JSON.parse(await window.pywebview.api.get_share_info());
        if (info.url) shareAppUrl = info.url;
        if (info.message) msg = info.message;
      } catch (e) {}
    }
    const ok = await copyTextSafe(msg);
    if (ok) {
      showToast('Share link copied! Send it to your friends.');
    } else {
      showToast('Could not copy share link.', true);
    }
  }

  async function openSharePage() {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.open_external_url) {
      await window.pywebview.api.open_external_url(shareAppUrl);
    } else {
      window.open(shareAppUrl, '_blank', 'noopener,noreferrer');
    }
  }

  const miniStatusBarEl = document.getElementById('miniStatusBar');
  if (miniStatusBarEl) {
    miniStatusBarEl.addEventListener('mouseenter', () => {
      if (capsuleCollapseTimer) {
        clearTimeout(capsuleCollapseTimer);
        capsuleCollapseTimer = null;
      }
      isCapsuleHovered = true;
      applyCapsuleExpandState();
    });
    miniStatusBarEl.addEventListener('mouseleave', () => {
      if (document.body.classList.contains('is-dragging')) return;
      if (capsuleCollapseTimer) clearTimeout(capsuleCollapseTimer);
      capsuleCollapseTimer = setTimeout(() => {
        capsuleCollapseTimer = null;
        if (!document.body.classList.contains('is-dragging')) {
          isCapsuleHovered = false;
          applyCapsuleExpandState();
        }
      }, 380);
    });
  }

  document.getElementById('matrixRows').addEventListener('click', (e) => {
    const box = e.target.closest('.station-box[data-station-id]');
    if (box) {
      openDrilldown(box.dataset.stationId);
    }
  });

  document.getElementById('capsuleLeds').addEventListener('dblclick', async (e) => {
    const led = e.target.closest('.capsule-led[data-station-id]');
    if (!led) return;
    e.stopPropagation();
    const sid = led.dataset.stationId;
    if (isCompact) {
      await toggleCompact();
    }
    openDrilldown(sid);
  });

  document.getElementById('reorderList').addEventListener('click', (e) => {
    const btn = e.target.closest('.btn-shift[data-idx][data-dir]');
    if (btn && !btn.disabled) {
      moveStation(parseInt(btn.dataset.idx, 10), parseInt(btn.dataset.dir, 10));
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (isSettingsOpen) {
        closeSettings();
      } else if (activeDrilldownId) {
        closeDrilldown();
      }
    }
  });

  window.addEventListener('pywebviewready', () => {
    loadData();
    setTimeout(() => {
      if (autoCheckUpdatesEnabled) {
        checkUpdatesNow(true);
      }
    }, 4500);
    setInterval(() => {
      if (autoCheckUpdatesEnabled && !isOfflineMode) {
        checkUpdatesNow(true);
      }
    }, 2 * 60 * 60 * 1000);
  });
</script>

</body>
</html>
"""


def main():
    global _widget_window, _is_compact_mode
    ui = backend_instance.load_ui_settings()
    if focus_existing_instance(ui):
        return

    _window_closing.clear()
    api = WidgetAPI()
    _is_compact_mode = bool(api.is_compact)

    if api.is_compact:
        widget_w, widget_h = api.current_capsule_size()
    else:
        widget_w, widget_h = api.width, api.full_height
    pos_x, pos_y = resolve_target_position(ui, api.is_compact, widget_w, widget_h)

    xk_init, yk_init = get_mode_pos_keys(api.is_compact)
    if ui.get(xk_init) is None or ui.get(yk_init) is None:
        backend_instance.save_ui_settings({xk_init: pos_x, yk_init: pos_y})

    init_scale = get_dpi_scale_for_point(pos_x, pos_y) if os.name == "nt" else 1.0
    init_logical_x = int(round(pos_x / init_scale))
    init_logical_y = int(round(pos_y / init_scale))

    init_theme = str(ui.get("theme", "dark")).lower()
    init_bg = (
        "#F4F6FA" if init_theme == "light"
        else ("#121A2C" if init_theme == "glass"
        else ("#0B0C0E" if init_theme == "minimal" else "#14161A"))
    )

    _widget_window = webview.create_window(
        title="IMD SYNOP SLA Widget",
        html=WIDGET_HTML,
        js_api=api,
        width=widget_w,
        height=widget_h,
        min_size=(60, 24),
        x=init_logical_x,
        y=init_logical_y,
        resizable=False,
        frameless=True,
        easy_drag=False,
        shadow=False,
        on_top=bool(api.is_compact or api.is_pinned),
        transparent=False,
        background_color=init_bg,
    )

    def _save_pos(*args):
        if time.monotonic() < _suppress_pos_save_until:
            return
        with _mode_lock:
            seq_before = _mode_transition_seq
            is_comp = api.is_compact
        try:
            if time.monotonic() < _suppress_pos_save_until:
                return
            pos = get_current_window_pos()
            if pos is None and len(args) >= 2 and isinstance(args[0], (int, float)) and isinstance(args[1], (int, float)):
                pos = (int(round(args[0])), int(round(args[1])))
            if pos is None:
                return
            x, y = pos
            with _mode_lock:
                if seq_before != _mode_transition_seq or time.monotonic() < _suppress_pos_save_until:
                    return
                if x > -30000 and y > -30000:
                    if is_comp and api.capsule_auto_shrink and api.is_capsule_expanded:
                        x, y = resolve_capsule_transition_position(
                            (x, y),
                            api.compact_width,
                            api.compact_height,
                            api.micro_width,
                            api.micro_height,
                        )
                    xk, yk = get_mode_pos_keys(is_comp)
                    backend_instance.save_ui_settings({xk: x, yk: y})
        except Exception:
            pass

    def _on_closed(*_args):
        _window_closing.set()
        _stop_taskbar_watchdog()

    _widget_window.events.moved += _save_pos
    _widget_window.events.closing += _save_pos
    _widget_window.events.closed += _on_closed

    _init_state_once = threading.Event()

    def _apply_initial_window_state(*_args):
        if _init_state_once.is_set():
            return
        _init_state_once.set()
        if api.is_compact:
            target_w, target_h = api.current_capsule_size()
        else:
            target_w, target_h = api.width, api.full_height
        for _ in range(40):
            if get_widget_hwnd():
                break
            time.sleep(0.05)
        apply_window_chrome(init_theme)
        apply_window_geometry(target_w, target_h, api.is_compact, target_x=pos_x, target_y=pos_y)
        apply_topmost_state(bool(api.is_compact or api.is_pinned), ensure_visible=True)
        if api.is_compact:
            ensure_capsule_above_taskbar(force=True)
        _start_taskbar_watchdog()
        api.set_opacity(ui.get("opacity", 88), persist=False)

    webview.start(
        func=_apply_initial_window_state,
        private_mode=False,
        storage_path=get_app_data_file("webview_storage"),
        debug=False,
    )


if __name__ == "__main__":
    main()
