"""Unit checks for llm/tools/reporter. Needs tests/mock_llm.py running on :8765."""
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "factory"))
os.environ.update(LLM_BASE_URL="http://127.0.0.1:8765", LLM_MODEL="mock", REPORT_URL="http://127.0.0.1:8765/report/v1/events")
import pytest, requests, llm, tools, reporter
from pydantic import BaseModel

class Crit(BaseModel):
    id: str; given: str; when: str; then: str
class Spec(BaseModel):
    criteria: list[Crit]; out_of_scope: list[str] = []

def test_extract_json():
    assert llm.extract_json('<think>x</think>```json\n{"a": 1}\n```') == '{"a": 1}'
    assert llm.extract_json('Sure! {"a": {"b": 2}} done') == '{"a": {"b": 2}}'

def test_chat_json_retries_then_validates():
    before = llm.STATS["calls"]
    spec = llm.chat_json([{"role": "system", "content": "# ROLE: spec INVALID_FIRST"}], Spec)
    assert spec.criteria[0].then == "it returns a - b"
    assert llm.STATS["calls"] - before == 2   # first reply invalid -> retried once

def test_token_estimate_when_usage_missing():
    est = llm.STATS["estimated"]
    llm.chat([{"role": "system", "content": "# ROLE: planner " + "x" * 400}])
    assert llm.STATS["estimated"] == est + 1 and llm.STATS["prompt_tokens"] >= 100

def test_tools_sandbox(tmp_path):
    tools.set_root(tmp_path)
    tools.write_file("a/b.py", "x = 1\n")
    (tmp_path / "node_modules").mkdir(); (tmp_path / "node_modules" / "z.js").write_text("")
    assert tools.list_dir() == ["a/b.py"]
    assert tools.read_file("a/b.py") == "x = 1\n"
    assert tools.grep(r"x =") == ["a/b.py:1: x = 1"]
    for bad in ["../evil.py", str(tmp_path.parent / "evil.py")]:
        with pytest.raises(ValueError):
            tools.write_file(bad, "")
    code, out = tools.run_cmd("echo hi")
    assert code == 0 and "hi" in out
    assert tools.run_cmd("ping -n 5 127.0.0.1" if os.name == "nt" else "sleep 5", timeout=1)[0] == 124

def test_reporter(tmp_path):
    reporter.EVENT_LOG = tmp_path / "events.jsonl"
    reporter.stage("spec", "writing criteria")
    reporter.send("heartbeat")
    assert '"stage": "spec"' in reporter.EVENT_LOG.read_text()
    got = requests.get("http://127.0.0.1:8765/").json()[-1]
    assert got["type"] == "heartbeat" and got["stage"] in got["stages"] and got["status"] == "working"
    assert got["usage"]["by_model"][0]["model"] == "mock" and "llm_calls" in got["usage"]
