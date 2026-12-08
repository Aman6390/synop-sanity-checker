import os
import sys
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import app as backend_app
import widget
from sla_engine import SLAEngine


def test_h5_widget_late_alerts_includes_late_overdue_and_aligns_early(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    wb.load_stations_config = lambda: [
        {"id": "42027", "name": "Srinagar", "state": "J&K", "required_hours": ["0000", "0300"]}
    ]
    # 0000 sent on time (+5m), 0300 missing at 03:20 -> LATE_OVERDUE
    now_utc = datetime(2026, 4, 1, 3, 20, tzinfo=timezone.utc)
    sample = "ZCZC 001\nSMIN41 VISR 010005\nAAXX 01004\n42027 32966 41504 10042 20018=\nNNNN\n"

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_utc

    monkeypatch.setattr(widget, "datetime", _FakeDT)
    with patch.object(wb.fetcher, "fetch_live_data", return_value=sample):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res = wb.fetch_and_evaluate()

    assert any(a["station_id"] == "42027" and a["status"] == "LATE_OVERDUE" for a in res["late_alerts"])
    assert "else if (earlyCount > 0 && onTimeCount === 0)" in widget.WIDGET_HTML
    assert "'LATE', 'VERY_LATE', 'LATE_OVERDUE', 'MISSING'" in widget.WIDGET_HTML


def test_h5_api_status_includes_pending_stations_and_total_sanity_flags():
    # Evaluate a station in PENDING_GRACE (03:05 UTC, 0300 not yet received)
    now_utc = datetime(2026, 4, 1, 3, 5, tzinfo=timezone.utc)
    cfg = {"id": "42027", "name": "Srinagar", "required_hours": ["0300"]}
    ev = SLAEngine.evaluate_station_timeliness(cfg, [], now_utc)
    assert ev["overall_severity"] == "sky"
    assert ev["ui_priority"] == "pending"

    orig_eval = list(backend_app.state["evaluated_stations"])
    try:
        backend_app.state["evaluated_stations"] = [ev]
        client = TestClient(backend_app.app)
        resp = client.get("/api/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["pending_stations"] == 1
        assert "total_sanity_flags" in body
    finally:
        backend_app.state["evaluated_stations"] = orig_eval


def test_h5_streamlit_and_react_parity_markers():
    with open(os.path.join(ROOT_DIR, "streamlit_app.py"), "r", encoding="utf-8") as f:
        st_src = f.read()
    assert 'severity == "sky"' in st_src
    assert 'status == "PENDING_GRACE"' in st_src
    assert 'sanity_flags' in st_src

    with open(os.path.join(ROOT_DIR, "frontend", "src", "components", "StationGrid.jsx"), "r", encoding="utf-8") as f:
        grid_src = f.read()
    assert "PENDING_GRACE" in grid_src
    assert "LATE_OVERDUE" in grid_src
    assert "overall_severity === 'sky'" in grid_src

    with open(os.path.join(ROOT_DIR, "frontend", "src", "components", "StationDrawer.jsx"), "r", encoding="utf-8") as f:
        drawer_src = f.read()
    assert "PENDING_GRACE" in drawer_src
    assert "LATE_OVERDUE" in drawer_src
    assert "Sanity Flags" in drawer_src
