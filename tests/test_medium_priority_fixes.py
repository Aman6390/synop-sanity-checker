import asyncio
import inspect
import json
import os
import ssl
import sys
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import app as backend_app
import desktop_app
import fetcher as fetcher_mod
import widget


def test_m1_widget_drilldown_report_metadata_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    wb.load_stations_config = lambda: [
        {"id": "42027", "name": "Srinagar", "state": "J&K", "required_hours": ["0300"]}
    ]

    now_utc = datetime(2026, 4, 1, 3, 20, tzinfo=timezone.utc)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_utc

    monkeypatch.setattr(widget, "datetime", _FakeDT)

    raw_stream = (
        "ZCZC 101\nSMIN90 VIDD 010305\nAAXX 01034\n"
        "42027 32966 41504 10042 20018=\n"
        "42056 32966 20000 10210 20130=\n"
        "NNNN\n"
        "ZCZC 102\nSMIN41 VISR 010310 COR\nAAXX 01034\n"
        "42027 32966 41504 10055 20019=\n"
        "NNNN\n"
    )

    with patch.object(wb.fetcher, "fetch_live_data", return_value=raw_stream):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res = wb.fetch_and_evaluate()

    assert res["success"] is True
    stn = res["stations"][0]
    slot_03 = next(s for s in stn["slots"] if s["hour"] == "0300")

    assert "10055" in slot_03["raw_synop"]
    reports = slot_03["reports"]
    assert len(reports) == 2

    collective_rep = next(r for r in reports if r["seq"] == "101")
    assert collective_rep["timestamp"] == "010305"
    assert collective_rep["origin"] == "VIDD"
    assert collective_rep["bulletin"] == "SMIN90"
    assert collective_rep["is_collective"] is True
    assert collective_rep["is_correction"] is False
    assert collective_rep["is_primary"] is False

    cor_rep = next(r for r in reports if r["seq"] == "102")
    assert cor_rep["timestamp"] == "010310"
    assert cor_rep["origin"] == "VISR"
    assert cor_rep["bulletin"] == "SMIN41"
    assert cor_rep["is_collective"] is False
    assert cor_rep["is_correction"] is True
    assert cor_rep["is_primary"] is True


def test_m2_widget_alert_set_banner_text_and_test_sound():
    html = widget.WIDGET_HTML
    assert "acknowledgedAlertKeys" in html
    assert "hasUnacknowledgedAlerts()" in html
    assert "acknowledgedAlertSig" not in html
    assert "Missing" in html and "Overdue" in html
    assert "+${alerts.length - 1} more" in html
    assert "function playAlertSound(force = false)" in html
    assert "playAlertSound(true);" in html


def test_m3_widget_settings_open_preserves_unsaved_edits():
    html = widget.WIDGET_HTML
    assert "let isSettingsOpen = false;" in html
    assert "if (!isSettingsOpen || stationsOrder.length === 0)" in html
    assert "if (!isSettingsOpen)" in html


def test_m4_spec_open_dashboard_hrgn_cleanup_and_toast(tmp_path, monkeypatch):
    with open(os.path.join(ROOT_DIR, "IMD-SYNOP-Widget.spec"), "r", encoding="utf-8") as f:
        spec_src = f.read()
    assert "streamlit_app.py" in spec_src

    # Missing streamlit_app.py must NOT open a broken browser tab
    monkeypatch.setattr(widget, "is_port_active", lambda port: False)
    monkeypatch.setattr(widget, "EXE_DIR", str(tmp_path))
    monkeypatch.setattr(widget, "BASE_DIR", str(tmp_path))
    api = widget.WidgetAPI()
    with patch.object(widget.webbrowser, "open") as mock_open:
        out = json.loads(api.open_dashboard())
        assert out["success"] is False
        assert out["status"] == "missing_script"
        mock_open.assert_not_called()

    # HRGN leak cleanup on SetWindowRgn failure
    if os.name == "nt":
        assert widget._DeleteObject is not None
        with patch.object(widget, "get_widget_hwnd", return_value=12345):
            with patch.object(widget, "_CreateRoundRectRgn", return_value=99999):
                with patch.object(widget, "_SetWindowRgn", return_value=0):
                    with patch.object(widget, "_DeleteObject", return_value=1) as mock_del:
                        widget.apply_capsule_region(True, 120, 34)
                        mock_del.assert_called_once_with(99999)

    assert "alert(" not in widget.WIDGET_HTML
    assert "function showToast(" in widget.WIDGET_HTML
    assert "await navigator.clipboard.writeText(" in widget.WIDGET_HTML


def test_m5_react_app_alarm_ref_and_selected_station_id():
    with open(os.path.join(ROOT_DIR, "frontend", "src", "App.jsx"), "r", encoding="utf-8") as f:
        app_src = f.read()
    assert "isAlarmSilencedRef" in app_src
    assert "!isAlarmSilencedRef.current" in app_src
    assert "selectedStationId" in app_src
    assert "stations.find(s => s.station_id === selectedStationId)" in app_src


def test_m6_backend_manual_upload_pause_and_stale_reeval(monkeypatch):
    orig_state = {
        "parsed_data": backend_app.state["parsed_data"],
        "evaluated_stations": list(backend_app.state["evaluated_stations"]),
        "stations_config": list(backend_app.state["stations_config"]),
        "is_polling": backend_app.state["is_polling"],
        "manual_override": backend_app.state["manual_override"],
        "last_eval_time": backend_app.state["last_eval_time"],
    }
    try:
        monkeypatch.setattr(backend_app, "load_stations_config", lambda: backend_app.state.__setitem__(
            "stations_config",
            [{"id": "42027", "name": "Srinagar", "state": "J&K", "region": "North", "required_hours": ["0300"]}],
        ))
        client = TestClient(backend_app.app)

        sample = "ZCZC 001\nSMIN41 VISR 010305\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"
        r_up = client.post("/api/upload-bulletin", json={"content": sample})
        assert r_up.status_code == 200
        assert r_up.json()["manual_override"] is True
        assert r_up.json()["is_polling"] is False

        r_st = client.get("/api/status")
        assert r_st.status_code == 200
        assert r_st.json()["manual_override"] is True
        assert r_st.json()["is_polling"] is False

        # Stale last_eval_time (> 15s) triggers in-memory re-evaluation without network fetch
        stale_time = datetime.now(timezone.utc) - timedelta(seconds=30)
        backend_app.state["last_eval_time"] = stale_time
        with patch.object(backend_app.fetcher, "fetch_live_data", side_effect=AssertionError("Must not hit network")):
            r_stns = client.get("/api/stations")
            assert r_stns.status_code == 200
        assert backend_app.state["last_eval_time"] > stale_time

        # /api/fetch-now clears manual_override and restores is_polling
        with patch.object(backend_app.fetcher, "fetch_live_data", return_value=sample):
            r_fn = client.post("/api/fetch-now")
            assert r_fn.status_code == 200
            assert r_fn.json()["success"] is True
        assert backend_app.state["manual_override"] is False
        assert backend_app.state["is_polling"] is True

        # Re-upload then re-enable via /api/poll-settings
        client.post("/api/upload-bulletin", json={"content": sample})
        assert backend_app.state["manual_override"] is True
        r_ps = client.post("/api/poll-settings", json={"is_polling": True})
        assert r_ps.status_code == 200
        assert r_ps.json()["manual_override"] is False
        assert r_ps.json()["is_polling"] is True
    finally:
        with backend_app.state_lock:
            backend_app.state.update(orig_state)


def test_m7_fetcher_size_cap_replace_decode_and_startup_nonblocking():
    class _SizedResp:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self, n: int = -1) -> bytes:
            if n is None or n < 0:
                return self._payload
            return self._payload[:n]

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    f = fetcher_mod.AMSSFetcher()

    # Corrupt byte becomes U+FFFD replacement char instead of gluing tokens
    corrupt = b"42027\xff32966"
    with patch("urllib.request.urlopen", return_value=_SizedResp(corrupt)):
        txt = f.fetch_live_data()
        assert "\ufffd" in txt
        assert "42027\ufffd32966" == txt

    # Exceeding MAX_BYTES raises RuntimeError
    oversize = b"A" * (fetcher_mod.MAX_BYTES + 1)
    with patch("urllib.request.urlopen", return_value=_SizedResp(oversize)):
        with pytest.raises(RuntimeError, match="maximum size limit"):
            f.fetch_live_data()

    # OpenSSL 3 OP_LEGACY_SERVER_CONNECT option applied if present in ssl module
    legacy_flag = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    if legacy_flag:
        ctx = f._build_tls_context(verify=True)
        assert bool(ctx.options & legacy_flag)

    # desktop_app timeout & dual Edge path check
    sig = inspect.signature(desktop_app.wait_for_server)
    assert sig.parameters["timeout"].default == 20
    with open(os.path.join(ROOT_DIR, "desktop_app.py"), "r", encoding="utf-8") as df:
        dsrc = df.read()
    assert r"Program Files (x86)\Microsoft\Edge\Application\msedge.exe" in dsrc
    assert r"Program Files\Microsoft\Edge\Application\msedge.exe" in dsrc

    # lifespan startup returns immediately without blocking on AMSS network fetch
    async def _run_startup_check():
        async def _noop_bg():
            return None

        with patch.object(backend_app, "load_stations_config"):
            with patch.object(backend_app, "_initial_fetch_and_poll", side_effect=_noop_bg) as mock_bg:
                async def _enter_lifespan():
                    async with backend_app.lifespan(backend_app.app):
                        await asyncio.sleep(0)

                await asyncio.wait_for(_enter_lifespan(), timeout=0.5)
                assert mock_bg.called

    asyncio.run(_run_startup_check())
