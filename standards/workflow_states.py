#!/usr/bin/env python3
"""Read what GitHub actually runs, for audit.py --workflow-states.

    GH_TOKEN=... python3 standards/workflow_states.py > states.json          # every non-fork repo
    GH_TOKEN=... python3 standards/workflow_states.py echowatch helm         # only these

A workflow file in a clone may be switched off on GitHub, and CodeQL may run without any
workflow file (default setup). Neither is visible in the files. Output, per repository:

    {"disabled": [".github/workflows/x.yml"],
     "codeql_default": {"active": true, "languages": ["actions", "python"]}}

`languages` are the jobs that succeeded in the newest successful default-setup run on the
default branch; null when there is none to read. A repository whose Actions state cannot be
read (private, and the token lacks actions:read) is null: audit.py then judges its files alone.
Read-only. Prints no detail about unreadable repositories beyond their name.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ALIAS = {"vertciti-prototype": "vertcity-prototype"}
DEFAULT_SETUP = "dynamic/github-code-scanning/codeql"


def gh_json(path):
    """Parsed body of GET /repos/HUIIIM/<path>, or None on any failure."""
    p = subprocess.run(["gh", "api", f"repos/HUIIIM/{path}"], capture_output=True, text=True)
    try:
        return json.loads(p.stdout) if p.returncode == 0 else None
    except ValueError:
        return None


def scanned_languages(repo, workflow_id, get):
    info = get(repo)
    if not info:
        return None
    branch = quote(info["default_branch"], safe="")
    runs = get(f"{repo}/actions/workflows/{workflow_id}/runs?branch={branch}&status=success&per_page=1")
    if not runs or not runs.get("workflow_runs"):
        return None
    jobs = get(f"{repo}/actions/runs/{runs['workflow_runs'][0]['id']}/jobs?per_page=100")
    if not jobs:
        return None
    return sorted({m.group(1) for j in jobs["jobs"] if j.get("conclusion") == "success"
                   and (m := re.fullmatch(r"Analyze \(([\w-]+)\)", j["name"]))})


def state_of(name, get=gh_json):
    repo = ALIAS.get(name, name)
    listing = get(f"{repo}/actions/workflows?per_page=100")
    if listing is None:
        return None
    flows = listing["workflows"]
    default = next((w for w in flows if w["path"] == DEFAULT_SETUP and w["state"] == "active"), None)
    return {
        "disabled": sorted(w["path"] for w in flows
                           if w["path"].startswith(".github/workflows/") and w["state"].startswith("disabled")),
        "codeql_default": {"active": default is not None,
                           "languages": scanned_languages(repo, default["id"], get) if default else None},
    }


def main():
    registry = json.loads((HERE / "repos.json").read_text(encoding="utf-8"))["repos"]
    names = sys.argv[1:] or [n for n, m in registry.items() if m["status"] != "fork"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        out = dict(zip(names, pool.map(state_of, names), strict=True))
    for name, state in out.items():
        if state is None:
            print(f"{name}: Actions state not readable, judged by its files alone", file=sys.stderr)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
