import json
import os
import asyncio
from contextlib import asynccontextmanager
import tempfile
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional
from fastapi import FastAPI, HTTPException, BackgroundTasks, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

from gts_parser import GTSParser
from sla_engine import SLAEngine, SYNOPTIC_HOURS, HOUR_LABELS, get_synoptic_window_status
from fetcher import AMSSFetcher

@asynccontextmanager
async def lifespan(_app: FastAPI):
    with state_lock:
        load_stations_config()
    # Kick off initial fetch + poller asynchronously so /api/status responds immediately
    poller_task = asyncio.create_task(_initial_fetch_and_poll())
    try:
        yield
    finally:
        poller_task.cancel()
        try:
            await poller_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="IMD SYNOP Sanity & Timeliness Tracker API",
    description="Real-time monitoring and SLA validation for IMD surface synoptic weather observations.",
    version="1.0.0",
    lifespan=lifespan,
)

# Enable CORS for Vite frontend (local origins only)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8000",
        "http://localhost:8000",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "stations_config.json")
fetcher = AMSSFetcher()
state_lock = threading.RLock()
_fetch_lock = threading.Lock()

# Global state
state = {
    "parsed_data": {"synops_by_station": {}, "activity_by_station": {}, "total_bulletins": 0},
    "evaluated_stations": [],
    "stations_config": [],
    "poll_interval_seconds": 60,
    "use_dynamic_polling": True,
    "is_polling": True,
    "manual_override": False,
    "last_eval_time": None
}


def _atomic_write_json(path: str, data: Any) -> None:
    """Atomically persists JSON to disk using a same-directory temp file and os.replace."""
    parent_dir = os.path.dirname(os.path.abspath(path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent_dir or None)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def load_stations_config():
    with state_lock:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                state["stations_config"] = data.get("stations", [])
        else:
            state["stations_config"] = []


def save_stations_config():
    with state_lock:
        _atomic_write_json(CONFIG_PATH, {"stations": list(state["stations_config"])})


def evaluate_all_stations():
    with state_lock:
        load_stations_config()
        synops_by_station = state["parsed_data"].get("synops_by_station", {})
        now_utc = datetime.now(timezone.utc)
        evaluated = []

        for stn_cfg in state["stations_config"]:
            stn_id = stn_cfg["id"]
            stn_synops = synops_by_station.get(stn_id, [])
            eval_result = SLAEngine.evaluate_station_timeliness(
                station_config=stn_cfg,
                received_synops=stn_synops,
                current_utc=now_utc
            )
            evaluated.append(eval_result)

        state["evaluated_stations"] = evaluated
        state["last_eval_time"] = now_utc


def _refresh_eval_if_stale(now_utc: Optional[datetime] = None) -> None:
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    with state_lock:
        last_eval = state.get("last_eval_time")
        if last_eval is not None and (now_utc - last_eval).total_seconds() > 15:
            evaluate_all_stations()


def perform_fetch_and_eval():
    with _fetch_lock:
        try:
            raw_text = fetcher.fetch_live_data()
            parsed = GTSParser.parse_bulletin_stream(raw_text, ref_utc=datetime.now(timezone.utc))
            with state_lock:
                state["parsed_data"] = parsed
                evaluate_all_stations()
            return True, "Successfully fetched and evaluated."
        except Exception as e:
            # If fetch fails, try evaluating against last cached raw text or local dump if available
            with state_lock:
                has_synops = bool(state["parsed_data"].get("synops_by_station"))
            if not has_synops:
                dump_file = os.path.join(os.path.dirname(__file__), "..", "sendata_dump.txt")
                if os.path.exists(dump_file):
                    with open(dump_file, "r", encoding="utf-8") as f:
                        raw_text = f.read()
                    parsed = GTSParser.parse_bulletin_stream(raw_text)
                    with state_lock:
                        if not state["parsed_data"].get("synops_by_station"):
                            state["parsed_data"] = parsed
                            evaluate_all_stations()
            return False, str(e)


# Background Polling Loop
async def background_poller():
    while True:
        with state_lock:
            sleep_secs = state["poll_interval_seconds"]
            use_dyn = state["use_dynamic_polling"]
            should_poll = state["is_polling"] and not state["manual_override"]
        if use_dyn:
            window_info = get_synoptic_window_status()
            sleep_secs = window_info["target_poll_seconds"]

        if should_poll:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, perform_fetch_and_eval)
            except Exception:
                pass
        await asyncio.sleep(sleep_secs)


async def _initial_fetch_and_poll():
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, perform_fetch_and_eval)
    except Exception:
        pass
    with state_lock:
        sleep_secs = state["poll_interval_seconds"]
        use_dyn = state["use_dynamic_polling"]
    if use_dyn:
        sleep_secs = get_synoptic_window_status()["target_poll_seconds"]
    await asyncio.sleep(sleep_secs)
    await background_poller()


@app.get("/api/status")
def get_status():
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc + timedelta(hours=5, minutes=30)
    window_info = get_synoptic_window_status(now_utc)

    with state_lock:
        _refresh_eval_if_stale(now_utc)
        evaluated_stations = list(state["evaluated_stations"])
        total_bulletins = state["parsed_data"].get("total_bulletins", 0)
        use_dyn = state["use_dynamic_polling"]
        poll_secs = state["poll_interval_seconds"]
        is_polling = state["is_polling"]
        manual_override = state["manual_override"]

    # Summary counters
    total_stns = len(evaluated_stations)
    red_alerts = sum(1 for s in evaluated_stations if s["overall_severity"] == "red")
    pending_stations = sum(1 for s in evaluated_stations if s["overall_severity"] == "sky")
    yellow_alerts = sum(1 for s in evaluated_stations if s["overall_severity"] == "yellow")
    green_all = sum(1 for s in evaluated_stations if s["overall_severity"] == "green")

    total_missing_slots = sum(s["counts"]["missing"] for s in evaluated_stations)
    total_late_slots = sum(s["counts"]["late"] for s in evaluated_stations)
    total_on_time_slots = sum(s["counts"]["on_time"] for s in evaluated_stations)
    total_sanity_flags = sum(s.get("sanity_flag_count", len(s.get("sanity_flags", []))) for s in evaluated_stations)

    current_poll_rate = window_info["target_poll_seconds"] if use_dyn else poll_secs

    return {
        "status": fetcher.last_fetch_status,
        "last_fetch_time": fetcher.last_fetch_time.isoformat() if fetcher.last_fetch_time else None,
        "last_fetch_error": fetcher.last_fetch_error,
        "total_bytes": fetcher.total_bytes,
        "total_bulletins": total_bulletins,
        "total_stations_monitored": total_stns,
        "red_alert_stations": red_alerts,
        "pending_stations": pending_stations,
        "yellow_alert_stations": yellow_alerts,
        "green_stations": green_all,
        "total_missing_slots": total_missing_slots,
        "total_late_slots": total_late_slots,
        "total_on_time_slots": total_on_time_slots,
        "total_sanity_flags": total_sanity_flags,
        "server_time_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "server_time_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        "poll_interval_seconds": current_poll_rate,
        "use_dynamic_polling": use_dyn,
        "dynamic_window": window_info,
        "is_polling": is_polling,
        "manual_override": manual_override,
    }


@app.get("/api/stations")
def get_stations(region: Optional[str] = None, severity: Optional[str] = None):
    with state_lock:
        _refresh_eval_if_stale()
        results = list(state["evaluated_stations"])
    if region and region != "ALL":
        results = [s for s in results if s.get("region") == region or s.get("state") == region]
    if severity and severity != "ALL":
        results = [s for s in results if s.get("overall_severity") == severity]
    return {
        "stations": results,
        "hours_meta": HOUR_LABELS,
        "synoptic_hours": SYNOPTIC_HOURS
    }


@app.post("/api/fetch-now")
def trigger_fetch():
    with state_lock:
        state["manual_override"] = False
        state["is_polling"] = True
    success, msg = perform_fetch_and_eval()
    return {"success": success, "message": msg, "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/api/station/{station_id}/activity")
def get_station_activity(station_id: str, message_type: Optional[str] = None):
    with state_lock:
        activity_log = list(state["parsed_data"].get("activity_by_station", {}).get(station_id, []))
        stn_meta = next((s for s in state["stations_config"] if s["id"] == station_id), None)
    if message_type and message_type != "ALL":
        activity_log = [a for a in activity_log if a.get("type") == message_type]

    return {
        "station_id": station_id,
        "station_name": stn_meta["name"] if stn_meta else f"Station {station_id}",
        "total_records": len(activity_log),
        "records": activity_log
    }


class StationModel(BaseModel):
    id: str
    name: str
    state: str = ""
    region: str = "North"
    required_hours: List[str] = SYNOPTIC_HOURS


@app.post("/api/stations/config")
def update_stations_config(station: StationModel):
    station_dict = station.model_dump()
    with state_lock:
        for i, s in enumerate(state["stations_config"]):
            if s["id"] == station.id:
                state["stations_config"][i] = station_dict
                save_stations_config()
                evaluate_all_stations()
                return {"success": True, "action": "updated", "station": station_dict}

        state["stations_config"].append(station_dict)
        save_stations_config()
        evaluate_all_stations()
        return {"success": True, "action": "added", "station": station_dict}


@app.delete("/api/stations/config/{station_id}")
def delete_station(station_id: str):
    with state_lock:
        initial_len = len(state["stations_config"])
        state["stations_config"] = [s for s in state["stations_config"] if s["id"] != station_id]
        if len(state["stations_config"]) == initial_len:
            raise HTTPException(status_code=404, detail="Station not found")
        save_stations_config()
        evaluate_all_stations()
    return {"success": True, "station_id": station_id}


@app.post("/api/upload-bulletin")
def upload_bulletin_data(payload: Dict[str, str] = Body(...)):
    raw_content = payload.get("content", "")
    if not raw_content:
        raise HTTPException(status_code=400, detail="Empty content provided")
    parsed = GTSParser.parse_bulletin_stream(raw_content)
    with state_lock:
        state["parsed_data"] = parsed
        state["is_polling"] = False
        state["manual_override"] = True
        evaluate_all_stations()
    return {
        "success": True,
        "total_bulletins": parsed["total_bulletins"],
        "stations_found": len(parsed["synops_by_station"]),
        "is_polling": False,
        "manual_override": True,
    }


@app.post("/api/poll-settings")
def update_poll_settings(payload: Dict[str, Any] = Body(...)):
    with state_lock:
        if "interval" in payload:
            val = int(payload["interval"])
            if val in [60, 120, 180, 300]:
                state["poll_interval_seconds"] = val
        if "is_polling" in payload:
            is_polling_val = bool(payload["is_polling"])
            state["is_polling"] = is_polling_val
            if is_polling_val:
                state["manual_override"] = False
        if "use_dynamic_polling" in payload:
            state["use_dynamic_polling"] = bool(payload["use_dynamic_polling"])

        use_dyn = state["use_dynamic_polling"]
        poll_secs = state["poll_interval_seconds"]
        is_polling = state["is_polling"]
        manual_override = state["manual_override"]

    window_info = get_synoptic_window_status()
    current_poll_rate = window_info["target_poll_seconds"] if use_dyn else poll_secs

    return {
        "poll_interval_seconds": current_poll_rate,
        "is_polling": is_polling,
        "manual_override": manual_override,
        "use_dynamic_polling": use_dyn,
        "dynamic_window": window_info
    }

# Mount static files from frontend/dist if built
DIST_PATH = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")
if os.path.exists(DIST_PATH):
    app.mount("/assets", StaticFiles(directory=os.path.join(DIST_PATH, "assets")), name="assets")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        # Don't intercept API routes
        if full_path.startswith("api"):
            raise HTTPException(status_code=404, detail="Not Found")
        dist_real = os.path.realpath(DIST_PATH)
        cleaned_path = full_path.lstrip("/\\")
        if not cleaned_path:
            return FileResponse(os.path.join(dist_real, "index.html"))
        target_real = os.path.realpath(os.path.join(dist_real, cleaned_path))
        try:
            is_within_dist = os.path.commonpath([dist_real, target_real]) == dist_real
        except ValueError:
            is_within_dist = False
        if not is_within_dist:
            raise HTTPException(status_code=403, detail="Forbidden")
        if os.path.isfile(target_real):
            return FileResponse(target_real)
        return FileResponse(os.path.join(dist_real, "index.html"))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
