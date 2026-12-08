import os
import sys
import threading
import time
import urllib.request
import webbrowser
import uvicorn


def _open_browser_when_ready(
    status_url: str = "http://127.0.0.1:8000/api/status",
    app_url: str = "http://127.0.0.1:8000",
    timeout: float = 15.0,
) -> bool:
    """Polls the local server health endpoint up to timeout seconds before opening the browser."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(status_url, timeout=1) as resp:
                if resp.status == 200:
                    webbrowser.open(app_url)
                    return True
        except Exception:
            time.sleep(0.25)
    return False


if __name__ == "__main__":
    print("=" * 65)
    print("   IMD SYNOP Sanity & SLA Timeliness Monitor")
    print("   Ingesting from https://amssdelhi.gov.in/sendata/sendata.txt")
    print("   Starting backend server on http://127.0.0.1:8000 ...")
    print("=" * 65)

    # Open browser once the server is listening
    threading.Thread(target=_open_browser_when_ready, daemon=True).start()

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "backend"))
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
