from collections import Counter
from datetime import datetime, timedelta
import calendar
import re
from typing import Dict, List, Any, Optional, Tuple


class GTSParser:
    """
    Parser for WMO GTS bulletins from AMSS Delhi (sendata.txt).
    Splits bulletins using standard WMO 'NNNN' terminators (and ZCZC headers),
    classifies message types, isolates AAXX blocks, enforces single-report per
    station per NNNN bulletin block, and records non-SYNOP activity.
    """

    NON_AAXX_CUTOFF = re.compile(
        r'\b(SX[A-Z]{2}\d{2}|TTAA|TTBB|TTCC|TTDD|PPAA|PPBB|PPCC|PPDD|SA[A-Z]{2}\d{2}|SP[A-Z]{2}\d{2}|US[A-Z]{2}\d{2}|UK[A-Z]{2}\d{2}|UL[A-Z]{2}\d{2}|UE[A-Z]{2}\d{2}|UG[A-Z]{2}\d{2}|UP[A-Z]{2}\d{2}|ZCZC)\b',
        re.IGNORECASE
    )

    _GENUINE_FM12_LINE_RE = re.compile(
        r'^\s*4[23]\d{3}[ \t]+(?:NIL\b|NA\b|MISDA\b|[0-4/][1-7/][0-9/]{3}[ \t]+[0-9/]{5})',
        re.IGNORECASE,
    )

    @staticmethod
    def classify_bulletin_type(header: str, body: str) -> str:
        body_upper = body.upper()
        header_upper = header.upper()

        if re.search(r'\bAAXX\b', body_upper) or header_upper.startswith(("SM", "SI", "SN")):
            return "SYNOP"
        elif any(k in body_upper for k in ["TTAA", "TTBB", "TTCC", "TTDD"]) or header_upper.startswith(("US", "UK", "UL", "UE")):
            return "TEMP"
        elif any(k in body_upper for k in ["PPAA", "PPBB", "PPCC", "PPDD"]) or header_upper.startswith(("UG", "UP")):
            return "PILOT"
        elif "METAR" in body_upper or header_upper.startswith("SA"):
            return "METAR"
        elif "SPECI" in body_upper or header_upper.startswith("SP"):
            return "SPECI"
        elif header_upper.startswith("SX") or "RH" in body_upper or "RF SINCE" in body_upper:
            return "REMARKS"
        return "OTHER"

    @staticmethod
    def _parse_wmo_timestamp(b_text: str) -> tuple[str, str, str, str, Optional[tuple[int, int, int]]]:
        """Extracts WMO header fields (bulletin_id, origin, YYGGgg, BBB) and parsed (day, hour, min)."""
        non_empty_lines = [l.strip() for l in b_text.splitlines() if l.strip()]
        header_scope = "\n".join(non_empty_lines[:3])
        m_hdr = re.search(
            r'\b([A-Z]{4}\d{2})[ \t]+([A-Z]{4})[ \t]+(\d{6})(?:[ \t]+([A-Z]{3})\b)?',
            header_scope,
        )
        if m_hdr:
            bulletin_id, originating_center, header_timestamp, bbb = (
                m_hdr.group(1), m_hdr.group(2), m_hdr.group(3), m_hdr.group(4) or ""
            )
        else:
            header_parts = non_empty_lines[1].split() if len(non_empty_lines) > 1 else []
            bulletin_id = header_parts[0] if len(header_parts) > 0 else ""
            originating_center = header_parts[1] if len(header_parts) > 1 else ""
            header_timestamp = header_parts[2] if len(header_parts) > 2 else ""
            cand_bbb = header_parts[3] if len(header_parts) > 3 else ""
            bbb = cand_bbb if re.fullmatch(r'[A-Z]{3}', cand_bbb) else ""

        parsed_ts = None
        if len(header_timestamp) == 6 and header_timestamp.isdigit():
            d, h, m = int(header_timestamp[:2]), int(header_timestamp[2:4]), int(header_timestamp[4:6])
            if 1 <= d <= 31 and 0 <= h <= 23 and 0 <= m <= 59:
                parsed_ts = (d, h, m)
        return bulletin_id, originating_center, header_timestamp, bbb, parsed_ts

    @staticmethod
    def _infer_rollover_month_len(days: List[int], ref_utc: Optional[datetime] = None) -> int:
        """
        Determines a robust month length (28..31) for day-of-month rollover math,
        immune to a single stray day-31 typo in a 28/29/30-day month.
        """
        if ref_utc is not None:
            if ref_utc.day <= 15:
                prev_last = ref_utc.replace(day=1) - timedelta(days=1)
                return calendar.monthrange(prev_last.year, prev_last.month)[1]
            return calendar.monthrange(ref_utc.year, ref_utc.month)[1]

        high_days = [d for d in days if 28 <= d <= 31]
        if not high_days:
            return 30
        counts = Counter(high_days)
        majority_high = [d for d, cnt in counts.items() if cnt >= 3]
        if majority_high:
            return max(majority_high)
        if len(high_days) >= 3:
            high_sorted = sorted(high_days)
            idx = int(0.8 * (len(high_sorted) - 1))
            return high_sorted[idx]
        return max(high_days)

    @staticmethod
    def _wrap_day_delta(day_a: int, day_b: int, max_stream_day: int = 0) -> int:
        """Computes signed day difference (day_a - day_b) cleanly across 28/29/30/31-day month boundaries."""
        dd = day_a - day_b
        if abs(dd) <= 15:
            return dd
        month_len = max_stream_day if 28 <= max_stream_day <= 31 else max(day_a, day_b)
        if month_len < 28:
            month_len = 30
        return dd + month_len if dd < -15 else dd - month_len

    @classmethod
    def parse_bulletin_stream(cls, raw_text: str, ref_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """
        Parses full GTS bulletin stream by splitting on WMO 'NNNN' delimiters (or ZCZC boundaries).
        Enforces intra-bulletin deduplication (max 1 report per station/hour between NNNN),
        and flags forward clock-typo headers and stale wrong-date headers.
        """
        # Strip zero-width spaces / BOM artifacts before parsing WMO headers
        raw_text = re.sub(r'[\u200b-\u200f\ufeff]', '', raw_text or '')
        raw_blocks = re.split(r'(?i)\bNNNN\b|(?=\bZCZC\b)', raw_text)

        synops_by_station: Dict[str, List[Dict[str, Any]]] = {}
        activity_by_station: Dict[str, List[Dict[str, Any]]] = {}
        total_bulletins = 0

        raw_parsed = []
        stream_days: List[int] = []
        for b_idx, block in enumerate(raw_blocks):
            b_text = block.strip()
            if not b_text:
                continue
            bulletin_id, originating_center, header_timestamp, bbb, parsed_ts = cls._parse_wmo_timestamp(b_text)
            if parsed_ts is not None:
                stream_days.append(parsed_ts[0])
            raw_parsed.append((b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, parsed_ts))

        rollover_month_len = cls._infer_rollover_month_len(stream_days, ref_utc=ref_utc)

        parsed_blocks = []
        base_day: Optional[int] = None
        for b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, parsed_ts in raw_parsed:
            rel_mins: Optional[int] = None
            if parsed_ts is not None:
                d, h, m = parsed_ts
                if base_day is None:
                    base_day = d
                dd = cls._wrap_day_delta(d, base_day, rollover_month_len)
                rel_mins = dd * 1440 + h * 60 + m
            parsed_blocks.append((b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, rel_mins))

        # Flag forward clock typos (>=90m ahead of surrounding stream) and stale wrong-date bulletins (>18h older + day mismatch)
        future_typo_context: Dict[int, str] = {}
        stale_date_context: Dict[int, str] = {}
        neighbor_context: Dict[int, str] = {}
        sandwiched_later_context: Dict[int, str] = {}

        for pos, item in enumerate(parsed_blocks):
            cur_mins = item[6]
            if cur_mins is None:
                continue
            cur_day = item[4][:2] if len(item[4]) >= 2 else ""
            before_items = [x for x in parsed_blocks[max(0, pos - 12): pos] if x[6] is not None]
            after_items = [x for x in parsed_blocks[pos + 1: pos + 16] if x[6] is not None]

            if after_items:
                after_sorted = sorted(after_items, key=lambda x: x[6])
                med_after = after_sorted[len(after_sorted) // 2]
                ahead_after = (cur_mins - med_after[6] >= 90)
                if before_items and len(before_items) >= 3 and len(after_items) >= 3:
                    before_sorted = sorted(before_items, key=lambda x: x[6])
                    med_before = before_sorted[len(before_sorted) // 2]
                    if ahead_after and (cur_mins - med_before[6] >= 90):
                        future_typo_context[item[0]] = med_after[4]
                elif len(after_items) >= 5 and ahead_after:
                    future_typo_context[item[0]] = med_after[4]

            if before_items:
                before_sorted_nb = sorted(before_items, key=lambda x: x[6])
                med_before_nb = before_sorted_nb[len(before_sorted_nb) // 2]
                if med_before_nb[6] - cur_mins >= 90:
                    sandwiched_later_context[item[0]] = med_before_nb[4]

            near_items = before_items + after_items
            if near_items:
                near_sorted = sorted(near_items, key=lambda x: x[6])
                med_near = near_sorted[len(near_sorted) // 2]
                neighbor_context[item[0]] = med_near[4]

            if len(before_items) >= 5 and len(after_items) >= 3:
                b_med = sorted(before_items, key=lambda x: x[6])[len(before_items) // 2]
                a_med = sorted(after_items, key=lambda x: x[6])[len(after_items) // 2]
                b_day = b_med[4][:2] if len(b_med[4]) >= 2 else ""
                a_day = a_med[4][:2] if len(a_med[4]) >= 2 else ""
                day_differs = bool(cur_day and b_day and a_day and cur_day != b_day and cur_day != a_day)
                if day_differs and (b_med[6] - cur_mins) > 1080 and (a_med[6] - cur_mins) > 1080:
                    stale_date_context[item[0]] = a_med[4]

        for b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, _ in parsed_blocks:
            total_bulletins += 1
            m_seq = re.search(r'\bZCZC[ \t]+([A-Z0-9]{1,8})\b', b_text, re.IGNORECASE)
            seq_num = m_seq.group(1) if m_seq else ""
            is_correction = bool(bbb and re.match(r'^(COR|AMD|CC[A-Z])$', bbb, re.IGNORECASE))
            mtype = cls.classify_bulletin_type(bulletin_id, b_text)
            is_future_typo = b_idx in future_typo_context
            is_stale_date_typo = b_idx in stale_date_context
            stream_ctx_ts = future_typo_context.get(b_idx) or stale_date_context.get(b_idx) or neighbor_context.get(b_idx, "")

            # Check if this bulletin block contains an AAXX surface synop section
            if re.search(r'\bAAXX\b', b_text, re.IGNORECASE):
                cls._extract_aaxx_reports(
                    b_text=b_text,
                    bulletin_id=bulletin_id,
                    seq_num=seq_num,
                    originating_center=originating_center,
                    header_timestamp=header_timestamp,
                    bbb=bbb,
                    is_correction=is_correction,
                    block_index=b_idx,
                    is_future_typo=is_future_typo,
                    is_stale_date_typo=is_stale_date_typo,
                    stream_context_timestamp=stream_ctx_ts,
                    stream_neighbor_timestamp=neighbor_context.get(b_idx, ""),
                    stream_later_before_timestamp=sandwiched_later_context.get(b_idx, ""),
                    max_stream_day=rollover_month_len,
                    synops_by_station=synops_by_station,
                    activity_by_station=activity_by_station
                )
            else:
                # Non-AAXX message: scan for any 5-digit station code appearances
                cls._extract_non_aaxx_activities(
                    b_text=b_text,
                    bulletin_id=bulletin_id,
                    seq_num=seq_num,
                    originating_center=originating_center,
                    header_timestamp=header_timestamp,
                    mtype=mtype,
                    activity_by_station=activity_by_station
                )

        return {
            "synops_by_station": synops_by_station,
            "activity_by_station": activity_by_station,
            "total_bulletins": total_bulletins
        }

    @classmethod
    def _split_missing_equals(cls, seg_clean: str) -> List[str]:
        """
        Splits a segment missing '=' terminators into individual station reports,
        only when a newline-leading 42xxx/43xxx line has valid FM-12 Section 0/1 structure
        (and never splitting Section 3/5 snow-depth or continuation lines).
        """
        lines = seg_clean.splitlines()
        if len(lines) <= 1:
            return [seg_clean]

        chunks: List[List[str]] = []
        current: List[str] = []
        for ln in lines:
            stripped = ln.strip()
            if not stripped:
                continue
            if current and cls._GENUINE_FM12_LINE_RE.match(stripped):
                chunks.append(current)
                current = [ln]
            else:
                current.append(ln)
        if current:
            chunks.append(current)
        return ["\n".join(c).strip() for c in chunks if c]

    @classmethod
    def _extract_aaxx_reports(
        cls,
        b_text: str,
        bulletin_id: str,
        seq_num: str,
        originating_center: str,
        header_timestamp: str,
        bbb: str,
        is_correction: bool,
        block_index: int,
        synops_by_station: Dict[str, List[Dict[str, Any]]],
        activity_by_station: Dict[str, List[Dict[str, Any]]],
        is_future_typo: bool = False,
        is_stale_date_typo: bool = False,
        stream_context_timestamp: str = "",
        stream_neighbor_timestamp: str = "",
        stream_later_before_timestamp: str = "",
        max_stream_day: int = 0,
    ):
        """
        Isolates AAXX sections within the block, cuts off trailing non-AAXX sections,
        splits into reports, and strictly enforces max 1 report per station/hour per block.
        """
        m_first_aaxx = re.search(r'\bAAXX\b', b_text, re.IGNORECASE)
        if not m_first_aaxx:
            return

        aaxx_segment = b_text[m_first_aaxx.start():]

        # Cut off any trailing non-AAXX bulletin that might appear before NNNN (e.g. SXIN remarks)
        m_cut = cls.NON_AAXX_CUTOFF.search(aaxx_segment[4:])
        if m_cut:
            trailing_snippet = aaxx_segment[4 + m_cut.start():]
            aaxx_segment = aaxx_segment[:4 + m_cut.start()]
            # Record the trailing snippet as non-AAXX activity if relevant
            cls._extract_non_aaxx_activities(
                b_text=trailing_snippet,
                bulletin_id=bulletin_id,
                seq_num=seq_num,
                originating_center=originating_center,
                header_timestamp=header_timestamp,
                mtype="REMARKS",
                activity_by_station=activity_by_station
            )

        # Split into multiple AAXX subsections if a single block contains more than one AAXX YYGGiw header
        aaxx_subsections = re.split(r'(?=\bAAXX\b[ \t]+\d{4}[\d/])', aaxx_segment, flags=re.IGNORECASE)
        aaxx_subsections = [sub for sub in aaxx_subsections if sub.strip()]
        if not aaxx_subsections:
            aaxx_subsections = [aaxx_segment]

        # Intra-bulletin station/hour map: strictly max 1 report per station/hour in this block
        block_station_reports: Dict[Tuple[str, str], Dict[str, Any]] = {}
        distinct_stations: set[str] = set()

        for subsec in aaxx_subsections:
            m_aaxx_hdr = re.search(r'\bAAXX\s+(\d{2})(\d{2})([\d/])', subsec, re.IGNORECASE)
            if m_aaxx_hdr:
                obs_day = m_aaxx_hdr.group(1)
                obs_hour = m_aaxx_hdr.group(2) + "00"
                wind_ind = m_aaxx_hdr.group(3)
            else:
                obs_day = header_timestamp[:2] if len(header_timestamp) >= 2 else "00"
                obs_hour = header_timestamp[2:4] + "00" if len(header_timestamp) >= 4 else "0000"
                wind_ind = "4"

            # Detect impossible negative deltas (<= -60m), date mismatches (>1d), or unflagged/contradictory wrong-hour headers
            header_body_mismatch = False
            if m_aaxx_hdr and len(header_timestamp) == 6 and header_timestamp.isdigit():
                hd, hh, hm = int(header_timestamp[:2]), int(header_timestamp[2:4]), int(header_timestamp[4:6])
                ad, ah = int(obs_day), int(m_aaxx_hdr.group(2))
                if 1 <= hd <= 31 and 0 <= hh <= 23 and 0 <= hm <= 59 and 1 <= ad <= 31 and 0 <= ah <= 23:
                    dd = cls._wrap_day_delta(hd, ad, max_stream_day)
                    wmo_delta_mins = dd * 1440 + (hh * 60 + hm) - (ah * 60)
                    is_flagged_late_or_cor = bool(
                        bbb and re.match(r'^(RTD|COR|AMD|RR[A-Z]|CC[A-Z])$', bbb, re.IGNORECASE)
                    )
                    contradicts_stream = False
                    if len(stream_neighbor_timestamp) == 6 and stream_neighbor_timestamp.isdigit():
                        nd, nh, nm = (
                            int(stream_neighbor_timestamp[:2]),
                            int(stream_neighbor_timestamp[2:4]),
                            int(stream_neighbor_timestamp[4:6]),
                        )
                        if 1 <= nd <= 31 and 0 <= nh <= 23 and 0 <= nm <= 59:
                            nd_dd = cls._wrap_day_delta(hd, nd, max_stream_day)
                            hdr_vs_nb = nd_dd * 1440 + (hh * 60 + hm) - (nh * 60 + nm)
                            if hdr_vs_nb >= 45:
                                contradicts_stream = True

                    if abs(dd) > 1 or wmo_delta_mins <= -60 or wmo_delta_mins > 360:
                        header_body_mismatch = True
                    elif wmo_delta_mins >= 90 and contradicts_stream:
                        header_body_mismatch = True

            # Split reports by '=', also splitting missing '=' when multiple valid FM-12 station lines appear consecutively
            raw_reports: List[str] = []
            for seg in subsec.split('='):
                seg_clean = re.sub(r'^\s*AAXX\s+\d{4}[\d/]\s*', '', seg.strip(), flags=re.IGNORECASE).strip()
                if not seg_clean:
                    continue
                raw_reports.extend(cls._split_missing_equals(seg_clean))

            for rep in raw_reports:
                rep_clean = rep.strip()
                if not rep_clean:
                    continue

                # Strip stray leading punctuation/quotes (e.g. '"' before station ID)
                rep_clean = re.sub(r'^[^0-9A-Za-z]+', '', rep_clean).strip()

                # Anchor station code to start of line/segment (prevents 333/555 numbers masquerading as stations)
                stn_match = re.match(r'^(4[23]\d{3})\b', rep_clean)
                if not stn_match:
                    m_line = re.search(r'(?:^|\n)\s*(4[23]\d{3})\b', rep_clean)
                    if not m_line:
                        continue
                    stn_id = m_line.group(1)
                else:
                    stn_id = stn_match.group(1)

                # Filter out non-synoptic remarks (RH=, RH:, RF SINCE, TS=NIL) only before 555 / when lacking FM-12 Sec 1
                pre_555 = re.split(r'\b555\b', rep_clean, maxsplit=1)[0]
                has_fm12_sec1 = bool(
                    re.match(r'^4[23]\d{3}\s+[0-4/][1-7/][0-9/]{3}\s+[0-9/]{5}\b', pre_555)
                )
                if not has_fm12_sec1 and (
                    re.search(r'\b(?:RH|RF|TS)\s*[:= ]', pre_555, re.IGNORECASE)
                    or "RF SINCE" in pre_555.upper()
                ):
                    continue

                # Check for explicit NIL/NA/MISDA or truncated/all-slash SYNOP body (ignoring 333/444/555 indicators)
                after_id = re.sub(rf'^.*?\b{stn_id}\b', '', rep_clean, count=1, flags=re.DOTALL).strip()
                is_nil = bool(re.match(r'^(?:NIL|NA|MISDA)\b', after_id, re.IGNORECASE))
                tokens = [t.strip('=') for t in after_id.split() if t.strip('=')]
                valid_groups = [
                    t for t in tokens
                    if not re.fullmatch(r'/+', t) and t not in {'333', '444', '555'}
                ]
                is_incomplete = (not is_nil) and (len(valid_groups) < 2)

                distinct_stations.add(stn_id)
                rep_key = (stn_id, obs_hour)
                existing = block_station_reports.get(rep_key)
                new_is_valid = (not is_nil) and (not is_incomplete)
                if existing is None or ((existing["is_nil"] or existing["is_incomplete"]) and new_is_valid):
                    block_station_reports[rep_key] = {
                        "station_id": stn_id,
                        "obs_day": obs_day,
                        "obs_hour": obs_hour,
                        "wind_ind": wind_ind,
                        "header_body_mismatch": header_body_mismatch,
                        "raw_text": rep_clean + "=",
                        "is_nil": is_nil,
                        "is_incomplete": is_incomplete,
                    }

        is_collective = len(distinct_stations) > 1

        for (_, _), rep_meta in block_station_reports.items():
            stn_id = rep_meta["station_id"]
            rep_text = rep_meta["raw_text"]
            report_item = {
                "station_id": stn_id,
                "observation_day": rep_meta["obs_day"],
                "observation_hour": rep_meta["obs_hour"],
                "wind_indicator": rep_meta["wind_ind"],
                "raw_text": rep_text,
                "bulletin_id": bulletin_id,
                "seq_num": seq_num,
                "originating_center": originating_center,
                "header_timestamp": header_timestamp,
                "bbb": bbb,
                "is_correction": is_correction,
                "is_collective": is_collective,
                "block_index": block_index,
                "is_future_typo": is_future_typo,
                "is_stale_date_typo": is_stale_date_typo,
                "header_body_mismatch": rep_meta["header_body_mismatch"],
                "is_nil": rep_meta["is_nil"],
                "is_incomplete": rep_meta["is_incomplete"],
                "stream_context_timestamp": stream_context_timestamp,
                "stream_neighbor_timestamp": stream_neighbor_timestamp,
                "stream_later_before_timestamp": stream_later_before_timestamp,
                "type": "SYNOP (Surface AAXX)"
            }

            if stn_id not in synops_by_station:
                synops_by_station[stn_id] = []
            synops_by_station[stn_id].append(report_item)

            # Record in activity log as well
            if stn_id not in activity_by_station:
                activity_by_station[stn_id] = []
            activity_by_station[stn_id].append({
                "station_id": stn_id,
                "timestamp": header_timestamp,
                "observation_hour": rep_meta["obs_hour"],
                "type": "SYNOP (Surface AAXX)",
                "bulletin_id": bulletin_id,
                "seq_num": seq_num,
                "originating_center": originating_center,
                "raw_text": rep_text
            })

    @classmethod
    def _extract_non_aaxx_activities(
        cls,
        b_text: str,
        bulletin_id: str,
        seq_num: str,
        originating_center: str,
        header_timestamp: str,
        mtype: str,
        activity_by_station: Dict[str, List[Dict[str, Any]]]
    ):
        """
        Scans for 5-digit station codes (42xxx / 43xxx) in non-AAXX reports
        and stores them into activity log.
        """
        station_matches = set(re.findall(r'\b(4[23]\d{3})\b', b_text))
        for station_id in station_matches:
            if station_id not in activity_by_station:
                activity_by_station[station_id] = []

            # Extract snippet of the line mentioning this station
            lines = [l.strip() for l in b_text.splitlines() if station_id in l]
            snippet = lines[0] if lines else b_text[:120].strip()

            activity_by_station[station_id].append({
                "station_id": station_id,
                "timestamp": header_timestamp,
                "observation_hour": header_timestamp[2:4] + "00" if len(header_timestamp) >= 4 else "0000",
                "type": mtype,
                "bulletin_id": bulletin_id,
                "seq_num": seq_num,
                "originating_center": originating_center,
                "raw_text": snippet
            })
