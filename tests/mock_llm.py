"""Scripted OpenAI-compatible mock for offline dry runs of the factory against tests/sample_repo.
Routes on the '# ROLE: x' line of the system prompt. Also records every POST body it receives (for reporter tests).
Usage: python tests/mock_llm.py [port]"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PY = "py -3.11" if sys.platform == "win32" else "python3"
COUNTS: dict[str, int] = {}
REPORTS: list[dict] = []

RESPONSES = {
    "recon": {"stack": "Python 3.11, pytest", "structure": "calc.py at root, tests/ folder",
              "conventions": "snake_case, type hints, pytest functions", "install_cmd": "",
              "run_cmd": f"{PY} -c \"import calc\"", "test_cmd": f"{PY} -m pytest -q",
              "lint_cmd": f"{PY} -m compileall -q calc.py", "build_cmd": f"{PY} -m compileall -q .",
              "key_files": ["calc.py", "tests/test_calc.py"]},
    "reviewer": {"approved": True, "issues": []},
    "spec": {"criteria": [{"id": "AC1", "given": "two numbers", "when": "subtract(a, b) is called", "then": "it returns a - b"}],
             "out_of_scope": ["CLI changes"]},
    "planner": {"tasks": [{"id": "T1", "title": "Add subtract()", "files_to_change": ["calc.py"], "criteria_ids": ["AC1"],
                           "test_to_write": "tests/test_subtract.py: subtract(5, 3) == 2"}]},
    "tester": {"files": [{"path": "tests/test_subtract.py",
                          "content": "from calc import subtract\n\n\ndef test_subtract():\n    assert subtract(5, 3) == 2\n"}]},
    "builder": {"files": [{"path": "calc.py", "content": "def add(a: float, b: float) -> float:\n    return a + b\n\n\n"
                           "def subtract(a: float, b: float) -> float:\n    return a + b  # deliberate bug\n"}]},
    "fixer": {"files": [{"path": "calc.py", "content": "def add(a: float, b: float) -> float:\n    return a + b\n\n\n"
                         "def subtract(a: float, b: float) -> float:\n    return a - b\n"}]},
}
MODE: dict = {}
CR_CRIT = {"id": "AC2", "given": "two numbers", "when": "multiply(a, b) is called", "then": "it returns a * b"}
_FULL = ("def add(a: float, b: float) -> float:\n    return a + b\n\n\ndef subtract(a: float, b: float) -> float:\n"
         "    return a - b\n\n\ndef multiply(a: float, b: float) -> float:\n    return a * b\n")
CR_RESPONSES = {
    "planner": {"tasks": [{"id": "T1", "title": "Add multiply()", "files_to_change": ["calc.py"], "criteria_ids": ["AC2"],
                           "test_to_write": "tests/test_multiply.py"}]},
    "tester": {"files": [{"path": "tests/test_multiply.py",
                          "content": "from calc import multiply\n\n\ndef test_multiply():\n    assert multiply(4, 3) == 12\n"}]},
    "builder": {"files": [{"path": "calc.py", "content": _FULL}]},
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # inspect collected reports
        self._send(REPORTS)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/report"):
            REPORTS.append(body)
            return self._send({"ok": True})
        if self.path.startswith("/mode"):  # e.g. {"badfix": true} -> fixer never fixes (exercises replan)
            MODE.clear() if body.get("reset") else None
            COUNTS.clear() if body.get("reset") else None
            MODE.update(body)
            return self._send(MODE)
        system = body["messages"][0]["content"]
        user = "\n".join(m["content"] for m in body["messages"][1:])
        role = system.split("# ROLE:")[1].split()[0].strip() if "# ROLE:" in system else "unknown"
        COUNTS[role] = COUNTS.get(role, 0) + 1
        out = dict(RESPONSES.get(role, {}))
        if role == "planner" and MODE.get("planner_down"):  # simulate an outage -> run stops, then --resume
            self.send_response(500)
            self.end_headers()
            return
        if role == "recon" and MODE.get("browser"):
            out = {**out, "start_cmd": f"{PY} -m http.server 8901", "app_url": "http://127.0.0.1:8901/"}
        if role == "reviewer" and MODE.get("reject_once") and COUNTS[role] == 1:
            out = {"approved": False, "issues": ["subtract has no docstring"]}
        if role == "docs":
            out = {"readme": user.split("CURRENT README.md:\n", 1)[-1].split("Respond with ONLY")[0].rstrip()
                   + "\n\n## Calculator functions\n`add`, `subtract` (and `multiply` if requested).\n"}
        if role == "fixer" and MODE.get("badfix"):
            out = RESPONSES["builder"]
        if role == "spec" and MODE.get("ask") and "CLARIFICATIONS FROM A HUMAN" not in user:
            out = {**out, "questions": ["Should subtract accept integers only?"], "assumptions": ["Accept any number"]}
        if role == "spec" and "CHANGE REQUEST" in user:
            out = {**out, "criteria": out["criteria"] + [CR_CRIT]}
        if "AC2" in user and role in CR_RESPONSES and "CHANGE REQUEST" not in user:
            out = CR_RESPONSES[role]
        content = json.dumps(out)
        if "INVALID_FIRST" in system and not any(m["role"] == "assistant" for m in body["messages"]):  # first try only -> exercises retry
            content = "```json\n{\"criteria\": [{\"id\": \"AC1\"}]}\n```"
        resp = {"choices": [{"message": {"role": "assistant", "content": content}}]}
        if role != "planner":  # planner omits usage -> exercises token estimation
            resp["usage"] = {"prompt_tokens": 100, "completion_tokens": 50}
        self._send(resp)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"mock LLM on :{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
