# Software factory

Give it a repository and a problem statement; it plans, builds, tests, reviews, commits and pushes the feature on
its own, using a free or open-weight model behind any OpenAI-compatible API. Humans only answer questions,
file new stories and restart it.

```bash
pip install -r requirements.txt && cp .env.example .env   # then pick a model in .env
python factory/run.py --github OWNER/REPO --requirement problem.md
```

See **[INSTRUCTION.md](INSTRUCTION.md)** for how to start a job and follow it through each stage.

## How it works
`clone -> recon -> spec -> clarify -> plan -> [build -> review -> ship] per task -> browser -> docs`

- **Recon** finds the exact install / setup (database) / test / typecheck / lint / build / start commands and runs
  them once to record a baseline. Nothing that was green may turn red.
- **Spec** writes Given/When/Then acceptance criteria. If the problem is unclear it asks a human (inbox file, UI or
  status board shows `waiting_on_human`), or decides and writes the assumption down.
- **Plan** makes small tasks (1-3 files each) that together cover every criterion.
- **Build**: a tester agent writes the test first, a builder implements, a fixer repairs failures. A repeated error
  triggers one replan; a task that still fails is rolled back so main stays green.
- **Review**: a separate reviewer agent checks every diff before it is pushed.
- **Ship**: commit under the factory's own git name and push to `main`. New GitHub issues are picked up between
  tasks and closed when done.
- **Browser**: starts the app, screenshots each screen with Playwright, runs the e2e tests.
- **Docs**: updates the README and writes `FACTORY.md` (how it worked, how it tested, decisions, where it got stuck).
- UI component libraries that ship agent rules (`node_modules/**/agents/llms.txt`) are fed to the UI agents.

Every prompt, reply, command, gate and human input is written to `factory-logs/` in the target repo and
committed. Status goes to a live board: the stage list at the start, a heartbeat every 60 seconds and `done` at
the end.

| file | role |
|---|---|
| `factory/run.py` | orchestrator / state machine, gates, resume |
| `factory/llm.py` | OpenAI-compatible client: retries, token + latency stats, JSON validation, prompt logs |
| `factory/tools.py` | repo-sandboxed file and shell tools, secret masking |
| `factory/github.py` | clone, own git identity, commit, push, issues |
| `factory/browser.py` | start the app, Playwright screenshots, e2e |
| `factory/reporter.py` | status board events + local event log |
| `factory/ui.py` | optional local web UI |
| `factory/prompts/` | one prompt per agent role |
| `factory/standards.md` | code standards given to every coding agent |

## License
MIT
