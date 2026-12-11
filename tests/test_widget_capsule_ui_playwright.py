"""Browser-rendered Playwright UI/UX regression tests for widget.WIDGET_HTML."""

import json
import os
import sys

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_sync.sync_playwright

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import widget


def _make_station(
    st_id,
    name,
    slot_statuses=("ON_TIME", "ON_TIME", "ON_TIME"),
    sanity_flags=None,
    offline=False,
):
    hours = ["0000", "0300", "0600"]
    slots = []
    for hr, status in zip(hours, slot_statuses):
        received = status in ("ON_TIME", "EARLY", "LATE", "VERY_LATE", "LATE_OVERDUE")
        slots.append(
            {
                "hour": hr,
                "label": f"{hr[:2]}Z",
                "status": status,
                "severity": "green" if status == "ON_TIME" else "red",
                "badge_text": status,
                "received": received,
                "transmission_count": 1 if received else 0,
                "duplicate_type": "NONE",
                "duplicate_badge": "",
                "delta_minutes": 3 if received else None,
                "filing_time": f"{hr[:2]}:03 UTC" if received else "",
                "first_seen_time": f"{hr[:2]}:04:00 UTC" if received else "",
                "first_seen_delta": 4 if received else None,
                "raw_synop": f"AAXX 10{hr[:2]}4 {st_id} 32966 41504 10240 20180=" if received else "",
                "reports": (
                    [
                        {
                            "raw_text": f"AAXX 10{hr[:2]}4 {st_id} 32966 41504=",
                            "timestamp": f"10{hr[:2]}03",
                            "seq": "001",
                            "origin": "VIDP",
                            "bulletin": "SMIN41",
                            "is_primary": True,
                            "is_collective": False,
                            "is_correction": False,
                        }
                    ]
                    if received
                    else []
                ),
            }
        )
    return {
        "id": st_id,
        "name": name,
        "state": "Delhi",
        "required_count": 3,
        "overall_status": "ALL_NORMAL",
        "overall_severity": "green",
        "ui_priority": "ok",
        "offline": offline,
        "counts": {"on_time": 3, "late": 0, "missing": 0, "early": 0},
        "sanity_flags": sanity_flags or [],
        "sanity_flag_count": len(sanity_flags or []),
        "next_day_00z": None,
        "slots": slots,
    }


def _make_payload(
    *,
    is_offline=False,
    is_compact=False,
    theme="dark",
    is_expectation_window=False,
    scenario="all_ok",
):
    base_names = [
        ("42182", "Safdarjung"),
        ("42181", "Palam"),
        ("42189", "Ridge"),
        ("42183", "Ayanagar"),
        ("42184", "Narela"),
        ("42185", "Mungeshpur"),
        ("42186", "Najafgarh"),
        ("42187", "Pitampura"),
        ("42188", "Sports Cpx"),
        ("42190", "Mayur Vihar"),
        ("42191", "Salwan"),
        ("42192", "Jafarpur"),
    ]
    stations = []
    late_alerts = []
    for idx, (st_id, name) in enumerate(base_names):
        statuses = ("ON_TIME", "ON_TIME", "ON_TIME")
        s_flags = []
        st_offline = is_offline
        if scenario == "wait" and idx in (0, 1):
            statuses = ("ON_TIME", "ON_TIME", "PENDING_GRACE")
        elif scenario == "late" and idx == 0:
            statuses = ("ON_TIME", "ON_TIME", "LATE")
            late_alerts.append(
                {
                    "station_id": st_id,
                    "station_name": name,
                    "hour": "0600",
                    "status": "LATE",
                    "badge_text": "LATE (+24m)",
                }
            )
        elif scenario == "late_and_wait":
            if idx == 0:
                statuses = ("ON_TIME", "ON_TIME", "LATE")
                late_alerts.append(
                    {
                        "station_id": st_id,
                        "station_name": name,
                        "hour": "0600",
                        "status": "LATE",
                        "badge_text": "LATE (+24m)",
                    }
                )
            elif idx == 1:
                statuses = ("ON_TIME", "ON_TIME", "PENDING_GRACE")
        elif scenario == "missing" and idx == 0:
            statuses = ("ON_TIME", "ON_TIME", "MISSING")
            late_alerts.append(
                {
                    "station_id": st_id,
                    "station_name": name,
                    "hour": "0600",
                    "status": "MISSING",
                    "badge_text": "MISSING",
                }
            )
        elif scenario == "sanity" and idx == 2:
            s_flags = [{"code": "TT_JUMP", "message": "Temp jump +12C"}]
        elif scenario == "early" and idx == 3:
            statuses = ("EARLY", "NOT_SCHEDULED", "NOT_SCHEDULED")

        stations.append(_make_station(st_id, name, statuses, sanity_flags=s_flags, offline=st_offline))

    return {
        "success": True,
        "is_offline": is_offline,
        "source": "Offline (Last Cached)" if is_offline else "AMSS Delhi Live",
        "app_version": "2.4.0",
        "share_url": "https://example.com/synop",
        "last_fetch_iso": "2026-12-10T07:00:00+00:00",
        "window_status": {
            "is_expectation_window": is_expectation_window,
            "target_poll_seconds": 30 if is_expectation_window else 120,
            "next_window_start_epoch": 0,
            "status_text": "Active Window (30s)" if is_expectation_window else "Idle (2m)",
            "cycle": "06Z",
        },
        "polling_settings": {
            "mode": "dynamic",
            "window_before_mins": 10,
            "window_after_mins": 25,
            "active_interval_secs": 30,
            "idle_interval_secs": 120,
            "early_exit_on_complete": True,
            "fixed_interval_secs": 60,
        },
        "ui_settings": {
            "opacity": 88,
            "theme": theme,
            "is_pinned": True,
            "is_compact": is_compact,
            "sound_enabled": False,
            "notify_new_synop": False,
            "auto_check_updates": False,
            "auto_install_updates": False,
            "capsule_auto_shrink": True,
        },
        "startup_enabled": False,
        "sync_info": {"enabled": True, "recorded_count": 12},
        "late_alerts": late_alerts,
        "metrics": {"total_stations": 12},
        "stations": stations,
    }


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


def _open_widget_page(browser, initial_payload, viewport=(350, 470)):
    context = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    payload_json = json.dumps(initial_payload)
    init_js = f"""
    window.__mockState = {{
      payload: {payload_json},
      calls: []
    }};
    window.pywebview = {{
      api: {{
        get_data: async () => {{
          window.__mockState.calls.push(['get_data']);
          return JSON.stringify(window.__mockState.payload);
        }},
        refresh_now: async () => {{
          window.__mockState.calls.push(['refresh_now']);
          return JSON.stringify(window.__mockState.payload);
        }},
        toggle_compact: async () => {{
          const next = !Boolean(window.__mockState.payload.ui_settings.is_compact);
          window.__mockState.payload.ui_settings.is_compact = next;
          window.__mockState.calls.push(['toggle_compact', next]);
          return next;
        }},
        toggle_pin: async () => {{
          const next = !Boolean(window.__mockState.payload.ui_settings.is_pinned);
          window.__mockState.payload.ui_settings.is_pinned = next;
          window.__mockState.calls.push(['toggle_pin', next]);
          return next;
        }},
        set_theme: async (t) => {{
          window.__mockState.payload.ui_settings.theme = t;
          window.__mockState.calls.push(['set_theme', t]);
          return t;
        }},
        set_opacity: async (v, persist) => {{
          window.__mockState.calls.push(['set_opacity', v, persist]);
        }},
        set_sound_enabled: async (v) => {{
          window.__mockState.calls.push(['set_sound_enabled', v]);
          return v;
        }},
        set_acknowledged_box_issues: async (raw) => {{
          const parsed = JSON.parse(raw);
          window.__mockState.payload.ui_settings.acknowledged_box_issues = parsed;
          window.__mockState.calls.push(['set_acknowledged_box_issues', parsed]);
          return JSON.stringify({{ success: true, acknowledged_box_issues: parsed }});
        }},
        set_capsule_expanded: async (expanded) => {{
          window.__mockState.calls.push(['set_capsule_expanded', Boolean(expanded)]);
          return Boolean(expanded);
        }},
        set_capsule_auto_shrink: async (enabled) => {{
          window.__mockState.payload.ui_settings.capsule_auto_shrink = Boolean(enabled);
          window.__mockState.calls.push(['set_capsule_auto_shrink', Boolean(enabled)]);
          return Boolean(enabled);
        }},
        get_share_info: async () => JSON.stringify({{ url: 'https://example.com', message: 'hi' }}),
        check_for_updates: async () => JSON.stringify({{ success: true, update_available: false, current_version: '2.4.0' }}),
      }}
    }};
    """
    page.route(
        "http://widget.local/",
        lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=widget.WIDGET_HTML),
    )
    page.add_init_script(init_js)
    page.goto("http://widget.local/", wait_until="domcontentloaded")
    page.evaluate("window.dispatchEvent(new Event('pywebviewready'))")
    page.wait_for_selector(".station-box", state="attached", timeout=5000)
    return context, page, errors


def test_full_grid_drilldown_settings_and_themes_regression(browser):
    api = widget.WidgetAPI()
    payload = _make_payload(scenario="all_ok")
    context, page, errors = _open_widget_page(browser, payload, viewport=(api.width, api.full_height))
    try:
        # 1. Full 12-station grid + clocks + no horizontal/vertical overflow
        assert page.locator(".station-box").count() == 12
        assert "12 OK" in page.locator("#legendCounts").inner_text()
        assert "UTC" in page.locator("#clockUtc").inner_text()
        assert "IST" in page.locator("#clockIst").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        assert page.evaluate("document.documentElement.scrollHeight <= document.documentElement.clientHeight")

        # 1b. Matrix footer & Open Dashboard removed; Refresh button sits right next to scan pill
        assert page.locator("#viewMatrix .widget-footer").count() == 0
        assert page.locator("button[onclick*='openDashboard']").count() == 0
        clock_layout = page.evaluate(
            """() => {
              const clkRight = document.querySelector('.clock-right');
              const utc = document.getElementById('clockUtc').getBoundingClientRect();
              const ist = document.getElementById('clockIst').getBoundingClientRect();
              const pill = document.querySelector('.scan-pill').getBoundingClientRect();
              const btn = document.getElementById('btnRefresh');
              const btnRect = btn.getBoundingClientRect();
              const sec = document.querySelector('.clock-section').getBoundingClientRect();
              return {
                inClockRight: Boolean(clkRight && clkRight.contains(btn)),
                noOverlapUtcIst: utc.right <= ist.left + 1,
                noOverlapIstPill: ist.right <= pill.left + 1,
                noOverlapPillRefresh: pill.right <= btnRect.left + 1,
                sameRow: Math.abs((pill.top + pill.height / 2) - (btnRect.top + btnRect.height / 2)) < 4,
                insideClockSection: btnRect.right <= sec.right + 1 && btnRect.left >= sec.left,
              };
            }"""
        )
        assert clock_layout["inClockRight"]
        assert clock_layout["noOverlapUtcIst"]
        assert clock_layout["noOverlapIstPill"]
        assert clock_layout["noOverlapPillRefresh"]
        assert clock_layout["sameRow"]
        assert clock_layout["insideClockSection"]

        page.locator("#btnRefresh").click()
        assert page.evaluate("window.__mockState.calls.some(c => c[0] === 'refresh_now')")

        # 2. Drilldown open and Escape close
        page.locator(".station-box[data-station-id='42182']").click()
        assert page.locator("#viewDrilldown").is_visible()
        assert not page.locator("#viewMatrix").is_visible()
        assert page.locator("#ddStCode").inner_text() == "42182"
        assert page.locator("#ddStName").inner_text() == "Safdarjung"
        page.keyboard.press("Escape")
        assert page.locator("#viewMatrix").is_visible()
        assert not page.locator("#viewDrilldown").is_visible()

        # 3. Settings open, Share moved into Settings, & theme switch across dark / light / glass / minimal
        page.locator("#btnSettings").click()
        assert page.locator("#viewSettings").is_visible()
        assert page.evaluate("document.getElementById('viewSettings').contains(document.getElementById('btnShare'))")
        assert page.locator("#btnShare").is_visible()
        share_layout = page.evaluate(
            """() => {
              const share = document.getElementById('btnShare').getBoundingClientRect();
              const done = document.querySelector('#viewSettings .btn-done').getBoundingClientRect();
              return { noOverlap: share.right <= done.left + 1 };
            }"""
        )
        assert share_layout["noOverlap"]

        for theme in ("light", "glass", "minimal", "dark"):
            page.locator(f".btn-theme-opt[data-theme-opt='{theme}']").click()
            assert page.evaluate("document.body.getAttribute('data-theme')") == theme
        page.keyboard.press("Escape")
        assert page.locator("#viewMatrix").is_visible()
        assert errors == []
    finally:
        context.close()


def test_alerts_and_offline_banner_regression(browser):
    payload = _make_payload(scenario="late")
    context, page, errors = _open_widget_page(browser, payload, viewport=(350, 470))
    try:
        assert page.locator("#alertBanner").is_visible()
        assert "Safdarjung" in page.locator("#alertBannerText").inner_text()

        # Sound toggle preserves alert-on state
        page.locator("#btnSound").click()
        assert "alert-on" in (page.locator("#btnSound").get_attribute("class") or "")

        # Offline suppresses alert banner and shows offline banner + capsule Offline text
        offline_payload = _make_payload(is_offline=True, scenario="late")
        page.evaluate("(d) => renderData(d)", offline_payload)
        assert page.locator("#offlineBanner").is_visible()
        assert not page.locator("#alertBanner").is_visible()
        assert "Offline" in page.locator("#miniStatusText").inner_text()
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize(
    "scenario,expected_cls,expected_text",
    [
        ("all_ok", "mini-ok", "All OK"),
        ("wait", "mini-wait", "2 Wait"),
        ("sanity", "mini-sanity", "1 Typo"),
        ("early", "mini-early", "1 Early"),
        ("late", "mini-late", "1 Late"),
        ("missing", "mini-missing", "1 Miss"),
    ],
)
def test_compact_capsule_modes_and_layout_no_clipping(browser, scenario, expected_cls, expected_text):
    payload = _make_payload(scenario=scenario, is_expectation_window=(scenario == "wait"))
    context, page, errors = _open_widget_page(browser, payload, viewport=(350, 470))
    try:
        # Toggle into compact mode via button (hover/force expand to audit full regular capsule)
        page.locator("#btnCompact").click()
        assert page.evaluate("document.body.classList.contains('compact-mode')")
        assert not page.locator(".widget-header").is_visible()
        assert not page.locator(".clock-section").is_visible()
        assert not page.locator("#viewMatrix").is_visible()
        assert page.locator("#miniStatusBar").is_visible()

        # Resize viewport to regular capsule dimensions and simulate hover expansion
        api = widget.WidgetAPI()
        page.set_viewport_size({"width": api.compact_width, "height": api.compact_height})
        page.locator("#miniStatusBar").hover()
        assert "is-micro" not in (page.locator("#miniStatusBar").get_attribute("class") or "")

        cls = page.locator("#miniStatusBar").get_attribute("class") or ""
        assert expected_cls in cls
        assert expected_text in page.locator("#miniStatusText").inner_text()

        # Layout & overlap audit inside compact viewport
        metrics = page.evaluate(
            """() => {
              const bar = document.getElementById('miniStatusBar').getBoundingClientRect();
              const ring = document.querySelector('.capsule-comp-ring');
              const ringRect = ring.getBoundingClientRect();
              const label = document.getElementById('miniStatusText').getBoundingClientRect();
              const ratio = document.getElementById('capsuleRatio').getBoundingClientRect();
              const ledsWrap = document.getElementById('capsuleLeds').getBoundingClientRect();
              const leds = Array.from(document.querySelectorAll('#capsuleLeds .capsule-led'));
              const cycleEl = document.getElementById('capsuleCycle');
              const cycleVisible = cycleEl ? getComputedStyle(cycleEl).display !== 'none' : false;
              const istEl = document.getElementById('capsuleIst');
              const ist = istEl.getBoundingClientRect();
              const btn = document.querySelector('.btn-capsule-expand').getBoundingClientRect();
              const scanArc = document.querySelector('.capsule-scan-arc');
              const ringStyle = getComputedStyle(ring);
              const arcStyle = getComputedStyle(document.querySelector('.capsule-comp-arc'));
              return {
                overflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth,
                overflowY: document.documentElement.scrollHeight > document.documentElement.clientHeight,
                btnInsideBar: btn.left >= bar.left && btn.right <= bar.right && btn.top >= bar.top && btn.bottom <= bar.bottom,
                ringInsideBar: ringRect.left >= bar.left && ringRect.top >= bar.top && ringRect.bottom <= bar.bottom,
                noOverlapRingLabel: ringRect.right <= label.left + 1,
                noOverlapRatioLeds: ratio.right <= ledsWrap.left + 1,
                noOverlapLedsIst: ledsWrap.right <= ist.left + 1,
                noOverlapIstBtn: ist.right <= btn.left + 1,
                labelWidth: label.width,
                ratioText: document.getElementById('capsuleRatio').innerText.trim(),
                cycleVisible,
                istText: istEl.innerText.trim(),
                ledCount: leds.length,
                ledClasses: leds.map(el => el.className),
                ringAnimName: ringStyle.animationName,
                arcStroke: arcStyle.stroke,
                hasScanArc: Boolean(scanArc && scanArc.getAttribute('stroke-dasharray')),
              };
            }"""
        )
        assert not metrics["overflowX"]
        assert not metrics["overflowY"]
        assert metrics["btnInsideBar"]
        assert metrics["ringInsideBar"]
        assert metrics["noOverlapRingLabel"]
        assert metrics["noOverlapRatioLeds"]
        assert metrics["noOverlapLedsIst"]
        assert metrics["noOverlapIstBtn"]
        assert metrics["labelWidth"] > 20
        assert metrics["ledCount"] == 12
        assert not metrics["cycleVisible"]
        expected_ist_prefix = page.evaluate(
            """() => {
              const now = new Date();
              const ist = new Date(now.getTime() + 5.5 * 3600 * 1000);
              return String(ist.getUTCHours()).padStart(2, '0') + ':' + String(ist.getUTCMinutes()).padStart(2, '0') + ' IST';
            }"""
        )
        assert metrics["istText"] == expected_ist_prefix
        assert metrics["hasScanArc"]

        if scenario == "all_ok":
            assert metrics["ratioText"] == "12/12"
            assert metrics["ringAnimName"] == "none"
            assert all("led-ok" in c for c in metrics["ledClasses"])
        elif scenario == "wait":
            assert metrics["ratioText"] == "10/12"
            assert metrics["ringAnimName"] != "none"
            assert "56, 189, 248" in metrics["arcStroke"]
            assert sum("led-wait" in c for c in metrics["ledClasses"]) == 2
        elif scenario == "late":
            assert metrics["ratioText"] == "11/12"
            assert metrics["ringAnimName"] == "none"
            assert sum("led-late" in c for c in metrics["ledClasses"]) == 1
        elif scenario == "missing":
            assert metrics["ratioText"] == "11/12"
            assert metrics["ringAnimName"] == "none"
            assert sum("led-missing" in c for c in metrics["ledClasses"]) == 1
        else:
            assert metrics["ringAnimName"] == "none"

        # Verify update badge indicator and theme variants don't break compact visibility
        page.evaluate("applyUpdateStateUI({update_available: true, tag_name: 'v9.9.9', is_frozen: false})")
        assert "has-update" in (page.locator("#miniStatusBar").get_attribute("class") or "")
        for theme in ("light", "minimal", "dark"):
            page.evaluate("(t) => applyThemeUI(t, true)", theme)
            assert page.locator("#miniStatusBar").is_visible()
            assert not page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")

        # Expand button returns cleanly to full grid
        page.set_viewport_size({"width": api.width, "height": api.full_height})
        page.locator(".btn-capsule-expand").click()
        assert not page.evaluate("document.body.classList.contains('compact-mode')")
        assert page.locator("#viewMatrix").is_visible()
        assert page.locator(".widget-header").is_visible()
        assert not page.locator("#miniStatusBar").is_visible()
        assert errors == []
    finally:
        context.close()


def test_capsule_led_double_click_opens_station_drilldown(browser):
    payload = _make_payload(scenario="late")
    context, page, errors = _open_widget_page(browser, payload, viewport=(350, 470))
    try:
        page.locator("#btnCompact").click()
        api = widget.WidgetAPI()
        page.set_viewport_size({"width": api.compact_width, "height": api.compact_height})
        led = page.locator("#capsuleLeds .capsule-led[data-station-id='42182']")
        assert "led-late" in (led.get_attribute("class") or "")
        led.dblclick()
        page.set_viewport_size({"width": api.width, "height": api.full_height})
        assert not page.evaluate("document.body.classList.contains('compact-mode')")
        assert page.locator("#viewDrilldown").is_visible()
        assert page.locator("#ddStCode").inner_text() == "42182"
        assert errors == []
    finally:
        context.close()


def test_reset_station_box_colors_preserves_dot_streak_and_realerts_on_new_cycle(browser):
    api = widget.WidgetAPI()
    payload = _make_payload(scenario="late_and_wait", is_expectation_window=True)
    context, page, errors = _open_widget_page(browser, payload, viewport=(api.width, api.full_height))
    try:
        box_late = page.locator(".station-box[data-station-id='42182']")
        box_wait = page.locator(".station-box[data-station-id='42181']")
        assert "box-late" in (box_late.get_attribute("class") or "")
        assert "box-wait" in (box_wait.get_attribute("class") or "")
        assert box_late.locator(".mini-slot.ms-late").count() == 1
        assert page.locator("#btnResetColors").is_visible()

        # Verify Reset button doesn't overlap legend counts in dark and light themes
        for theme in ("dark", "light"):
            page.evaluate("(t) => applyThemeUI(t, true)", theme)
            hdr_check = page.evaluate(
                """() => {
                  const hdr = document.querySelector('.matrix-header').getBoundingClientRect();
                  const btn = document.getElementById('btnResetColors').getBoundingClientRect();
                  const leg = document.getElementById('legendCounts').getBoundingClientRect();
                  return {
                    noOverlap: btn.right <= leg.left + 1,
                    insideHdr: btn.left >= hdr.left && leg.right <= hdr.right + 1,
                    noScrollX: document.documentElement.scrollWidth <= document.documentElement.clientWidth,
                  };
                }"""
            )
            assert hdr_check["noOverlap"]
            assert hdr_check["insideHdr"]
            assert hdr_check["noScrollX"]
        page.evaluate("() => applyThemeUI('dark', true)")

        # Click Reset Colors -> 42182 turns green, dot streak keeps .ms-late, 42181 stays waiting
        page.locator("#btnResetColors").click()
        assert "box-ok" in (box_late.get_attribute("class") or "")
        assert "box-late" not in (box_late.get_attribute("class") or "")
        assert box_late.locator(".mini-slot.ms-late").count() == 1
        assert box_late.locator(".box-count").inner_text().strip() == "3/3"
        assert "box-wait" in (box_wait.get_attribute("class") or "")
        assert not page.locator("#btnResetColors").is_visible()
        assert "11 OK" in page.locator("#legendCounts").inner_text()
        assert "led-ok" in (page.locator("#capsuleLeds .capsule-led[data-station-id='42182']").get_attribute("class") or "")
        assert page.evaluate("window.__mockState.calls.some(c => c[0] === 'set_acknowledged_box_issues')")

        # Simulate a NEW cycle (0900: MISSING) later the same UTC day -> box & capsule must re-alert!
        later_payload = _make_payload(scenario="late_and_wait", is_expectation_window=False)
        later_payload["stations"][0]["slots"].append(
            {
                "hour": "0900",
                "label": "09Z",
                "status": "MISSING",
                "severity": "red",
                "badge_text": "MISSING",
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
        )
        page.evaluate("(d) => renderData(d)", later_payload)
        assert "box-missing" in (box_late.get_attribute("class") or "")
        assert page.locator("#btnResetColors").is_visible()
        assert "led-missing" in (page.locator("#capsuleLeds .capsule-led[data-station-id='42182']").get_attribute("class") or "")
        assert "1 Miss" in page.locator("#miniStatusText").inner_text()

        # Per-station reset inside Drilldown resets 42182 again while preserving dot streak
        box_late.click()
        assert page.locator("#viewDrilldown").is_visible()
        assert page.locator("#btnResetStationColor").is_visible()
        page.locator("#btnResetStationColor").click()
        page.locator("#viewDrilldown .btn-back").click()
        assert "box-ok" in (box_late.get_attribute("class") or "")
        assert box_late.locator(".mini-slot.ms-late").count() == 1
        assert box_late.locator(".mini-slot.ms-missing").count() == 1
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize("scenario,expected_cls,expected_text", [
    ("all_ok", "mini-ok", "All OK"),
    ("wait", "mini-wait", "2 Wait"),
    ("early", "mini-early", "1 Early"),
])
def test_micro_capsule_idle_states_and_themes_no_clipping(browser, scenario, expected_cls, expected_text):
    api = widget.WidgetAPI()
    payload = _make_payload(scenario=scenario, is_compact=True, is_expectation_window=(scenario == "wait"))
    context, page, errors = _open_widget_page(browser, payload, viewport=(api.micro_width, api.micro_height))
    try:
        bar = page.locator("#miniStatusBar")
        cls = bar.get_attribute("class") or ""
        assert "is-micro" in cls
        assert expected_cls in cls
        assert expected_text in page.locator("#miniStatusText").inner_text()

        for theme in ("dark", "light", "minimal"):
            page.evaluate("(t) => applyThemeUI(t, true)", theme)
            micro_metrics = page.evaluate(
                """() => {
                  const barRect = document.getElementById('miniStatusBar').getBoundingClientRect();
                  const ring = document.querySelector('.capsule-comp-ring');
                  const ringRect = ring.getBoundingClientRect();
                  const labelRect = document.getElementById('miniStatusText').getBoundingClientRect();
                  const ratioRect = document.getElementById('capsuleRatio').getBoundingClientRect();
                  const ringStyle = getComputedStyle(ring);
                  const arcStyle = getComputedStyle(document.querySelector('.capsule-comp-arc'));
                  return {
                    overflowX: document.documentElement.scrollWidth > document.documentElement.clientWidth,
                    overflowY: document.documentElement.scrollHeight > document.documentElement.clientHeight,
                    ringInsideBar: ringRect.left >= barRect.left && ringRect.top >= barRect.top && ringRect.bottom <= barRect.bottom,
                    noOverlapRingLabel: ringRect.right <= labelRect.left + 1,
                    noOverlapLabelRatio: labelRect.right <= ratioRect.left + 1,
                    ratioInsideBar: ratioRect.right <= barRect.right + 1,
                    ratioText: document.getElementById('capsuleRatio').innerText.trim(),
                    ringAnimName: ringStyle.animationName,
                    arcStroke: arcStyle.stroke,
                  };
                }"""
            )
            assert not micro_metrics["overflowX"]
            assert not micro_metrics["overflowY"]
            assert micro_metrics["ringInsideBar"]
            assert micro_metrics["noOverlapRingLabel"]
            assert micro_metrics["noOverlapLabelRatio"]
            assert micro_metrics["ratioInsideBar"]
            if scenario == "wait":
                assert micro_metrics["ratioText"] == "10/12"
                assert micro_metrics["ringAnimName"] != "none"
                assert "56, 189, 248" in micro_metrics["arcStroke"]
            else:
                assert micro_metrics["ringAnimName"] == "none"

        assert errors == []
    finally:
        context.close()


def test_dynamic_micro_capsule_hover_alert_expand_and_settings_toggle(browser):
    api = widget.WidgetAPI()
    payload = _make_payload(scenario="all_ok", is_compact=True)
    context, page, errors = _open_widget_page(browser, payload, viewport=(api.micro_width, api.micro_height))
    try:
        bar = page.locator("#miniStatusBar")
        assert "is-micro" in (bar.get_attribute("class") or "")
        assert not page.locator("#capsuleLeds").is_visible()
        assert not page.locator("#capsuleIst").is_visible()
        assert not page.locator(".btn-capsule-expand").is_visible()

        # Hover expands to regular capsule with LEDs, IST clock, and enlarge button
        page.set_viewport_size({"width": api.compact_width, "height": api.compact_height})
        bar.dispatch_event("mouseenter")
        assert "is-micro" not in (bar.get_attribute("class") or "")
        assert page.locator("#capsuleLeds").is_visible()
        assert page.locator("#capsuleIst").is_visible()
        assert page.locator(".btn-capsule-expand").is_visible()
        assert page.evaluate("window.__mockState.calls.some(c => c[0] === 'set_capsule_expanded' && c[1] === true)")

        # Re-entering before 380ms debounce cancels collapse so capsule stays regular without flicker
        bar.dispatch_event("mouseleave")
        page.wait_for_timeout(140)
        bar.dispatch_event("mouseenter")
        page.wait_for_timeout(340)
        assert "is-micro" not in (bar.get_attribute("class") or "")

        # Dragging locks expanded capsule against mouseleave; native drag end shrinks cleanly
        page.evaluate("document.body.classList.add('is-dragging')")
        bar.dispatch_event("mouseleave")
        page.wait_for_timeout(420)
        assert "is-micro" not in (bar.get_attribute("class") or "")
        page.evaluate("document.body.classList.remove('is-dragging'); window.__onNativeDragEnd()")
        page.wait_for_timeout(150)
        assert "is-micro" in (bar.get_attribute("class") or "")
        assert page.evaluate("window.__mockState.calls.some(c => c[0] === 'set_capsule_expanded' && c[1] === false)")

        # Active Late alert forces regular expanded capsule even without hover
        late_payload = _make_payload(scenario="late", is_compact=True)
        page.evaluate("(d) => renderData(d)", late_payload)
        assert "is-micro" not in (bar.get_attribute("class") or "")
        assert page.locator("#capsuleLeds").is_visible()

        # Clicking enlarge button opens full widget, and disabling auto-shrink in Settings keeps capsule regular
        page.set_viewport_size({"width": api.width, "height": api.full_height})
        page.locator(".btn-capsule-expand").click()
        assert not page.evaluate("document.body.classList.contains('compact-mode')")
        page.locator("#btnSettings").click()
        chk = page.locator("#cfgCapsuleAutoShrink")
        assert chk.is_checked()
        chk.uncheck()
        assert page.evaluate("window.__mockState.calls.some(c => c[0] === 'set_capsule_auto_shrink' && c[1] === false)")
        page.keyboard.press("Escape")

        # Return to compact via #btnCompact with All OK + auto-shrink OFF -> stays regular capsule
        page.locator("#btnCompact").click()
        all_ok_auto_off = _make_payload(scenario="all_ok", is_compact=True)
        all_ok_auto_off["ui_settings"]["capsule_auto_shrink"] = False
        page.evaluate("(d) => renderData(d)", all_ok_auto_off)
        assert "is-micro" not in (bar.get_attribute("class") or "")

        # Re-enabling auto-shrink returns idle All OK capsule to micro
        page.locator(".btn-capsule-expand").click()
        page.locator("#btnSettings").click()
        chk.check()
        assert page.evaluate("window.__mockState.calls.some(c => c[0] === 'set_capsule_auto_shrink' && c[1] === true)")
        page.keyboard.press("Escape")
        page.locator("#btnCompact").click()
        page.set_viewport_size({"width": api.micro_width, "height": api.micro_height})
        page.evaluate("(d) => renderData(d)", _make_payload(scenario="all_ok", is_compact=True))
        assert "is-micro" in (bar.get_attribute("class") or "")
        assert errors == []
    finally:
        context.close()
