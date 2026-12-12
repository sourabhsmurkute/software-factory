"""Stand-in for the `gh` CLI in tests (GH_CMD="python tests/fake_gh.py"). State lives in $FAKE_GH_DIR:
issues.json (open issues), closed.log, origin.git (bare repo used for `repo clone`)."""
import json
import os
import subprocess
import sys
from pathlib import Path

d = Path(os.environ["FAKE_GH_DIR"])
args = sys.argv[1:]
issues_file = d / "issues.json"
issues = json.loads(issues_file.read_text()) if issues_file.exists() else []
if args[:2] == ["repo", "clone"]:
    sys.exit(subprocess.call(["git", "clone", str(d / "origin.git"), args[3]]))
if args[:2] == ["issue", "list"]:
    print(json.dumps([i for i in issues if not i.get("closed")]))
elif args[:2] == ["issue", "close"]:
    for i in issues:
        if i["number"] == int(args[2]):
            i["closed"] = True
    issues_file.write_text(json.dumps(issues))
    with (d / "closed.log").open("a") as f:
        f.write(" ".join(args[2:]) + "\n")
