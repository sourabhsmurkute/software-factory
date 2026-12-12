"""Git + GitHub on its own: clone (private ok), own git identity, commit, push to main, read and close issues.
Auth: GITHUB_TOKEN if set, otherwise the `gh` CLI login. GH_CMD overrides the gh binary (used by the tests)."""
import json
import os
import re
import subprocess

import tools

GH = os.getenv("GH_CMD", "gh")


def clone(repo: str, dest: str) -> tuple[bool, str]:
    """Clone owner/name into dest, or pull if it is already there (restart)."""
    if os.path.isdir(os.path.join(dest, ".git")):
        tools.set_root(dest)
        code, out = tools.run_cmd("git pull --rebase origin main")
        return code == 0, f"pulled existing clone: {out[-200:]}"
    token = os.getenv("GITHUB_TOKEN", "")
    if token:
        tools.SECRETS.append(token)
        cmd = f'git -c core.longpaths=true clone "https://x-access-token:{token}@github.com/{repo}.git" "{dest}"'
    else:
        cmd = f'{GH} repo clone {repo} "{dest}" -- -c core.longpaths=true'
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
    tools.set_root(dest)
    return r.returncode == 0, tools.mask(r.stdout + r.stderr)[-500:]


def setup_identity() -> None:
    """Every factory commit uses its own git name (repo-local config, the user's global config is untouched)."""
    tools.run_cmd(f'git config user.name "{os.getenv("FACTORY_GIT_NAME", "Software Factory")}"')
    tools.run_cmd(f'git config user.email "{os.getenv("FACTORY_GIT_EMAIL", "factory@noreply.local")}"')


def has_remote() -> bool:
    return tools.run_cmd("git remote get-url origin")[0] == 0


def repo_url() -> str:
    code, url = tools.run_cmd("git remote get-url origin")
    if code != 0:
        return ""
    url = re.sub(r"//[^@/]+@", "//", url.strip())  # drop credentials
    url = re.sub(r"^git@github\.com:", "https://github.com/", url)
    return url.removesuffix(".git")


def commit(message: str, paths: list[str]) -> str:
    """Stage the given paths (+ factory-logs) and commit. Returns the short sha, or '' if nothing to commit."""
    tools.run_cmd("git add -A -- " + " ".join(f'"{p}"' for p in paths + ["factory-logs"]))
    msg_file = tools.ROOT / ".git" / "FACTORY_MSG"
    msg_file.write_text(message, encoding="utf-8")
    code, _ = tools.run_cmd(f'git commit -F "{msg_file}"')
    return tools.run_cmd("git rev-parse --short HEAD")[1].strip() if code == 0 else ""


def push() -> tuple[bool, str]:
    code, out = tools.run_cmd("git push origin HEAD:main", timeout=180)
    if code != 0:  # main moved on: rebase onto it and retry once
        tools.run_cmd("git pull --rebase origin main", timeout=180)
        code, out = tools.run_cmd("git push origin HEAD:main", timeout=180)
    return code == 0, out[-300:]


def new_issues(seen: list[int]) -> list[dict]:
    code, out = tools.run_cmd(f"{GH} issue list --state open --limit 50 --json number,title,body", timeout=60)
    if code != 0:
        return []
    try:
        issues = json.loads(out[out.find("["):])
    except ValueError:
        return []
    return sorted((i for i in issues if i["number"] not in seen), key=lambda i: i["number"])


def close_issue(number: int, comment: str) -> None:
    comment = re.sub(r'["`$%\n]', " ", comment)[:500]
    tools.run_cmd(f'{GH} issue close {number} --comment "{comment}"', timeout=60)
