import json
import os
import sys
import urllib.error
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from gts_parser import GTSParser
from sla_engine import SLAEngine, get_synoptic_window_status
import run as run_mod
import widget


def test_l1_stations_config_unique_names_and_consistent_states():
    cfg_path = os.path.join(BACKEND_DIR, "stations_config.json")
    with open(cfg_path, "r", encoding="utf-8") as f:
        stations = json.load(f)["stations"]

    names = [s["name"] for s in stations]
    assert len(names) == len(set(names)), "Duplicate station names found"

    by_id = {s["id"]: s for s in stations}
    assert by_id["42045"]["name"] == "Banihal"
    assert by_id["42046"]["name"] == "Kukernag"
    assert by_id["42034"]["state"] == "Ladakh"
    for s in stations:
        assert "Jammu and Kashmir" not in s["state"]


def test_l2_widget_silent_vbs_sets_working_directory():
    vbs_path = os.path.join(ROOT_DIR, "Launch-SYNOP-Widget-Silent.vbs")
    with open(vbs_path, "r", encoding="utf-8") as f:
        src = f.read()
    assert "GetParentFolderName(WScript.ScriptFullName)" in src
    assert "WshShell.CurrentDirectory = currentDir" in src
    assert "pythonw widget.py" in src


def test_l3_run_py_waits_for_server_before_opening_browser():
    class _OkResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    attempts = {"n": 0}

    def fake_urlopen(url, timeout=1):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise urllib.error.URLError("not ready")
        return _OkResp()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        with patch("time.sleep"):
            with patch("webbrowser.open") as mock_open:
                assert run_mod._open_browser_when_ready(timeout=5.0) is True
                mock_open.assert_called_once_with("http://127.0.0.1:8000")

    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
        with patch("time.sleep"):
            with patch("time.monotonic", side_effect=[0.0, 0.5, 20.0]):
                with patch("webbrowser.open") as mock_open:
                    assert run_mod._open_browser_when_ready(timeout=15.0) is False
                    mock_open.assert_not_called()


def test_l4_sync_manager_https_size_schema_and_token_hygiene(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    mgr = widget.TimestampSyncManager()

    # Non-HTTPS read_url / publish_url rejected in save_config
    with pytest.raises(ValueError, match="https://"):
        mgr.save_config({"read_url": "http://example.com/shared.json"})
    with pytest.raises(ValueError, match="https://"):
        mgr.save_config({"publish_url": "http://example.com/hook"})

    # Token never logged in plaintext warning
    secret = "ghp_superSecretTokenValue12345"
    with caplog.at_level("WARNING"):
        mgr.save_config({"publish_token": secret})
    assert all(secret not in rec.message for rec in caplog.records)
    assert any("plaintext" in rec.message for rec in caplog.records)

    # Oversized (> 2 MB) payload skipped cleanly
    oversize = b"{" + b" " * (widget.TimestampSyncManager.MAX_REMOTE_BYTES + 10) + b"}"
    resp_big = MagicMock(status_code=200, headers={}, content=oversize)
    with patch("widget.requests.get", return_value=resp_big):
        mgr.fetch_remote(force=True)
    assert mgr.timestamps == {}

    # Schema validation: valid entries kept, malformed entries skipped
    payload = json.dumps({
        "schema_version": 1,
        "station_timestamps": {
            "42027_2026-04-01_0300": {
                "station_id": "42027",
                "hour": "0300",
                "first_seen_utc": "2026-04-01T03:05:00+00:00",
            },
            "bad_hour": {
                "station_id": "42027",
                "hour": "9900",
                "first_seen_utc": "2026-04-01T03:05:00+00:00",
            },
            "bad_iso": {
                "station_id": "42027",
                "hour": "0300",
                "first_seen_utc": "not-a-date",
            },
            "bad_shape": "not-a-dict",
        },
    }).encode("utf-8")
    resp_mixed = MagicMock(status_code=200, headers={"Content-Length": str(len(payload))}, content=payload)
    with patch("widget.requests.get", return_value=resp_mixed):
        mgr.fetch_remote(force=True)
    assert list(mgr.timestamps.keys()) == ["42027_2026-04-01_0300"]


def test_l5_alphanumeric_zczc_sequence_numbers():
    raw = (
        "ZCZC VAA123\n"
        "SMIN41 VISR 010305\n"
        "AAXX 01034\n"
        "42027 32966 41504 10042 20018=\n"
        "NNNN\n"
        "zczc ab99x\n"
        "SMIN41 VISR 010306\n"
        "AAXX 01034\n"
        "42056 32966 20000 10210 20130=\n"
        "NNNN\n"
    )
    parsed = GTSParser.parse_bulletin_stream(raw)
    assert parsed["synops_by_station"]["42027"][0]["seq_num"] == "VAA123"
    assert parsed["synops_by_station"]["42056"][0]["seq_num"] == "ab99x"


def test_l6_impossible_day_number_flagged_invalid_date_header():
    raw = (
        "ZCZC 001\n"
        "SMIN41 VISR 010305\n"
        "AAXX 35034\n"
        "42027 32966 41504 10042 20018=\n"
        "NNNN\n"
    )
    now_utc = datetime(2026, 4, 1, 3, 20, tzinfo=timezone.utc)
    parsed = GTSParser.parse_bulletin_stream(raw, ref_utc=now_utc)
    cfg = {"id": "42027", "name": "Srinagar", "required_hours": ["0300"]}
    ev = SLAEngine.evaluate_station_timeliness(cfg, parsed["synops_by_station"]["42027"], now_utc)
    assert ev["slots"]["0300"]["received"] is False
    assert any(f["type"] == "INVALID_DATE_HEADER" for f in ev["sanity_flags"])


def test_l7_unified_dynamic_window_and_dead_code_cleanup(tmp_path, monkeypatch):
    # Shared helper preserves default backend behavior
    now_active = datetime(2026, 4, 1, 3, 10, tzinfo=timezone.utc)
    ws_backend = get_synoptic_window_status(now_active)
    assert ws_backend["is_active"] is True
    assert ws_backend["cycle"] == "03:00 UTC"
    assert ws_backend["target_poll_seconds"] == 60

    # WidgetBackend.compute_dynamic_window delegates to shared helper with early-exit & fixed mode
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    evaluated = [{"slots": [{"hour": "0300", "status": "ON_TIME", "received": True}]}]
    ws_early = wb.compute_dynamic_window(
        now_active,
        {
            "mode": "dynamic",
            "window_before_mins": 15,
            "window_after_mins": 30,
            "active_interval_secs": 45,
            "idle_interval_secs": 900,
            "early_exit_on_complete": True,
        },
        evaluated,
    )
    assert ws_early["all_complete"] is True
    assert ws_early["is_active"] is False
    assert ws_early["status_text"] == "03Z Complete · Idle"
    assert ws_early["target_poll_seconds"] == 900

    ws_fixed = wb.compute_dynamic_window(
        now_active,
        {"mode": "fixed", "fixed_interval_secs": 120},
        evaluated,
    )
    assert ws_fixed["mode"] == "fixed"
    assert ws_fixed["target_poll_seconds"] == 120

    # Dead WidgetAPI methods removed and absolute timer used
    for dead_method in ("export_timestamps_json", "push_timestamps_now", "minimize"):
        assert not hasattr(widget.WidgetAPI, dead_method)
    assert "scanRemainingSecs" not in widget.WIDGET_HTML
    assert "nextScanEpochMs" in widget.WIDGET_HTML

    # Unused frontend modals removed
    assert not os.path.exists(os.path.join(ROOT_DIR, "frontend", "src", "components", "UploadModal.jsx"))
    assert not os.path.exists(os.path.join(ROOT_DIR, "frontend", "src", "components", "WatchlistModal.jsx"))


def test_l1_widget_load_stations_config_auto_reconciles_legacy_appdata(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    user_cfg_path = tmp_path / "stations_config.json"

    legacy_stations = [
        {"id": "42046", "name": "Banihal", "state": "Jammu and Kashmir", "region": "North"},
        {"id": "42034", "name": "Leh", "state": "Jammu & Kashmir", "region": "North"},
        {"id": "42043", "name": "Batote", "state": "Jammu and Kashmir", "region": "North"},
        {"id": "42045", "name": "Banihal", "state": "Jammu & Kashmir", "region": "North"},
    ]
    user_cfg_path.write_text(json.dumps({"stations": legacy_stations}), encoding="utf-8")

    wb = widget.WidgetBackend()
    loaded = wb.load_stations_config()

    # Preserves user-defined station order
    assert [s["id"] for s in loaded] == ["42046", "42034", "42043", "42045"]
    assert loaded[0]["name"] == "Kukernag"
    assert loaded[0]["state"] == "Jammu & Kashmir"
    assert loaded[1]["state"] == "Ladakh"
    assert loaded[2]["state"] == "Jammu & Kashmir"
    assert loaded[3]["name"] == "Banihal"

    # Persisted migrated config back to user path
    persisted = json.loads(user_cfg_path.read_text(encoding="utf-8"))["stations"]
    assert persisted == loaded

    # Custom user renames / custom states are preserved untouched
    custom_stations = [
        {"id": "42046", "name": "My Kukernag Station", "state": "Jammu & Kashmir", "region": "North"},
        {"id": "42034", "name": "Leh Custom", "state": "UT Ladakh", "region": "North"},
    ]
    user_cfg_path.write_text(json.dumps({"stations": custom_stations}), encoding="utf-8")
    loaded_custom = wb.load_stations_config()
    assert loaded_custom[0]["name"] == "My Kukernag Station"
    assert loaded_custom[1]["state"] == "UT Ladakh"

