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

def get_synoptic_window_status(now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Calculates whether current UTC time is inside the 45-minute Active Synoptic Window
    (from HH-1:45 UTC to HH:30 UTC for all 8 synoptic observation hours).
    - Inside Window: 1-minute high-frequency polling.
    - Outside Window: relaxed polling (30 minutes) with countdown to next active window.
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    synoptic_hours = [0, 3, 6, 9, 12, 15, 18, 21]
    candidates = []
    for day_offset in [-1, 0, 1]:
        base_date = (now_utc + timedelta(days=day_offset)).date()
        for h in synoptic_hours:
            obs_dt = datetime(base_date.year, base_date.month, base_date.day, h, 0, tzinfo=timezone.utc)
            w_start = obs_dt - timedelta(minutes=15)
            w_end = obs_dt + timedelta(minutes=30)
            candidates.append((obs_dt, w_start, w_end, f"{h:02d}:00 UTC"))

    # Check if currently inside active window
    for obs_dt, w_start, w_end, cycle_name in candidates:
        if w_start <= now_utc <= w_end:
            mins_left = max(0, int((w_end - now_utc).total_seconds() / 60))
            end_str = w_end.strftime("%H:%M UTC")
            return {
                "is_active": True,
                "cycle": cycle_name,
                "target_poll_seconds": 60,
                "status_text": f"Active Window ({cycle_name})",
                "description": f"Polling every 1m until {end_str} ({mins_left}m remaining)",
                "minutes_remaining": mins_left
            }

    # Outside active window -> find next upcoming window
    future_windows = [c for c in candidates if c[1] > now_utc]
    if future_windows:
        obs_dt, next_start, _, next_cycle = min(future_windows, key=lambda x: x[1])
        secs_until = max(1, int(math.ceil((next_start - now_utc).total_seconds())))
        mins_until = max(0, int((next_start - now_utc).total_seconds() / 60))
        start_str = next_start.strftime("%H:%M UTC")
        return {
            "is_active": False,
            "cycle": next_cycle,
            "target_poll_seconds": min(1800, secs_until),
            "next_window_start_iso": next_start.isoformat(),
            "next_window_start_epoch": int(next_start.timestamp()),
            "status_text": f"Idle Window (Next: {next_cycle})",
            "description": f"Polling relaxed (30m). Next 1m active window in {mins_until}m ({start_str})",
            "minutes_until_next": mins_until
        }

    return {
        "is_active": False,
        "cycle": "00:00 UTC",
        "target_poll_seconds": 1800,
        "status_text": "Normal Polling",
        "description": "Standard polling active (30m)",
        "minutes_until_next": 0
    }


def normalize_synop_text(text: str) -> str:
    """Normalize raw SYNOP string by stripping leading AAXX header, collapsing spaces, and stripping trailing '='."""
    t = re.sub(r'^\s*AAXX\s+\d{5}\s*', '', text)
    t = re.sub(r'\s+', ' ', t).strip().rstrip('=').strip()
    return t


def _synop_weather_core(text: str) -> str:
    """Extracts normalized main/333 weather core ignoring optional national 555 remarks."""
    t = normalize_synop_text(text or "")
    return re.sub(r'\s+555\b.*$', '', t).strip()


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
        current_utc: Optional[datetime] = None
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

            # Check tomorrow/future date typos cleanly across month wrap (whitelist valid 23:15-23:59 UTC early 00Z)
            if obs_day_str and obs_day_str != today_day and h[:2].isdigit():
                obs_dt = _resolve_wmo_datetime(current_utc, int(obs_day_str), int(h[:2]), 0)
                if obs_dt is not None:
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
        seen_earlier_cores: Dict[str, tuple[int, str]] = {}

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
                    target_day_match = expected_day
                    if is_premidnight_00z and obs_day and str(obs_day).isdigit() and str(obs_day).zfill(2) == tomorrow_day:
                        target_day_match = tomorrow_day
                        slot_time = (current_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    if obs_day and str(obs_day).isdigit() and str(obs_day).zfill(2) != target_day_match:
                        continue
                    if r.get("is_nil"):
                        _record_sanity_flag(r, hour, f"{hour[:2]}Z station transmitted NIL / NA (no observation)", "NIL_REPORT")
                        continue
                    if r.get("is_incomplete"):
                        _record_sanity_flag(r, hour, f"{hour[:2]}Z incomplete / corrupted SYNOP body", "INCOMPLETE_REPORT")
                        continue

                    core = _synop_weather_core(r.get("raw_text", ""))
                    blk = r.get("block_index")
                    if core and isinstance(blk, int) and core in seen_earlier_cores and blk < seen_earlier_cores[core][0]:
                        earlier_hr = seen_earlier_cores[core][1]
                        _record_sanity_flag(
                            r,
                            hour,
                            f"Mistyped {hour[:2]}Z header ({r.get('header_timestamp', hour)}) duplicates {earlier_hr[:2]}Z report",
                            "DUPLICATE_EARLIER_OBS",
                        )
                        continue

                    # Flag stale earlier-hour header reused during a later cycle when slot already has valid data
                    if reports and not r.get("is_correction") and core != _synop_weather_core(reports[0].get("raw_text", "")) and later_unsent_due:
                        nb_ts = r.get("stream_neighbor_timestamp", "")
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
                    if core and isinstance(blk, int):
                        prev = seen_earlier_cores.get(core)
                        if prev is None or blk > prev[0]:
                            seen_earlier_cores[core] = (blk, hour)
            trans_count = len(reports)

            if trans_count > 0:
                # -------------------------------------------------------------
                # Tier 2 Inter-Bulletin Deduplication & Reconciliation
                # -------------------------------------------------------------
                earliest_report = reports[0]
                latest_report = reports[-1]

                # Check weather group text equivalence across transmissions
                base_norm = normalize_synop_text(earliest_report.get("raw_text", ""))
                all_identical = all(
                    normalize_synop_text(r.get("raw_text", "")) == base_norm
                    for r in reports
                )

                if trans_count == 1:
                    duplicate_type = "NONE"
                    duplicate_badge = "Single Transmission"
                    duplicate_description = "Single clean observation received."
                    has_discrepancy = False
                    primary_report = earliest_report
                elif all_identical:
                    has_collective = any(r.get("is_collective") for r in reports)
                    has_individual = any(not r.get("is_collective") for r in reports)
                    if has_collective and has_individual:
                        duplicate_type = "ECHO"
                        duplicate_badge = "Collective Echo"
                        duplicate_description = f"{trans_count} transmissions: Verified identical across individual and regional collective bulletins."
                    else:
                        duplicate_type = "ECHO"
                        duplicate_badge = "Relay Echo"
                        duplicate_description = f"{trans_count} identical transmissions relayed over GTS."
                    has_discrepancy = False
                    primary_report = latest_report
                else:
                    # Content differed between transmissions!
                    has_cor = any(r.get("is_correction") for r in reports) or any("COR" in r.get("raw_text", "") for r in reports)
                    if has_cor:
                        duplicate_type = "CORRECTION"
                        duplicate_badge = "Amended (COR)"
                        duplicate_description = f"Station observation corrected in subsequent bulletin (Seq {latest_report.get('seq_num')})."
                    else:
                        duplicate_type = "REVISED"
                        duplicate_badge = "Data Discrepancy"
                        duplicate_description = f"Weather values differ between transmission Seq {earliest_report.get('seq_num', '1')} and Seq {latest_report.get('seq_num', '2')}."
                    has_discrepancy = True
                    primary_report = latest_report  # Display latest corrected data

                # -------------------------------------------------------------
                # SLA Timeliness: Evaluated on EARLIEST received transmission!
                # -------------------------------------------------------------
                ht = earliest_report.get("header_timestamp", "")
                if len(ht) >= 6 and ht[:6].isdigit():
                    t_day = int(ht[:2])
                    t_hour = int(ht[2:4])
                    t_min = int(ht[4:6])
                    receipt_time = _resolve_wmo_datetime(slot_time, t_day, t_hour, t_min) or slot_time
                else:
                    receipt_time = slot_time

                delta_minutes = (receipt_time - slot_time).total_seconds() / 60.0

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
                for idx, r in enumerate(reports):
                    enriched_r = dict(r)
                    enriched_r["is_primary"] = (r == primary_report)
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

        return {
            "station_id": station_config["id"],
            "station_name": station_config["name"],
            "state": station_config.get("state", ""),
            "region": station_config.get("region", ""),
            "required_hours": station_config.get("required_hours", SYNOPTIC_HOURS),
            "slots": slot_evaluations,
            "counts": counts,
            "sanity_flags": sanity_flags,
            "sanity_flag_count": len(sanity_flags),
            "overall_status": overall_status,
            "overall_severity": overall_severity,
            "status_desc": status_desc
        }
