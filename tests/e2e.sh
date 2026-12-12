#!/usr/bin/env bash
# Offline dry run of every scenario against the mock (start it first: python tests/mock_llm.py 8765).
# Needs .env pointing at the mock (LLM_BASE_URL=http://127.0.0.1:8765).
set -u
PY=${PY:-python}; T=$(mktemp -d)
mode() { curl -s -X POST localhost:8765/mode -d "$1" >/dev/null; }
run() {  # name expected_exit [extra args]
  rm -rf "$T/$1"; cp -r tests/sample_repo "$T/$1"
  $PY factory/run.py --repo "$T/$1" --requirement tests/requirement.md "${@:3}" | grep -E "gate:|change_request|question|commit:"
  echo "EXIT=${PIPESTATUS[0]} (expected $2)"; (cd "$T/$1" && git log --oneline 2>/dev/null | head -3)
}
mode '{"badfix": false, "ask": false}'
echo "== happy path (headless)"; run happy 0 --headless
echo "== change request"; printf 'Also add multiply(a, b) returning a times b.\n' > inbox/cr-001.md; run cr 0 --headless
echo "== clarifying question, headless -> assumptions"; mode '{"ask": true}'; run ask-headless 0 --headless
echo "== clarifying question, answered"; (sleep 6; echo "Any number is fine." > inbox/answers.txt) & run ask-answered 0
echo "== replan + rollback"; mode '{"ask": false, "badfix": true}'; run replan 1 --headless
mode '{"badfix": false, "ask": false}'
