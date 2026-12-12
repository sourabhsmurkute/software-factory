"""Software factory: RECON -> SPEC -> PLAN -> BUILD -> REPORT, every stage gated, no human in the loop.
Usage: python factory/run.py --repo <path> --requirement <file.md>"""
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
import llm, reporter, tools, ui  # noqa: E402  (after load_dotenv so modules see the config)

INBOX, HUMAN_LOG = BASE / "inbox", BASE / "human_inputs.log"
MAX_FIX = int(os.getenv("MAX_FIX_ATTEMPTS", "3"))
GIT = 'git -c user.name="Software Factory" -c user.email=factory@noreply.local'  # neutral author for factory commits
CONFIG_NAMES = {"package.json", "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "pytest.ini", "tox.ini",
                "makefile", "go.mod", "cargo.toml", "pom.xml", "build.gradle", "tsconfig.json", ".eslintrc.json",
                "ruff.toml", ".flake8", "jest.config.js", "vite.config.ts", "composer.json", "gemfile"}
SRC_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".c", ".cpp",
           ".vue", ".svelte", ".html", ".css", ".scss"}
is_test = lambda f: any(k in f.lower() for k in ("test", ".spec.", "/e2e/", "cypress/"))  # noqa: E731


# ---------- handoff schemas ----------
class Recon(BaseModel):
    stack: str
    structure: str
    conventions: str
    install_cmd: str = ""
    run_cmd: str = ""
    test_cmd: str
    lint_cmd: str = ""
    key_files: list[str] = []


class Criterion(BaseModel):
    id: str
    given: str
    when: str
    then: str


class Spec(BaseModel):
    criteria: list[Criterion]
    out_of_scope: list[str] = []
    questions: list[str] = []  # clarifications for a human; answered via inbox/answers.txt or the UI
    assumptions: list[str] = []  # what we build if nobody answers


class Task(BaseModel):
    id: str
    title: str
    files_to_change: list[str] = Field(min_length=1, max_length=3)
    criteria_ids: list[str]
    test_to_write: str
    status: str = "todo"  # todo | done | failed | replan
    attempts: int = 0
    commit: str = ""
    note: str = ""


class Plan(BaseModel):
    tasks: list[Task]


class FileContent(BaseModel):
    path: str
    content: str


class FileSet(BaseModel):
    files: list[FileContent]


class State:
    run_dir: Path
    requirement = ""
    recon: Recon
    recon_md = ""
    spec: Spec
    tasks: list[Task] = []
    baseline: dict = {}
    questions: list[str] = []
    headless = False
    branch = ""


S = State()


# ---------- helpers ----------
def ask(role: str, user: str, model: type[BaseModel], with_standards: bool = False) -> BaseModel:
    system = (HERE / "prompts" / f"{role}.md").read_text(encoding="utf-8").replace("{os}", platform.system())
    if with_standards:
        system += "\n\n" + (HERE / "standards.md").read_text(encoding="utf-8")
    return llm.chat_json([{"role": "system", "content": system}, {"role": "user", "content": user}], model)


def handoff(name: str, content) -> None:
    text = content.model_dump_json(indent=2) if isinstance(content, BaseModel) else content
    (S.run_dir / name).write_text(text, encoding="utf-8")


def gate(stage: str, ok: bool, detail: str) -> bool:
    reporter.report("gate", stage=stage, status="pass" if ok else "fail", detail=detail)
    with (S.run_dir / "gates.log").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%H:%M:%S} {stage:<14} {'PASS' if ok else 'FAIL'}  {detail}\n")
    return ok


def gated(stage: str, produce, check, tries: int = 2):
    """Run produce(feedback) until check(result) -> (ok, detail) passes its gate; feed failures back."""
    feedback = ""
    for attempt in range(1, tries + 1):
        reporter.report("stage", stage=stage, status="running", detail=f"attempt {attempt}")
        try:
            result = produce(feedback)
            ok, detail = check(result)
        except RuntimeError as e:
            result, ok, detail = None, False, f"error: {e}"
        if gate(stage, ok, detail):
            return result
        feedback = f"\n\nYOUR PREVIOUS ATTEMPT FAILED THE QUALITY GATE:\n{detail}\nFix this."
    raise RuntimeError(f"stage {stage} failed its gate {tries} times: {detail}")


def tail(text: str, n: int) -> str:
    return "\n".join(text.splitlines()[-n:])


def counts(output: str) -> dict:
    c = {"passed": 0, "failed": 0}
    for n, word in re.findall(r"(\d+)\s+(passed|passing|failed|failing|errors?)\b", output, re.I):
        c["passed" if word.lower().startswith("pass") else "failed"] += int(n)
    return c


def show(paths) -> str:
    return "".join(f"\n=== {p} ===\n{tools.read_file(p) or '(new file)'}\n" for p in paths)


def log_human(kind: str, text: str) -> None:
    with HUMAN_LOG.open("a", encoding="utf-8") as f:
        f.write(f"--- {datetime.now().isoformat(timespec='seconds')} {kind}\n{text.strip()}\n")


# ---------- stage 0: recon ----------
def stage_recon() -> None:
    files = tools.list_dir()
    words = set(re.findall(r"[a-z]{4,}", S.requirement.lower()))
    rank = lambda f: (-sum(w in f.lower() for w in words), len(f))  # noqa: E731  requirement-relevant first
    config = [f for f in files if Path(f).name.lower() in CONFIG_NAMES or Path(f).name.lower().startswith("readme")]
    src = sorted((f for f in files if Path(f).suffix in SRC_EXT), key=rank)
    tests_ = [f for f in src if is_test(f)][:3]
    picks = config[:8] + [f for f in src if not is_test(f)][:5] + tests_
    context = "FILE TREE:\n" + "\n".join(files) + "".join(f"\n\n=== {f} ===\n{tools.read_file(f, 4000)}" for f in picks)
    context += f"\n\nREQUIREMENT (for context only):\n{S.requirement}"

    def check(r: Recon):
        if r.install_cmd:
            code, out = tools.run_cmd(r.install_cmd, timeout=900)
            if code != 0:
                return False, f"install command `{r.install_cmd}` failed (exit {code}):\n{tail(out, 30)}"
        code, out = tools.run_cmd(r.test_cmd)
        if code in (124, 127, 9009) or re.search(r"not recognized|command not found|No module named", out):
            return False, f"test command `{r.test_cmd}` could not run (exit {code}):\n{tail(out, 30)}"
        lint_code, lint_out = tools.run_cmd(r.lint_cmd) if r.lint_cmd else (0, "")
        S.baseline = {"test_exit": code, **counts(out), "lint_exit": lint_code, "test_tail": tail(out, 15)}
        return True, f"baseline tests exit={code} passed={S.baseline['passed']} failed={S.baseline['failed']} lint_exit={lint_code}"

    S.recon = gated("recon", lambda fb: ask("recon", context + fb, Recon), check)
    b = S.baseline
    S.recon_md = (f"# Recon\n\n**Stack:** {S.recon.stack}\n\n**Structure:** {S.recon.structure}\n\n"
                  f"**Conventions:** {S.recon.conventions}\n\n## Commands\n| purpose | command |\n|---|---|\n"
                  f"| install | `{S.recon.install_cmd}` |\n| run | `{S.recon.run_cmd}` |\n| test | `{S.recon.test_cmd}` |\n"
                  f"| lint | `{S.recon.lint_cmd}` |\n\n**Key files:** {', '.join(S.recon.key_files)}\n\n"
                  f"## Baseline\ntests exit={b['test_exit']} passed={b['passed']} failed={b['failed']}, lint exit={b['lint_exit']}\n"
                  f"```\n{b['test_tail']}\n```\n")
    handoff("00-recon.md", S.recon_md)


# ---------- stage 1 + 2: spec and plan ----------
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


def stage_spec_and_plan() -> None:
    S.spec = gated("spec", lambda fb: ask("spec", f"REQUIREMENT:\n{S.requirement}\n\nRECON:\n{S.recon_md}{fb}", Spec),
                   check_spec)
    clarify()
    handoff("01-spec.json", S.spec)
    plan = gated("plan", lambda fb: ask("planner", f"SPEC:\n{S.spec.model_dump_json(indent=2)}\n\nRECON:\n{S.recon_md}{fb}",
                                        Plan), check_coverage({c.id for c in S.spec.criteria}))
    S.tasks = plan.tasks
    handoff("02-plan.json", plan)


def clarify() -> None:
    """Ask the spec's open questions; wait for inbox/answers.txt (or the UI), else go on with the assumptions."""
    if not S.spec.questions:
        return
    S.questions = S.spec.questions
    qs = "\n".join(f"{i}. {q}" for i, q in enumerate(S.questions, 1))
    handoff("01-questions.md", f"# Questions\n{qs}\n\n# Assumptions if unanswered\n" + "\n".join(S.spec.assumptions))
    wait = 0 if S.headless else int(os.getenv("CLARIFY_TIMEOUT_SEC", "300"))
    reporter.report("question", stage="clarify", status="waiting", detail=f"{qs} (waiting {wait}s for inbox/answers.txt)")
    answer_file, deadline = INBOX / "answers.txt", time.time() + wait
    while time.time() < deadline and not answer_file.exists():
        time.sleep(2)
    S.questions = []
    if not answer_file.exists():
        gate("clarify", True, "no answer; proceeding with assumptions: " + "; ".join(S.spec.assumptions))
        return
    answer = answer_file.read_text(encoding="utf-8")
    answer_file.replace(INBOX / "processed" / f"answers-{datetime.now():%H%M%S}.txt")
    log_human("answers to clarifying questions", f"{qs}\n---\n{answer}")
    S.requirement += f"\n\nCLARIFICATIONS FROM A HUMAN:\nQuestions:\n{qs}\nAnswers:\n{answer}"
    S.spec = gated("spec", lambda fb: ask("spec", f"REQUIREMENT:\n{S.requirement}\n\nRECON:\n{S.recon_md}{fb}", Spec),
                   check_spec)
    gate("clarify", True, "answers received and merged into the spec")


def check_inbox() -> None:
    """Change requests dropped in inbox/*.md are merged into the spec and turned into new tasks."""
    for f in sorted(INBOX.glob("*.md")):
        text = f.read_text(encoding="utf-8")
        log_human(f"change request {f.name}", text)
        f.replace(INBOX / "processed" / f.name)
        reporter.report("change_request", stage="inbox", status="received", detail=f.name)
        try:
            old = {c.id: c for c in S.spec.criteria}
            spec = gated("spec:cr", lambda fb: ask("spec", f"EXISTING SPEC:\n{S.spec.model_dump_json(indent=2)}\n\n"
                                                   f"CHANGE REQUEST:\n{text}{fb}", Spec), check_spec)
            changed = [c for c in spec.criteria if old.get(c.id) != c]
            S.spec = spec
            handoff(f"01-spec-{f.stem}.json", spec)
            if not changed:
                continue
            plan = gated("plan:cr", lambda fb: ask("planner", f"Plan tasks ONLY for these new/changed criteria:\n"
                                                   f"{json.dumps([c.model_dump() for c in changed], indent=2)}\n\n"
                                                   f"EXISTING TASKS:\n{json.dumps([t.title for t in S.tasks])}\n\n"
                                                   f"RECON:\n{S.recon_md}{fb}", Plan),
                         check_coverage({c.id for c in changed}))
            for t in plan.tasks:
                t.id, t.note = f"{f.stem}-{t.id}", f"from change request {f.name}"
            S.tasks += plan.tasks
            handoff(f"02-plan-{f.stem}.json", plan)
        except RuntimeError as e:
            reporter.report("change_request", stage="inbox", status="failed", detail=str(e))


# ---------- stage 3: build loop ----------
def verify() -> tuple[bool, str]:
    b = S.baseline
    code, out = tools.run_cmd(S.recon.test_cmd)
    c = counts(out)
    tests_ok = code == 0 or (b["test_exit"] != 0 and c["failed"] <= b["failed"] and c["passed"] > b["passed"])
    lint_ok, lint_out = True, ""
    if S.recon.lint_cmd and b["lint_exit"] == 0:  # only gate on lint if it was clean at baseline
        lint_code, lint_out = tools.run_cmd(S.recon.lint_cmd)
        lint_ok = lint_code == 0
    return tests_ok and lint_ok, f"TESTS (exit {code}):\n{out}\nLINT:\n{lint_out}"


def signature(output: str) -> str:
    return hashlib.md5(re.sub(r"[\d.]+s\b|0x[0-9a-f]+|\d+", "#", tail(output, 40)).encode()).hexdigest()


def write_allowed(fileset: FileSet, allowed: set[str]) -> list[str]:
    written = []
    for f in fileset.files:
        path = f.path.replace("\\", "/").removeprefix("./")
        if path in allowed:
            tools.write_file(path, f.content)
            written.append(path)
    return written


def run_task(task: Task) -> None:
    reporter.report("task", stage=f"build:{task.id}", status="running", detail=task.title)
    crits = [c.model_dump() for c in S.spec.criteria if c.id in task.criteria_ids]
    ctx = f"RECON:\n{S.recon_md}\n\nTASK:\n{task.model_dump_json(include={'id', 'title', 'files_to_change', 'test_to_write'})}" \
          f"\n\nACCEPTANCE CRITERIA:\n{json.dumps(crits, indent=2)}"
    existing_tests = [f for f in tools.list_dir() if is_test(f) and Path(f).suffix in SRC_EXT]
    mentioned = [f for f in existing_tests if f in task.test_to_write]
    snapshot = {p: tools.read_file(p, 10**7) for p in task.files_to_change + existing_tests}
    test_paths: list[str] = []
    try:
        # a. tester (test-first)
        tests = ask("tester", f"{ctx}\n\nEXISTING TEST FILES: {existing_tests}\n{show(mentioned + task.files_to_change)}",
                    FileSet, with_standards=True)
        test_paths = [f.path for f in tests.files if is_test(f.path) and f.path not in task.files_to_change]
        snapshot.update({p: tools.read_file(p, 10**7) for p in test_paths if p not in snapshot})
        write_allowed(tests, set(test_paths))
        # b. builder
        build = ask("builder", f"{ctx}\n\nCURRENT FILES:{show(task.files_to_change)}\n\nTESTS:{show(test_paths)}",
                    FileSet, with_standards=True)
        write_allowed(build, set(task.files_to_change))
        # c. verify + fix loop
        allowed, seen = set(task.files_to_change) | set(test_paths), []
        for attempt in range(MAX_FIX + 1):
            task.attempts = attempt
            ok, out = verify()
            if ok:
                task.status = "done"
                break
            sig = signature(out)
            if seen and seen[-1] == sig:
                task.status = "replan"
                break
            seen.append(sig)
            if attempt == MAX_FIX:
                task.status = "failed"
                break
            reporter.report("fix", stage=f"build:{task.id}", status="fixing", detail=f"attempt {attempt + 1}/{MAX_FIX}")
            fix = ask("fixer", f"{ctx}\n\nALLOWED FILES:{show(sorted(allowed))}\n\nERROR OUTPUT (last 150 lines):\n"
                      f"{tail(out, 150)}", FileSet, with_standards=True)
            write_allowed(fix, allowed)
    except RuntimeError as e:
        task.status, out = "failed", str(e)
    if task.status != "done":  # keep the repo green: roll back this task's edits
        for p, content in snapshot.items():
            tools.write_file(p, content) if content else (tools.ROOT / p).unlink(missing_ok=True)
        task.note = (task.note + f" | last error: {tail(out, 5)}").strip(" |")
    if task.status == "done":
        git_commit(task, sorted(set(task.files_to_change) | set(test_paths)))
    handoff(f"03-build-{task.id}.json", task)
    gate(f"build:{task.id}", task.status == "done", f"{task.status} after {task.attempts} fix attempts")
    if task.status == "replan":
        replan(task, out)


def replan(task: Task, error: str) -> None:
    if "replan of" in task.note:  # replan only once per original task
        task.status = "failed"
        return
    try:
        crit_ids = set(task.criteria_ids)
        plan = gated("replan", lambda fb: ask("planner", f"REPLAN this failed task (same error repeated):\n"
                                              f"{task.model_dump_json(indent=2)}\n\nERROR:\n{tail(error, 150)}\n\n"
                                              f"SPEC:\n{S.spec.model_dump_json()}\n\nRECON:\n{S.recon_md}{fb}", Plan),
                     check_coverage(crit_ids))
    except RuntimeError:
        task.status = "failed"
        return
    for n, t in enumerate(plan.tasks, 1):
        t.id, t.note = f"{task.id}.{n}", f"replan of {task.id}"
    pos = S.tasks.index(task) + 1
    S.tasks[pos:pos] = plan.tasks


def git_start() -> None:
    """Work on a fresh branch; init a repo if the target is not its own git root."""
    code, top = tools.run_cmd("git rev-parse --show-toplevel")
    if code != 0 or Path(top.strip()).resolve() != tools.ROOT:
        tools.run_cmd("git init")
    S.branch = f"factory/{S.run_dir.name}"
    code, out = tools.run_cmd(f"git checkout -b {S.branch}")
    gate("git", code == 0, f"branch {S.branch}" if code == 0 else out[-300:])


def git_commit(task: Task, paths: list[str]) -> None:
    tools.run_cmd("git add -- " + " ".join(f'"{p}"' for p in paths))
    title = re.sub(r"[^\w .,:()/-]", "", task.title)[:72]
    crits = ", ".join(task.criteria_ids)
    code, out = tools.run_cmd(f'{GIT} commit -m "{task.id}: {title}" -m "Acceptance criteria: {crits}"')
    task.commit = tools.run_cmd("git rev-parse --short HEAD")[1].strip() if code == 0 else ""
    reporter.report("commit", stage=f"build:{task.id}", status="committed" if code == 0 else "commit-failed",
                    detail=task.commit or out[-300:])


def stage_build() -> None:
    git_start()
    while True:
        check_inbox()
        task = next((t for t in S.tasks if t.status == "todo"), None)
        if task is None:
            break
        run_task(task)
    handoff("03-build.json", Plan(tasks=S.tasks))
    done = sum(t.status == "done" for t in S.tasks)
    gate("build", all(t.status in ("done", "replan") for t in S.tasks), f"{done}/{len(S.tasks)} tasks done")


# ---------- stage 4: report ----------
def stage_report(error: str = "") -> bool:
    b = S.baseline
    final_ok, out = verify() if b else (False, "")
    c = counts(out)
    covered = {cid for t in S.tasks if t.status == "done" for cid in t.criteria_ids}
    crits = S.spec.criteria if hasattr(S, "spec") else []
    rows = "\n".join(f"| {t.id} | {t.title} | {t.status} | {t.attempts} | {t.commit} | {', '.join(t.files_to_change)} |"
                     for t in S.tasks)
    crit_rows = "\n".join(f"| {k.id} | {k.then} | {'yes' if k.id in covered else 'NO'} |" for k in crits)
    st = llm.STATS
    md = (f"# Factory report\n\n{'**ABORTED:** ' + error if error else ''}\n\n## Result\n"
          f"- Final verification: **{'PASS' if final_ok else 'FAIL'}** (tests passed={c['passed']} failed={c['failed']})\n"
          f"- Baseline: passed={b.get('passed')} failed={b.get('failed')}\n"
          f"- Criteria delivered: {len(covered & {k.id for k in crits})}/{len(crits)}\n\n"
          f"## Tasks (branch `{S.branch}`)\n| id | title | status | fix attempts | commit | files |\n|---|---|---|---|---|---|\n{rows}\n\n"
          f"## Acceptance criteria\n| id | then | delivered |\n|---|---|---|\n{crit_rows}\n\n"
          f"## LLM usage\ncalls={st['calls']} prompt_tokens={st['prompt_tokens']} completion_tokens={st['completion_tokens']} "
          f"latency={st['latency_sec']}s (estimated usage on {st['estimated']} calls)\n\n"
          f"## Final test output (tail)\n```\n{tail(out, 30)}\n```\n")
    handoff("04-report.md", md)
    ok = final_ok and not error and bool(crits) and {k.id for k in crits} <= covered
    gate("report", ok, f"final tests {'pass' if final_ok else 'fail'}; {len(covered)}/{len(crits)} criteria delivered")
    return ok


def status() -> dict:
    gates = S.run_dir / "gates.log"
    return {**reporter.STATE, "llm": dict(llm.STATS), "questions": S.questions, "branch": S.branch,
            "tasks": [(t.id, t.title, t.status, t.commit) for t in S.tasks],
            "gates": gates.read_text(encoding="utf-8") if gates.exists() else ""}


def main() -> int:
    ap = argparse.ArgumentParser(description="Autonomous software factory")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--requirement", required=True)
    ap.add_argument("--headless", action="store_true", help="never wait for a human; no UI")
    ap.add_argument("--ui", type=int, metavar="PORT", help="serve a local status/control page on this port")
    args = ap.parse_args()
    S.headless = args.headless
    sys.stdout.reconfigure(errors="replace")
    tools.set_root(args.repo)
    S.requirement = Path(args.requirement).read_text(encoding="utf-8")
    S.run_dir = BASE / "handoffs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    S.run_dir.mkdir(parents=True)
    (INBOX / "processed").mkdir(parents=True, exist_ok=True)
    log_human(f"requirement {args.requirement}", S.requirement)
    reporter.setup_logging(S.run_dir)
    reporter.start_heartbeat(S.run_dir / "progress.jsonl")
    if args.ui and not args.headless:
        ui.start(args.ui, INBOX, status)
    reporter.report("start", stage="init", status="running", detail=f"repo={tools.ROOT} run={S.run_dir.name}")
    error = ""
    try:
        stage_recon()
        stage_spec_and_plan()
        stage_build()
    except (RuntimeError, KeyboardInterrupt) as e:
        error = str(e) or type(e).__name__
    ok = stage_report(error)
    reporter.report("finished", stage="done", status="success" if ok else "failed", detail=str(S.run_dir / "04-report.md"))
    reporter.stop_heartbeat()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
