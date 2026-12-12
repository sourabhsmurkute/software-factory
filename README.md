# Software factory

An autonomous plan -> build -> test -> commit -> report loop, driven by a free, open-weight model behind any
OpenAI-compatible API (Ollama locally, or the free tiers of OpenRouter / Groq). The factory writes all of the code;
humans only give requirements, change requests and answers.

    pip install -r requirements.txt
    cp .env.example .env          # pick a free model (see the options in the file)
    python factory/run.py --repo <path> --requirement <file.md>             # waits briefly for answers to questions
    python factory/run.py --repo <path> --requirement <file.md> --headless  # never waits: for CI / testing
    python factory/run.py --repo <path> --requirement <file.md> --ui 8080   # plus a local web page

## Stages
Each stage writes a handoff to `handoffs/<run-id>/` and must pass a gate (logged in `gates.log` and reported).

| stage | handoff | gate |
|---|---|---|
| 0 recon | `00-recon.md` | the detected test command really runs; baseline pass/fail recorded |
| 1 spec | `01-spec.json` (+ `01-questions.md`) | valid schema, at least 1 acceptance criterion |
| 2 plan | `02-plan.json` | every criterion is covered by a task |
| 3 build | `03-build-<task>.json` | per task: tester writes a test first, builder implements, fixer retries until tests + lint pass |
| 4 report | `04-report.md` | final tests green and every criterion delivered (exit code 0) |

- **Commits:** each run works on a new branch `factory/<run-id>` in the target repo (a repo is initialised if
  needed) and commits every finished task as "Software Factory". Failed tasks are rolled back so the branch stays green.
  A task that repeats the same error is replanned once.
- **Logging:** `factory.log` (every LLM call with tokens/latency, every command, every file written),
  `progress.jsonl` (every event, also POSTed to `REPORT_URL`, plus a heartbeat every `REPORT_INTERVAL_SEC`)
  and `human_inputs.log` (every requirement, change request and answer a human gave).
- **Change requests:** drop a `*.md` file into `inbox/` (or use the UI) at any time. It is merged into the spec and
  planned as new tasks.
- **Clarifying questions:** if the spec is ambiguous the factory writes `01-questions.md` and waits
  `CLARIFY_TIMEOUT_SEC` for `inbox/answers.txt` (or an answer in the UI). With no answer, or with `--headless`,
  it carries on using the assumptions it wrote down.
- **Code standards:** put them in `factory/standards.md`; the tester, builder and fixer all get them.

## Testing without a model
    python tests/mock_llm.py 8765       # scripted OpenAI-compatible mock
    # point .env at http://127.0.0.1:8765, then:
    python -m pytest tests/test_units.py
    bash tests/e2e.sh                   # happy path, change request, clarifying question, replan + rollback

## License
MIT
