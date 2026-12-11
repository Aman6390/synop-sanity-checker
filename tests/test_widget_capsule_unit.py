"""Unit tests for WidgetAPI capsule geometry, persistence, and existing controls."""

import json
import os
import sys
from unittest.mock import patch

import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import widget


def _make_sample_ui(**overrides):
    base = {
        "opacity": 88,
        "theme": "dark",
        "is_pinned": True,
        "is_compact": False,
        "sound_enabled": True,
        "notify_new_synop": True,
        "auto_check_updates": True,
        "auto_install_updates": False,
        "window_x": 100,
        "window_y": 120,
        "capsule_x": 1400,
        "capsule_y": 900,
        "capsule_auto_shrink": True,
    }
    base.update(overrides)
    return base


def test_widget_api_toggle_compact_preserves_separate_positions(monkeypatch):
    stored_ui = _make_sample_ui(is_compact=False)

    def _fake_load():
        return dict(stored_ui)

    def _fake_save(patch_dict):
        stored_ui.update(patch_dict)
        return dict(stored_ui)

    monkeypatch.setattr(widget.backend_instance, "load_ui_settings", _fake_load)
    monkeypatch.setattr(widget.backend_instance, "save_ui_settings", _fake_save)
    monkeypatch.setattr(widget, "resolve_target_position", lambda ui, compact, w, h: (1400, 900) if compact else (100, 120))

    pos_seq = iter([(105, 125), (1410, 910)])
    monkeypatch.setattr(widget, "get_current_window_pos", lambda: next(pos_seq))

    geom_calls = []
    monkeypatch.setattr(
        widget,
        "apply_window_geometry",
        lambda w, h, is_cap, target_x=None, target_y=None: geom_calls.append((w, h, is_cap, target_x, target_y)) or True,
    )
    topmost_calls = []
    monkeypatch.setattr(
        widget,
        "apply_topmost_state",
        lambda pinned, ensure_visible=False: topmost_calls.append((pinned, ensure_visible)),
    )
    above_calls = []
    monkeypatch.setattr(
        widget,
        "ensure_capsule_above_taskbar",
        lambda force=False: above_calls.append(force) or True,
    )

    api = widget.WidgetAPI()
    assert api.is_compact is False
    assert api.width == 350
    assert api.full_height == 432
    assert api.compact_width == 310
    assert api.compact_height == 38
    assert api.micro_width == 134
    assert api.micro_height == 32
    assert api.capsule_auto_shrink is True

    # Enter compact capsule mode (starts at micro size when capsule_auto_shrink=True)
    assert api.toggle_compact() is True
    assert stored_ui["is_compact"] is True
    assert stored_ui["window_x"] == 105 and stored_ui["window_y"] == 125
    assert geom_calls[-1] == (api.micro_width, api.micro_height, True, 1400, 900)
    assert topmost_calls[-1] == (True, True)
    assert above_calls == [True]

    # Expand back to full grid
    assert api.toggle_compact() is False
    assert stored_ui["is_compact"] is False
    assert stored_ui["capsule_x"] == 1410 and stored_ui["capsule_y"] == 910
    assert geom_calls[-1] == (api.width, api.full_height, False, 100, 120)
    assert len(above_calls) == 1  # Not called when expanding to full grid


def test_widget_api_pin_keeps_compact_capsule_topmost(monkeypatch):
    stored_ui = _make_sample_ui(is_pinned=True, is_compact=True)
    monkeypatch.setattr(widget.backend_instance, "load_ui_settings", lambda: dict(stored_ui))
    monkeypatch.setattr(widget.backend_instance, "save_ui_settings", lambda p: stored_ui.update(p) or dict(stored_ui))

    topmost_calls = []
    monkeypatch.setattr(widget, "apply_topmost_state", lambda val: topmost_calls.append(val))

    api = widget.WidgetAPI()
    # Unpinning while in compact mode must keep OS window topmost
    assert api.toggle_pin() is False
    assert stored_ui["is_pinned"] is False
    assert topmost_calls[-1] is True

    # In full mode, unpinning drops topmost
    api.is_compact = False
    assert api.toggle_pin() is True
    assert topmost_calls[-1] is True
    assert api.toggle_pin() is False
    assert topmost_calls[-1] is False


def test_widget_api_theme_opacity_and_sound_validation(monkeypatch):
    stored_ui = _make_sample_ui()
    monkeypatch.setattr(widget.backend_instance, "load_ui_settings", lambda: dict(stored_ui))
    monkeypatch.setattr(widget.backend_instance, "save_ui_settings", lambda p: stored_ui.update(p) or dict(stored_ui))
    chrome_themes = []
    monkeypatch.setattr(widget, "apply_window_chrome", lambda t: chrome_themes.append(t))

    api = widget.WidgetAPI()
    assert api.set_theme("LIGHT") == "light"
    assert api.set_theme("invalid-theme") == "dark"
    assert api.set_theme("minimal") == "minimal"
    assert chrome_themes == ["light", "dark", "minimal"]

    api.set_opacity(10, persist=True)
    assert stored_ui["opacity"] == 30
    api.set_opacity(150, persist=True)
    assert stored_ui["opacity"] == 100

    assert api.set_sound_enabled(False) is False
    assert stored_ui["sound_enabled"] is False
    assert api.set_notify_new_synop(False) is False
    assert stored_ui["notify_new_synop"] is False


def test_widget_api_get_data_handles_errors_gracefully(monkeypatch):
    monkeypatch.setattr(widget.backend_instance, "load_ui_settings", lambda: _make_sample_ui())
    api = widget.WidgetAPI()

    monkeypatch.setattr(widget.backend_instance, "fetch_and_evaluate", lambda: {"success": True, "stations": []})
    ok = json.loads(api.get_data())
    assert ok["success"] is True

    def _boom():
        raise RuntimeError("amss down")

    monkeypatch.setattr(widget.backend_instance, "fetch_and_evaluate", _boom)
    err = json.loads(api.refresh_now())
    assert err["success"] is False
    assert "amss down" in err["error"]


def test_resolve_target_position_clamping_and_legacy_migration(monkeypatch):
    class _Screen:
        x = 0
        y = 0
        width = 1920
        height = 1080
        scale = 1.0

    monkeypatch.setattr(widget.webview, "screens", [_Screen()])
    monkeypatch.setattr(widget, "get_dpi_scale_for_point", lambda x, y, hwnd=None: 1.0)

    # Legacy user upgrading with only window_x/window_y while is_compact=True
    ui = {"is_compact": True, "window_x": 5000, "window_y": 3000}
    x, y = widget.resolve_target_position(ui, is_compact=True, target_w=310, target_h=38)
    assert 0 <= x <= 1920 - 310
    assert 0 <= y <= 1080 - 38


def test_acknowledged_box_issues_persistence_and_daily_rollover(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    monkeypatch.setattr(widget, "backend_instance", wb)
    api = widget.WidgetAPI()

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    res = json.loads(
        api.set_acknowledged_box_issues(
            json.dumps({"date_utc": today_utc, "keys": ["slot:42182:0600", "slot:42182:0600", "sanity:42189:TT_JUMP"]})
        )
    )
    assert res["success"] is True
    assert res["acknowledged_box_issues"]["date_utc"] == today_utc
    assert res["acknowledged_box_issues"]["keys"] == ["sanity:42189:TT_JUMP", "slot:42182:0600"]

    loaded = wb.load_ui_settings()
    assert loaded["acknowledged_box_issues"]["date_utc"] == today_utc
    assert "slot:42182:0600" in loaded["acknowledged_box_issues"]["keys"]

    # Stale yesterday acknowledgments auto-clear on a new UTC day
    wb.save_ui_settings({"acknowledged_box_issues": {"date_utc": "2020-01-01", "keys": ["slot:42182:0600"]}})
    rolled = wb.load_ui_settings()
    assert rolled["acknowledged_box_issues"]["date_utc"] == today_utc
    assert rolled["acknowledged_box_issues"]["keys"] == []


def test_dynamic_capsule_hover_edge_anchoring_and_auto_shrink_setting(monkeypatch):
    class _Screen:
        x = 0
        y = 0
        width = 1920
        height = 1080
        scale = 1.0

    monkeypatch.setattr(widget.webview, "screens", [_Screen()])
    monkeypatch.setattr(widget, "get_dpi_scale_for_point", lambda x, y, hwnd=None: 1.0)

    # 1. Right-bottom resting capsule expands leftward & upward keeping right/bottom edges pinned
    nx, ny = widget.resolve_capsule_transition_position((1760, 990), 134, 32, 310, 38)
    assert nx + 310 == 1760 + 134
    assert ny + 38 == 990 + 32

    # 2. Left-top capsule expands rightward & downward keeping left/top edges pinned
    lx, ly = widget.resolve_capsule_transition_position((40, 40), 134, 32, 310, 38)
    assert (lx, ly) == (40, 40)

    # 3. WidgetAPI set_capsule_expanded & set_capsule_auto_shrink geometry calls
    stored_ui = _make_sample_ui(is_compact=True, capsule_auto_shrink=True)
    monkeypatch.setattr(widget.backend_instance, "load_ui_settings", lambda: dict(stored_ui))
    monkeypatch.setattr(widget.backend_instance, "save_ui_settings", lambda p: stored_ui.update(p) or dict(stored_ui))
    monkeypatch.setattr(widget, "get_current_window_pos", lambda: (1760, 990))
    geom_calls = []
    monkeypatch.setattr(
        widget,
        "apply_window_geometry",
        lambda w, h, is_cap, target_x=None, target_y=None: geom_calls.append((w, h, is_cap, target_x, target_y)) or True,
    )
    monkeypatch.setattr(widget, "ensure_capsule_above_taskbar", lambda force=False: True)

    api = widget.WidgetAPI()
    assert api.set_capsule_expanded(True) is True
    assert geom_calls[-1] == (310, 38, True, 1760 + 134 - 310, 990 + 32 - 38)
    assert api.set_capsule_expanded(False) is False
    assert geom_calls[-1][:2] == (134, 32)

    # Disabling auto-shrink forces regular size and persists setting
    assert api.set_capsule_auto_shrink(False) is False
    assert stored_ui["capsule_auto_shrink"] is False
    assert geom_calls[-1][:2] == (310, 38)

    # With auto-shrink disabled, set_capsule_expanded(False) keeps regular size
    assert api.set_capsule_expanded(False) is True
    assert api.current_capsule_size() == (310, 38)

    # Re-enabling auto-shrink returns capsule to micro size and honors anchoring
    assert api.set_capsule_auto_shrink(True) is True
    assert stored_ui["capsule_auto_shrink"] is True
    assert api.current_capsule_size() == (134, 32)
    assert geom_calls[-1][:2] == (134, 32)

    # When not in compact mode, set_capsule_expanded returns False without resizing
    api.is_compact = False
    calls_before = len(geom_calls)
    assert api.set_capsule_expanded(True) is False
    assert len(geom_calls) == calls_before

    # Leaving compact mode while hover-expanded converts regular pos back to micro anchor before saving
    api.is_compact = True
    api.is_capsule_expanded = True
    monkeypatch.setattr(widget, "get_current_window_pos", lambda: (1584, 984))
    assert api.toggle_compact() is False
    expected_micro_x, expected_micro_y = widget.resolve_capsule_transition_position(
        (1584, 984), 310, 38, 134, 32
    )
    assert (stored_ui["capsule_x"], stored_ui["capsule_y"]) == (expected_micro_x, expected_micro_y)
    assert api.current_capsule_size() == (134, 32)
