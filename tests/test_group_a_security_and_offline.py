import os
import ssl
import sys
import urllib.error
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fetcher import AMSSFetcher
import app as backend_app
import widget


class _DummyResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_fetcher_raises_on_network_error_after_prior_success():
    fetcher = AMSSFetcher()
    sample = b"ZCZC 001\nSMIN41 VISR 010300\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"

    with patch("urllib.request.urlopen", return_value=_DummyResp(sample)):
        res = fetcher.fetch_live_data()
        assert "42027" in res
        assert fetcher.last_fetch_status == "SUCCESS"

    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("network down")):
        with pytest.raises(RuntimeError, match="Unable to fetch live data"):
            fetcher.fetch_live_data()
        assert fetcher.last_fetch_status == "ERROR"
        assert fetcher.last_raw_text != ""

        # Explicit allow_cache=True still returns cached raw text
        cached = fetcher.fetch_live_data(allow_cache=True)
        assert cached == fetcher.last_raw_text


def test_fetcher_verified_tls_first_and_fallback_only_on_cert_error(caplog):
    fetcher = AMSSFetcher()
    sample = b"ZCZC 001\nSMIN41 VISR 010300\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"
    seen_verify_modes = []

    def fake_urlopen(req, context=None, timeout=None):
        seen_verify_modes.append(context.verify_mode)
        if len(seen_verify_modes) == 1:
            raise urllib.error.URLError(ssl.SSLCertVerificationError("self-signed"))
        return _DummyResp(sample)

    with caplog.at_level("WARNING"):
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = fetcher.fetch_live_data()
    assert "42027" in res
    assert seen_verify_modes == [ssl.CERT_REQUIRED, ssl.CERT_NONE]
    assert any("CERT_NONE" in rec.message for rec in caplog.records)

    # Non-cert errors must NOT fall back to CERT_NONE
    seen_verify_modes.clear()

    def fake_timeout(req, context=None, timeout=None):
        seen_verify_modes.append(context.verify_mode)
        raise urllib.error.URLError("timed out")

    with patch("urllib.request.urlopen", side_effect=fake_timeout):
        with pytest.raises(RuntimeError):
            fetcher.fetch_live_data()
    assert seen_verify_modes == [ssl.CERT_REQUIRED]


def test_widget_backend_enters_offline_mode_after_prior_success(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    wb.load_stations_config = lambda: [
        {"id": "42027", "name": "Srinagar", "state": "J&K", "required_hours": ["0000", "0300"]}
    ]
    sample = "ZCZC 001\nSMIN41 VISR 010300\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"

    with patch.object(wb.fetcher, "fetch_live_data", return_value=sample):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res1 = wb.fetch_and_evaluate()
    assert res1["is_offline"] is False
    assert res1["source"] == "AMSS Delhi Live"

    with patch.object(wb.fetcher, "fetch_live_data", side_effect=RuntimeError("offline")):
        res2 = wb.fetch_and_evaluate()
    assert res2["is_offline"] is True
    assert res2["late_alerts"] == []
    assert res2["source"] == "Offline (Last Cached)"


def test_backend_app_perform_fetch_and_eval_returns_false_on_error():
    sample = "ZCZC 001\nSMIN41 VISR 010300\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"
    with patch.object(backend_app.fetcher, "fetch_live_data", return_value=sample):
        ok, _ = backend_app.perform_fetch_and_eval()
        assert ok is True

    with patch.object(backend_app.fetcher, "fetch_live_data", side_effect=RuntimeError("network error")):
        ok2, msg2 = backend_app.perform_fetch_and_eval()
        assert ok2 is False
        assert "network error" in msg2


def test_backend_app_path_traversal_and_cors():
    client = TestClient(backend_app.app)
    if os.path.exists(backend_app.DIST_PATH):
        r1 = client.get("/C:/Windows/win.ini")
        assert r1.status_code == 403
        r2 = client.get("/..%2F..%2Fbackend%2Fapp.py")
        assert r2.status_code == 403

    # Check CORS middleware configuration
    cors_mw = [m for m in backend_app.app.user_middleware if "CORSMiddleware" in str(m.cls)]
    assert len(cors_mw) == 1
    opts = cors_mw[0].kwargs
    assert "*" not in opts.get("allow_origins", [])
    assert opts.get("allow_credentials") is False


def test_widget_html_xss_escaping_and_delegated_handlers():
    html = widget.WIDGET_HTML
    assert "function escHtml(v)" in html
    assert "&#39;" in html
    assert 'data-station-id="${escHtml(st.id)}"' in html
    assert 'onclick="openDrilldown(' not in html
    assert "${escHtml(rawSynop)}" in html
    assert "${escHtml(timingInfo)}" in html
    assert "${escHtml(transLabel)}" in html
    assert "${escHtml(slot.badge_text)}" in html
    assert "${escHtml(st.id)}" in html
    assert "${escHtml(st.name)}" in html
