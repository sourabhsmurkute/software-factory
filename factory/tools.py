"""Repo-sandboxed file and shell tools. Every path is resolved against ROOT and refused if it escapes."""
import logging
import os
import re
import subprocess
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "env", "build", "dist", "target", "out", "__pycache__",
             ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".next", ".idea", ".vscode", "coverage"}
ROOT = Path(".").resolve()
LOG = logging.getLogger("factory")
SECRETS: list[str] = [v for k in ("DATABASE_URL", "LLM_API_KEY", "REPORT_TOKEN", "GITHUB_TOKEN")
                     if len(v := os.getenv(k, "")) > 6]  # masked in every log line and output


def mask(text: str) -> str:
    for secret in SECRETS:
        text = text.replace(secret, "***")
    return text


def set_root(path: str) -> None:
    global ROOT
    ROOT = Path(path).resolve()


def _safe(rel: str) -> Path:
    p = (ROOT / rel).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise ValueError(f"Refusing path outside repo: {rel}")
    return p


def read_file(rel: str, max_chars: int = 20000) -> str:
    p = _safe(rel)
    if not p.is_file():
        return ""
    text = p.read_text(encoding="utf-8", errors="replace")
    return text if len(text) <= max_chars else text[:max_chars] + "\n...[truncated]"


def list_dir(rel: str = ".", max_files: int = 400) -> list[str]:
    """Return repo-relative file paths (posix style), skipping vendored/build dirs."""
    out = []
    for p in sorted(_safe(rel).rglob("*")):
        parts = p.relative_to(ROOT).parts
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in parts) or not p.is_file():
            continue
        out.append(p.relative_to(ROOT).as_posix())
        if len(out) >= max_files:
            break
    return out


def grep(pattern: str, rel: str = ".", max_hits: int = 50) -> list[str]:
    rx, hits = re.compile(pattern), []
    for f in list_dir(rel):
        for i, line in enumerate(read_file(f).splitlines(), 1):
            if rx.search(line):
                hits.append(f"{f}:{i}: {line.strip()[:200]}")
                if len(hits) >= max_hits:
                    return hits
    return hits


def write_file(rel: str, content: str) -> None:
    p = _safe(rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    LOG.info("wrote %s (%d chars)", rel, len(content))


def run_cmd(cmd: str, timeout: int = 600) -> tuple[int, str]:
    """Run a shell command with cwd locked to the repo. Returns (exit_code, combined output)."""
    if not cmd or not cmd.strip():
        return 0, "(no command)"
    try:
        r = subprocess.run(cmd, shell=True, cwd=ROOT, capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace",
                           env={**os.environ, "CI": "true"})  # CI=true: jest/vitest/CRA run once, no watch mode
        LOG.info("cmd exit=%s: %s", r.returncode, mask(cmd)[:200])
        return r.returncode, mask((r.stdout or "") + (r.stderr or ""))
    except subprocess.TimeoutExpired as e:
        LOG.warning("cmd TIMEOUT %ss: %s", timeout, mask(cmd)[:200])
        return 124, mask(f"TIMEOUT after {timeout}s\n{e.stdout or ''}")


def start_bg(cmd: str, log_file: Path) -> subprocess.Popen:
    """Start a long-running command (e.g. the app's dev server) in the repo, output to log_file."""
    LOG.info("start background: %s", mask(cmd)[:200])
    out = log_file.open("w", encoding="utf-8")
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    return subprocess.Popen(cmd, shell=True, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, creationflags=flags,
                            env={**os.environ, "CI": "true", "BROWSER": "none"}, start_new_session=os.name != "nt")


def stop_bg(proc: subprocess.Popen) -> None:
    """Kill the background command and all its children."""
    if os.name == "nt":
        subprocess.run(f"taskkill /F /T /PID {proc.pid}", shell=True, capture_output=True)
    else:
        import signal
        os.killpg(proc.pid, signal.SIGTERM)
