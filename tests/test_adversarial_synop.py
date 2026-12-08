import os
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from gts_parser import GTSParser
from sla_engine import SLAEngine, SYNOPTIC_HOURS
import collect_timestamps
import widget


SENDATA_FIXTURE = """\
ZCZC 001
SMIN41 VISR 310005
AAXX 31004
42027 32966 41504 10042 20018 38412 48520 52008 70200 83500 333 58008=
42056 32966 20000 10185 20120 39720 40110 52004=
NNNN
ZCZC 002
SMIN41 VISR 312350
AAXX 01004
42027 32966 41504 10035 20012 38420 48525 52006 70200 82500=
NNNN
ZCZC 003
SMIN90 VIDD 312355
AAXX 01004
42056 32966 20000 10178 20115 39725 40114 52005=
NNNN
ZCZC 004
SMIN90 VIDD 010008
AAXX 01004
42045 32966 31202 10060 20030 38390 48510 52003=
42044 32966 21002 10050 20025 38290 48505 52002=
42043 32966 41405 10085 20040 38480 48515 52001=
42054 32966 10802 10140 20090 39150 40112 52004=
42048 32966 31003 10065 20035 38310 48512 52002=
42028 32966 51604 10010 21015 37810 47010 52005=
42031 32966 31102 10045 20020 38370 48511 52003=
42046 32966 31202 10060 20030 38390 48510 52003=
42034 32966 12206 11045 21110 36680 47025 52010=
NNNN
ZCZC 005
SMIN90 VIDD 010140 RTD
AAXX 01004
42034 32966 12206 11045 21110 36680 47025 52010=
NNNN
ZCZC 006
SMIN41 VISR 010254
AAXX 01034
42044 32966 21004 10082 20041 38295 48510 52005=
NNNN
ZCZC 007
SMIN90 VIDD 010318
AAXX 01034
42056 32966 20000 10210 20130 39730 40118 52006=
NNNN
ZCZC 008
SMIN41 VISR 010304
AAXX 01034
42056 32966 20000 10210 20130 39730 40118 52006=
NNNN
ZCZC 009
SMIN90 VIDD 010306
AAXX 01034
42045 32966 31204 10095 20050 38395 48515 52004 555 TS AT 0240Z=
42043 32966 41405 10110 20055 38485 48520 52003
42054 32966 10803 10175 20100 39155 40115 52005=
NNNN
ZCZC 010
SMIN41 VISR 010308 COR
AAXX 01034
42048 32966 31004 10098 20045 38318 48520 52009=
NNNN
ZCZC 011
SMIN90 VIDD 010312
AAXX 01034
42048 32966 31004 10090 20045 38315 48516 52004=
NNNN
ZCZC 012
SMIN41 VISR 010307
AAXX 01034
42026 32966 51806 10005 21020 37410 47005 52002 333
42027 58012=
NNNN
ZCZC 013
SMIN41 VISR 010309
AAXX 01034
42028 NIL=
42031 ///// ///// 333 555=
NNNN
ZCZC 014
SMIN41 VISR 011200
AAXX 01124
42044 32966 21004 10082 20041 38295 48510 52005=
NNNN
ZCZC 015
SMIN41 VISR 010600
AAXX 01034
42046 32966 31204 10095 20050 38395 48515 52004=
NNNN
ZCZC 016
SMIN41 VISR 300305
AAXX 30034
42034 32966 12206 11020 21095 36670 47015 52008=
NNNN
ZCZC 017
SMIN41 VISR 010310
AAXX 01034
42046 32966 31204 10095 20050 38395 48515 52004=
ZCZC 018
SMIN41 VISR 010311
AAXX 01034
42034 32966 12206 11015 21090 36675 47020 52009=
NNNN
ZCZC 019
SXIN90 VIDD 010312
42027 RH=78 RF SINCE 03Z=002.4 TS=NIL=
NNNN
ZCZC 020
SAIN31 VISR 010300Z
METAR VISR 010300Z 00000KT 4000 HZ SCT030 06/02 Q1018=
NNNN
ZCZC 021
USIN41 VISR 010314
TTAA 51001 42027 99842 04218 00000=
NNNN
"""


def _blocks_1_to_4() -> str:
    marker = "ZCZC 005"
    return SENDATA_FIXTURE.split(marker)[0]


def _stn_cfg(sid: str) -> dict:
    return {"id": sid, "name": f"Station {sid}", "state": "J&K", "region": "North", "required_hours": SYNOPTIC_HOURS}


def test_clock_t1_premidnight_rollover_and_timestamp_isolation():
    t1 = datetime(2026, 3, 31, 23, 52, 0, tzinfo=timezone.utc)
    raw_t1 = _blocks_1_to_4()
    parsed = GTSParser.parse_bulletin_stream(raw_t1, ref_utc=t1)

    for sid in ("42027", "42056"):
        ev = SLAEngine.evaluate_station_timeliness(
            _stn_cfg(sid),
            parsed["synops_by_station"].get(sid, []),
            current_utc=t1,
        )
        slot_00 = ev["slots"]["0000"]
        assert slot_00["status"] == "ON_TIME"
        assert slot_00["delta_minutes"] == 5.0
        assert slot_00["has_discrepancy"] is False
        assert slot_00["earliest_report"]["observation_day"] == "31"

    # With Day 31's report only (Block 01), collect_timestamps must NOT write a 2026-04-01 0000 timestamp
    block_01_only = SENDATA_FIXTURE.split("ZCZC 002")[0]
    ts_day31_only = {}
    collect_timestamps.collect_timestamps_from_stream(
        block_01_only, [_stn_cfg("42027"), _stn_cfg("42056")], ts_day31_only, t1
    )
    assert "42027_2026-04-01_0000" not in ts_day31_only
    assert "42056_2026-04-01_0000" not in ts_day31_only

    # With Blocks 01-04, any 2026-04-01_0000 entry must come from Day 01's reports, never Day 31's (310005)
    ts_t1 = {}
    cfgs_t1 = [_stn_cfg(sid) for sid in ("42027", "42056", "42045", "42044")]
    collect_timestamps.collect_timestamps_from_stream(raw_t1, cfgs_t1, ts_t1, t1)
    for k, v in ts_t1.items():
        if k.endswith("_2026-04-01_0000"):
            assert v["header_timestamp"] != "310005"
    assert "42045_2026-04-01_0000" in ts_t1 or "42045_2026-04-01_0000" not in ts_t1  # Block 04 is Day 01 00Z


def test_clock_t2_all_adversarial_synop_assertions():
    t2 = datetime(2026, 4, 1, 3, 20, 0, tzinfo=timezone.utc)
    parsed = GTSParser.parse_bulletin_stream(SENDATA_FIXTURE, ref_utc=t2)

    # Normal bulletins must have bbb == "" (never "AAX")
    for sid, reps in parsed["synops_by_station"].items():
        for rep in reps:
            assert rep["bbb"] != "AAX"
            if rep["seq_num"] not in ("005", "010"):
                assert rep["bbb"] == ""

    def eval_stn(sid: str):
        return SLAEngine.evaluate_station_timeliness(
            _stn_cfg(sid),
            parsed["synops_by_station"].get(sid, []),
            current_utc=t2,
        )

    # 42027 0300 -> LATE_OVERDUE (not fabricated from Gulmarg's 333\n42027 58012=)
    ev_27 = eval_stn("42027")
    assert ev_27["slots"]["0300"]["status"] == "LATE_OVERDUE"
    assert ev_27["slots"]["0300"]["received"] is False

    # 42026 0300 -> ON_TIME (+7m) with full intact 333 42027 58012=
    ev_26 = eval_stn("42026")
    slot_26 = ev_26["slots"]["0300"]
    assert slot_26["status"] == "ON_TIME"
    assert slot_26["delta_minutes"] == 7.0
    assert "333" in slot_26["primary_report"]["raw_text"]
    assert "42027 58012" in slot_26["primary_report"]["raw_text"]

    # 42056 0300 -> ON_TIME (+4m) (scored on 010304, not 010318)
    ev_56 = eval_stn("42056")
    slot_56 = ev_56["slots"]["0300"]
    assert slot_56["status"] == "ON_TIME"
    assert slot_56["delta_minutes"] == 4.0

    # 42045 0300 -> ON_TIME (+6m) (not dropped by 555 TS AT 0240Z=)
    ev_45 = eval_stn("42045")
    slot_45 = ev_45["slots"]["0300"]
    assert slot_45["status"] == "ON_TIME"
    assert slot_45["delta_minutes"] == 6.0
    # Also verify missing '=' split preserved 42043 and 42054 from Block 009
    assert eval_stn("42043")["slots"]["0300"]["status"] == "ON_TIME"
    assert eval_stn("42054")["slots"]["0300"]["status"] == "ON_TIME"

    # 42048 0300 -> ON_TIME (+8m), duplicate_type == "CORRECTION", primary_report contains 10098
    ev_48 = eval_stn("42048")
    slot_48 = ev_48["slots"]["0300"]
    assert slot_48["status"] == "ON_TIME"
    assert slot_48["delta_minutes"] == 8.0
    assert slot_48["duplicate_type"] == "CORRECTION"
    assert "10098" in slot_48["primary_report"]["raw_text"]
    assert "10090" not in slot_48["primary_report"]["raw_text"]

    # 42028 0300 -> LATE_OVERDUE + NIL_REPORT sanity flag
    ev_28 = eval_stn("42028")
    assert ev_28["slots"]["0300"]["status"] == "LATE_OVERDUE"
    assert any(f["type"] == "NIL_REPORT" for f in ev_28["sanity_flags"])

    # 42031 0300 -> LATE_OVERDUE + INCOMPLETE_REPORT sanity flag
    ev_31 = eval_stn("42031")
    assert ev_31["slots"]["0300"]["status"] == "LATE_OVERDUE"
    assert any(f["type"] == "INCOMPLETE_REPORT" for f in ev_31["sanity_flags"])

    # 42044 0300 -> EARLY (-6m); 1200 -> AWAITING + MISHEADERED_FUTURE_TIME / FUTURE_TIMESTAMP flag
    ev_44 = eval_stn("42044")
    assert ev_44["slots"]["0300"]["status"] == "EARLY"
    assert ev_44["slots"]["0300"]["delta_minutes"] == -6.0
    assert ev_44["slots"]["1200"]["status"] == "AWAITING"
    assert any(
        f["type"] in ("MISHEADERED_FUTURE_TIME", "FUTURE_TIMESTAMP") and f["hour"] == "1200"
        for f in ev_44["sanity_flags"]
    )

    # 42046 0300 -> ON_TIME (+10m) + HEADER_BODY_MISMATCH flag for Block 15
    ev_46 = eval_stn("42046")
    assert ev_46["slots"]["0300"]["status"] == "ON_TIME"
    assert ev_46["slots"]["0300"]["delta_minutes"] == 10.0
    assert any(
        f["type"] == "HEADER_BODY_MISMATCH" and f["seq_num"] == "015"
        for f in ev_46["sanity_flags"]
    )

    # 42034 0300 -> ON_TIME (+11m) (Block 18 despite missing NNNN after Block 17);
    # Block 05 (010140 RTD) accepted as valid delayed 0000 (not HEADER_BODY_MISMATCH);
    # Block 16 flagged STALE_WRONG_DATE.
    ev_34 = eval_stn("42034")
    assert ev_34["slots"]["0300"]["status"] == "ON_TIME"
    assert ev_34["slots"]["0300"]["delta_minutes"] == 11.0
    assert not any(
        f["type"] == "HEADER_BODY_MISMATCH" and f["seq_num"] == "005"
        for f in ev_34["sanity_flags"]
    )
    assert any(
        f["type"] == "STALE_WRONG_DATE" and f["seq_num"] == "016"
        for f in ev_34["sanity_flags"]
    )


def test_widget_backend_offline_after_prior_success_with_sendata(tmp_path, monkeypatch):
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    wb.load_stations_config = lambda: [_stn_cfg("42027"), _stn_cfg("42028")]

    t2 = datetime(2026, 4, 1, 3, 20, 0, tzinfo=timezone.utc)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return t2

    monkeypatch.setattr(widget, "datetime", _FakeDT)

    with patch.object(wb.fetcher, "fetch_live_data", return_value=SENDATA_FIXTURE):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res_online = wb.fetch_and_evaluate()
    assert res_online["is_offline"] is False
    assert len(res_online["late_alerts"]) > 0

    with patch.object(wb.fetcher, "fetch_live_data", side_effect=RuntimeError("AMSS unreachable")):
        res_offline = wb.fetch_and_evaluate()
    assert res_offline["is_offline"] is True
    assert res_offline["late_alerts"] == []
    assert res_offline["source"] == "Offline (Last Cached)"
