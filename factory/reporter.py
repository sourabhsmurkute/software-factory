"""Live status reporting. Sends `pipeline` at the start, a `heartbeat` every 60s from its own thread (so it keeps
going while an agent is busy), `stage_change` the moment stage or status changes, `human_intervention` and
`artifact` when they happen, and `done` at the end. Every event is also logged locally. Never raises."""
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
STAGES = ["clone", "recon", "spec", "clarify", "plan", "build", "review", "ship", "browser", "docs"]
STATE = {"stage": "clone", "status": "working", "now": "starting", "progress": {"done": 0, "total": 0},
         "tests": {"passed": 0, "failed": 0}, "agents_active": 0, "human_interventions": 0, "links": {}}
EVENT_LOG: Path | None = None
_stop, _lock, _sent = threading.Event(), threading.RLock(), []


def update(**fields) -> None:
    """Change state silently; the next heartbeat carries it."""
    with _lock:
        STATE.update(fields)


def stage(name: str, now: str, status: str = "working") -> None:
    """Enter a stage. Sends stage_change straight away if stage or status changed."""
    with _lock:
        changed = (STATE["stage"], STATE["status"]) != (name, status)
        STATE.update(stage=name, status=status, now=now)
    LOG.info("[%s/%s] %s", name, status, now)
    if changed:
        send("stage_change")


def _payload(kind: str, message: str) -> dict:
    usage = {"llm_calls": llm.STATS["calls"], "by_model": [
        {"model": os.getenv("LLM_MODEL", "unknown"), "input_tokens": llm.STATS["prompt_tokens"],
         "output_tokens": llm.STATS["completion_tokens"]}]}
    with _lock:
        p = {"type": kind, "stages": STAGES, **json.loads(json.dumps(STATE)), "usage": usage}
    p["now"] = str(p["now"])[:200]
    if message:
        p["message"] = message[:300]
    return p


def send(kind: str, message: str = "") -> None:
    """kind: pipeline | heartbeat | stage_change | human_intervention | artifact | done."""
    payload = _payload(kind, message)
    if kind not in ("heartbeat", "stage_change"):
        LOG.info("event %s: %s", kind, message)
    if EVENT_LOG:
        with _lock, EVENT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"), **payload}) + "\n")
    url = os.getenv("REPORT_URL")
    if not url:
        return
    with _lock:  # server limit is 30 a minute: drop optional events first, never pipeline/done
        now = time.time()
        _sent[:] = [t for t in _sent if now - t < 60]
        if len(_sent) >= 27 and kind not in ("pipeline", "done", "human_intervention"):
            return
        _sent.append(now)
    try:
        r = requests.post(url, json=payload, timeout=5,
                          headers={"Authorization": f"Bearer {os.getenv('REPORT_TOKEN', '')}"})
        if r.status_code >= 300:
            LOG.warning("report %s -> HTTP %s %s", kind, r.status_code, r.text[:300])
    except Exception as e:  # never crash the factory over a report
        LOG.warning("report %s failed: %s", kind, e)


def setup_logging(run_dir: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    for h in (logging.FileHandler(run_dir / "factory.log", encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        LOG.addHandler(h)
    LOG.setLevel(logging.INFO)


def start(run_dir: Path) -> None:
    global EVENT_LOG
    EVENT_LOG = run_dir / "events.jsonl"
    send("pipeline")
    interval = int(os.getenv("REPORT_INTERVAL_SEC", "60"))

    def loop():
        while not _stop.wait(interval):
            send("heartbeat")
    threading.Thread(target=loop, daemon=True).start()


def done(message: str) -> None:
    """Compulsory final event. Heartbeats keep running (status done) in case we watch for more issues."""
    update(status="done", agents_active=0, now=message)
    send("done", message)
