import os
import sys
from datetime import datetime, timezone

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from gts_parser import GTSParser
from sla_engine import SLAEngine


def test_c6_wmo_header_does_not_capture_aax_across_newlines():
    raw = "ZCZC 001\nSMIN41 VISR 010305\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"
    parsed = GTSParser.parse_bulletin_stream(raw)
    rep = parsed["synops_by_station"]["42027"][0]
    assert rep["bbb"] == ""
    assert rep["is_correction"] is False

    raw_cor = "ZCZC 002\nSMIN41 VISR 010308 COR\nAAXX 01034\n42048 32966 31004 10098 20045=\nNNNN\n"
    parsed_cor = GTSParser.parse_bulletin_stream(raw_cor)
    rep_cor = parsed_cor["synops_by_station"]["42048"][0]
    assert rep_cor["bbb"] == "COR"
    assert rep_cor["is_correction"] is True


def test_c5_section3_snow_depth_does_not_fabricate_station():
    raw = (
        "ZCZC 012\n"
        "SMIN41 VISR 010307\n"
        "AAXX 01034\n"
        "42026 32966 51806 10005 21020 37410 47005 52002 333\n"
        "42027 58012=\n"
        "NNNN\n"
    )
    parsed = GTSParser.parse_bulletin_stream(raw)
    assert "42026" in parsed["synops_by_station"]
    assert "42027" not in parsed["synops_by_station"]
    assert "42027 58012" in parsed["synops_by_station"]["42026"][0]["raw_text"]

    # Real missing '=' between two valid FM-12 reports still splits
    raw_split = (
        "ZCZC 009\n"
        "SMIN90 VIDD 010306\n"
        "AAXX 01034\n"
        "42043 32966 41405 10110 20055 38485 48520 52003\n"
        "42054 32966 10803 10175 20100 39155 40115 52005=\n"
        "NNNN\n"
    )
    parsed_split = GTSParser.parse_bulletin_stream(raw_split)
    assert "42043" in parsed_split["synops_by_station"]
    assert "42054" in parsed_split["synops_by_station"]


def test_c4_rtd_and_cor_over_90m_late_accepted_while_impossible_rejected():
    raw = (
        "ZCZC 001\nSMIN90 VIDD 010140 RTD\nAAXX 01004\n"
        "42034 32966 12206 11045 21110 36680 47025 52010=\nNNNN\n"
    )
    parsed = GTSParser.parse_bulletin_stream(raw)
    rep = parsed["synops_by_station"]["42034"][0]
    assert rep["header_body_mismatch"] is False

    now_utc = datetime(2026, 4, 1, 3, 20, tzinfo=timezone.utc)
    cfg = {"id": "42034", "name": "Test", "required_hours": ["0000"]}
    ev = SLAEngine.evaluate_station_timeliness(cfg, parsed["synops_by_station"]["42034"], now_utc)
    slot = ev["slots"]["0000"]
    assert slot["received"] is True
    assert slot["status"] == "VERY_LATE"
    assert slot["delta_minutes"] == 100.0
    assert ev["sanity_flags"] == []

    # Impossible negative delta (-180m) still rejected
    raw_neg = (
        "ZCZC 002\nSMIN41 VISR 010000\nAAXX 01034\n"
        "42046 32966 31204 10095 20050 38395 48515 52004=\nNNNN\n"
    )
    parsed_neg = GTSParser.parse_bulletin_stream(raw_neg)
    assert parsed_neg["synops_by_station"]["42046"][0]["header_body_mismatch"] is True


def test_h1_feb_mar_rollover_immune_to_single_day31_typo():
    blocks = []
    for i in range(1, 10):
        blocks.append(
            f"ZCZC {i:03d}\nSMIN41 VISR 28235{i % 10}\nAAXX 01004\n42027 32966 41504 10042 20018=\nNNNN\n"
        )
    # Single stray day-31 typo in stream
    blocks.append(
        "ZCZC 010\nSMIN41 VISR 310305\nAAXX 01004\n42056 32966 20000 10185 20120=\nNNNN\n"
    )
    blocks.append(
        "ZCZC 011\nSMIN41 VISR 010005\nAAXX 01004\n42044 32966 21002 10050 20025=\nNNNN\n"
    )
    parsed = GTSParser.parse_bulletin_stream("".join(blocks))
    # 282351 vs 010004 should wrap across 28-day month cleanly (not flagged as header_body_mismatch)
    for rep in parsed["synops_by_station"]["42027"]:
        assert rep["header_body_mismatch"] is False


def test_h2_missing_nnnn_remarks_all_slash_iw_slash_and_valid_replaces_nil():
    raw = (
        "ZCZC 001\nSMIN41 VISR 010305\naaxx 0103/\n"
        "42045 32966 31204 10095 20050 555 TS AT 0240Z=\n"
        "42028 NIL=\n"
        "42028 32966 51604 10010 21015=\n"
        "42031 ///// ///// 333 555=\n"
        "ZCZC 002\nSMIN41 VISR 010311\nAAXX 01034\n"
        "42034 32966 12206 11015 21090=\n"
        "NNNN\n"
    )
    parsed = GTSParser.parse_bulletin_stream(raw)
    assert parsed["total_bulletins"] == 2
    assert "42045" in parsed["synops_by_station"]
    assert parsed["synops_by_station"]["42045"][0]["wind_indicator"] == "/"
    # Valid report replaced leading NIL for 42028 in same block
    assert parsed["synops_by_station"]["42028"][0]["is_nil"] is False
    # 42031 ///// ///// 333 555= must still be marked incomplete
    assert parsed["synops_by_station"]["42031"][0]["is_incomplete"] is True
    # 42034 parsed cleanly despite missing NNNN before ZCZC 002
    assert "42034" in parsed["synops_by_station"]


def test_h3_same_day_delayed_not_stale_duplicate_order_independent_and_empty_stale_hour():
    # Same-day 00Z delayed 12h inside 12Z stream must NOT be flagged STALE_WRONG_DATE
    blocks = []
    for i in range(1, 7):
        blocks.append(f"ZCZC {i:03d}\nSMIN41 VISR 01120{i}\nAAXX 01124\n42027 32966 41504 10042 20018=\nNNNN\n")
    blocks.append("ZCZC 007\nSMIN41 VISR 011207 RTD\nAAXX 01004\n42056 32966 20000 10185 20120=\nNNNN\n")
    for i in range(8, 14):
        blocks.append(f"ZCZC {i:03d}\nSMIN41 VISR 01120{i % 10}\nAAXX 01124\n42044 32966 21002 10050 20025=\nNNNN\n")
    parsed = GTSParser.parse_bulletin_stream("".join(blocks))
    rep_56 = parsed["synops_by_station"]["42056"][0]
    assert rep_56["is_stale_date_typo"] is False

    # DUPLICATE_EARLIER_OBS caught regardless of block_index order when sent in same transmission window (<=45m)
    now_utc = datetime(2026, 4, 1, 3, 20, tzinfo=timezone.utc)
    cfg = {"id": "42044", "name": "Test", "required_hours": ["0000", "0300"]}
    dup_raw = (
        "ZCZC 001\nSMIN41 VISR 010220 RTD\nAAXX 01004\n42044 32966 21004 10082 20041 38295=\nNNNN\n"
        "ZCZC 002\nSMIN41 VISR 010255\nAAXX 01034\n42044 32966 21004 10082 20041 38295=\nNNNN\n"
    )
    parsed_dup = GTSParser.parse_bulletin_stream(dup_raw)
    ev_dup = SLAEngine.evaluate_station_timeliness(cfg, parsed_dup["synops_by_station"]["42044"], now_utc)
    assert any(f["type"] == "DUPLICATE_EARLIER_OBS" for f in ev_dup["sanity_flags"])
    assert ev_dup["slots"]["0300"]["received"] is False

    # Calm-weather identical observation 3 hours apart (00:05 vs 03:05) must NOT be falsely flagged
    calm_raw = (
        "ZCZC 001\nSMIN41 VISR 010005\nAAXX 01004\n42044 32966 00000 10010 20005 40180=\nNNNN\n"
        "ZCZC 002\nSMIN41 VISR 010305\nAAXX 01034\n42044 32966 00000 10010 20005 40180=\nNNNN\n"
    )
    parsed_calm = GTSParser.parse_bulletin_stream(calm_raw)
    ev_calm = SLAEngine.evaluate_station_timeliness(cfg, parsed_calm["synops_by_station"]["42044"], now_utc)
    assert not any(f["type"] == "DUPLICATE_EARLIER_OBS" for f in ev_calm["sanity_flags"])
    assert ev_calm["slots"]["0300"]["received"] is True

    # STALE_HOUR_HEADER caught even when 0000 reports is initially empty
    stale_hr_raw = (
        "ZCZC 001\nSMIN41 VISR 010305\nAAXX 01034\n42027 32966 41504 10042 20018=\nNNNN\n"
        "ZCZC 002\nSMIN41 VISR 010005\nAAXX 01004\n42044 32966 21004 10082 20041 38295=\nNNNN\n"
        "ZCZC 003\nSMIN41 VISR 010306\nAAXX 01034\n42056 32966 20000 10185 20120=\nNNNN\n"
    )
    parsed_sh = GTSParser.parse_bulletin_stream(stale_hr_raw)
    ev_sh = SLAEngine.evaluate_station_timeliness(cfg, parsed_sh["synops_by_station"]["42044"], now_utc)
    assert any(f["type"] == "STALE_HOUR_HEADER" for f in ev_sh["sanity_flags"])
    assert ev_sh["slots"]["0000"]["received"] is False
