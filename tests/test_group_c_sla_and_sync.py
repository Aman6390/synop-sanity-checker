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


def test_startup_backfill_batch_cron_and_verified_live_transition(tmp_path, monkeypatch):
    from unittest.mock import patch
    import widget

    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    wb.load_stations_config = lambda: [
        {"id": "42027", "name": "Srinagar", "state": "J&K", "required_hours": ["0300", "0600", "0900"]}
    ]

    # Pre-seed an unverified batch cron snapshot (3 stations at +46.9m) and legacy +85m startup entry
    for sid in ("42027", "42034", "42044"):
        wb.sync_mgr.timestamps[f"{sid}_2026-12-08_0300"] = {
            "station_id": sid,
            "date_utc": "2026-12-08",
            "hour": "0300",
            "first_seen_utc": "2026-12-08T03:46:55+00:00",
            "delta_minutes": 46.9,
            "source": "github_actions_live",
        }
    wb.sync_mgr.timestamps["42027_2026-12-08_0600"] = {
        "station_id": "42027",
        "date_utc": "2026-12-08",
        "hour": "0600",
        "first_seen_utc": "2026-12-08T07:25:00+00:00",
        "delta_minutes": 85.0,
        "source": "amss_live_seen",
    }

    assert wb.sync_mgr.is_verified_live_entry(wb.sync_mgr.timestamps["42027_2026-12-08_0300"]) is False
    assert wb.sync_mgr.is_verified_live_entry(wb.sync_mgr.timestamps["42027_2026-12-08_0600"]) is False

    # 1. Startup poll at 09:16 UTC: 03Z & 06Z present with nominal headers, 09Z not yet present
    t_poll1 = datetime(2026, 12, 8, 9, 16, tzinfo=timezone.utc)

    class _FakeDT1(datetime):
        @classmethod
        def now(cls, tz=None):
            return t_poll1

    raw_poll1 = (
        "ZCZC 003\nSIIN90 VISR 080300\nAAXX 08034\n42027 32596 61801 11014 21028=\nNNNN\n"
        "ZCZC 020\nSMIN90 VISR 080600\nAAXX 08064\n42027 32596 22302 10066 21053=\nNNNN\n"
    )
    monkeypatch.setattr(widget, "datetime", _FakeDT1)
    with patch.object(wb.fetcher, "fetch_live_data", return_value=raw_poll1):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res1 = wb.fetch_and_evaluate()

    st1 = res1["stations"][0]
    s03 = next(s for s in st1["slots"] if s["hour"] == "0300")
    s06 = next(s for s in st1["slots"] if s["hour"] == "0600")
    s09 = next(s for s in st1["slots"] if s["hour"] == "0900")
    assert s03["status"] == "ON_TIME" and s03["first_seen_time"] == ""
    assert s06["status"] == "ON_TIME" and s06["first_seen_time"] == ""
    assert s09["status"] == "LATE_OVERDUE"

    # 2. Live poll at 09:24 UTC: 09Z arrives with nominal 080900 header -> must score LATE (+24m)
    t_poll2 = datetime(2026, 12, 8, 9, 24, tzinfo=timezone.utc)

    class _FakeDT2(datetime):
        @classmethod
        def now(cls, tz=None):
            return t_poll2

    raw_poll2 = raw_poll1 + "ZCZC 039\nSIIN90 VISR 080900\nAAXX 08094\n42027 32596 32301 10098 21032=\nNNNN\n"
    monkeypatch.setattr(widget, "datetime", _FakeDT2)
    with patch.object(wb.fetcher, "fetch_live_data", return_value=raw_poll2):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res2 = wb.fetch_and_evaluate()

    st2 = res2["stations"][0]
    s09_after = next(s for s in st2["slots"] if s["hour"] == "0900")
    assert s09_after["status"] == "LATE"
    assert s09_after["first_seen_time"] == "09:24:00 UTC"
    assert s09_after["first_seen_delta"] == 24.0
    assert any(a["station_id"] == "42027" and a["hour"] == "0900" and a["status"] == "LATE" for a in res2["late_alerts"])

    # 3. collect_timestamps without prior run at +46.9m marks snapshot as verified_live=False
    ts_col = {}
    collect_timestamps.collect_timestamps_from_stream(
        raw_poll1,
        [{"id": "42027", "name": "Srinagar", "required_hours": ["0300"]}],
        ts_col,
        datetime(2026, 12, 8, 3, 46, 55, tzinfo=timezone.utc),
        prev_updated_utc=None,
    )
    assert ts_col["42027_2026-12-08_0300"]["verified_live"] is False
    assert ts_col["42027_2026-12-08_0300"]["source"] == "github_actions_snapshot"


def test_delayed_batch_cron_at_0000_does_not_self_verify_remaining_stations(tmp_path, monkeypatch):
    from unittest.mock import patch
    import widget

    raw_00z = (
        "ZCZC 001\nSMIN90 VISR 090000\nAAXX 09004\n"
        "42027 32596 41504 10042 20018=\n"
        "42056 32966 20000 10185 20120=\n"
        "42045 32966 31202 10060 20030=\n"
        "NNNN\n"
    )
    cfgs = [
        {"id": "42027", "name": "Srinagar", "state": "J&K", "required_hours": ["0000"]},
        {"id": "42056", "name": "Jammu", "state": "J&K", "required_hours": ["0000"]},
        {"id": "42045", "name": "Banihal", "state": "J&K", "required_hours": ["0000"]},
    ]

    # 1. Delayed batch cron (+76.9m) with no prior 0000 poll must mark ALL stations as unverified snapshot
    ts_batch = {}
    collect_timestamps.collect_timestamps_from_stream(
        raw_00z,
        cfgs,
        ts_batch,
        datetime(2026, 12, 9, 1, 16, 55, tzinfo=timezone.utc),
        prev_updated_utc=None,
    )
    for sid in ("42027", "42056", "42045"):
        entry = ts_batch[f"{sid}_2026-12-09_0000"]
        assert entry["verified_live"] is False
        assert entry["source"] == "github_actions_snapshot"

    # 2. Genuine incremental arrival: 42027 seen on-time (+5m), then 42056 arrives at +25m
    ts_inc = {}
    raw_early = "ZCZC 001\nSMIN90 VISR 090000\nAAXX 09004\n42027 32596 41504 10042 20018=\nNNNN\n"
    collect_timestamps.collect_timestamps_from_stream(
        raw_early,
        cfgs,
        ts_inc,
        datetime(2026, 12, 9, 0, 5, 0, tzinfo=timezone.utc),
        prev_updated_utc=None,
    )
    assert ts_inc["42027_2026-12-09_0000"]["verified_live"] is True

    collect_timestamps.collect_timestamps_from_stream(
        raw_00z,
        cfgs,
        ts_inc,
        datetime(2026, 12, 9, 0, 25, 0, tzinfo=timezone.utc),
        prev_updated_utc=datetime(2026, 12, 9, 0, 5, 0, tzinfo=timezone.utc),
    )
    assert ts_inc["42056_2026-12-09_0000"]["verified_live"] is True
    assert ts_inc["42056_2026-12-09_0000"]["source"] == "github_actions_live"

    # 3. Widget TimestampSyncManager must reject legacy/remote poisoned github_actions_live batch entries
    #    even when verified_live=True is present (both >=3-station 00Z and 2-station 15Z batches)
    monkeypatch.setattr(widget, "get_app_data_file", lambda name: str(tmp_path / name))
    wb = widget.WidgetBackend()
    wb.load_stations_config = lambda: [
        {"id": "42027", "name": "Srinagar", "state": "J&K", "required_hours": ["0000", "1500"]},
        {"id": "42056", "name": "Jammu", "state": "J&K", "required_hours": ["0000", "1500"]},
        {"id": "42045", "name": "Banihal", "state": "J&K", "required_hours": ["0000"]},
    ]
    wb.sync_mgr.timestamps = {
        "42027_2026-12-09_0000": {
            "station_id": "42027", "date_utc": "2026-12-09", "hour": "0000",
            "first_seen_utc": "2026-12-09T01:16:55+00:00", "delta_minutes": 76.9,
            "verified_live": False, "source": "github_actions_snapshot",
        },
        "42056_2026-12-09_0000": {
            "station_id": "42056", "date_utc": "2026-12-09", "hour": "0000",
            "first_seen_utc": "2026-12-09T01:16:55+00:00", "delta_minutes": 76.9,
            "verified_live": True, "source": "github_actions_live",
        },
        "42045_2026-12-09_0000": {
            "station_id": "42045", "date_utc": "2026-12-09", "hour": "0000",
            "first_seen_utc": "2026-12-09T01:16:55+00:00", "delta_minutes": 76.9,
            "verified_live": True, "source": "github_actions_live",
        },
        # 2-station 1500 UTC batch (only 42027 & 42056 schedule 1500)
        "42027_2026-12-09_1500": {
            "station_id": "42027", "date_utc": "2026-12-09", "hour": "1500",
            "first_seen_utc": "2026-12-09T15:43:40+00:00", "delta_minutes": 43.7,
            "verified_live": False, "source": "github_actions_snapshot",
        },
        "42056_2026-12-09_1500": {
            "station_id": "42056", "date_utc": "2026-12-09", "hour": "1500",
            "first_seen_utc": "2026-12-09T15:43:40+00:00", "delta_minutes": 43.7,
            "verified_live": True, "source": "github_actions_live",
        },
    }
    assert wb.sync_mgr.is_verified_live_entry(wb.sync_mgr.timestamps["42056_2026-12-09_0000"]) is False
    assert wb.sync_mgr.is_verified_live_entry(wb.sync_mgr.timestamps["42045_2026-12-09_0000"]) is False
    assert wb.sync_mgr.is_verified_live_entry(wb.sync_mgr.timestamps["42056_2026-12-09_1500"]) is False

    # Genuine late entry (when 42027 was seen earlier at +5m) stays verified
    wb.sync_mgr.timestamps["42027_2026-12-09_0300"] = {
        "station_id": "42027", "date_utc": "2026-12-09", "hour": "0300",
        "first_seen_utc": "2026-12-09T03:05:00+00:00", "delta_minutes": 5.0,
        "verified_live": True, "source": "github_actions_live",
    }
    wb.sync_mgr.timestamps["42056_2026-12-09_0300"] = {
        "station_id": "42056", "date_utc": "2026-12-09", "hour": "0300",
        "first_seen_utc": "2026-12-09T03:25:00+00:00", "delta_minutes": 25.0,
        "verified_live": True, "source": "github_actions_live",
    }
    assert wb.sync_mgr.is_verified_live_entry(wb.sync_mgr.timestamps["42056_2026-12-09_0300"]) is True

    raw_both = raw_00z + (
        "ZCZC 002\nSIIN90 VISR 091500\nAAXX 09154\n"
        "42027 32596 41504 10042 20018=\n"
        "42056 32966 20000 10185 20120=\n"
        "NNNN\n"
    )
    t_eval = datetime(2026, 12, 9, 16, 50, 0, tzinfo=timezone.utc)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return t_eval

    monkeypatch.setattr(widget, "datetime", _FakeDT)
    with patch.object(wb.fetcher, "fetch_live_data", return_value=raw_both):
        with patch.object(wb.sync_mgr, "fetch_remote", return_value=None):
            res = wb.fetch_and_evaluate()

    assert res["late_alerts"] == []
    for st in res["stations"]:
        assert st["overall_status"] == "ALL_NORMAL"
        for sl in st["slots"]:
            if sl["status"] != "NOT_SCHEDULED":
                assert sl["status"] == "ON_TIME"


def test_empty_window_poll_heartbeat_verifies_late_arrival(tmp_path, monkeypatch):
    import json
    from unittest.mock import patch

    cfg_path = tmp_path / "stations_config.json"
    out_path = tmp_path / "shared_timestamps.json"
    cfg_path.write_text(
        json.dumps({"stations": [{"id": "42027", "name": "Srinagar", "required_hours": ["0600"]}]}),
        encoding="utf-8",
    )
    out_path.write_text(
        json.dumps({"schema_version": 1, "updated_utc": "2026-12-10T03:10:00+00:00", "station_timestamps": {}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(collect_timestamps, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(collect_timestamps, "OUTPUT_PATH", str(out_path))

    # 1. Poll at 06:08 UTC when zero stations have reported yet -> writes last_poll_utc heartbeat
    t_empty = datetime(2026, 12, 10, 6, 8, 0, tzinfo=timezone.utc)

    class _FakeDT1(datetime):
        @classmethod
        def now(cls, tz=None):
            return t_empty

    monkeypatch.setattr(collect_timestamps, "datetime", _FakeDT1)
    with patch.object(collect_timestamps.AMSSFetcher, "fetch_live_data", return_value=""):
        assert collect_timestamps.main() == 0

    saved1 = json.loads(out_path.read_text(encoding="utf-8"))
    assert saved1["last_poll_utc"] == t_empty.isoformat()
    assert saved1["station_timestamps"] == {}

    # 2. First arrival lands at 06:22 UTC (+22m late) -> verified_live=True thanks to last_poll_utc heartbeat
    t_late = datetime(2026, 12, 10, 6, 22, 0, tzinfo=timezone.utc)

    class _FakeDT2(datetime):
        @classmethod
        def now(cls, tz=None):
            return t_late

    raw_late = "ZCZC 001\nSMIN90 VISR 100600\nAAXX 10064\n42027 32596 41504 10042 20018=\nNNNN\n"
    monkeypatch.setattr(collect_timestamps, "datetime", _FakeDT2)
    with patch.object(collect_timestamps.AMSSFetcher, "fetch_live_data", return_value=raw_late):
        assert collect_timestamps.main() == 0

    saved2 = json.loads(out_path.read_text(encoding="utf-8"))
    entry = saved2["station_timestamps"]["42027_2026-12-10_0600"]
    assert entry["verified_live"] is True
    assert entry["source"] == "github_actions_live"
    assert entry["delta_minutes"] == 22.0
