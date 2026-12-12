#!/usr/bin/env bash
# Offline end-to-end runs of every scenario against the mock model and a fake GitHub.
# Start the mock first:  python tests/mock_llm.py 8765
set -u
# Force the mock: these override whatever real endpoints and tokens are in .env.
export LLM_BASE_URL=http://127.0.0.1:8765 LLM_API_KEY=mock LLM_MODEL=mock-model REPORT_URL=http://127.0.0.1:8765/report/v1/events REPORT_TOKEN=test-token DATABASE_URL= CLARIFY_TIMEOUT_SEC=20 GITHUB_TOKEN= LLM_RETRY_SEC=1
PY=${PY:-python}; T=$(mktemp -d); ROOT=$(pwd -W 2>/dev/null || pwd)
export FAKE_GH_DIR="$T/gh" GH_CMD="$PY $ROOT/tests/fake_gh.py"; mkdir -p "$FAKE_GH_DIR"
mode() { curl -s -X POST localhost:8765/mode -d "$1" >/dev/null; }
fresh() { rm -rf "$T/$1"; cp -r tests/sample_repo "$T/$1"; }
run() {  # expected_exit args...
  local want=$1; shift
  $PY factory/run.py --requirement tests/requirement.md "$@" > "$T/out.log" 2>&1; local got=$?
  cp "$T/out.log" "$T/last.log"
  grep -E "gate |event |QUESTIONS" "$T/out.log" | sed -E 's/^[0-9:]+ INFO +//' | cut -c1-140
  [ "$got" = "$want" ] && echo "  -> OK exit $got" || { echo "  -> FAIL: exit $got, expected $want"; tail -20 "$T/out.log"; }
}

echo "== 1. local repo, headless, reviewer rejects once"; mode '{"reset": true, "reject_once": true}'
fresh local; run 0 --repo "$T/local" --headless
git -C "$T/local" log --format="  %an <%ae> | %s"; ls "$T/local"/factory-logs/*/llm | head -3 | sed 's/^/  prompt log: /'

echo "== 2. GitHub: clone, pick up issue #7, push to main, close issue"; mode '{"reset": true}'
git init -q --bare -b main "$FAKE_GH_DIR/origin.git"; fresh seed
(cd "$T/seed" && git init -q -b main && git -c user.name=seed -c user.email=seed@example.com commit -qm init --allow-empty \
  && git add -A && git -c user.name=seed -c user.email=seed@example.com commit -qm "sample app" && git push -q "$FAKE_GH_DIR/origin.git" main)
echo '[{"number": 7, "title": "Add multiply", "body": "Also add multiply(a, b) returning a times b."}]' > "$FAKE_GH_DIR/issues.json"
run 0 --github me/sample --workdir "$T/work" --headless
git -C "$FAKE_GH_DIR/origin.git" log main --format="  %an <%ae> | %s"
echo "  closed issues: $(cat "$FAKE_GH_DIR/closed.log" 2>/dev/null)"
echo "  on main: $(git -C "$FAKE_GH_DIR/origin.git" ls-tree --name-only main | tr '\n' ' ')"

echo "== 3. clarifying question answered by a human"; mode '{"reset": true, "ask": true}'
fresh ask; (sleep 6; echo "Any number is fine." > inbox/answers.txt) & run 0 --repo "$T/ask"

echo "== 4. fixer never fixes -> replan once -> roll back"; mode '{"reset": true, "badfix": true}'
fresh replan; run 1 --repo "$T/replan" --headless
(cd "$T/replan" && $PY -m pytest -q 2>&1 | tail -1 | sed 's/^/  repo still green: /')

echo "== 5. model outage stops the run, --resume finishes it"; mode '{"reset": true, "planner_down": true}'
fresh resume; run 2 --repo "$T/resume" --headless
mode '{"reset": true}'; run 0 --repo "$T/resume" --headless --resume
mode '{"reset": true}'
