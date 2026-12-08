import os
import sys
from datetime import datetime, timezone

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from gts_parser import GTSParser
from sla_engine import SLAEngine, resolve_slot_datetime
import collect_timestamps


def test_c3_premidnight_00z_no_slot_collision_and_no_tomorrow_poisoning():
    raw = (
        "ZCZC 001\nSMIN41 VISR 310005\nAAXX 31004\n"
        "42027 32966 41504 10042 20018=\n"
        "42056 32966 20000 10185 20120=\n"
        "NNNN\n"
        "ZCZC 002\nSMIN41 VISR 312350\nAAXX 01004\n"
        "42027 32966 41504 10035 20012=\n"
        "NNNN\n"
    )
    t1 = datetime(2026, 3, 31, 23, 52, tzinfo=timezone.utc)
    parsed = GTSParser.parse_bulletin_stream(raw, ref_utc=t1)

    cfg_27 = {"id": "42027", "name": "Srinagar", "required_hours": ["0000"]}
    ev_27 = SLAEngine.evaluate_station_timeliness(cfg_27, parsed["synops_by_station"]["42027"], t1)
    slot_00 = ev_27["slots"]["0000"]
    assert slot_00["status"] == "ON_TIME"
    assert slot_00["delta_minutes"] == 5.0
    assert slot_00["has_discrepancy"] is False
    assert ev_27["next_day_00z"] is not None
    assert ev_27["next_day_00z"]["observation_day"] == "01"
    assert ev_27["next_day_00z"]["delta_minutes"] == -10.0

    # collect_timestamps with ONLY Day 31's report for 42056 must NOT poison 2026-04-01
    ts = {}
    stations_cfg = [
        {"id": "42027", "name": "Srinagar", "required_hours": ["0000"]},
        {"id": "42056", "name": "Jammu", "required_hours": ["0000"]},
    ]
    collect_timestamps.collect_timestamps_from_stream(raw, stations_cfg, ts, t1)
    assert "42056_2026-04-01_0000" not in ts
    # 42027_2026-04-01_0000 came from Block 002 (header 312350), never from Block 001 (310005)
    assert ts["42027_2026-04-01_0000"]["header_timestamp"] == "312350"
    assert resolve_slot_datetime(t1, "0000") == datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)


def test_h4_tier2_sorts_by_resolved_timestamp_and_prioritizes_cor():
    # Collective (010318) appears BEFORE individual (010304)
    # Unamended collective (010312) appears AFTER COR (010308 COR)
    raw = (
        "ZCZC 007\nSMIN90 VIDD 010318\nAAXX 01034\n"
        "42056 32966 20000 10210 20130=\n"
        "42027 32966 41504 10042 20018=\n"
        "NNNN\n"
        "ZCZC 008\nSMIN41 VISR 010304\nAAXX 01034\n"
        "42056 32966 20000 10210 20130=\n"
        "NNNN\n"
        "ZCZC 010\nSMIN41 VISR 010308 COR\nAAXX 01034\n"
        "42048 32966 31004 10098 20045=\n"
        "NNNN\n"
        "ZCZC 011\nSMIN90 VIDD 010312\nAAXX 01034\n"
        "42048 32966 31004 10090 20045=\n"
        "42027 32966 41504 10042 20018=\n"
        "NNNN\n"
    )
    t2 = datetime(2026, 4, 1, 3, 20, tzinfo=timezone.utc)
    parsed = GTSParser.parse_bulletin_stream(raw, ref_utc=t2)

    ev_56 = SLAEngine.evaluate_station_timeliness(
        {"id": "42056", "name": "Jammu", "required_hours": ["0300"]},
        parsed["synops_by_station"]["42056"],
        t2,
    )
    assert ev_56["slots"]["0300"]["status"] == "ON_TIME"
    assert ev_56["slots"]["0300"]["delta_minutes"] == 4.0

    ev_48 = SLAEngine.evaluate_station_timeliness(
        {"id": "42048", "name": "Pahalgam", "required_hours": ["0300"]},
        parsed["synops_by_station"]["42048"],
        t2,
    )
    slot_48 = ev_48["slots"]["0300"]
    assert slot_48["status"] == "ON_TIME"
    assert slot_48["delta_minutes"] == 8.0
    assert slot_48["duplicate_type"] == "CORRECTION"
    assert "10098" in slot_48["primary_report"]["raw_text"]
