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

    @staticmethod
    def classify_bulletin_type(header: str, body: str) -> str:
        body_upper = body.upper()
        header_upper = header.upper()

        if "AAXX" in body_upper or header_upper.startswith(("SM", "SI", "SN")):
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
        m_hdr = re.search(r'\b([A-Z]{4}\d{2})\s+([A-Z]{4})\s+(\d{6})(?:\s+([A-Z0-9]{3}))?', b_text)
        if m_hdr:
            bulletin_id, originating_center, header_timestamp, bbb = (
                m_hdr.group(1), m_hdr.group(2), m_hdr.group(3), m_hdr.group(4) or ""
            )
        else:
            lines = [l.strip() for l in b_text.splitlines() if l.strip()]
            header_parts = lines[1].split() if len(lines) > 1 else []
            bulletin_id = header_parts[0] if len(header_parts) > 0 else ""
            originating_center = header_parts[1] if len(header_parts) > 1 else ""
            header_timestamp = header_parts[2] if len(header_parts) > 2 else ""
            bbb = header_parts[3] if len(header_parts) > 3 else ""

        parsed_ts = None
        if len(header_timestamp) == 6 and header_timestamp.isdigit():
            d, h, m = int(header_timestamp[:2]), int(header_timestamp[2:4]), int(header_timestamp[4:6])
            if 1 <= d <= 31 and 0 <= h <= 23 and 0 <= m <= 59:
                parsed_ts = (d, h, m)
        return bulletin_id, originating_center, header_timestamp, bbb, parsed_ts

    @staticmethod
    def _wrap_day_delta(day_a: int, day_b: int, max_stream_day: int = 0) -> int:
        """Computes signed day difference (day_a - day_b) cleanly across 28/29/30/31-day month boundaries."""
        dd = day_a - day_b
        if abs(dd) <= 15:
            return dd
        month_len = max(max_stream_day, day_a, day_b)
        if month_len < 28:
            month_len = 30
        return dd + month_len if dd < -15 else dd - month_len

    @classmethod
    def parse_bulletin_stream(cls, raw_text: str) -> Dict[str, Any]:
        """
        Parses full GTS bulletin stream by splitting on WMO 'NNNN' delimiters.
        Enforces intra-bulletin deduplication (max 1 report per station between NNNN),
        and flags forward clock-typo headers positioned far ahead of subsequent stream traffic.
        """
        # Strip zero-width spaces / BOM artifacts before parsing WMO headers
        raw_text = re.sub(r'[\u200b-\u200f\ufeff]', '', raw_text or '')
        raw_blocks = re.split(r'NNNN', raw_text)

        synops_by_station: Dict[str, List[Dict[str, Any]]] = {}
        activity_by_station: Dict[str, List[Dict[str, Any]]] = {}
        total_bulletins = 0

        raw_parsed = []
        max_stream_day = 0
        for b_idx, block in enumerate(raw_blocks):
            b_text = block.strip()
            if not b_text:
                continue
            bulletin_id, originating_center, header_timestamp, bbb, parsed_ts = cls._parse_wmo_timestamp(b_text)
            if parsed_ts is not None and parsed_ts[0] > max_stream_day:
                max_stream_day = parsed_ts[0]
            raw_parsed.append((b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, parsed_ts))

        parsed_blocks = []
        base_day: Optional[int] = None
        for b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, parsed_ts in raw_parsed:
            rel_mins: Optional[int] = None
            if parsed_ts is not None:
                d, h, m = parsed_ts
                if base_day is None:
                    base_day = d
                dd = cls._wrap_day_delta(d, base_day, max_stream_day)
                rel_mins = dd * 1440 + h * 60 + m
            parsed_blocks.append((b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, rel_mins))

        # Flag forward clock typos (>=90m ahead of next 15 blocks) and stale dates sandwiched inside newer traffic
        future_typo_context: Dict[int, str] = {}
        stale_date_context: Dict[int, str] = {}
        neighbor_context: Dict[int, str] = {}

        for pos, item in enumerate(parsed_blocks):
            cur_mins = item[6]
            if cur_mins is None:
                continue
            before_items = [x for x in parsed_blocks[max(0, pos - 12): pos] if x[6] is not None]
            after_items = [x for x in parsed_blocks[pos + 1: pos + 16] if x[6] is not None]
            if after_items:
                after_sorted = sorted(after_items, key=lambda x: x[6])
                med_after = after_sorted[len(after_sorted) // 2]
                if len(after_items) >= 5 and cur_mins - med_after[6] >= 90:
                    future_typo_context[item[0]] = med_after[4]
            near_items = before_items + after_items
            if near_items:
                near_sorted = sorted(near_items, key=lambda x: x[6])
                med_near = near_sorted[len(near_sorted) // 2]
                neighbor_context[item[0]] = med_near[4]
            if len(before_items) >= 5 and len(after_items) >= 5:
                b_med = sorted(before_items, key=lambda x: x[6])[len(before_items) // 2]
                a_med = sorted(after_items, key=lambda x: x[6])[len(after_items) // 2]
                if (b_med[6] - cur_mins) >= 720 and (a_med[6] - cur_mins) >= 720:
                    stale_date_context[item[0]] = a_med[4]

        for b_idx, b_text, bulletin_id, originating_center, header_timestamp, bbb, _ in parsed_blocks:
            total_bulletins += 1
            m_seq = re.search(r'ZCZC\s+(\d+)', b_text)
            seq_num = m_seq.group(1) if m_seq else ""
            is_correction = bool(bbb and re.match(r'^(COR|AMD|CC[A-Z])$', bbb, re.IGNORECASE))
            mtype = cls.classify_bulletin_type(bulletin_id, b_text)
            is_future_typo = b_idx in future_typo_context
            is_stale_date_typo = b_idx in stale_date_context
            stream_ctx_ts = future_typo_context.get(b_idx) or stale_date_context.get(b_idx) or neighbor_context.get(b_idx, "")

            # Check if this bulletin block contains an AAXX surface synop section
            if "AAXX" in b_text:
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
    ):
        """
        Isolates the AAXX section within the NNNN block, cuts off trailing non-AAXX sections,
        splits into reports, and strictly enforces max 1 report per station between NNNN.
        """
        aaxx_pos = b_text.find("AAXX")
        if aaxx_pos == -1:
            return

        aaxx_segment = b_text[aaxx_pos:]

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

        # Extract observation day & hour from AAXX YYGGiw
        m_aaxx_hdr = re.search(r'AAXX\s+(\d{2})(\d{2})(\d)', aaxx_segment)
        if m_aaxx_hdr:
            obs_day = m_aaxx_hdr.group(1)
            obs_hour = m_aaxx_hdr.group(2) + "00"
            wind_ind = m_aaxx_hdr.group(3)
        else:
            obs_day = header_timestamp[:2] if len(header_timestamp) >= 2 else "00"
            obs_hour = header_timestamp[2:4] + "00" if len(header_timestamp) >= 4 else "0000"
            wind_ind = "4"

        # Detect WMO YYGGgg vs AAXX YYGG00 mismatch (>= 90m delta indicates header/body date or hour typo)
        header_body_mismatch = False
        if m_aaxx_hdr and len(header_timestamp) == 6 and header_timestamp.isdigit():
            hd, hh, hm = int(header_timestamp[:2]), int(header_timestamp[2:4]), int(header_timestamp[4:6])
            ad, ah = int(obs_day), int(m_aaxx_hdr.group(2))
            if 1 <= hd <= 31 and 0 <= hh <= 23 and 0 <= hm <= 59 and 1 <= ad <= 31 and 0 <= ah <= 23:
                dd = cls._wrap_day_delta(hd, ad)
                wmo_delta_mins = dd * 1440 + (hh * 60 + hm) - (ah * 60)
                if abs(wmo_delta_mins) >= 90:
                    header_body_mismatch = True

        # Split reports by '=', also splitting missing '=' when multiple station lines appear consecutively
        raw_reports: List[str] = []
        for seg in aaxx_segment.split('='):
            seg_clean = re.sub(r'^\s*AAXX\s+\d{5}\s*', '', seg.strip()).strip()
            if not seg_clean:
                continue
            sub_segs = re.split(r'\s*\n+\s*(?=4[23]\d{3}\b)', seg_clean)
            raw_reports.extend(sub_segs)

        # Intra-bulletin station map: strictly max 1 report per station in this NNNN block
        block_station_reports: Dict[str, Dict[str, Any]] = {}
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

            # Filter out non-synoptic remarks (RH=, RH:, RF SINCE, TS=NIL, etc.)
            if re.search(r'\b(?:RH|RF|TS)\s*[:= ]', rep_clean, re.IGNORECASE) or "RF SINCE" in rep_clean.upper():
                continue

            # Check for explicit NIL/NA/MISDA or truncated/all-slash SYNOP body
            after_id = re.sub(rf'^.*?\b{stn_id}\b', '', rep_clean, count=1, flags=re.DOTALL).strip()
            is_nil = bool(re.match(r'^(?:NIL|NA|MISDA)\b', after_id, re.IGNORECASE))
            tokens = [t.strip('=') for t in after_id.split() if t.strip('=')]
            valid_groups = [t for t in tokens if not re.fullmatch(r'/+', t)]
            is_incomplete = (not is_nil) and (len(valid_groups) < 2)

            # Enforce single station occurrence per NNNN block
            if stn_id not in block_station_reports:
                block_station_reports[stn_id] = {
                    "raw_text": rep_clean + "=",
                    "is_nil": is_nil,
                    "is_incomplete": is_incomplete,
                }

        is_collective = len(block_station_reports) > 1

        for stn_id, rep_meta in block_station_reports.items():
            rep_text = rep_meta["raw_text"]
            report_item = {
                "station_id": stn_id,
                "observation_day": obs_day,
                "observation_hour": obs_hour,
                "wind_indicator": wind_ind,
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
                "header_body_mismatch": header_body_mismatch,
                "is_nil": rep_meta["is_nil"],
                "is_incomplete": rep_meta["is_incomplete"],
                "stream_context_timestamp": stream_context_timestamp,
                "stream_neighbor_timestamp": stream_neighbor_timestamp,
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
                "observation_hour": obs_hour,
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
