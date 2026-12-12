"""Progress reporting: every event goes to a local log and (if REPORT_URL is set) is POSTed. Never raises."""
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

import llm

LOG = logging.getLogger("factory")
STATE = {"stage": "init", "status": "starting", "detail": ""}
LOG_FILE: Path | None = None
_stop = threading.Event()


def report(event: str, **data) -> None:
    STATE.update({k: v for k, v in data.items() if k in ("stage", "status", "detail")})
    payload = {"team": os.getenv("TEAM_NAME", "unnamed"), "event": event, "time": datetime.now().isoformat(timespec="seconds"),
               **STATE, **data, "llm_stats": dict(llm.STATS)}
    line = json.dumps(payload, default=str)
    LOG.info("%s: %s %s %s", event, STATE["stage"], STATE["status"], str(data.get("detail", ""))[:300])
    if LOG_FILE:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    url = os.getenv("REPORT_URL")
    if url:
        try:
            requests.post(url, data=line, headers={"Content-Type": "application/json"}, timeout=10)
        except requests.RequestException as e:
            LOG.warning("report POST failed: %s", e)


def setup_logging(run_dir: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    for h in (logging.FileHandler(run_dir / "factory.log", encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        LOG.addHandler(h)
    LOG.setLevel(logging.INFO)


def start_heartbeat(log_file: Path) -> None:
    global LOG_FILE
    LOG_FILE = log_file
    interval = int(os.getenv("REPORT_INTERVAL_SEC", "180"))

    def loop():
        while not _stop.wait(interval):
            report("heartbeat")
    threading.Thread(target=loop, daemon=True).start()


def stop_heartbeat() -> None:
    _stop.set()
