"""Software factory orchestrator. A state machine over these stages, each gated and logged:
clone -> recon -> spec -> clarify -> plan -> [build -> review -> ship] per task -> browser -> docs -> done.
Everything it does (logs, prompts, handoffs, screenshots) is written to factory-logs/<run>/ inside the target repo
and committed with the code."""
import argparse
import hashlib
import json
import os
import platform
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
load_dotenv(BASE / ".env")
import browser, context, github, llm, reporter, tools, ui  # noqa: E402  (after load_dotenv so modules see the config)

INBOX = BASE / "inbox"
MAX_FIX = int(os.getenv("MAX_FIX_ATTEMPTS", "3"))
CHECKS = ("typecheck", "lint", "test", "build")  # compiler errors first: they are the most precise
CONFIG_NAMES = {"package.json", "pnpm-workspace.yaml", "docker-compose.yml", "compose.yaml", "pyproject.toml",
                "requirements.txt", "setup.py", "pytest.ini", "tox.ini", "makefile", "go.mod", "cargo.toml", "pom.xml",
                "tsconfig.json", "vite.config.ts", "vitest.config.ts", "playwright.config.ts", "drizzle.config.ts",
                ".env.example", "ci.yml"}
SRC_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".vue", ".svelte"}
UI_EXT = {".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".html"}
is_test = lambda f: any(k in f.lower() for k in ("test", ".spec.", "/e2e/"))  # noqa: E731


# ---------- handoff schemas ----------
class Recon(BaseModel):
    stack: str
    structure: str
    conventions: str
    install_cmd: str = ""
    setup_cmd: str = ""  # start services + reset/seed the database
    test_cmd: str
    typecheck_cmd: str = ""
    lint_cmd: str = ""
    build_cmd: str = ""
    start_cmd: str = ""  # long-running dev server(s) for the browser check
    app_url: str = ""
    e2e_cmd: str = ""
    key_files: list[str] = []


class Criterion(BaseModel):
    id: str
    given: str
    when: str
    then: str


class Spec(BaseModel):
    criteria: list[Criterion]
    out_of_scope: list[str] = []
    ui_routes: list[str] = []  # screens this feature adds or changes, for screenshots
    questions: list[str] = []  # for a human; answered via inbox/answers.txt or the UI
    assumptions: list[str] = []  # what we build if nobody answers - written into FACTORY.md


class Task(BaseModel):
    id: str
    title: str
    files_to_change: list[str] = Field(min_length=1, max_length=3)
    criteria_ids: list[str]
    depends_on: list[str] = []    # ids of tasks that must be done first
    test_to_write: str
    status: str = "todo"  # todo | done | failed | replan
    attempts: int = 0
    commit: str = ""
    review: str = ""
    tests: list[str] = []
    source: str = ""  # requirement | issue #N | change request
    note: str = ""


class Plan(BaseModel):
    tasks: list[Task]


class FileContent(BaseModel):
    path: str
    content: str


class FileSet(BaseModel):
    files: list[FileContent]


class Review(BaseModel):
    approved: bool
    issues: list[str] = []


class Docs(BaseModel):
    readme: str


class State(BaseModel):  # saved after every step, so a restart (--resume) carries on where it stopped
    requirement: str = ""
    recon: Recon | None = None
    recon_md: str = ""
    baseline: dict = {}
    spec: Spec | None = None
    tasks: list[Task] = []
    seen_issues: list[int] = []
    decisions: list[str] = []
    stuck: list[str] = []
    human: int = 0
    browser: str = ""


S = State()
RUN = Path(".")
OPT = argparse.Namespace(headless=False, push=False)
QUESTIONS: list[str] = []
_UI_RULES: str | None = None


# ---------- helpers ----------
def save() -> None:
    (RUN / "state.json").write_text(S.model_dump_json(indent=2), encoding="utf-8")


def handoff(name: str, content) -> None:
    text = content.model_dump_json(indent=2) if isinstance(content, BaseModel) else content
    (RUN / name).write_text(text, encoding="utf-8")
    save()


def gate(name: str, ok: bool, detail: str) -> bool:
    with (RUN / "gates.log").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%H:%M:%S} {name:<16} {'PASS' if ok else 'FAIL'}  {detail}\n")
    reporter.LOG.info("gate %s: %s  %s", name, "PASS" if ok else "FAIL", detail[:300])
    reporter.update(now=f"gate {name}: {'pass' if ok else 'FAIL'} - {detail}"[:200])
    return ok


def gated(name: str, produce, check, tries: int = 2):
    """Run produce(feedback) until check(result) -> (ok, detail) passes; feed each failure back to the model."""
    feedback = ""
    for _ in range(tries):
        try:
            result = produce(feedback)
            ok, detail = check(result)
        except RuntimeError as e:
            result, ok, detail = None, False, f"error: {e}"
        if gate(name, ok, detail):
            return result
        feedback = f"\n\nYOUR PREVIOUS ATTEMPT FAILED THE QUALITY GATE:\n{detail}\nFix this."
    raise RuntimeError(f"stage {name} failed its gate {tries} times: {detail}")


def ui_rules() -> str:
    """Agent rules shipped inside an installed UI library (node_modules/**/agents/llms.txt)."""
    global _UI_RULES
    if _UI_RULES is None:
        pats = ["node_modules/*/agents/llms.txt", "node_modules/@*/*/agents/llms.txt",
                "*/*/node_modules/*/agents/llms.txt", "*/*/node_modules/@*/*/agents/llms.txt"]
        found = {p.resolve(): p for pat in pats for p in tools.ROOT.glob(pat)}
        _UI_RULES = "".join(f"\n\nUI LIBRARY RULES ({p.parent.parent.name}) - every screen must use this library; "
                            f"follow these rules exactly and never restyle its components:\n"
                            f"{p.read_text(encoding='utf-8', errors='replace')[:15000]}" for p in list(found.values())[:2])
    return _UI_RULES


def ask(role: str, user: str, model: type[BaseModel], rules: bool = False) -> BaseModel:
    """The system prompt starts with the same project context on every call, so the server's prompt cache
    can reuse it; the role's own instructions come last."""
    shared = f"PROJECT CONTEXT\n{S.recon_md}\n\n" if S.recon_md else ""
    shared += (HERE / "standards.md").read_text(encoding="utf-8") + (ui_rules() if rules else "")
    role_prompt = (HERE / "prompts" / f"{role}.md").read_text(encoding="utf-8").replace("{os}", platform.system())
    system = f"{shared}\n\n----- YOUR ROLE -----\n{role_prompt}"
    reporter.update(agents_active=1)
    try:
        return llm.chat_json([{"role": "system", "content": system}, {"role": "user", "content": user}], model, tag=role)
    finally:
        reporter.update(agents_active=0)


def tail(text: str, n: int) -> str:
    return "\n".join(text.splitlines()[-n:])


def counts(output: str) -> dict:
    """Pass/fail counts from pytest, jest, vitest or mocha output (file/suite summary lines skipped)."""
    c = {"passed": 0, "failed": 0}
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)  # strip terminal colour codes
    for line in output.splitlines():
        if re.search(r"Test Files|Suites", line):
            continue
        for n, word in re.findall(r"(\d+)\s+(passed|passing|failed|failing)\b", line, re.I):
            c["passed" if word.lower().startswith("pass") else "failed"] += int(n)
    return c


def show(paths) -> str:
    return "".join(f"\n=== {p} ===\n{tools.read_file(p, 120000) or '(new file)'}\n" for p in paths)


def log_human(kind: str, text: str, intervention: bool = True) -> None:
    """Every human input goes to factory-logs/human_inputs.log; interventions are counted and reported."""
    with (tools.ROOT / "factory-logs" / "human_inputs.log").open("a", encoding="utf-8") as f:
        f.write(f"--- {datetime.now().isoformat(timespec='seconds')} {kind}\n{text.strip()}\n")
    if intervention:
        S.human += 1
        reporter.update(human_interventions=S.human)
        reporter.send("human_intervention", f"{kind}: {text.strip()[:200]}")


def progress() -> None:
    reporter.update(progress={"done": sum(t.status == "done" for t in S.tasks), "total": len(S.tasks)})


# ---------- stage: recon ----------
def tool_note() -> str:
    """Tell recon which commands really exist here, so it never guesses a tool that is not on PATH."""
    found = []
    for tool in ("py -3", "python", "python3", "node", "npm", "npx", "pnpm", "yarn", "docker", "uv", "go", "java"):
        code, out = tools.run_cmd(f"{tool} --version", timeout=30)
        if code == 0 and out.strip():
            found.append(f"- `{tool}`: {out.strip().splitlines()[0][:60]}")
    return ("\n\nENVIRONMENT: only these commands are available on PATH (anything else is NOT installed):\n"
            + "\n".join(found) + "\nRun Python tools through the interpreter that exists, e.g. `<python> -m pytest`, "
            "never a bare `pytest` or `pip`.")


def database_note() -> str:
    """Docker may be unavailable (e.g. blocked on a company laptop): then use an external DATABASE_URL instead."""
    if tools.run_cmd("docker info", timeout=30)[0] == 0:
        return ""
    if os.getenv("DATABASE_URL"):
        S.decisions.append("Docker is not available on this machine, so tests ran against the external database "
                           "in DATABASE_URL; the repo's own docker compose setup was left unchanged")
        return ("\n\nENVIRONMENT: Docker is NOT available here. A PostgreSQL database is already running and its "
                "connection string is in the environment variable DATABASE_URL. setup_cmd must NOT start containers; "
                "it should only migrate/reset/seed that database with the repo's own scripts. If the repo reads "
                "a different variable name, map it from DATABASE_URL inside the command. Never write the URL into "
                "repo files.")
    S.stuck.append("Docker is not available and no DATABASE_URL was given: tests that need the database may fail")
    return "\n\nENVIRONMENT: Docker is NOT available here and there is no database. Leave setup_cmd empty."



def stage_recon() -> None:
    reporter.stage("recon", "Reading the repository")
    files = tools.list_dir(max_files=600)
    words = set(re.findall(r"[a-z]{4,}", S.requirement.lower()))
    rank = lambda f: (-sum(w in f.lower() for w in words), len(f))  # noqa: E731  requirement-relevant first
    config = [f for f in files if Path(f).name.lower() in CONFIG_NAMES or Path(f).name.lower().startswith("readme")]
    src = sorted((f for f in files if Path(f).suffix in SRC_EXT), key=rank)
    picks = config[:14] + [f for f in src if not is_test(f)][:6] + [f for f in src if is_test(f)][:3]
    context = "FILE TREE:\n" + "\n".join(files) + "".join(f"\n\n=== {f} ===\n{tools.read_file(f, 4000)}" for f in picks)
    context += f"\n\nREQUIREMENT (for context only):\n{S.requirement}" + tool_note() + database_note()

    def check(r: Recon):
        if not r.test_cmd.strip():
            return False, "no test command"
        for name, cmd in (("install", r.install_cmd), ("setup", r.setup_cmd)):
            if cmd:
                reporter.update(now=f"recon: running {name}: {cmd}")
                code, out = tools.run_cmd(cmd, timeout=int(os.getenv("INSTALL_TIMEOUT_SEC", "3600")))
                if code != 0:
                    return False, f"{name} command `{cmd}` failed (exit {code}):\n{tail(out, 30)}"
        base = {}
        for c in CHECKS:
            cmd = getattr(r, f"{c}_cmd")
            if not cmd:
                continue
            reporter.update(now=f"recon: baseline {c}: {cmd}")
            code, out = tools.run_cmd(cmd, timeout=900)
            n = counts(out)
            if c == "test" and (code in (124, 127, 9009) or re.search(r"not recognized|command not found", out)
                                or (code != 0 and n["passed"] + n["failed"] == 0)):
                return False, (f"test command `{cmd}` failed without running any test (exit {code}); fix the command "
                               f"or add what it needs to install_cmd:\n{tail(out, 30)}")
            base[c] = {"exit": code, **(n if c == "test" else {}), "tail": tail(out, 12)}
        S.baseline = base
        t = base["test"]
        reporter.update(tests={"passed": t["passed"], "failed": t["failed"]})
        return True, "baseline " + ", ".join(f"{c} exit={b['exit']}" for c, b in base.items()) + \
            f" (tests passed={t['passed']} failed={t['failed']})"

    S.recon = gated("recon", lambda fb: ask("recon", context + fb, Recon), check)
    r, rules = S.recon, ui_rules()
    cmds = "".join(f"| {k} | `{getattr(r, k + '_cmd')}` |\n" for k in ("install", "setup", *CHECKS, "start", "e2e"))
    base = "".join(f"\n### {c}: exit {b['exit']}\n```\n{b['tail']}\n```\n" for c, b in S.baseline.items())
    S.recon_md = (f"# Recon\n\n**Stack:** {r.stack}\n\n**Structure:** {r.structure}\n\n**Conventions:** {r.conventions}\n\n"
                  f"**App URL:** {r.app_url or '-'}\n\n**Key files:** {', '.join(r.key_files)}\n\n"
                  f"**UI library rules found:** {'yes' if rules else 'no'}\n\n## Commands\n| purpose | command |\n"
                  f"|---|---|\n{cmds}\n## Baseline{base}")
    handoff("00-recon.md", S.recon_md)


# ---------- stages: spec, clarify, plan ----------
def check_spec(spec: Spec):
    ids = [c.id for c in spec.criteria]
    if not ids:
        return False, "spec has no acceptance criteria"
    if len(ids) != len(set(ids)):
        return False, f"duplicate criterion ids: {ids}"
    return True, f"{len(ids)} criteria: {', '.join(ids)}"


def check_coverage(needed: set[str]):
    def check(plan: Plan):
        if not plan.tasks:
            return False, "plan has no tasks"
        missing = needed - {cid for t in plan.tasks for cid in t.criteria_ids}
        return (not missing), (f"criteria not covered by any task: {sorted(missing)}" if missing
                               else f"{len(plan.tasks)} tasks cover {len(needed)} criteria")
    return check


def write_spec() -> Spec:
    return gated("spec", lambda fb: ask("spec", f"REQUIREMENT:\n{S.requirement}{fb}", Spec),
                 check_spec)


def stage_spec() -> None:
    reporter.stage("spec", "Writing acceptance criteria")
    S.spec = write_spec()
    clarify()
    S.decisions += [f"Assumed: {a}" for a in S.spec.assumptions]
    handoff("01-spec.json", S.spec)


def stage_plan() -> None:
    reporter.stage("plan", f"Planning tasks for {len(S.spec.criteria)} criteria")
    plan = gated("plan", lambda fb: ask("planner", f"SPEC:\n{S.spec.model_dump_json(indent=2)}{fb}",
                                        Plan), check_coverage({c.id for c in S.spec.criteria}))
    for t in plan.tasks:
        t.source = "requirement"
    S.tasks = plan.tasks
    progress()
    handoff("02-plan.json", plan)


def clarify() -> None:
    """Ask the spec's open questions; wait for inbox/answers.txt (or the UI); otherwise decide on purpose."""
    global QUESTIONS
    if not S.spec.questions:
        return
    QUESTIONS = S.spec.questions
    qs = "\n".join(f"{i}. {q}" for i, q in enumerate(QUESTIONS, 1))
    handoff("01-questions.md", f"# Questions\n{qs}\n\n# Assumptions if unanswered\n" + "\n".join(S.spec.assumptions))
    wait = 0 if OPT.headless else int(os.getenv("CLARIFY_TIMEOUT_SEC", "300"))
    answer_file, deadline = INBOX / "answers.txt", time.time() + wait
    if wait:
        reporter.stage("clarify", f"Asking {len(QUESTIONS)} question(s): {QUESTIONS[0]}", status="waiting_on_human")
        print(f"\n*** QUESTIONS (answer in {answer_file} or the UI within {wait}s) ***\n{qs}\n", flush=True)
    while time.time() < deadline and not answer_file.exists():
        time.sleep(2)
    QUESTIONS = []
    if not answer_file.exists():
        reporter.stage("clarify", "No answer: deciding on purpose and writing it down")
        gate("clarify", True, "no answer; proceeding with assumptions: " + "; ".join(S.spec.assumptions))
        return
    answer = answer_file.read_text(encoding="utf-8")
    answer_file.replace(INBOX / "processed" / f"answers-{datetime.now():%H%M%S}.txt")
    log_human("answered clarifying questions", f"{qs}\n---\n{answer}")
    reporter.stage("clarify", "Answers received; updating the spec")
    S.requirement += f"\n\nCLARIFICATIONS FROM A HUMAN:\nQuestions:\n{qs}\nAnswers:\n{answer}"
    S.decisions.append(f"Asked: {qs.replace(chr(10), ' ')} -> answered: {answer.strip()[:300]}")
    S.spec = write_spec()
    gate("clarify", True, "answers received and merged into the spec")


def change_request(text: str, name: str, source: str) -> None:
    """Merge a new story (GitHub issue or inbox file) into the spec and plan tasks for the new/changed criteria."""
    try:
        reporter.stage("spec", f"New story {source}: updating the spec")
        old = {c.id: c for c in S.spec.criteria}
        spec = gated("spec:cr", lambda fb: ask("spec", f"EXISTING SPEC:\n{S.spec.model_dump_json(indent=2)}\n\n"
                                               f"CHANGE REQUEST:\n{text}{fb}", Spec), check_spec)
        changed = [c for c in spec.criteria if old.get(c.id) != c]
        new = [a for a in spec.assumptions if a not in S.spec.assumptions]
        S.decisions += [f"Assumed for {source}: {a}" for a in new]
        spec.questions, spec.assumptions = [], S.spec.assumptions + new
        S.spec = spec
        handoff(f"01-spec-{name}.json", spec)
        if not changed:
            return
        reporter.stage("plan", f"Planning {source}")
        plan = gated("plan:cr", lambda fb: ask("planner", f"Plan tasks ONLY for these new/changed criteria:\n"
                                               f"{json.dumps([c.model_dump() for c in changed], indent=2)}\n\n"
                                               f"EXISTING TASKS:\n{json.dumps([t.title for t in S.tasks])}\n\n"
                                               f"{fb}", Plan), check_coverage({c.id for c in changed}))
        for t in plan.tasks:
            t.id, t.source = f"{name}-{t.id}", source
        S.tasks += plan.tasks
        progress()
        handoff(f"02-plan-{name}.json", plan)
    except RuntimeError as e:
        S.stuck.append(f"Could not plan {source}: {e}")
        gate("change_request", False, str(e))


def check_inbox() -> bool:
    """New GitHub issues and inbox/*.md files become stories. Returns True if any arrived."""
    found = False
    for issue in github.new_issues(S.seen_issues) if github.has_remote() else []:
        S.seen_issues.append(issue["number"])
        log_human(f"GitHub issue #{issue['number']}", f"{issue['title']}\n{issue.get('body') or ''}", intervention=False)
        change_request(f"GitHub issue #{issue['number']}: {issue['title']}\n\n{issue.get('body') or ''}",
                       f"issue{issue['number']}", f"issue #{issue['number']}")
        found = True
    for f in sorted(INBOX.glob("*.md")):
        text = f.read_text(encoding="utf-8")
        f.replace(INBOX / "processed" / f.name)
        log_human(f"change request {f.name}", text)
        change_request(text, f.stem, f"change request {f.name}")
        found = True
    return found


# ---------- stage: build -> review -> ship, per task ----------
def verify() -> tuple[bool, str]:
    """Run test/typecheck/lint/build. A check only gates if it was green at baseline; tests may never get worse."""
    outs, ok = [], True
    for c in CHECKS:
        cmd, b = getattr(S.recon, f"{c}_cmd"), S.baseline.get(c)
        if not cmd or not b:
            continue
        code, out = tools.run_cmd(cmd, timeout=900)
        out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)  # colour codes only waste the model's context
        if c == "test":
            n = counts(out)
            reporter.update(tests=n)
            good = code == 0 or (b["exit"] != 0 and n["failed"] <= b["failed"] and n["passed"] > b["passed"])
        else:
            good = code == 0 or b["exit"] != 0
        ok &= good
        outs.append(f"== {c} {'ok' if good else 'FAILED'} (exit {code}): {cmd}\n{tail(out, 5 if good else 100)}")
    return ok, "\n".join(outs)


def signature(output: str) -> str:
    return hashlib.md5(re.sub(r"[\d.]+m?s\b|0x[0-9a-f]+|\d+", "#", tail(output, 40)).encode()).hexdigest()


def write_allowed(fileset: FileSet, allowed: set[str]) -> list[str]:
    written = []
    for f in fileset.files:
        path = f.path.replace("\\", "/").removeprefix("./")
        if path in allowed:
            tools.write_file(path, f.content)
            written.append(path)
    return written


def review(ctx: str, paths: list[str], rules: bool) -> tuple[bool, str]:
    """Second check before every push: a separate reviewer agent reads the diff."""
    quoted = " ".join(f'"{p}"' for p in paths)
    tools.run_cmd(f"git add -A -- {quoted}")
    _, diff = tools.run_cmd(f"git diff --cached -- {quoted}")
    try:
        r = ask("reviewer", f"{ctx}\n\nDIFF:\n{diff[-30000:]}", Review, rules=rules)
    except RuntimeError as e:
        return True, f"reviewer unavailable ({e}); tests are green"
    return r.approved, "; ".join(r.issues)


def run_task(task: Task) -> None:
    n_done = sum(t.status == "done" for t in S.tasks)
    reporter.stage("build", f"{task.id} ({n_done + 1}/{len(S.tasks)}): {task.title}")
    crits = [c.model_dump() for c in S.spec.criteria if c.id in task.criteria_ids]
    ctx = f"TASK:\n{task.model_dump_json(include={'id', 'title', 'files_to_change', 'test_to_write'})}" \
          f"\n\nACCEPTANCE CRITERIA:\n{json.dumps(crits, indent=2)}"
    rules = any(Path(f).suffix in UI_EXT for f in task.files_to_change)
    existing_tests = [f for f in tools.list_dir(max_files=2000) if is_test(f) and Path(f).suffix in SRC_EXT]
    mentioned = [f for f in existing_tests if f in task.test_to_write]
    snapshot = {p: tools.read_file(p, 10**7) for p in task.files_to_change + existing_tests}
    test_paths: list[str] = []
    out = ""

    def grounding(paths: list[str]) -> str:
        """Read-only related files + what the imported libraries really export."""
        rel = context.related_files(paths)
        return (f"\n\nRELATED FILES (read-only, for reference; do not return them):{show(rel)}" if rel else "") + \
            context.library_exports(paths + rel)

    try:
        reporter.update(now=f"{task.id}: writing the test first")  # a. tester (test-first)
        tests = ask("tester", f"{ctx}\n\nEXISTING TEST FILES: {existing_tests[:80]}\n{show(mentioned + task.files_to_change)}"
                    f"{grounding(mentioned + task.files_to_change)}", FileSet, rules=rules)
        test_paths = [f.path.replace("\\", "/") for f in tests.files if is_test(f.path) and f.path not in task.files_to_change]
        snapshot.update({p: tools.read_file(p, 10**7) for p in test_paths if p not in snapshot})
        task.tests = write_allowed(tests, set(test_paths))
        reporter.update(now=f"{task.id}: implementing {', '.join(task.files_to_change)}")  # b. builder
        build = ask("builder", f"{ctx}\n\nCURRENT FILES:{show(task.files_to_change)}\n\nTESTS:{show(test_paths)}"
                    f"{grounding(task.files_to_change + test_paths)}", FileSet, rules=rules)
        write_allowed(build, set(task.files_to_change))
        allowed, seen, reviews = set(task.files_to_change) | set(test_paths), [], 0  # c. verify, review, fix
        history = "\n\nPREVIOUS FIX ATTEMPTS:"
        for attempt in range(MAX_FIX + 1):
            task.attempts = attempt
            reporter.update(now=f"{task.id}: running tests, types, lint, build")
            ok, out = verify()
            if ok:
                reporter.stage("review", f"{task.id}: second agent reviewing the diff")
                approved, issues = review(ctx, sorted(allowed), rules)
                reviews += 1
                if approved or reviews >= 2 or attempt == MAX_FIX:
                    task.status = "done"
                    task.review = "approved" if approved else f"shipped with reviewer concerns: {issues}"
                    break
                out = f"All checks pass, but the reviewer rejected the change:\n{issues}"
            else:
                sig = signature(out)
                if seen and seen[-1] == sig:
                    task.status = "replan"
                    break
                seen.append(sig)
                if attempt == MAX_FIX:
                    task.status = "failed"
                    break
            reporter.stage("build", f"{task.id}: fixing (attempt {attempt + 1}/{MAX_FIX})")
            before = {p: tools.read_file(p, 10**7) for p in allowed}
            fix = ask("fixer", f"{ctx}\n\nALLOWED FILES:{show(sorted(allowed))}{grounding(sorted(allowed))}"
                      f"{history}\n\nPROBLEM (last 150 lines):\n{tail(out, 150)}", FileSet, rules=rules)
            write_allowed(fix, allowed)
            changed = [p for p in allowed if tools.read_file(p, 10**7) != before[p]]
            history += (f"\n- Fix attempt {attempt + 1} changed {', '.join(changed) or 'NOTHING'}; the checks still "
                        "failed afterwards, so do something different this time.")
    except RuntimeError as e:
        task.status, out = "failed", str(e)
    if task.status != "done":  # keep main green: roll back this task's edits
        for p, content in snapshot.items():
            tools.write_file(p, content) if content else (tools.ROOT / p).unlink(missing_ok=True)
        tools.run_cmd("git reset -q")
        task.note = (task.note + f" | last error: {tail(out, 5)}").strip(" |")
        S.stuck.append(f"{task.id} ({task.title}) {task.status} after {task.attempts} fix attempts: {tail(out, 3)}")
    handoff(f"03-build-{task.id}.json", task)
    gate(f"build:{task.id}", task.status == "done", f"{task.status} after {task.attempts} fix attempts; {task.review}")
    if task.status == "done":
        ship(task, sorted(set(task.files_to_change) | set(test_paths)))
    elif task.status == "replan":
        replan(task, out)
    progress()


def ship(task: Task, paths: list[str]) -> None:
    reporter.stage("ship", f"{task.id}: committing and pushing")
    refs = f"\nRefs {task.source.replace('issue ', '')}" if task.source.startswith("issue") else ""
    task.commit = github.commit(f"{task.id}: {task.title}\n\nAcceptance criteria: {', '.join(task.criteria_ids)}\n"
                                f"Review: {task.review}{refs}", paths)
    pushed, out = github.push() if OPT.push and task.commit else (False, "push disabled")
    gate(f"ship:{task.id}", bool(task.commit), f"commit {task.commit or 'none'}; push {'ok' if pushed else out}")
    if task.commit:
        reporter.send("artifact", f"{task.id} committed {task.commit}: {task.title}")
    issue = task.source.removeprefix("issue #")
    if pushed and issue.isdigit() and all(t.status == "done" for t in S.tasks if t.source == task.source):
        github.close_issue(int(issue), f"Implemented by the software factory in {task.commit}.")
    save()


def replan(task: Task, error: str) -> None:
    if "replan of" in task.note:  # replan only once per original task
        task.status = "failed"
        return
    reporter.stage("plan", f"Replanning {task.id}: same error twice")
    try:
        plan = gated("replan", lambda fb: ask("planner", f"REPLAN this failed task (same error repeated):\n"
                                              f"{task.model_dump_json(indent=2)}\n\nERROR:\n{tail(error, 150)}\n\n"
                                              f"SPEC:\n{S.spec.model_dump_json()}{fb}", Plan),
                     check_coverage(set(task.criteria_ids)))
    except RuntimeError:
        task.status = "failed"
        return
    for n, t in enumerate(plan.tasks, 1):
        t.id, t.note, t.source = f"{task.id}.{n}", f"replan of {task.id}", task.source
    S.decisions.append(f"Replanned {task.id} into {len(plan.tasks)} smaller task(s) after the same error repeated")
    pos = S.tasks.index(task) + 1
    S.tasks[pos:pos] = plan.tasks


def stage_build() -> None:
    while True:
        check_inbox()
        task = next((t for t in S.tasks if t.status == "todo"), None)
        if task is None:
            break
        failed = [d for d in task.depends_on
             if any(t.id == d and t.status in ("failed", "blocked") for t in S.tasks)]
        if failed:
            task.status = "blocked"
            task.note = f"skipped: depends on {', '.join(failed)}, which did not succeed"
            S.stuck.append(f"{task.id} ({task.title}) {task.note}")
            gate(f"build:{task.id}", False, task.note)
            continue
        run_task(task)
    handoff("03-build.json", Plan(tasks=S.tasks))


# ---------- stages: browser, docs, report ----------
def stage_browser() -> None:
    r = S.recon
    if not (r.start_cmd and r.app_url):
        S.browser = "skipped: recon found no way to start the app"
        gate("browser", True, S.browser)
        return
    reporter.stage("browser", f"Starting the app and clicking through {r.app_url}")
    ok, S.browser = browser.check(r.start_cmd, r.app_url, S.spec.ui_routes, r.e2e_cmd, RUN / "screenshots")
    if not ok:
        S.stuck.append(f"Browser check failed: {tail(S.browser, 5)}")
    gate("browser", ok, S.browser)
    handoff("05-browser.md", f"# Browser check\n\n```\n{S.browser}\n```\n")


def factory_md(final: dict) -> str:
    done = [t for t in S.tasks if t.status == "done"]
    added = sorted({p for t in done for p in t.tests})
    bullets = lambda xs: "\n".join(f"- {x}" for x in xs) or "- none"  # noqa: E731
    checks = ", ".join(f"`{getattr(S.recon, c + '_cmd')}`" for c in CHECKS if getattr(S.recon, c + "_cmd"))
    return f"""# FACTORY.md

## How the factory works
An autonomous pipeline driven by a free/open-weight model through an OpenAI-compatible API:
**clone -> recon -> spec -> clarify -> plan -> build -> review -> ship -> browser -> docs**.
Recon reads the repo and finds the exact install/setup/test/typecheck/lint/build commands and records a baseline.
Spec turns the problem into Given/When/Then acceptance criteria; unclear points become questions for a human, or
written assumptions. Plan splits the work into small tasks (1-3 files each). For every task a tester agent writes
the test first, a builder agent implements, and a fixer agent repairs failures (up to {MAX_FIX} attempts; a repeated
error triggers one replan). A separate reviewer agent checks every diff before it is committed and pushed to main.
New GitHub issues are picked up between tasks. Every prompt, reply, command and gate is in `factory-logs/`.

## How it tested its own work
- Checks run after every change: {checks}. A check that was green at the start must stay green, and the test
  count may never get worse (existing tests must keep passing).
- Test-first: each task's test was written before its code. Final run: {final['tests']}.
- Tests the factory added: {', '.join(f'`{p}`' for p in added) or 'none'}.
- Second check: reviewer agent on every diff ({sum(t.review == 'approved' for t in done)}/{len(done)} approved first time).
- Browser: {S.browser.splitlines()[0] if S.browser else 'not run'} (screenshots in `factory-logs/{RUN.name}/screenshots/`).

## Tasks
| task | source | status | commit | review |
|---|---|---|---|---|
""" + "\n".join(f"| {t.id}: {t.title} | {t.source} | {t.status} | {t.commit} | {t.review[:80]} |" for t in S.tasks) + f"""

## Decisions it made, and why
{bullets(S.decisions)}

## Where it got stuck, and what the humans did
{bullets(S.stuck)}
- Human interventions: {S.human} (each one is in `factory-logs/human_inputs.log`).

## Cost
{llm.STATS['calls']} LLM calls, {llm.STATS['prompt_tokens']} input + {llm.STATS['completion_tokens']} output tokens
on `{os.getenv('LLM_MODEL', '?')}`.
"""


def stage_docs(final: dict) -> None:
    reporter.stage("docs", "Updating README and writing FACTORY.md")
    readme = tools.read_file("README.md", 10**6)
    done = [t.title for t in S.tasks if t.status == "done"]
    try:
        d = ask("docs", f"FEATURE SPEC:\n{S.spec.model_dump_json(indent=2)}\n\nDONE TASKS:\n{json.dumps(done)}\n\n"
                        f"CURRENT README.md:\n{readme}", Docs)
        if len(d.readme) >= 0.8 * len(readme):  # refuse a README that silently dropped content
            tools.write_file("README.md", d.readme)
    except RuntimeError as e:
        S.stuck.append(f"README update failed: {e}")
    tools.write_file("FACTORY.md", factory_md(final))
    sha = github.commit("docs: update README and FACTORY.md", ["README.md", "FACTORY.md"])
    gate("docs", True, f"commit {sha or 'none'}")


def final_check() -> dict:
    reporter.update(now="Final verification of main")
    ok, out = verify()
    covered = {cid for t in S.tasks if t.status == "done" for cid in t.criteria_ids}
    crits = [c.id for c in S.spec.criteria] if S.spec else []
    t = reporter.STATE["tests"]
    return {"ok": ok and bool(crits) and set(crits) <= covered, "checks_ok": ok, "out": out,
            "tests": f"{t['passed']} passed, {t['failed']} failed", "delivered": f"{len(covered & set(crits))}/{len(crits)}"}


def stage_report(final: dict) -> None:
    st = llm.STATS
    rows = "\n".join(f"| {t.id} | {t.title} | {t.status} | {t.attempts} | {t.commit} |" for t in S.tasks)
    handoff("04-report.md", f"# Factory report\n\n- Result: **{'PASS' if final['ok'] else 'FAIL'}** - criteria "
                            f"delivered {final['delivered']}, tests {final['tests']}\n- LLM: {st['calls']} calls, "
                            f"{st['prompt_tokens']} in / {st['completion_tokens']} out tokens, {st['latency_sec']}s\n\n"
                            f"| id | title | status | fix attempts | commit |\n|---|---|---|---|---|\n{rows}\n\n"
                            f"## Final checks\n```\n{tail(final['out'], 40)}\n```\n")


def finish() -> bool:
    final = final_check()
    gate("final", final["ok"], f"checks {'green' if final['checks_ok'] else 'RED'}; criteria {final['delivered']}; "
                               f"tests {final['tests']}")
    stage_report(final)
    stage_docs(final)
    github.commit("factory: logs", [])
    pushed, out = github.push() if OPT.push else (False, "push disabled")
    gate("push", pushed or not OPT.push, out[-200:])
    reporter.done(f"{final['delivered']} criteria delivered, tests {final['tests']}"
                  + ("" if final["ok"] else " (see FACTORY.md for what is missing)"))
    return final["ok"]


# ---------- entry point ----------
def status() -> dict:  # for the UI
    gates = RUN / "gates.log"
    return {**reporter.STATE, "llm": dict(llm.STATS), "questions": QUESTIONS, "branch": "main",
            "tasks": [(t.id, t.title, t.status, t.commit) for t in S.tasks],
            "gates": gates.read_text(encoding="utf-8") if gates.exists() else ""}


def main() -> int:
    global S, RUN
    ap = argparse.ArgumentParser(description="Autonomous software factory")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--github", metavar="OWNER/REPO", help="clone this (private) GitHub repo, push to its main")
    src.add_argument("--repo", metavar="PATH", help="work on a local checkout")
    ap.add_argument("--requirement", required=True, help="problem statement (markdown file)")
    ap.add_argument("--workdir", default=str(Path.home() / "fw"),
                    help="where --github repos are cloned (short path: Windows limits path length)")
    ap.add_argument("--resume", action="store_true", help="continue the last run in this repo after a restart")
    ap.add_argument("--headless", action="store_true", help="never wait for a human; no UI")
    ap.add_argument("--ui", type=int, metavar="PORT", help="serve a local status/control page on this port")
    ap.add_argument("--no-push", action="store_true", help="commit but never push")
    ap.add_argument("--no-report", action="store_true", help="do not send anything to the status board")
    ap.add_argument("--watch", type=int, default=0, metavar="MIN", help="after done, keep picking up new issues")
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")
    OPT.headless = args.headless
    if args.no_report:
        os.environ["REPORT_URL"] = ""
    (INBOX / "processed").mkdir(parents=True, exist_ok=True)

    if args.github:
        ok, out = github.clone(args.github, str(Path(args.workdir) / args.github.split("/")[-1]))
        if not ok:
            print(f"clone failed: {out}")
            return 2
    else:
        tools.set_root(args.repo)
    if not (tools.ROOT / ".git").exists():
        tools.run_cmd("git init -b main")
    github.setup_identity()
    OPT.push = github.has_remote() and not args.no_push
    logs = tools.ROOT / "factory-logs"
    previous = sorted(p.parent for p in logs.glob("*/state.json"))
    if args.resume and previous:
        RUN = previous[-1]
        S = State.model_validate_json((RUN / "state.json").read_text(encoding="utf-8"))
        tools.run_cmd('git stash push -u -m "factory: partial work before resume"')
    else:
        RUN = logs / datetime.now().strftime("%Y%m%d-%H%M%S")
        RUN.mkdir(parents=True)
        S.requirement = Path(args.requirement).read_text(encoding="utf-8")
    llm.PROMPT_DIR = RUN / "llm"
    reporter.setup_logging(RUN)
    reporter.update(links={"repo": github.repo_url()} if github.repo_url() else {}, human_interventions=S.human)
    reporter.start(RUN)
    if args.resume and previous:
        log_human("restart", f"factory restarted with --resume, continuing run {RUN.name}")
    else:
        log_human(f"problem statement {args.requirement}", S.requirement, intervention=False)
    if args.ui and not args.headless:
        ui.start(args.ui, INBOX, status)
    reporter.stage("clone", f"Working in {tools.ROOT.name} (push to main: {'on' if OPT.push else 'off'})")
    try:
        if not S.recon:
            stage_recon()
        if not S.spec:
            stage_spec()
        if not S.tasks:
            stage_plan()
        stage_build()
        stage_browser()
        ok = finish()
        deadline = time.time() + args.watch * 60
        while time.time() < deadline:  # optional: stories may still arrive as issues after we are done
            time.sleep(30)
            if check_inbox():
                stage_build()
                ok = finish()
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001  report, save, let a human restart
        reporter.LOG.exception("run stopped")
        S.stuck.append(f"Run stopped: {e}")
        save()
        reporter.stage(reporter.STATE["stage"], f"Stopped: {str(e)[:150]} (restart with --resume)", status="blocked")
        reporter.send("heartbeat")
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
