"""Real-browser check: start the app, wait for it, screenshot each screen with Playwright, run the e2e tests."""
import time
from pathlib import Path

import requests

import tools


def wait_for(url: str, timeout: int = 180) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(url, timeout=5).status_code < 500:
                return True
        except requests.RequestException:
            pass
        time.sleep(2)
    return False


def check(start_cmd: str, app_url: str, routes: list[str], e2e_cmd: str, out_dir: Path) -> tuple[bool, str]:
    """Returns (ok, detail). Screenshots go to out_dir (inside factory-logs, so they are committed)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = tools.start_bg(start_cmd, out_dir / "app.log")
    lines, ok = [], True
    try:
        if not wait_for(app_url):
            return False, f"app did not answer at {app_url} within 180s; see {out_dir / 'app.log'}"
        for i, route in enumerate(["/"] + [r for r in routes if r != "/"], 1):
            url = app_url.rstrip("/") + "/" + route.lstrip("/")
            shot = out_dir / f"{i:02d}-{route.strip('/').replace('/', '_') or 'home'}.png"
            code, out = tools.run_cmd(f'npx -y playwright screenshot --full-page --wait-for-timeout 2000 "{url}" "{shot}"',
                                      timeout=180)
            lines.append(f"screenshot {url}: {'ok' if code == 0 else 'FAILED ' + out[-200:]}")
            ok &= code == 0
        if e2e_cmd:
            code, out = tools.run_cmd(e2e_cmd, timeout=900)
            lines.append(f"e2e `{e2e_cmd}` exit {code}:\n{out[-1500:]}")
            ok &= code == 0
    finally:
        tools.stop_bg(proc)
    return ok, "\n".join(lines)
