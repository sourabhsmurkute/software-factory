# How to run the factory

## 1. One-time setup
Requirements: Python 3.11+, git, and whatever the target repo needs (for a Node/TypeScript repo: Node 22+,
pnpm, Docker for the database, and `npx playwright install chromium` for the browser check).

```bash
pip install -r requirements.txt
cp .env.example .env
```
Edit `.env`:
- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`: any OpenAI-compatible endpoint with a free/open-weight model.
- `REPORT_URL`, `REPORT_TOKEN`: the status board endpoint and your team token (optional).
- `GITHUB_TOKEN`: only if you are not logged in with `gh auth login`.
- `DATABASE_URL`: only if Docker is not available on your machine (e.g. blocked by company policy): a Postgres
  connection string, for example a free hosted Postgres. The repo's own Docker setup is left untouched.
- Paste your code standards into `factory/standards.md`.

## 2. Start a job
Write the problem statement to a markdown file, then:

```bash
# a GitHub repo (private is fine): clones into a short folder (~/fw/<repo>), commits and pushes to main as "Software Factory"
python factory/run.py --github OWNER/REPO --requirement problem.md

# or a local checkout (pushes to origin/main if it has a remote; add --no-push to only commit)
python factory/run.py --repo path/to/repo --requirement problem.md
```

Useful flags:
| flag | effect |
|---|---|
| `--ui 8080` | local web page with live status, questions and a change-request form |
| `--headless` | never waits for a human (questions are answered with written-down assumptions); for CI/testing |
| `--resume` | after a crash or a restart, continue the last run in that repo instead of starting again |
| `--watch 60` | after finishing, keep picking up new GitHub issues for 60 more minutes |
| `--no-push` | commit only |
| `--no-report` | send nothing to the status board (for practice runs) |

Exit codes: `0` everything delivered and green, `1` finished but something is missing (see FACTORY.md),
`2` stopped (restart with `--resume`).

## 3. Follow the job through each stage
The console prints every stage, gate and command. The same appears on the status board and, with `--ui`, at
http://127.0.0.1:8080. Everything is also written to `factory-logs/<run>/` in the target repo and committed:

| stage | what happens | written to factory-logs/<run>/ |
|---|---|---|
| clone | clone or pull the repo, set the factory's own git name | `factory.log` |
| recon | read the repo, find install/setup/test/typecheck/lint/build/start commands, run them for a baseline | `00-recon.md` |
| spec | requirement -> Given/When/Then acceptance criteria | `01-spec.json` |
| clarify | if something is unclear: ask (status `waiting_on_human`), else decide and write it down | `01-questions.md` |
| plan | small ordered tasks, every criterion covered | `02-plan.json` |
| build | per task: tester writes the test first, builder implements, fixer repairs failures | `03-build-<task>.json` |
| review | a second agent reviews the diff before it can be pushed | in `03-build-<task>.json` |
| ship | commit + push to main; a GitHub issue is closed when all its tasks are done | git history |
| browser | start the app, screenshot each screen, run the e2e tests | `05-browser.md`, `screenshots/` |
| docs | update README.md, write FACTORY.md, final report | `04-report.md`, `FACTORY.md` |

Also in `factory-logs/<run>/`: `gates.log` (every gate result), `events.jsonl` (every status event),
`llm/` (every prompt and reply) and `../human_inputs.log` (every human input).

## 4. Talking to the factory while it runs
- **Answer its questions:** write your answer to `inbox/answers.txt`, or use the UI.
- **New story / change request:** open a GitHub issue in the repo, drop a `.md` file into `inbox/`, or use the UI.
  The factory checks before every task.
- **Restart:** stop it (Ctrl+C) and run the same command with `--resume`.

Every answer, change request and restart is counted as a human intervention and logged.

## 5. Try it without a model
```bash
python tests/mock_llm.py 8765        # scripted model + status board stand-in
# (the tests override .env, so your real tokens are never used)
python -m pytest tests/test_units.py
bash tests/e2e.sh                    # local repo, GitHub flow, questions, replan, resume
```
