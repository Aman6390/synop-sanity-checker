import ctypes
import json
import os
import sys
import threading
from datetime import datetime, timezone
from unittest.mock import patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import widget


def test_h6_atomic_write_json_and_thread_safe_timestamp_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    mgr = widget.TimestampSyncManager()

    # Concurrent record_if_live, prune_old, build_payload, _save_cache must not raise RuntimeError
    now_utc = datetime(2026, 4, 1, 3, 5, tzinfo=timezone.utc)
    errors = []

    def writer(tid: int):
        try:
            for i in range(50):
                mgr.record_if_live(f"42{tid:02d}{i % 10}", "2026-04-01", "0300", now_utc.replace(minute=0), now_utc)
                mgr.build_payload()
        except Exception as exc:
            errors.append(exc)

    def reader():
        try:
            for _ in range(50):
                mgr.prune_old(now_utc)
                mgr._save_cache()
                mgr.get_recorded_count()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)] + [threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    with open(mgr.cache_path, "r", encoding="utf-8") as f:
        saved = json.load(f)
    assert "station_timestamps" in saved

    # Verify JS in-flight guard and backend locks exist
    assert "let isFetchingData = false;" in widget.WIDGET_HTML
    wb = widget.WidgetBackend()
    assert hasattr(wb, "_fetch_lock")
    assert hasattr(wb, "_poll_cfg_lock")


def test_h7_win32_ctypes_signatures_and_single_instance_mutex(monkeypatch):
    if os.name == "nt":
        assert widget._SetWindowPos.argtypes is not None
        assert widget._GetWindowLongPtrW.restype == ctypes.c_ssize_t
        assert widget._SetWindowLongPtrW.restype == ctypes.c_ssize_t
        assert widget._CreateMutexW.restype == ctypes.wintypes.HANDLE
        assert widget._GetDpiForWindow.restype == ctypes.wintypes.UINT
        assert widget._GetWindowRect.restype == ctypes.wintypes.BOOL

        # Simulate ERROR_ALREADY_EXISTS even if FindWindowW returns 0 -> must still return True!
        with patch.object(widget, "_CreateMutexW", return_value=1234):
            with patch.object(widget, "_CloseHandle", return_value=1) as mock_close:
                with patch.object(widget, "_FindWindowW", return_value=0):
                    with patch("ctypes.get_last_error", return_value=widget.ERROR_ALREADY_EXISTS):
                        res = widget.focus_existing_instance({}, find_timeout=0.01)
                        assert res is True
                        mock_close.assert_called_once_with(1234)


def test_h7_dpi_no_double_scaling_and_single_startup_registration():
    # Ensure duplicate events.shown registration was removed
    assert "_widget_window.events.shown +=" not in widget.__dict__.get("__doc__", "")
    with open(os.path.join(ROOT_DIR, "widget.py"), "r", encoding="utf-8") as f:
        src = f.read()
    assert "_widget_window.events.shown +=" not in src
    assert "_init_state_once = threading.Event()" in src
    # Ensure WinForms branch does NOT multiply target_x/target_y by scale
    assert "target_x * scale" not in src
    assert "target_y * scale" not in src

    # Verify resolve_target_position respects 150% DPI screen scaling in physical coordinates
    class _FakeScreen:
        x = 0
        y = 0
        width = 1280
        height = 720
        scale = 1.5

    with patch.object(widget.webview, "screens", [_FakeScreen()]):
        with patch.object(widget, "get_dpi_scale_for_point", return_value=1.5):
            # Saved physical coords near bottom-right of 1920x1080 (1280*1.5 x 720*1.5)
            px, py = widget.resolve_target_position(
                {"window_x": 1500, "window_y": 500}, False, 350, 470
            )
            # 1920 - 350*1.5 = 1395; 1080 - 470*1.5 = 375
            assert px == 1395
            assert py == 375


def test_drag_does_not_leak_pywebview_region_or_stick_when_button_released():
    html = widget.WIDGET_HTML
    assert "pywebview-drag-region" not in html
    assert ".widget-header:active" not in html
    assert ".mini-status-bar:active" not in html
    assert "window.__onNativeDragEnd = __onNativeDragEnd;" in html
    assert "Math.abs(ev.screenX - startX) >= 3" in html

    if os.name == "nt":
        assert widget._GetAsyncKeyState.argtypes == [ctypes.c_int]
        assert widget._GetAsyncKeyState.restype == ctypes.c_short
        assert widget._GetCursorPos.argtypes is not None
        assert widget._GetFocus.restype == ctypes.wintypes.HWND
        assert widget._WindowFromPoint.restype == ctypes.wintypes.HWND

        # When VK_LBUTTON is NOT held down, start_drag() fallback must NOT post WM_NCLBUTTONDOWN
        api = widget.WidgetAPI()
        with patch.object(widget, "_widget_window", None):
            with patch.object(widget, "get_widget_hwnd", return_value=12345):
                with patch.object(widget, "_GetAsyncKeyState", return_value=0):
                    with patch.object(widget, "_PostMessageW") as mock_post:
                        api.start_drag()
                        mock_post.assert_not_called()

        # When VK_LBUTTON IS held down, start_drag() packs GetCursorPos coords and releases capture
        class _FakePt:
            x = 400
            y = 250

        def _fill_pt(ptr):
            ptr._obj.x = 400
            ptr._obj.y = 250
            return 1

        with patch.object(widget, "_widget_window", None):
            with patch.object(widget, "get_widget_hwnd", return_value=12345):
                with patch.object(widget, "_GetAsyncKeyState", return_value=-32768):
                    with patch.object(widget, "_GetCursorPos", side_effect=_fill_pt):
                        with patch.object(widget, "_ReleaseCapture") as mock_rel:
                            with patch.object(widget, "_PostMessageW") as mock_post:
                                api.start_drag()
                                mock_rel.assert_called_once()
                                expected_lparam = ((250 & 0xFFFF) << 16) | (400 & 0xFFFF)
                                mock_post.assert_called_once()
                                call_args = mock_post.call_args[0]
                                assert call_args[0].value == 12345
                                assert call_args[1:] == (
                                    widget.WM_NCLBUTTONDOWN,
                                    widget.HTCAPTION,
                                    expected_lparam,
                                )


def test_sound_mute_persists_across_restart_and_ota_update_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb1 = widget.WidgetBackend()
    monkeypatch.setattr(widget, "backend_instance", wb1)

    api = widget.WidgetAPI()
    assert api.set_sound_enabled(False) is False

    # Simulate fresh process restart loading from disk
    wb2 = widget.WidgetBackend()
    loaded = wb2.load_ui_settings()
    assert loaded["sound_enabled"] is False

    # Theme persistence & CSS markers (dark, light, apple glass, minimal)
    assert widget.DEFAULT_UI_SETTINGS["theme"] == "dark"
    assert api.set_theme("light") == "light"
    assert widget.WidgetBackend().load_ui_settings()["theme"] == "light"
    assert api.set_theme("glass") == "glass"
    assert widget.WidgetBackend().load_ui_settings()["theme"] == "glass"
    assert api.set_theme("minimal") == "minimal"
    assert widget.WidgetBackend().load_ui_settings()["theme"] == "minimal"
    assert api.set_theme("invalid-theme") == "dark"
    assert 'data-theme="light"' in widget.WIDGET_HTML
    assert 'data-theme="glass"' in widget.WIDGET_HTML
    assert 'data-theme="minimal"' in widget.WIDGET_HTML
    assert "Apple Glass" in widget.WIDGET_HTML
    assert "Ultra Minimal" in widget.WIDGET_HTML
    assert "applyThemeUI" in widget.WIDGET_HTML

    # Semver & URL allowlist checks
    assert widget.UpdateManager.is_newer_version("v99.0.0", "1.2.0") is True
    assert widget.UpdateManager.is_newer_version("v1.2.0", "1.2.0") is False
    assert widget.UpdateManager.is_allowed_https_url("https://github.com/Aman6390/synop-sanity-checker/releases/latest") is True
    assert widget.UpdateManager.is_allowed_https_url("http://github.com/evil.exe") is False
    assert widget.UpdateManager.is_allowed_https_url("https://evil.example.com/IMD-SYNOP-Widget.exe") is False

    # Check release parsing and SHA-256 mismatch rejection
    fake_sha = "a" * 64
    class _FakeResp:
        status_code = 200
        headers = {}
        def __init__(self, payload):
            self._b = json.dumps(payload).encode("utf-8")
        def iter_content(self, chunk_size=65536):
            yield self._b
        def close(self):
            pass

    release_payload = {
        "tag_name": "v9.9.9",
        "html_url": "https://github.com/Aman6390/synop-sanity-checker/releases/tag/v9.9.9",
        "body": f"SHA256: {fake_sha}",
        "assets": [
            {
                "name": "IMD-SYNOP-Widget.exe",
                "browser_download_url": "https://github.com/Aman6390/synop-sanity-checker/releases/download/v9.9.9/IMD-SYNOP-Widget.exe",
                "size": 2000000,
                "digest": f"sha256:{fake_sha}",
            }
        ],
    }

    mgr = widget.UpdateManager()
    with patch("widget.requests.get", return_value=_FakeResp(release_payload)):
        check_res = mgr.check_for_updates(force=True)
    assert check_res["success"] is True
    assert check_res["update_available"] is True
    assert check_res["expected_sha256"] == fake_sha

    # Test SHA-256 mismatch aborts update cleanly in frozen mode
    class _FakeExeResp:
        status_code = 200
        headers = {}
        def iter_content(self, chunk_size=65536):
            yield b"MZ" + b"\x00" * (widget.UpdateManager.MIN_BINARY_BYTES + 10)
        def close(self):
            pass

    monkeypatch.setattr(widget.sys, "frozen", True, raising=False)
    with patch("widget.requests.get", return_value=_FakeExeResp()):
        dl_res = mgr.download_and_apply_update()
    assert dl_res["success"] is False
    assert dl_res["status"] == "checksum_mismatch"

    # Share info & URL validation
    share_info = json.loads(api.get_share_info())
    assert share_info["url"] == widget.SHARE_APP_URL
    assert widget.SHARE_APP_URL in share_info["message"]
    bad_open = json.loads(api.open_external_url("https://evil.example.com/phish"))
    assert bad_open["success"] is False

    # Auto-install setting persistence + periodic update check markers
    assert api.set_auto_install_updates(False) is False
    assert widget.WidgetBackend().load_ui_settings()["auto_install_updates"] is False
    assert "triggerAutoStageAndCountdown" in widget.WIDGET_HTML
    assert "2 * 60 * 60 * 1000" in widget.WIDGET_HTML

    # Test ETag 304 Not Modified returns cached result cleanly
    class _Fake304Resp:
        status_code = 304
        headers = {"ETag": '"etag-123"'}
        def close(self):
            pass

    class _Fake200EtagResp(_FakeResp):
        headers = {"ETag": '"etag-123"'}

    with patch("widget.requests.get", return_value=_Fake200EtagResp(release_payload)):
        r1 = mgr.check_for_updates(force=True)
        assert r1["update_available"] is True
    with patch("widget.requests.get", return_value=_Fake304Resp()):
        r2 = mgr.check_for_updates(force=True)
        assert r2["update_available"] is True
        assert r2["tag_name"] == "v9.9.9"

    # Test 403 rate-limit redirect fallback
    class _Fake403Resp:
        status_code = 403
        headers = {}
        def close(self):
            pass

    class _FakeRedirectResp:
        status_code = 302
        headers = {"Location": "https://github.com/Aman6390/synop-sanity-checker/releases/tag/v10.0.0"}
        def close(self):
            pass

    class _FakeShaResp:
        status_code = 200
        headers = {}
        def __init__(self, sha_hex):
            self._b = f"{sha_hex}  IMD-SYNOP-Widget.exe".encode("utf-8")
        def iter_content(self, chunk_size=65536):
            yield self._b
        def close(self):
            pass

    with patch("widget.requests.get", side_effect=[_Fake403Resp(), _FakeRedirectResp(), _FakeShaResp("b" * 64)]):
        r3 = mgr.check_for_updates(force=True)
        assert r3["success"] is True
        assert r3["tag_name"] == "v10.0.0"
        assert r3["expected_sha256"] == "b" * 64

    # Cooldown must be short enough that 2h periodic checks and restarts never skip GitHub checks
    assert widget.UpdateManager.CHECK_COOLDOWN_SECS <= 300
    assert "if (!stageRes.success)" in widget.WIDGET_HTML
    assert "Background update download failed" in widget.WIDGET_HTML

    # Verify Windows updater script never uses tasklist/find/timeout and never combines DETACHED_PROCESS
    script = mgr._build_windows_updater_script(1234, r"C:\tmp\new.exe", r"E:\app\IMD-SYNOP-Widget.exe")
    assert "tasklist" not in script.lower()
    assert "find " not in script.lower()
    assert "timeout " not in script.lower()
    assert "ping -n 4 127.0.0.1" in script
    assert "ping -n 2 127.0.0.1" in script
    assert "PYINSTALLER_RESET_ENVIRONMENT=1" in script
    assert 'start "" /D "E:\\app" "%DST%"' in script
    assert "copy /Y" in script
    if os.name == "nt":
        staged_file = tmp_path / "updates" / "IMD-SYNOP-Widget.new.exe"
        staged_file.parent.mkdir(parents=True, exist_ok=True)
        staged_file.write_bytes(b"MZ" + b"\x00" * 100)
        mgr._staged_exe = str(staged_file)
        monkeypatch.setattr(widget.sys, "frozen", True, raising=False)
        monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
        monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\Temp\_MEI_OLD")
        monkeypatch.setenv("_MEIPASS2", r"C:\Temp\_MEI_OLD")
        with patch("widget.subprocess.Popen") as mock_popen:
            with patch("widget.threading.Timer"):
                res_apply = mgr.apply_staged_update()
        assert res_apply["success"] is True
        popen_kwargs = mock_popen.call_args.kwargs
        assert popen_kwargs["creationflags"] & widget.subprocess.CREATE_NO_WINDOW
        assert not (popen_kwargs["creationflags"] & getattr(widget.subprocess, "DETACHED_PROCESS", 0x00000008))
        assert popen_kwargs["stdin"] == widget.subprocess.DEVNULL
        passed_env = popen_kwargs["env"]
        assert passed_env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
        for pyi_var in ("_PYI_PARENT_PROCESS_LEVEL", "_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE", "_MEIPASS", "_MEIPASS2"):
            assert pyi_var not in passed_env


def test_compact_capsule_stays_in_taskbar_and_above_tray(monkeypatch):
    if os.name != "nt":
        return

    # Ensure WS_EX_APPWINDOW is set and WS_EX_TOOLWINDOW is stripped
    with patch.object(widget, "_GetWindowLongPtrW", return_value=widget.WS_EX_TOOLWINDOW | widget.WS_EX_LAYERED):
        with patch.object(widget, "_SetWindowLongPtrW") as mock_set_long:
            widget.ensure_taskbar_appwindow_style(999)
            expected_style = (widget.WS_EX_LAYERED | widget.WS_EX_APPWINDOW) & ~widget.WS_EX_TOOLWINDOW
            assert mock_set_long.called
            assert mock_set_long.call_args[0][1] == widget.GWL_EXSTYLE
            assert mock_set_long.call_args[0][2] == expected_style

    # Detect Shell_TrayWnd above our hwnd in z-order
    chain = {100: 200, 200: 300, 300: 0}
    classes = {200: "Chrome_WidgetWin_1", 300: "Shell_TrayWnd"}

    def _fake_get_window(hwnd, cmd):
        val = hwnd.value if hasattr(hwnd, "value") else int(hwnd)
        return chain.get(val, 0) if cmd == widget.GW_HWNDPREV else 0

    def _fake_get_class(hwnd, buf, _max_len):
        val = hwnd.value if hasattr(hwnd, "value") else int(hwnd)
        name = classes.get(val, "")
        buf.value = name
        return len(name)

    with patch.object(widget, "_GetWindow", side_effect=_fake_get_window):
        with patch.object(widget, "_GetClassNameW", side_effect=_fake_get_class):
            assert widget.is_taskbar_above_hwnd(100) is True
            classes[300] = "Notepad"
            assert widget.is_taskbar_above_hwnd(100) is False

    # ensure_capsule_above_taskbar: restores Win+D minimized capsule and raises HWND_TOPMOST without focus
    monkeypatch.setattr(widget, "_is_compact_mode", True)
    widget._window_closing.clear()
    with patch.object(widget, "get_widget_hwnd", return_value=100):
        with patch.object(widget, "is_fullscreen_app_on_monitor", return_value=False):
            with patch.object(widget, "ensure_taskbar_appwindow_style"):
                with patch.object(widget, "_IsIconic", return_value=1):
                    with patch.object(widget, "_ShowWindow") as mock_show:
                        with patch.object(widget, "apply_capsule_region") as mock_rgn:
                            with patch.object(widget, "_GetWindowLongPtrW", return_value=widget.WS_EX_TOPMOST):
                                with patch.object(widget, "_SetWindowPos") as mock_swp:
                                    raised = widget.ensure_capsule_above_taskbar(force=False)
                                    assert raised is True
                                    mock_show.assert_called_once()
                                    assert mock_show.call_args[0][1] == widget.SW_SHOWNOACTIVATE
                                    mock_rgn.assert_called_once_with(True)
                                    mock_swp.assert_called_once()
                                    swp_args = mock_swp.call_args[0]
                                    assert swp_args[1] == widget.HWND_TOPMOST
                                    assert swp_args[6] & widget.SWP_NOACTIVATE
                                    assert swp_args[6] & widget.SWP_SHOWWINDOW

    # Skips raising over a fullscreen app on the same monitor
    with patch.object(widget, "get_widget_hwnd", return_value=100):
        with patch.object(widget, "is_fullscreen_app_on_monitor", return_value=True):
            with patch.object(widget, "_SetWindowPos") as mock_swp:
                assert widget.ensure_capsule_above_taskbar(force=True) is False
                mock_swp.assert_not_called()

    # Never restores while window is closing
    widget._window_closing.set()
    with patch.object(widget, "_SetWindowPos") as mock_swp:
        assert widget.ensure_capsule_above_taskbar(force=True) is False
        mock_swp.assert_not_called()
    widget._window_closing.clear()


def test_ota_timeout_fallback_and_clean_error_message(tmp_path, monkeypatch):
    import requests as req_mod

    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    mgr = widget.UpdateManager()

    class _FakeRedirectResp:
        status_code = 302
        headers = {"Location": "https://github.com/Aman6390/synop-sanity-checker/releases/tag/v9.9.9"}
        def close(self):
            pass

    class _FakeShaResp:
        status_code = 200
        headers = {}
        def iter_content(self, chunk_size=65536):
            yield f"{'c' * 64}  IMD-SYNOP-Widget.exe".encode("utf-8")
        def close(self):
            pass

    # 1. If api.github.com times out twice, fallback to github.com/releases/latest succeeds
    with patch(
        "widget.requests.get",
        side_effect=[
            req_mod.exceptions.ConnectTimeout("HTTPSConnectionPool(host='api.github.com'): timed out"),
            req_mod.exceptions.ConnectTimeout("HTTPSConnectionPool(host='api.github.com'): timed out"),
            _FakeRedirectResp(),
            _FakeShaResp(),
        ],
    ):
        res_ok = mgr.check_for_updates(force=True)
    assert res_ok["success"] is True
    assert res_ok["tag_name"] == "v9.9.9"
    assert res_ok["expected_sha256"] == "c" * 64

    # 2. If both api.github.com and redirect fallback fail, error message is concise and free of raw urllib3 dumps
    with patch(
        "widget.requests.get",
        side_effect=req_mod.exceptions.ConnectTimeout("HTTPSConnectionPool(host='api.github.com', port=443) at 0x1234"),
    ):
        res_err = mgr.check_for_updates(force=True)
    assert res_err["success"] is False
    assert "HTTPSConnectionPool" not in res_err["error"]
    assert "0x" not in res_err["error"]
    assert "timed out" in res_err["error"].lower()


