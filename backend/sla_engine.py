import calendar
import math
import re
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

SYNOPTIC_HOURS = ["0000", "0300", "0600", "0900", "1200", "1500", "1800", "2100"]

# Hour to standard labels
HOUR_LABELS = {
    "0000": {"utc": "00:00 UTC", "ist": "05:30 IST", "display": "00:00 UTC / 05:30 IST"},
    "0300": {"utc": "03:00 UTC", "ist": "08:30 IST", "display": "03:00 UTC / 08:30 IST"},
    "0600": {"utc": "06:00 UTC", "ist": "11:30 IST", "display": "06:00 UTC / 11:30 IST"},
    "0900": {"utc": "09:00 UTC", "ist": "14:30 IST", "display": "09:00 UTC / 14:30 IST"},
    "1200": {"utc": "12:00 UTC", "ist": "17:30 IST", "display": "12:00 UTC / 17:30 IST"},
    "1500": {"utc": "15:00 UTC", "ist": "20:30 IST", "display": "15:00 UTC / 20:30 IST"},
    "1800": {"utc": "18:00 UTC", "ist": "23:30 IST", "display": "18:00 UTC / 23:30 IST"},
    "2100": {"utc": "21:00 UTC", "ist": "02:30 IST (+1d)", "display": "21:00 UTC / 02:30 IST (+1d)"},
}

def _format_interval_label(secs: int) -> str:
    return f"{secs // 60}m" if secs >= 60 and secs % 60 == 0 else f"{secs}s"


def get_synoptic_window_status(
    now_utc: Optional[datetime] = None,
    *,
    window_before_mins: int = 15,
    window_after_mins: int = 30,
    active_interval_secs: int = 60,
    idle_interval_secs: int = 1800,
    fixed_interval_secs: int = 60,
    mode: str = "dynamic",
    early_exit_on_complete: bool = False,
    evaluated_stations: Optional[List[Dict[str, Any]]] = None,
    short_cycle_labels: bool = False,
) -> Dict[str, Any]:
    """
    Calculates synoptic expectation window status and polling intervals across all 8 synoptic hours.
    Supports both standard backend/dashboard defaults and customizable widget polling settings
    (before/after margins, active/idle/fixed intervals, and early-exit on cycle completion).
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    before_m = int(window_before_mins)
    after_m = int(window_after_mins)
    active_secs = max(15, int(active_interval_secs))
    idle_secs = max(60, int(idle_interval_secs))
    fixed_secs = max(15, int(fixed_interval_secs))

    synoptic_hours = [0, 3, 6, 9, 12, 15, 18, 21]
    candidates = []
    for day_offset in (-1, 0, 1):
        base_date = (now_utc + timedelta(days=day_offset)).date()
        for h in synoptic_hours:
            obs_dt = datetime(base_date.year, base_date.month, base_date.day, h, 0, tzinfo=timezone.utc)
            w_start = obs_dt - timedelta(minutes=before_m)
            w_end = obs_dt + timedelta(minutes=after_m)
            cycle_label = f"{h:02d}Z" if short_cycle_labels else f"{h:02d}:00 UTC"
            candidates.append((obs_dt, w_start, w_end, f"{h:02d}00", cycle_label))

    in_expectation = False
    active_obs_dt: Optional[datetime] = None
    active_end_dt: Optional[datetime] = None
    active_cycle_str = ""
    active_hour_key = ""
    mins_left = 0

    for obs_dt, w_start, w_end, h_key, cycle_label in candidates:
        if w_start <= now_utc <= w_end:
            in_expectation = True
            active_obs_dt = obs_dt
            active_end_dt = w_end
            active_cycle_str = cycle_label
            active_hour_key = h_key
            mins_left = max(0, int((w_end - now_utc).total_seconds() / 60))
            break

    # Next upcoming expectation window (caps idle sleep so polling wakes on time)
    future_windows = [c for c in candidates if c[1] > now_utc]
    if future_windows:
        _, next_start, _, _, next_cycle = min(future_windows, key=lambda x: x[1])
        secs_until = max(1, int(math.ceil((next_start - now_utc).total_seconds())))
        mins_until = max(0, int((next_start - now_utc).total_seconds() / 60))
        capped_idle_secs = min(idle_secs, secs_until)
        next_start_iso = next_start.isoformat()
        next_start_epoch = int(next_start.timestamp())
        start_str = next_start.strftime("%H:%M UTC")
    else:
        next_cycle = "00Z" if short_cycle_labels else "00:00 UTC"
        mins_until = 0
        capped_idle_secs = idle_secs
        next_start_iso = ""
        next_start_epoch = 0
        start_str = "00:00 UTC"

    # Check if all stations requiring the active hour have already reported for this cycle date
    all_complete = False
    if in_expectation and evaluated_stations and active_obs_dt is not None and active_obs_dt.date() == now_utc.date():
        required_for_cycle = []
        for st in evaluated_stations:
            slots = st.get("slots")
            if isinstance(slots, list):
                slot = next((sl for sl in slots if sl.get("hour") == active_hour_key), None)
            elif isinstance(slots, dict):
                slot = slots.get(active_hour_key)
            else:
                slot = None
            if slot and slot.get("status") != "NOT_SCHEDULED":
                required_for_cycle.append(bool(slot.get("received", False)))
        if required_for_cycle and all(required_for_cycle):
            all_complete = True

    active_lbl = _format_interval_label(active_secs)
    idle_lbl = _format_interval_label(idle_secs)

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
            "description": f"Fixed polling active every {_format_interval_label(fixed_secs)}",
        }

    if in_expectation:
        end_str = active_end_dt.strftime("%H:%M UTC") if active_end_dt else ""
        if early_exit_on_complete and all_complete:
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
                "description": f"All stations reported for {active_cycle_str}. Polling relaxed ({idle_lbl}).",
                "minutes_remaining": mins_left,
            }
        status_txt = f"Expecting {active_cycle_str} ({mins_left}m left)" if short_cycle_labels else f"Active Window ({active_cycle_str})"
        return {
            "mode": "dynamic",
            "is_active": True,
            "is_expectation_window": True,
            "all_complete": False,
            "cycle": active_cycle_str,
            "target_poll_seconds": active_secs,
            "next_window_start_iso": next_start_iso,
            "next_window_start_epoch": next_start_epoch,
            "status_text": status_txt,
            "description": f"Polling every {active_lbl} until {end_str} ({mins_left}m remaining)",
            "minutes_remaining": mins_left,
        }

    idle_status = f"Idle · Next {next_cycle}" if short_cycle_labels else f"Idle Window (Next: {next_cycle})"
    return {
        "mode": "dynamic",
        "is_active": False,
        "is_expectation_window": False,
        "all_complete": False,
        "cycle": next_cycle,
        "target_poll_seconds": capped_idle_secs,
        "next_window_start_iso": next_start_iso,
        "next_window_start_epoch": next_start_epoch,
        "status_text": idle_status,
        "description": f"Polling relaxed ({idle_lbl}). Next {active_lbl} active window in {mins_until}m ({start_str})",
        "minutes_until_next": mins_until,
    }


def normalize_synop_text(text: str) -> str:
    """Normalize raw SYNOP string by stripping leading AAXX header, collapsing spaces, and stripping trailing '='."""
    t = re.sub(r'^\s*AAXX\s+\d{4}[\d/]\s*', '', text, flags=re.IGNORECASE)
    t = re.sub(r'\s+', ' ', t).strip().rstrip('=').strip()
    return t


def _synop_weather_core(text: str) -> str:
    """Extracts normalized main/333 weather core ignoring optional national 555 remarks."""
    t = normalize_synop_text(text or "")
    return re.sub(r'\s+555\b.*$', '', t).strip()


def resolve_slot_datetime(now_utc: datetime, hour_str: str) -> datetime:
    """Resolves the closest synoptic slot datetime (YYYY-MM-DD HH:00 UTC) to now_utc."""
    hour_int = int(hour_str[:2])
    candidates = []
    for offset in (-1, 0, 1):
        d = (now_utc + timedelta(days=offset)).date()
        candidates.append(datetime(d.year, d.month, d.day, hour_int, 0, tzinfo=timezone.utc))
    return min(candidates, key=lambda dt: abs((now_utc - dt).total_seconds()))


def _resolve_wmo_datetime(ref_utc: datetime, target_day: int, target_hour: int, target_min: int = 0) -> Optional[datetime]:
    """Safely resolves WMO day-of-month (YY) across month/year boundaries to the closest date to ref_utc."""
    best_dt: Optional[datetime] = None
    best_diff = float("inf")
    for month_offset in (-1, 0, 1):
        year = ref_utc.year
        month = ref_utc.month + month_offset
        if month < 1:
            month += 12
            year -= 1
        elif month > 12:
            month -= 12
            year += 1
        max_d = calendar.monthrange(year, month)[1]
        if 1 <= target_day <= max_d and 0 <= target_hour <= 23 and 0 <= target_min <= 59:
            cand = datetime(year, month, target_day, target_hour, target_min, tzinfo=timezone.utc)
            diff = abs((cand - ref_utc).total_seconds())
            if diff < best_diff:
                best_diff = diff
                best_dt = cand
    return best_dt


class SLAEngine:
    """
    Evaluates timeliness and SLA status for each synoptic hour per station.
    Features 2-Tier Inter-Bulletin Reconciliation:
      - Uses EARLIEST transmission for Timeliness SLA score (giving observer on-time credit).
      - Uses LATEST / AMENDED transmission for primary weather data display.
      - Flags Relay Echoes, Collective Confirmations, and Corrected (COR) revisions.
    """

    @classmethod
    def evaluate_station_timeliness(
        cls,
        station_config: Dict[str, Any],
        received_synops: List[Dict[str, Any]],
        current_utc: Optional[datetime] = None,
        observed_arrivals: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if current_utc is None:
            current_utc = datetime.now(timezone.utc)

        required_hours = set(station_config.get("required_hours", SYNOPTIC_HOURS))

        # Track valid vs mis-headered future reports
        today_day = f"{current_utc.day:02d}"
        seen_sanity_keys = set()
        sanity_flags: List[Dict[str, Any]] = []

        def _record_sanity_flag(rep: Dict[str, Any], hour_key: str, reason: str, flag_type: str) -> None:
            dedup_key = (
                rep.get("bulletin_id", ""),
                rep.get("seq_num", ""),
                rep.get("header_timestamp", ""),
                hour_key,
                rep.get("block_index"),
            )
            if dedup_key in seen_sanity_keys:
                return
            seen_sanity_keys.add(dedup_key)
            ctx_ts = rep.get("stream_context_timestamp", "")
            ctx_lbl = f"{ctx_ts[2:4]}:{ctx_ts[4:6]} UTC" if len(ctx_ts) == 6 and ctx_ts.isdigit() else ""
            sanity_flags.append({
                "type": flag_type,
                "hour": hour_key,
                "label": f"{hour_key[:2]}Z",
                "header_timestamp": rep.get("header_timestamp", ""),
                "stream_context": ctx_lbl,
                "bulletin_id": rep.get("bulletin_id", ""),
                "seq_num": rep.get("seq_num", ""),
                "originating_center": rep.get("originating_center", ""),
                "raw_text": rep.get("raw_text", ""),
                "message": reason,
            })

        # Group received synops by observation_hour, filtering & flagging date/header typos first
        synops_by_hour: Dict[str, List[Dict[str, Any]]] = {}
        tomorrow_utc = current_utc + timedelta(days=1)
        tomorrow_day = f"{tomorrow_utc.day:02d}"
        valid_std_hours = set(SYNOPTIC_HOURS)

        for s in received_synops:
            h = s.get("observation_hour", "0000")
            obs_day_raw = s.get("observation_day")
            obs_day_str = str(obs_day_raw).zfill(2) if (obs_day_raw and str(obs_day_raw).isdigit()) else ""

            if s.get("header_body_mismatch"):
                _record_sanity_flag(
                    s,
                    h,
                    f"WMO header ({s.get('header_timestamp', '')}) mismatches AAXX {obs_day_str}{h[:2]} observation",
                    "HEADER_BODY_MISMATCH",
                )
                continue

            # Wall-clock fallback check for standalone >=90m unflagged header/body mismatch
            ht_chk = s.get("header_timestamp", "")
            if len(ht_chk) == 6 and ht_chk.isdigit() and h[:2].isdigit():
                hdr_dt_chk = _resolve_wmo_datetime(current_utc, int(ht_chk[:2]), int(ht_chk[2:4]), int(ht_chk[4:6]))
                obs_dt_chk = _resolve_wmo_datetime(current_utc, int(obs_day_str), int(h[:2]), 0) if obs_day_str else None
                if hdr_dt_chk is not None and obs_dt_chk is not None:
                    wmo_diff_m = (hdr_dt_chk - obs_dt_chk).total_seconds() / 60.0
                    ahead_wall_m = (hdr_dt_chk - current_utc).total_seconds() / 60.0
                    if wmo_diff_m >= 90 and ahead_wall_m >= 45:
                        _record_sanity_flag(
                            s,
                            h,
                            f"WMO header ({ht_chk}) mismatches AAXX {obs_day_str}{h[:2]} observation",
                            "HEADER_BODY_MISMATCH",
                        )
                        continue

            if s.get("is_future_typo"):
                if not obs_day_str or obs_day_str in (today_day, tomorrow_day):
                    ctx_ts = s.get("stream_context_timestamp", "")
                    ctx_txt = f" during ~{ctx_ts[2:4]}:{ctx_ts[4:6]} UTC stream" if len(ctx_ts) == 6 and ctx_ts.isdigit() else ""
                    _record_sanity_flag(
                        s,
                        h,
                        f"Mistyped {h[:2]}Z header ({s.get('header_timestamp', h)}) transmitted{ctx_txt}",
                        "MISHEADERED_FUTURE_TIME",
                    )
                continue

            if s.get("is_stale_date_typo"):
                ctx_ts = s.get("stream_context_timestamp", "")
                ctx_txt = f" inside {ctx_ts[:2]}/{ctx_ts[2:4]}:{ctx_ts[4:6]} UTC stream" if len(ctx_ts) == 6 and ctx_ts.isdigit() else ""
                _record_sanity_flag(
                    s,
                    h,
                    f"Stale wrong date ({obs_day_str} {h[:2]}Z) transmitted{ctx_txt}",
                    "STALE_WRONG_DATE",
                )
                continue

            # Flag impossible day/hour headers instead of silently dropping; check tomorrow/future typos cleanly across month wrap
            if obs_day_str and h[:2].isdigit():
                obs_dt = _resolve_wmo_datetime(current_utc, int(obs_day_str), int(h[:2]), 0)
                if obs_dt is None:
                    _record_sanity_flag(
                        s,
                        h,
                        f"Invalid date header (AAXX {obs_day_str}{h[:2]}) received on {current_utc.strftime('%d %b UTC')}",
                        "INVALID_DATE_HEADER",
                    )
                    continue
                if obs_day_str != today_day:
                    ahead_mins = (obs_dt - current_utc).total_seconds() / 60.0
                    is_valid_premidnight_00z = (h == "0000" and obs_day_str == tomorrow_day and current_utc.hour == 23 and current_utc.minute >= 15)
                    if ahead_mins > 45 and not is_valid_premidnight_00z:
                        _record_sanity_flag(
                            s,
                            h,
                            f"Wrong future date ({obs_day_str} {h[:2]}Z) received on {current_utc.strftime('%d %b UTC')}",
                            "WRONG_FUTURE_DATE",
                        )
                        continue

            if h not in valid_std_hours and (not obs_day_str or obs_day_str == today_day):
                if not s.get("is_nil") and not s.get("is_incomplete"):
                    _record_sanity_flag(
                        s,
                        h,
                        f"Non-standard SYNOP hour ({obs_day_str or today_day}{h[:2]}) outside 3-hourly schedule",
                        "NON_STANDARD_HOUR",
                    )
                continue

            if h not in synops_by_hour:
                synops_by_hour[h] = []
            synops_by_hour[h].append(s)

        # Track core weather groups from earlier valid slots today to catch mis-headered copies
        seen_earlier_cores: Dict[str, tuple[int, str, Optional[datetime], Optional[datetime]]] = {}
        next_day_00z_reports: List[Dict[str, Any]] = []

        slot_evaluations: Dict[str, Any] = {}
        counts = {
            "on_time": 0,
            "early": 0,
            "pending": 0,
            "late": 0,
            "missing": 0,
            "awaiting": 0,
            "not_scheduled": 0,
            "sanity_flags": 0,
        }

        for hour in SYNOPTIC_HOURS:
            label_info = HOUR_LABELS.get(hour, {"utc": hour, "ist": "", "display": hour})
            is_required = hour in required_hours

            if not is_required:
                slot_evaluations[hour] = {
                    "hour": hour,
                    "label": label_info["display"],
                    "utc_label": label_info["utc"],
                    "ist_label": label_info["ist"],
                    "status": "NOT_SCHEDULED",
                    "severity": "muted",
                    "badge_text": "Not Scheduled",
                    "received": False,
                    "transmission_count": 0,
                    "duplicate_count": 0,
                    "duplicate_type": "NONE",
                    "duplicate_badge": "",
                    "duplicate_description": "",
                    "has_discrepancy": False,
                    "reports": []
                }
                counts["not_scheduled"] += 1
                continue

            # Slot time on current day
            hour_int = int(hour[:2])
            slot_time = current_utc.replace(hour=hour_int, minute=0, second=0, microsecond=0)
            expected_day = f"{slot_time.day:02d}"
            earliest_valid_dt = slot_time - timedelta(minutes=45)

            all_hour_reports = synops_by_hour.get(hour, [])
            is_premidnight_00z = (hour == "0000" and current_utc.hour == 23 and current_utc.minute >= 15)
            if current_utc < earliest_valid_dt and not is_premidnight_00z:
                # Impossible for a legitimate SYNOP of this future hour to exist >45m ahead
                for r in all_hour_reports:
                    obs_day = r.get("observation_day")
                    if not obs_day or not str(obs_day).isdigit() or str(obs_day).zfill(2) == expected_day:
                        _record_sanity_flag(
                            r,
                            hour,
                            f"Future {hour[:2]}Z header ({r.get('header_timestamp', hour)}) received at {current_utc.strftime('%H:%M UTC')}",
                            "FUTURE_TIMESTAMP",
                        )
                reports = []
            else:
                reports = []
                # Pre-check whether any subsequent required hour today is still missing a report
                later_unsent_due = False
                for lh in SYNOPTIC_HOURS:
                    if lh > hour and lh in required_hours:
                        l_dt = current_utc.replace(hour=int(lh[:2]), minute=0, second=0, microsecond=0)
                        if current_utc >= l_dt - timedelta(minutes=15) and not synops_by_hour.get(lh):
                            later_unsent_due = True
                            break

                for r in all_hour_reports:
                    obs_day = r.get("observation_day")
                    obs_day_norm = str(obs_day).zfill(2) if (obs_day and str(obs_day).isdigit()) else ""

                    # Keep Day D's 0000 slot strictly matched to expected_day (D);
                    # route pre-midnight D+1 00Z arrivals to next_day_00z without mutating slot_time.
                    if is_premidnight_00z and obs_day_norm == tomorrow_day:
                        if not r.get("is_nil") and not r.get("is_incomplete"):
                            next_day_00z_reports.append(r)
                        continue

                    if obs_day_norm and obs_day_norm != expected_day:
                        continue
                    if r.get("is_nil"):
                        _record_sanity_flag(r, hour, f"{hour[:2]}Z station transmitted NIL / NA (no observation)", "NIL_REPORT")
                        continue
                    if r.get("is_incomplete"):
                        _record_sanity_flag(r, hour, f"{hour[:2]}Z incomplete / corrupted SYNOP body", "INCOMPLETE_REPORT")
                        continue

                    def _parse_ts_for_dup(ts_str: str, ref_dt: datetime) -> Optional[datetime]:
                        if len(ts_str) == 6 and ts_str.isdigit():
                            return _resolve_wmo_datetime(ref_dt, int(ts_str[:2]), int(ts_str[2:4]), int(ts_str[4:6]))
                        return None

                    cur_hdr_dt = _parse_ts_for_dup(r.get("header_timestamp", ""), slot_time)
                    cur_nb_dt = _parse_ts_for_dup(r.get("stream_neighbor_timestamp", ""), slot_time) or cur_hdr_dt

                    core = _synop_weather_core(r.get("raw_text", ""))
                    if core and len(core.split()) >= 4 and core in seen_earlier_cores and seen_earlier_cores[core][1] != hour:
                        _, earlier_hr, prev_hdr_dt, prev_nb_dt = seen_earlier_cores[core]
                        close_by_hdr = (
                            cur_hdr_dt is not None
                            and prev_hdr_dt is not None
                            and abs((cur_hdr_dt - prev_hdr_dt).total_seconds()) / 60.0 <= 45.0
                        )
                        close_by_stream = (
                            cur_nb_dt is not None
                            and prev_nb_dt is not None
                            and abs((cur_nb_dt - prev_nb_dt).total_seconds()) / 60.0 <= 45.0
                        )
                        if close_by_hdr or close_by_stream:
                            _record_sanity_flag(
                                r,
                                hour,
                                f"Mistyped {hour[:2]}Z header ({r.get('header_timestamp', hour)}) duplicates {earlier_hr[:2]}Z report",
                                "DUPLICATE_EARLIER_OBS",
                            )
                            continue

                    # Flag stale earlier-hour header reused during a later cycle (even if reports is currently empty)
                    is_explicit_rtd = bool(r.get("bbb", "") and r.get("bbb", "").upper().startswith("RT"))
                    same_as_existing = bool(reports and core == _synop_weather_core(reports[0].get("raw_text", "")))
                    if not same_as_existing and not r.get("is_correction") and not is_explicit_rtd and later_unsent_due:
                        nb_ts = r.get("stream_later_before_timestamp", "")
                        if len(nb_ts) == 6 and nb_ts.isdigit():
                            nb_dt = _resolve_wmo_datetime(slot_time, int(nb_ts[:2]), int(nb_ts[2:4]), int(nb_ts[4:6]))
                            if nb_dt and (nb_dt - slot_time).total_seconds() / 60.0 >= 90:
                                _record_sanity_flag(
                                    r,
                                    hour,
                                    f"New data sent under stale {hour[:2]}Z header during ~{nb_ts[2:4]}:{nb_ts[4:6]} UTC stream",
                                    "STALE_HOUR_HEADER",
                                )
                                continue

                    reports.append(r)
                    if core and len(core.split()) >= 4:
                        seen_earlier_cores.setdefault(
                            core,
                            (r.get("block_index") or 0, hour, cur_hdr_dt, cur_nb_dt),
                        )
            trans_count = len(reports)

            if trans_count > 0:
                # -------------------------------------------------------------
                # Tier 2 Inter-Bulletin Deduplication & Reconciliation
                # Sort by resolved WMO receipt_time (tie-breaking on block_index),
                # and prioritize COR/AMD/CCx revisions for primary weather display.
                # -------------------------------------------------------------
                def _report_receipt_dt(rep: Dict[str, Any]) -> datetime:
                    ht_val = rep.get("header_timestamp", "")
                    if len(ht_val) >= 6 and ht_val[:6].isdigit():
                        resolved = _resolve_wmo_datetime(
                            slot_time, int(ht_val[:2]), int(ht_val[2:4]), int(ht_val[4:6])
                        )
                        if resolved is not None:
                            return resolved
                    return slot_time

                def _report_sort_key(rep: Dict[str, Any]) -> tuple[datetime, int]:
                    blk_val = rep.get("block_index")
                    return (_report_receipt_dt(rep), blk_val if isinstance(blk_val, int) else 0)

                ordered_reports = sorted(reports, key=_report_sort_key)
                earliest_report = ordered_reports[0]
                latest_report = ordered_reports[-1]

                # Check weather group text equivalence across transmissions
                base_norm = normalize_synop_text(earliest_report.get("raw_text", ""))
                all_identical = all(
                    normalize_synop_text(r.get("raw_text", "")) == base_norm
                    for r in ordered_reports
                )

                cor_reports = [r for r in ordered_reports if r.get("is_correction")]
                if trans_count == 1:
                    duplicate_type = "NONE"
                    duplicate_badge = "Single Transmission"
                    duplicate_description = "Single clean observation received."
                    has_discrepancy = False
                    primary_report = earliest_report
                elif all_identical:
                    has_collective = any(r.get("is_collective") for r in ordered_reports)
                    has_individual = any(not r.get("is_collective") for r in ordered_reports)
                    if has_collective and has_individual:
                        duplicate_type = "ECHO"
                        duplicate_badge = "Collective Echo"
                        duplicate_description = f"{trans_count} transmissions: Verified identical across individual and regional collective bulletins."
                    else:
                        duplicate_type = "ECHO"
                        duplicate_badge = "Relay Echo"
                        duplicate_description = f"{trans_count} identical transmissions relayed over GTS."
                    has_discrepancy = False
                    primary_report = cor_reports[-1] if cor_reports else latest_report
                else:
                    # Content differed between transmissions!
                    if cor_reports or any("COR" in r.get("raw_text", "") for r in ordered_reports):
                        primary_report = cor_reports[-1] if cor_reports else latest_report
                        duplicate_type = "CORRECTION"
                        duplicate_badge = "Amended (COR)"
                        duplicate_description = f"Station observation corrected in subsequent bulletin (Seq {primary_report.get('seq_num')})."
                    else:
                        primary_report = latest_report  # Display latest data
                        duplicate_type = "REVISED"
                        duplicate_badge = "Data Discrepancy"
                        duplicate_description = f"Weather values differ between transmission Seq {earliest_report.get('seq_num', '1')} and Seq {latest_report.get('seq_num', '2')}."
                    has_discrepancy = True

                # -------------------------------------------------------------
                # SLA Timeliness: Evaluated on EARLIEST received transmission!
                # If a verified live poller transition proved it arrived >15m
                # after the synoptic hour, use that live arrival delta so
                # nominal WMO headers (e.g. 080300 sent at 03:25) score Late.
                # -------------------------------------------------------------
                receipt_time = _report_receipt_dt(earliest_report)
                delta_minutes = (receipt_time - slot_time).total_seconds() / 60.0

                obs_entry = (observed_arrivals or {}).get(hour)
                if isinstance(obs_entry, dict) and obs_entry.get("verified_live") is True:
                    obs_delta = obs_entry.get("delta_minutes")
                    if obs_delta is None and isinstance(obs_entry.get("first_seen_utc"), str):
                        try:
                            obs_dt = datetime.fromisoformat(obs_entry["first_seen_utc"])
                            if obs_dt.tzinfo is None:
                                obs_dt = obs_dt.replace(tzinfo=timezone.utc)
                            obs_delta = (obs_dt - slot_time).total_seconds() / 60.0
                        except ValueError:
                            obs_delta = None
                    if isinstance(obs_delta, (int, float)) and obs_delta > 15.0 and delta_minutes <= 15.0:
                        delta_minutes = float(obs_delta)

                if delta_minutes < 0:
                    status = "EARLY"
                    severity = "yellow"
                    badge_text = "Early (Still OK)"
                    counts["early"] += 1
                elif 0 <= delta_minutes <= 15:
                    status = "ON_TIME"
                    severity = "green"
                    badge_text = "On Time"
                    counts["on_time"] += 1
                elif 15 < delta_minutes <= 30:
                    status = "LATE"
                    severity = "red"
                    badge_text = "Late (Extreme Red)"
                    counts["late"] += 1
                else:
                    status = "VERY_LATE"
                    severity = "red"
                    badge_text = f"Very Late (+{int(delta_minutes)}m)"
                    counts["late"] += 1

                # Enrich reports with index labels for UI inspection
                enriched_reports = []
                for idx, r in enumerate(ordered_reports):
                    enriched_r = dict(r)
                    enriched_r["is_primary"] = (r is primary_report)
                    enriched_r["transmission_index"] = idx + 1
                    enriched_reports.append(enriched_r)

                slot_evaluations[hour] = {
                    "hour": hour,
                    "label": label_info["display"],
                    "utc_label": label_info["utc"],
                    "ist_label": label_info["ist"],
                    "status": status,
                    "severity": severity,
                    "badge_text": badge_text,
                    "received": True,
                    "transmission_count": trans_count,
                    "delta_minutes": round(delta_minutes, 1),
                    "primary_report": primary_report,
                    "earliest_report": earliest_report,
                    "latest_report": latest_report,
                    "duplicate_count": max(0, trans_count - 1),
                    "duplicate_type": duplicate_type,
                    "duplicate_badge": duplicate_badge,
                    "duplicate_description": duplicate_description,
                    "has_discrepancy": has_discrepancy,
                    "reports": enriched_reports
                }
            else:
                # No report received for this required slot
                cutoff_time = slot_time + timedelta(minutes=30)
                if current_utc > cutoff_time:
                    status = "MISSING"
                    severity = "red"
                    badge_text = "Missing / Very Late"
                    counts["missing"] += 1
                elif current_utc >= slot_time:
                    elapsed_mins = (current_utc - slot_time).total_seconds() / 60.0
                    mins_past = int(elapsed_mins)
                    if elapsed_mins <= 15.0:
                        status = "PENDING_GRACE"
                        severity = "sky"
                        badge_text = f"Pending ({mins_past}m into window)"
                        counts["pending"] += 1
                    else:
                        status = "LATE_OVERDUE"
                        severity = "red"
                        badge_text = f"Overdue (+{mins_past}m)"
                        counts["late"] += 1
                else:
                    status = "AWAITING"
                    severity = "neutral"
                    badge_text = "Awaiting"
                    counts["awaiting"] += 1

                slot_evaluations[hour] = {
                    "hour": hour,
                    "label": label_info["display"],
                    "utc_label": label_info["utc"],
                    "ist_label": label_info["ist"],
                    "status": status,
                    "severity": severity,
                    "badge_text": badge_text,
                    "received": False,
                    "transmission_count": 0,
                    "delta_minutes": None,
                    "duplicate_count": 0,
                    "duplicate_type": "NONE",
                    "duplicate_badge": "",
                    "duplicate_description": "",
                    "has_discrepancy": False,
                    "reports": []
                }

        # Overall station status:
        # If any required past slot is missing or late -> RED ALERT
        # Else if early -> YELLOW
        # Else -> GREEN
        if counts["missing"] > 0 or counts["late"] > 0:
            overall_severity = "red"
            overall_status = "EXTREME_RED_ALERT"
            status_desc = f"{counts['missing']} Missing, {counts['late']} Late"
        elif counts["pending"] > 0:
            overall_severity = "sky"
            overall_status = "PENDING_GRACE"
            status_desc = f"{counts['pending']} Pending"
        elif counts["early"] > 0 and counts["on_time"] == 0:
            overall_severity = "yellow"
            overall_status = "YELLOW_ALERT"
            status_desc = f"{counts['early']} Early"
        else:
            overall_severity = "green"
            overall_status = "ALL_NORMAL"
            status_desc = f"{counts['on_time']} On Time"

        counts["sanity_flags"] = len(sanity_flags)

        if counts["missing"] > 0:
            ui_priority = "missing"
        elif counts["late"] > 0:
            ui_priority = "late"
        elif counts["pending"] > 0:
            ui_priority = "pending"
        elif len(sanity_flags) > 0:
            ui_priority = "sanity"
        elif counts["early"] > 0 and counts["on_time"] == 0:
            ui_priority = "early"
        else:
            ui_priority = "ok"

        next_day_00z_meta: Optional[Dict[str, Any]] = None
        if next_day_00z_reports:
            nd_slot_time = (current_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

            def _nd_sort_key(rep: Dict[str, Any]) -> tuple[datetime, int]:
                ht_val = rep.get("header_timestamp", "")
                dt_val = nd_slot_time
                if len(ht_val) >= 6 and ht_val[:6].isdigit():
                    resolved = _resolve_wmo_datetime(
                        nd_slot_time, int(ht_val[:2]), int(ht_val[2:4]), int(ht_val[4:6])
                    )
                    if resolved is not None:
                        dt_val = resolved
                blk_val = rep.get("block_index")
                return (dt_val, blk_val if isinstance(blk_val, int) else 0)

            nd_ordered = sorted(next_day_00z_reports, key=_nd_sort_key)
            nd_earliest = nd_ordered[0]
            nd_cor = [r for r in nd_ordered if r.get("is_correction")]
            nd_primary = nd_cor[-1] if nd_cor else nd_ordered[-1]
            nd_receipt = _nd_sort_key(nd_earliest)[0]
            nd_delta = round((nd_receipt - nd_slot_time).total_seconds() / 60.0, 1)
            next_day_00z_meta = {
                "hour": "0000",
                "date_utc": nd_slot_time.strftime("%Y-%m-%d"),
                "observation_day": tomorrow_day,
                "received": True,
                "delta_minutes": nd_delta,
                "earliest_report": nd_earliest,
                "primary_report": nd_primary,
                "reports": nd_ordered,
            }

        return {
            "station_id": station_config["id"],
            "station_name": station_config["name"],
            "state": station_config.get("state", ""),
            "region": station_config.get("region", ""),
            "required_hours": station_config.get("required_hours", SYNOPTIC_HOURS),
            "slots": slot_evaluations,
            "next_day_00z": next_day_00z_meta,
            "counts": counts,
            "sanity_flags": sanity_flags,
            "sanity_flag_count": len(sanity_flags),
            "overall_status": overall_status,
            "overall_severity": overall_severity,
            "ui_priority": ui_priority,
            "status_desc": status_desc
        }
