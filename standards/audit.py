#!/usr/bin/env python3
"""Independent assessment of the portfolio against STANDARDS.md (v2: graded).

    python3 standards/audit.py ~/src                 # every repo in repos.json found under ~/src
    python3 standards/audit.py ~/src --md            # markdown scorecard (SCORECARD.md)
    python3 standards/audit.py ~/src --json out.json # machine scorecard (scorecard.json)
    ... --visibility vis.json        # {"repo": "PUBLIC"|"PRIVATE"|...}; see redact() (#87)
    ... --json-full full.json        # unredacted card, for incidents.py only -- never publish it
    python3 standards/audit.py ~/src --live          # also probe deployed URLs (repos.json "url")
    python3 standards/audit.py ~/src --only echowatch
    python3 standards/audit.py ~/src --incidents     # JSON list of repos below the bar

Read-only against the repositories. The assessor is independent of the
repositories it grades: it lives here, runs on its own schedule, and the
grade is published whatever it says (STANDARDS.md §考核).

Grading: every applicable check carries weight 3 (MUST) or 1 (SHOULD);
score = earned / applicable * 100. Grades: S >= 95, A++ >= 90, A >= 85,
B >= 70, C below. The bar is A++ ("state of the art" line). A repo below
the bar is an incident: P0 < 70 or a failing safety MUST, P1 < 85 or any
failing MUST, P2 < 90. Checks that cannot run (no URL, tool missing) are
"unprobed" and count as failed for the score: an empty stratum is
"unverified", never "passed". A deployment that is private by design is
declared in repos.json ("public": false + "public_reason"); its live checks
are then recorded as n/a with the reason, not scored.

A registered repository that cannot be read (clone failed, not found) is not
dropped: it gets a MISSING row (score 0, grade C, P0) on every output.

Exit code 2 when any registered repository is MISSING, else 1 when any
applicable MUST check fails, else 0.
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import re
import ssl
import sys
import time
import tokenize
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REGISTRY = json.loads((HERE / "repos.json").read_text(encoding="utf-8"))["repos"]

ALL = {"app", "library", "skill", "tool", "site", "docs", "profile", "meta"}
CODE = {"app", "library", "tool"}
WEIGHT = {"MUST": 3, "SHOULD": 1}
GRADES = (("S", 95), ("A++", 90), ("A", 85), ("B", 70), ("C", 0))
BAR = "A++"
BAR_MIN = 90
SAFETY_MUST = {"SEC-1", "SEC-6", "GOV-1", "REL-1"}  # a failing one of these is P0 on its own
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", ".next", "dist", "build", "__pycache__", "evidence"}
LIVE = {"enabled": False, "timeout": 12}


# ----------------------------------------------------------------------------- helpers

def exists(root, *paths):
    return any((root / p).exists() for p in paths)


def read(root, *paths):
    for p in paths:
        f = root / p
        if f.is_file():
            return f.read_text(encoding="utf-8", errors="replace")
    return ""


def skipped(root, p):
    """True when p lies under a vendored/build directory *inside* the repository.

    Judged on the path relative to root: the directory the portfolio is checked
    out under (/tmp/build/..., ~/dist/...) must not change any grade.
    """
    return any(part in SKIP_DIRS for part in p.relative_to(root).parts)


def iter_files(root, suffixes):
    for p in root.rglob("*"):
        if skipped(root, p):
            continue
        if p.is_file() and (p.name in suffixes or p.suffix in suffixes):
            yield p


JS_COMMENT = re.compile(r"/\*.*?\*/|(?<![:\w\"'])//[^\n]*", re.DOTALL)


def strip_comments(path, text):
    """Source text with comments removed: a word in a comment is not code (#83).

    Python uses the tokenizer (so a '#' inside a string survives); JS/TS drop // and /* */
    comments (a '//' right after ':' or a quote, as in https:// or "//", is kept)."""
    if path.suffix == ".py":
        try:
            toks = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type != tokenize.COMMENT]
            return tokenize.untokenize(toks)
        except (tokenize.TokenError, IndentationError, SyntaxError):
            return re.sub(r"(^|\s)#[^\n]*", r"\1", text)
    if path.suffix in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
        return JS_COMMENT.sub("", text)
    return text


def code_grep(root, pattern, suffixes, path_filter=None):
    """grep over source with comments stripped; path_filter(rel_path) limits which files count."""
    rx = re.compile(pattern, re.MULTILINE)
    for p in iter_files(root, suffixes):
        if path_filter and not path_filter(p.relative_to(root)):
            continue
        try:
            if rx.search(strip_comments(p, p.read_text(encoding="utf-8", errors="replace"))):
                return True
        except OSError:
            continue
    return False


def is_test_file(rel):
    """tests/, __tests__/, e2e/ directories, or test_*.py / *_test.py / *.test.* / *.spec.* files."""
    name = rel.name
    return (any(part in ("tests", "test", "__tests__", "e2e") for part in rel.parts[:-1])
            or name.startswith("test_") or re.search(r"_test\.py$|\.(test|spec)\.[cm]?[jt]sx?$", name) is not None)


def grep(root, pattern, suffixes):
    rx = re.compile(pattern, re.MULTILINE)
    for p in iter_files(root, suffixes):
        try:
            if rx.search(p.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


COMMENT = re.compile(r"(^|\s)#.*$", re.MULTILINE)


CONST_FALSE_IF = re.compile(r"""^(\s*)(-\s+)?if:\s*(?:false|'false'|"false"|\$\{\{\s*false\s*\}\})\s*$""")


def drop_disabled(text):
    """Remove every step or job whose own `if:` is a constant false: it can never run (#83).

    A step is the `- ` list item that holds the `if:`; a job is the mapping under `jobs:` whose key
    line sits one level above the `if:`. The block ends at the next line indented no deeper than
    the block's own start."""
    lines = text.splitlines()
    changed = True
    while changed:
        changed = False
        for i, line in enumerate(lines):
            m = CONST_FALSE_IF.match(line)
            if not m:
                continue
            if m.group(2):  # `- if: false` opens the step itself
                start, base = i, len(m.group(1))
            else:
                key_indent = len(m.group(1))
                start = i - 1
                while start >= 0 and (not lines[start].strip() or len(lines[start]) - len(lines[start].lstrip()) >= key_indent):
                    start -= 1
                if start < 0:
                    break
                base = len(lines[start]) - len(lines[start].lstrip())
            end = start + 1
            while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > base):
                end += 1
            lines = lines[:start] + lines[end:]
            changed = True
            break
    return "\n".join(lines)


def workflows(root):
    """All workflow files, YAML comments and never-running (`if: false`) steps/jobs removed:
    a tool named in a comment, or wired up but disabled, is not a tool that runs."""
    d = root / ".github" / "workflows"
    return "\n".join(drop_disabled(COMMENT.sub("", f.read_text(encoding="utf-8", errors="replace")))
                     for f in sorted(d.glob("*.y*ml"))) if d.is_dir() else ""


def substantive(root, *paths, min_chars=40):
    """The file exists AND has real content: at least min_chars of text outside headings.

    STANDARDS.md 诚实条款: a check that can be passed by faking (an empty CHANGELOG) counts as failed.
    """
    for p in paths:
        f = root / p
        if f.is_file():
            body = "\n".join(l for l in f.read_text(encoding="utf-8", errors="replace").splitlines()
                             if l.strip() and not l.lstrip().startswith("#"))
            if len(re.sub(r"\s+", "", body)) >= min_chars:
                return True
    return False


def readme(root):
    return read(root, "README.md", "README.rst")


def has_section(text, *words):
    heads = "\n".join(l for l in text.splitlines() if l.lstrip().startswith("#") or l.startswith("**"))
    return any(re.search(w, heads, re.IGNORECASE) for w in words)


def meta_of(root):
    return REGISTRY.get(root.name, {})


def ui_repo(root):
    return "ui" in meta_of(root)


# An app "uses an LLM" when its code imports an LLM SDK -- not when an identifier merely contains
# the letters "llm" (re.fullmatch) or "openai" appears in a comment.
LLM_SDK = (
    r"^\s*(?:from|import)\s+(?:anthropic|openai|ollama|litellm|langchain\w*|llama_index|"
    r"google\.generativeai|google\.genai|vertexai|mistralai|cohere|groq)\b"
    r"|(?:from\s+|require\(\s*|import\(\s*)['\"](?:@anthropic-ai/sdk|openai|ollama|@google/generative-ai|"
    r"@google/genai|@ai-sdk/[\w-]+|ai|@mistralai/mistralai|cohere-ai|groq-sdk|@langchain/[\w-]+|langchain)['\"/]"
    r"|\benv\.AI\.run\(|['\"]@cf/[\w-]+/"
    r"|^\s*from\s+google\s+import\s+(?:genai|generativeai)\b"
    # raw HTTP to an LLM API (Workers / Edge code often has no SDK import)
    r"|\b(?:api\.anthropic\.com|api\.openai\.com|generativelanguage\.googleapis\.com|api\.mistral\.ai|"
    r"api\.groq\.com|api\.cohere\.(?:ai|com)|openrouter\.ai/api|[\w-]+\.openai\.azure\.com|"
    r"bedrock-runtime\.[\w-]+\.amazonaws\.com|api\.deepseek\.com|dashscope(?:-intl)?\.aliyuncs\.com|"
    r"api\.moonshot\.(?:cn|ai)|open\.bigmodel\.cn)\b"
    # OpenAI-compatible endpoint behind a configured base URL: f"{base_url}/chat/completions"
    r"|/chat/completions\b"
)


def uses_llm(root):
    return grep(root, LLM_SDK, (".py", ".ts", ".tsx", ".js", ".mjs")) if meta_of(root).get("kind") == "app" else False


# GOV-1: a licence that is not decided yet may be stated in a README licence section
# (STANDARDS.md GOV-1: "未定稿的…在 README 写明状态"). Only that section counts.
LICENSE_STATUS = re.compile(
    r"all rights reserved|proprietary|licen[cs]e\b[^\n]{0,60}\b(?:pending|tbd|undecided|not (?:yet )?decided)"
    r"|保留所有权利|专有|(?:许可|授权)[^\n]{0,20}(?:待定|未定|待法务)", re.IGNORECASE)


def license_ok(root):
    files = [f for f in ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING") if (root / f).is_file()]
    if files:
        return True, f"{files[0]} present"
    lines, out, inside = readme(root).splitlines(), [], False
    for line in lines:
        if re.match(r"\s*#{1,6}\s", line):
            inside = bool(re.search(r"licen[cs]e|许可|授权", line, re.IGNORECASE))
            continue
        if inside:
            out.append(line)
    for line in out:
        for m in LICENSE_STATUS.finditer(line):
            before = line[max(0, m.start() - 30):m.start()]
            if re.search(r"\b(?:not|no|never|non)\b|n't\b|不|非|无|未", before, re.IGNORECASE):
                continue  # "not proprietary", "非专有": a negation is not a licence status
            return True, f"no LICENSE file; README licence section states: {m.group(0)!r}"
    return False, ("no LICENSE/LICENSE.md/LICENSE.txt/COPYING, and no README licence section stating "
                   "the status (proprietary / all rights reserved / pending)")


def dependabot_ok(root):
    cfg = read(root, ".github/dependabot.yml", ".github/dependabot.yaml")
    if not cfg or "github-actions" not in cfg:
        return False
    need = set()
    if any(iter_files(root, ("requirements.txt", "pyproject.toml"))):
        need.add("pip")
    if any(iter_files(root, ("package.json",))):
        need.add("npm")
    return all(n in cfg for n in need)


def top_level_permissions(text):
    """(inline value, block lines) of the workflow-level `permissions:` key, or None if absent."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^permissions:\s*(.*)$", line)
        if m:
            block = []
            for nxt in lines[i + 1:]:
                if nxt.strip() and not nxt[0].isspace():
                    break
                block.append(nxt)
            return m.group(1).strip().strip("'\""), block
    return None


def job_blocks(text):
    """{job id: its lines} for the jobs under the top-level `jobs:` key (2-space job keys)."""
    jobs, current, inside = {}, None, False
    for line in text.splitlines():
        if re.match(r"^jobs:\s*$", line):
            inside = True
            continue
        if inside and line.strip() and not line[0].isspace():
            break  # next top-level key
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line) if inside else None
        if m:
            current = m.group(1)
            jobs[current] = []
        elif current:
            jobs[current].append(line)
    return jobs


def all_workflows_have_permissions(root):
    """SEC-6: every workflow declares least-privilege permissions.

    Either workflow-level permissions that grant no write, or -- when there is no
    workflow-level key -- a `permissions:` on every job. write-all (quoted or not) fails
    anywhere; `<scope>: write` fails at workflow level, where it reaches every job.
    """
    d = root / ".github" / "workflows"
    if not d.is_dir():
        return True, "no workflows"
    for f in sorted(d.glob("*.y*ml")):
        text = COMMENT.sub("", f.read_text(encoding="utf-8", errors="replace"))
        if re.search(r"permissions:\s*['\"]?write-all\b", text):
            return False, f"{f.name}: write-all"
        top = top_level_permissions(text)
        if top is None:
            jobs = job_blocks(text)
            bare = [j for j, lines in jobs.items() if not any(re.match(r"^    permissions:", ln) for ln in lines)]
            if not jobs or bare:
                return False, f"{f.name}: no workflow-level permissions" + (f" and job(s) {', '.join(bare)} declare none" if bare else "")
            continue  # every job declares its own permissions: least privilege at job level
        inline, block = top
        flow = re.fullmatch(r"\{(.*)\}", inline)  # flow mapping: permissions: { contents: read }
        if flow:
            block = flow.group(1).split(",")
        elif inline and inline != "read-all":
            return False, f"{f.name}: workflow-level permissions: {inline}"
        writes = [b.strip() for b in block if re.search(r":\s*['\"]?write\b", b)]
        if writes:
            return False, f"{f.name}: workflow-level {', '.join(writes)} (move write scopes to the job)"
    return True, "every workflow declares least-privilege permissions (workflow-level read-only, or on every job)"


RUN_PREFIX = re.compile(r"^(?:\w+=\S*\s+)*(?:(?:uv|poetry|pipenv|hatch)\s+run\s+|python3?\s+-m\s+|npx\s+|bunx\s+|"
                        r"pnpm\s+(?:exec|dlx)\s+|yarn\s+dlx\s+|sudo\s+)*")


PR_TRIGGER = re.compile(r"^on:.*\bpull_request\b|^\s+pull_request(?:_target)?:|^\s*-\s*pull_request\b", re.MULTILINE)
SWALLOWED = re.compile(r"\|\|\s*(?:true|:|exit\s+0)\b")


def run_commands(root, pr_only=False):
    """Every command a workflow `run:` STEP executes (split on && || ; | and newlines), prefixes removed.

    Only real step-level `run:` keys count (not a `with:` input that happens to be called run),
    a command chain that cannot fail (`pytest || true`) does not count, and with pr_only only
    workflows triggered by pull_request are read.
    """
    d = root / ".github" / "workflows"
    cmds = []
    if not d.is_dir():
        return cmds
    for f in sorted(d.glob("*.y*ml")):
        text = drop_disabled(COMMENT.sub("", f.read_text(encoding="utf-8", errors="replace")))
        if pr_only and not PR_TRIGGER.search(text):
            continue
        lines = text.splitlines()
        i, step_keys = 0, None  # indent of the current step's own keys
        while i < len(lines):
            dash = re.match(r"^(\s*)-\s+", lines[i])
            if dash:
                step_keys = len(dash.group(1)) + 2
            m = re.match(r"^(\s*)(-\s+)?run:\s*(.*)$", lines[i])
            if not m or (not m.group(2) and len(m.group(1)) != step_keys):
                i += 1
                continue
            body, indent = [m.group(3)], len(m.group(1))
            if m.group(3).strip() in ("|", ">", "|-", ">-", "|+", ">+"):
                body = []
                i += 1
                while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                    body.append(lines[i])
                    i += 1
            else:
                i += 1
            for chain in re.split(r";|\n", "\n".join(body)):
                if SWALLOWED.search(chain):
                    continue  # `pytest || true` can never fail the job
                for part in re.split(r"&&|\|\||\|", chain):
                    c = RUN_PREFIX.sub("", part.strip().strip("'\""))
                    if c:
                        cmds.append(c)
    return cmds


def runs_tool(root, pattern):
    """A workflow `run:` command starts with one of these tools (not `echo pytest`)."""
    rx = re.compile(rf"^(?:{pattern})(?:\s|$)")
    return any(rx.match(c) for c in run_commands(root, pr_only=True))


SCRIPT_RUN = re.compile(r"^(?:npm|pnpm|yarn|bun)\s+(?:run(?:-script)?\s+)?(?:--?[\w-]+(?:=\S+)?\s+)*([\w:.-]+)")


def package_scripts(root):
    """name -> [script bodies] across every package.json in the repo (monorepos have several)."""
    out = {}
    for f in iter_files(root, ("package.json",)):
        try:
            scripts = json.loads(f.read_text(encoding="utf-8", errors="replace")).get("scripts") or {}
        except (ValueError, AttributeError):
            continue
        for k, v in scripts.items():
            if isinstance(v, str):
                out.setdefault(k, []).append(v)
    return out


def ci_runs(root, pattern):
    """A PR workflow runs the tool: directly (`mypy app`), or through a package script it calls
    (`npm run lint` where scripts.lint is `tsc --noEmit`). Text that merely names the tool does not
    count (#83: `run: echo mypy playwright` passed QA-4/QA-5)."""
    rx = re.compile(rf"^(?:{pattern})(?:\s|$)")
    scripts = None
    for c in run_commands(root, pr_only=True):
        if rx.match(c):
            return True
        m = SCRIPT_RUN.match(c)
        if not m or m.group(1) in ("ci", "install", "i", "add", "init", "exec", "dlx"):
            continue
        if scripts is None:
            scripts = package_scripts(root)
        for body in scripts.get(m.group(1), []):
            for part in re.split(r"&&|\|\||;", body):
                if rx.match(RUN_PREFIX.sub("", part.strip())):
                    return True
    return False


TYPECHECK_TOOLS = r"mypy|pyright|basedpyright|tsc|vue-tsc|next build"
BROWSER_GATES = r"playwright test|cypress run|(?:bash\s+|sh\s+|node\s+)?\S*(?:check[-_]contrast|contrast_audit|layout_audit)\S*"
HEALTH_PATH = r"(?:/api)?(?:/v\d+)?/(?:healthz|health|livez|readyz)"
HEALTH_ROUTE = (rf"(?:\.(?:get|head|route|api_route|all)\s*\(\s*|@\w+(?:\.\w+)*\s*\(\s*|pathname\s*===?\s*|case\s+)"
                rf"[\"'`]{HEALTH_PATH}[\"'`]")
HEADER_SET = (r"[\"'`](?:Content-Security-Policy|X-Content-Type-Options)[\"'`]"
              r"|[\"'`][^\"'`\n]*frame-ancestors[^\"'`\n]*[\"'`]"
              r"|^\s*(?:Content-Security-Policy|X-Content-Type-Options)\s*:")


def health_endpoint(root):
    """OPS-1: a route is registered for the health path (decorator, router call, Workers pathname
    match) or a framework route file exists for it. A string in a client fetch or a comment is not
    an endpoint (#83)."""
    if code_grep(root, HEALTH_ROUTE, (".py", ".ts", ".tsx", ".js", ".mjs")):
        return True
    return any(re.search(r"(?:^|/)(?:healthz|health|livez|readyz)/route\.[jt]sx?$|(?:^|/)pages/api/(?:healthz|health)\.[jt]sx?$",
                         p.relative_to(root).as_posix()) for p in iter_files(root, (".ts", ".tsx", ".js")))


def all_jobs_have_timeouts(root):
    d = root / ".github" / "workflows"
    if not d.is_dir():
        return True
    for f in d.glob("*.y*ml"):
        text = f.read_text(encoding="utf-8", errors="replace")
        if "workflow_call" in text and "uses:" in text and "runs-on" not in text:
            continue
        lines = COMMENT.sub("", text).splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^(\s+)runs-on:", line)
            if not m:
                continue
            if re.match(r"^\s+runs-on:\s*['\"]?ubuntu-slim['\"]?\s*$", line):
                continue  # GitHub ends every job on this runner at 15 minutes
            indent = m.group(1)
            # the job's own keys share runs-on's indent; a step-level timeout does not count
            j = i - 1
            while j >= 0 and (not lines[j].strip() or lines[j].startswith(indent)):
                j -= 1
            k = i + 1
            while k < len(lines) and (not lines[k].strip() or lines[k].startswith(indent)):
                k += 1
            if not any(re.match(rf"^{indent}timeout-minutes:", l) for l in lines[j + 1:k]):
                return False
    return True


USES_REF = re.compile(r"^\s*-?\s*uses:\s*['\"]?([^\s'\"#]+)", re.MULTILINE)
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def uses_tool(root, *actions):
    """True iff a real `uses:` step runs one of these actions, named by `owner/repo`.

    A tool mentioned in a `run:` line, an env value or a step name is not a
    tool that runs -- only a `uses:` ref counts. (Issue #17, PR #21 verdict:
    substring search over workflow text passed `run: echo gitleaks`.) The ref must
    be the action's own repository (or a sub-action of it, e.g.
    github/codeql-action/init): a look-alike such as someone/gitleaks-lookalike
    is not the scanner (#17 round 4 P2-11)."""
    want = tuple(a.lower() for a in actions)
    for m in USES_REF.finditer(workflows(root)):
        path = m.group(1).lower().split("@", 1)[0]
        if any(path == a or path.startswith(a + "/") for a in want):
            return True
    return False


# The actions each check accepts (owner/repo). zricethezav/ is gitleaks-action's former home.
SECRET_SCANNERS = ("gitleaks/gitleaks-action", "zricethezav/gitleaks-action", "trufflesecurity/trufflehog")


def verified_scanner_run(root):
    """SEC-1 for a workflow that runs the gitleaks binary itself: True iff one file
    downloads it from the official gitleaks release page, checks the archive against
    a pinned sha256 and runs a real scan. A checksum-verified binary is stronger than
    an action that downloads an unverified one (SOTA SEC-A5), so it counts; a bare
    `run: echo gitleaks` or a binary from anywhere else does not."""
    d = root / ".github" / "workflows"
    if not d.is_dir():
        return False
    source = re.compile(r"https://github\.com/gitleaks/gitleaks/releases/download/")
    verify = re.compile(r"\bsha256sum\s+(?:-c|--check)\b|\bshasum\s+-a\s*256\s+(?:-c|--check)\b")
    pinned = re.compile(r"\b[0-9a-f]{64}\b")
    scan = re.compile(r"^\s*(?:-\s*)?(?:run:\s*)?(?:\./)?gitleaks\s+(?:git|detect|dir|protect)\b", re.MULTILINE)
    for f in sorted(d.glob("*.y*ml")):
        text = f.read_text(encoding="utf-8", errors="replace")
        if all(p.search(text) for p in (source, verify, pinned, scan)):
            return True
    return False


def unpinned_actions(root):
    """SEC-11 evidence: every workflow `uses:` ref that is not pinned by full SHA."""
    d = root / ".github" / "workflows"
    if not d.is_dir():
        return []
    bad = []
    for f in sorted(d.glob("*.y*ml")):
        for m in USES_REF.finditer(f.read_text(encoding="utf-8", errors="replace")):
            ref = m.group(1)
            if ref.startswith(("./", "docker://")):
                continue  # local actions and docker images are not remote action refs
            if "@" not in ref:
                bad.append(f"{f.name}: {ref} (no ref)")
            elif not FULL_SHA.match(ref.rsplit("@", 1)[1]):
                bad.append(f"{f.name}: {ref}")
            elif re.fullmatch(r"(.)\1{39}", ref.rsplit("@", 1)[1]):
                bad.append(f"{f.name}: {ref} (placeholder SHA, not a commit)")
    return bad


def actions_sha_pinned(root):
    d = root / ".github" / "workflows"
    if not d.is_dir() or not any(d.glob("*.y*ml")):
        return True, "no workflows"
    bad = unpinned_actions(root)
    if not bad:
        return True, "all action refs pinned by full-length SHA"
    shown = "; ".join(bad[:6]) + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else "")
    return False, "unpinned: " + shown


def env_ok(root):
    if not grep(root, r"os\.environ|os\.getenv|process\.env|BaseSettings", (".py", ".ts", ".tsx", ".js")):
        return True
    ignore = read(root, ".gitignore")
    return any(iter_files(root, (".env.example",))) and ".env" in ignore


NODE_LOCKS = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb")
PYTHON_LOCKS = ("uv.lock", "poetry.lock", "pdm.lock")
PINNED_REQUIREMENTS = ("requirements.lock", "requirements-lock.txt")


def requirement_lines(text):
    """The requirements of a pip file: no blank lines, comments, options (-r, -e) or the indented
    `--hash=` / `# via` continuation lines pip-compile writes under each pin."""
    return [s for s in (raw.strip() for raw in text.splitlines()) if s and not s.startswith(("#", "-"))]


def requirement_name(req):
    m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", req)
    return re.sub(r"[-_.]+", "-", m.group(0)).lower() if m else ""


EXACT_VERSION = re.compile(r"===?\s*[^\s,;*\\]+(?=[\s,;\\)]|$)")


def pinned(req):
    """The requirement itself is fixed to one version. A `==` in its environment marker
    (`; python_version == "3.12"`), comment or URL is not a pin, and `==1.*` is a range."""
    spec = re.split(r"\s#|\s--|;", req, maxsplit=1)[0]
    return "@" not in spec and EXACT_VERSION.search(spec) is not None


def pinned_beside(d, reqs):
    """A pip lock next to the manifest pins (`==`) every requirement the manifest names."""
    want = {requirement_name(r) for r in reqs}
    for name in PINNED_REQUIREMENTS:
        if (d / name).is_file():
            locked = requirement_lines((d / name).read_text(encoding="utf-8", errors="replace"))
            if locked and all(pinned(r) for r in locked) and want <= {requirement_name(r) for r in locked}:
                return True
    return False


def workspace_patterns(d):
    """Globs of the npm/yarn/pnpm workspaces whose root is d (empty when d is not a workspace root)."""
    pats = []
    try:
        ws = json.loads((d / "package.json").read_text(encoding="utf-8", errors="replace")).get("workspaces") or []
        pats += ws.get("packages") or [] if isinstance(ws, dict) else ws
    except (OSError, ValueError, AttributeError):
        pass
    # only the list under `packages:`; the file holds other lists too (onlyBuiltDependencies, ...)
    m = re.search(r"^packages:[ \t]*(\[[^\]]*\]|(?:(?:#[^\n]*)?\n(?:[ \t]*(?:-[^\n]*|#[^\n]*)?(?=\n|\Z)\n?)*))",
                  read(d, "pnpm-workspace.yaml"), re.MULTILINE)
    if m and m.group(1).startswith("["):
        pats += [p.strip(" \t\n'\"") for p in m.group(1)[1:-1].split(",") if p.strip()]
    elif m:
        pats += re.findall(r"^[ \t]*-\s*['\"]?([^'\"\s#]+)", m.group(1), re.MULTILINE)
    return [p for p in pats if isinstance(p, str)]


def glob_match(pattern, rel):
    body = re.escape(pattern.removeprefix("./").rstrip("/")).replace(r"\*\*", ".+").replace(r"\*", "[^/]+")
    return re.fullmatch(body, rel) is not None


def locked_by_workspace(root, d):
    """One lockfile at a workspace root locks every member package (npm writes no other)."""
    for up in d.parents:
        if up != root and root not in up.parents:
            break
        if any((up / lock).exists() for lock in NODE_LOCKS):
            rel, pats = d.relative_to(up).as_posix(), workspace_patterns(up)
            if (any(glob_match(p, rel) for p in pats if not p.startswith("!"))
                    and not any(glob_match(p[1:], rel) for p in pats if p.startswith("!"))):
                return True
    return False


def pyproject_requirements(path):
    """Every third-party requirement a pyproject.toml declares, or None when it cannot be told
    (unparsable, Poetry tables, a setuptools setup.py / setup.cfg, or dependencies computed at build time)."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except tomllib.TOMLDecodeError:
        return None
    project = data.get("project", {})
    if "poetry" in data.get("tool", {}) or {"dependencies", "optional-dependencies"} & set(project.get("dynamic", [])):
        return None
    if "project" not in data and ((path.parent / "setup.py").exists()
                                  or re.search(r"^\[(?:metadata|options)", read(path.parent, "setup.cfg"), re.MULTILINE)):
        return None  # the dependencies live in the setuptools file
    tool = data.get("tool", {})
    reqs = list(project.get("dependencies", []))
    groups = [*project.get("optional-dependencies", {}).values(), *data.get("dependency-groups", {}).values(),
              tool.get("uv", {}).get("dev-dependencies", []), *tool.get("pdm", {}).get("dev-dependencies", {}).values()]
    for env in tool.get("hatch", {}).get("envs", {}).values():
        groups += [env.get("dependencies", []), env.get("extra-dependencies", [])]
    for group in groups:
        reqs += [r for r in group if isinstance(r, str)]
    return reqs


def lockfile_ok(root):
    """SEC-10: every package manifest that declares dependencies is locked: a lockfile next to it
    (or at the root of its npm/yarn/pnpm workspace), or every requirement pinned with `==`."""
    for m in iter_files(root, ("package.json", "pyproject.toml", "requirements.txt")):
        d = m.parent
        if m.name == "package.json":
            if not any((d / lock).exists() for lock in NODE_LOCKS) and not locked_by_workspace(root, d):
                return False
            continue
        if m.name == "requirements.txt":
            reqs = requirement_lines(m.read_text(encoding="utf-8", errors="replace"))
        elif (d / "requirements.txt").exists() or any((d / lock).exists() for lock in PYTHON_LOCKS):
            continue  # judged by the requirements file, or locked
        else:
            reqs = pyproject_requirements(m)
            if reqs is None:
                return False
        if not all(pinned(r) for r in reqs) and not pinned_beside(d, reqs):
            return False
    return True


def bilingual(root):
    rd = readme(root)
    has_zh = bool(re.search(r"[一-鿿]", rd))
    has_en = bool(re.search(r"\b(the|and|with|for)\b", rd))
    return (has_zh and has_en) or exists(root, "README.zh-CN.md", "README.zh.md", "README.en.md", "en", "frontend/messages", "locales", "i18n")


# ----------------------------------------------------------------------------- live probes

class Probe:
    """One HTTP fetch, remembered per URL so several checks share it.

    ms = time to first response (status line + headers received, after redirects),
    not the time to download the body -- PERF-1 budgets the first response (首响).
    """
    # Process-wide memo by design (see class docstring); shared mutable state is the point.
    cache: dict[str, Probe] = {}  # noqa: RUF012

    def __init__(self, url):
        self.url, self.status, self.headers, self.ms, self.body, self.error = url, None, {}, None, b"", ""
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={"User-Agent": "vertciti-standards-audit/2.0 (+https://github.com/HUIIIM/.github)"})
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=LIVE["timeout"], context=ctx) as r:
                self.ms = round((time.monotonic() - t0) * 1000)
                self.body = r.read(400_000)
                self.status = r.status
                self.headers = {k.lower(): v for k, v in r.headers.items()}
        except urllib.error.HTTPError as e:
            self.status = e.code
            self.headers = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
            self.error = f"HTTP {e.code}"
        except (TimeoutError, urllib.error.URLError, ssl.SSLError, OSError) as e:
            self.error = str(getattr(e, "reason", e))[:120]
        if self.ms is None:  # error before or instead of a 2xx/3xx response
            self.ms = round((time.monotonic() - t0) * 1000)

    @classmethod
    def get(cls, url):
        if url not in cls.cache:
            cls.cache[url] = cls(url)
        return cls.cache[url]

    def evidence(self):
        return f"{self.url} -> {self.status or self.error} in {self.ms} ms"


def live_url(root):
    return meta_of(root).get("url", "")


def probe_ok(root):
    """REL-1: deployed URL answers 2xx (after redirects) within the timeout."""
    url = live_url(root)
    if not url:
        return None, "no url in repos.json (unprobed)"
    p = Probe.get(url)
    return (p.status is not None and 200 <= p.status < 400), p.evidence()


def health_ok(root):
    m = meta_of(root)
    url = m.get("health") or (m.get("url", "").rstrip("/") + "/healthz" if m.get("url") else "")
    if not url:
        return None, "no url (unprobed)"
    p = Probe.get(url)
    return (p.status == 200), p.evidence()


def live_headers_ok(root):
    """SEC-9: CSP + nosniff + frame protection + HSTS + referrer policy on the live site."""
    url = live_url(root)
    if not url:
        return None, "no url (unprobed)"
    p = Probe.get(url)
    if p.status is None:
        return False, p.evidence()
    h = p.headers
    want = {
        "content-security-policy": "content-security-policy" in h,
        "x-content-type-options": h.get("x-content-type-options", "").lower() == "nosniff",
        "frame": "x-frame-options" in h or "frame-ancestors" in h.get("content-security-policy", ""),
        "strict-transport-security": "strict-transport-security" in h,
        "referrer-policy": "referrer-policy" in h,
    }
    missing = [k for k, v in want.items() if not v]
    return (not missing), ("all five present" if not missing else "missing: " + ", ".join(missing))


def ttfb_ok(root):
    url = live_url(root)
    if not url:
        return None, "no url (unprobed)"
    p = Probe.get(url)
    if p.status is None:
        return False, p.evidence()
    return (p.ms <= 800), f"{p.ms} ms to first response (budget 800 ms)"


def discoverability_ok(root):
    """PUB-1 (sites): robots.txt, sitemap.xml and llms.txt all served."""
    url = live_url(root)
    if not url:
        return None, "no url (unprobed)"
    base = url.rstrip("/")
    missing = [f for f in ("robots.txt", "sitemap.xml", "llms.txt") if Probe.get(f"{base}/{f}").status != 200]
    return (not missing), ("all served" if not missing else "missing: " + ", ".join(missing))


def demo_link_ok(root):
    url = live_url(root)
    if not url:
        return False, "no public url registered"
    host = re.sub(r"^https?://", "", url).split("/")[0]
    return (host in readme(root)), f"README mentions {host}" if host in readme(root) else f"README does not mention {host}"


# ----------------------------------------------------------------------------- checks
# (id, level, kinds, statuses, description, check)
# check(root) -> bool | (bool|None, evidence). None = unprobed (counts as fail, labelled).
CHECKS = [
    # ---- governance (every repo) ----
    ("GOV-1", "MUST", ALL - {"profile", "meta"}, {"active", "archive", "placeholder"}, "LICENSE file present (or README states proprietary/pending)",
     license_ok),
    ("GOV-2", "MUST", ALL, {"active", "archive", "placeholder"}, "CODEOWNERS routes reviews",
     lambda r: exists(r, "CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS")),
    ("GOV-3", "SHOULD", ALL, {"active", "archive", "placeholder"}, ".editorconfig for consistent whitespace",
     lambda r: exists(r, ".editorconfig")),
    ("GOV-4", "MUST", ALL - {"profile", "meta"}, {"active"}, "Status is stated honestly in README (active/archive/early/etc.)",
     lambda r: bool(re.search(r"\b(status|archive[ds]?|early|experimental|stable|beta|alpha|phase)\b|状态|历史档案", readme(r)[:4000], re.IGNORECASE))),
    ("GOV-5", "MUST", ALL, {"archive"}, "Archive banner at top of README",
     lambda r: bool(re.search(r"历史档案|历史快照|archive|已封存", readme(r)[:1500], re.IGNORECASE))),
    ("GOV-6", "SHOULD", {"app", "library", "tool", "site"}, {"active"}, "SECURITY.md in repo (vulnerability reporting route, not only the org default)",
     lambda r: substantive(r, "SECURITY.md", ".github/SECURITY.md", "docs/SECURITY.md")),
    # ---- supply chain / security ----
    ("SEC-1", "MUST", ALL, {"active", "archive", "placeholder"}, "Secret scanning in CI (gitleaks or equivalent)",
     lambda r: uses_tool(r, *SECRET_SCANNERS) or verified_scanner_run(r)),
    ("SEC-2", "MUST", ALL - {"profile"}, {"active"}, "Dependabot covers github-actions + every package ecosystem in repo",
     lambda r: dependabot_ok(r)),
    ("SEC-3", "MUST", CODE, {"active"}, "CodeQL / SAST runs on PRs",
     lambda r: uses_tool(r, "github/codeql-action/init", "github/codeql-action/analyze")),
    ("SEC-4", "SHOULD", CODE, {"active"}, "Dependency review blocks vulnerable additions on PRs",
     lambda r: uses_tool(r, "actions/dependency-review-action")),
    ("SEC-5", "SHOULD", ALL - {"profile"}, {"active"}, "OpenSSF Scorecard published",
     lambda r: uses_tool(r, "ossf/scorecard-action")),
    ("SEC-6", "MUST", ALL, {"active", "archive", "placeholder"}, "Workflows declare least-privilege `permissions:`",
     lambda r: all_workflows_have_permissions(r)),
    ("SEC-7", "SHOULD", CODE, {"active"}, ".env.example documents config; .env is git-ignored",
     lambda r: env_ok(r)),
    ("SEC-8", "MUST", ALL, {"active", "archive", "placeholder"}, "Workflows set timeout-minutes (no 6h runaway jobs)",
     lambda r: all_jobs_have_timeouts(r)),
    ("SEC-9", "SHOULD", {"app", "site"}, {"active"}, "[live] Security headers on the deployed site: CSP, nosniff, frame protection, HSTS, Referrer-Policy",
     live_headers_ok),
    ("SEC-10", "SHOULD", CODE, {"active"}, "Reproducible dependencies: lockfile or pinned requirements for every manifest",
     lambda r: lockfile_ok(r)),
    ("SEC-11", "MUST", ALL, {"active", "archive", "placeholder"}, "Every action referenced by a workflow is pinned by full-length commit SHA (no tag or branch pins)",
     actions_sha_pinned),
    # ---- quality ----
    ("QA-1", "MUST", CODE, {"active"}, "CI workflow runs tests on PRs",
     lambda r: runs_tool(r, r"pytest|vitest|jest|(?:npm|pnpm|yarn|bun) (?:run )?test|go test|cargo test|node --test|unittest|tox|nox|make test")),
    ("QA-2", "MUST", CODE, {"active"}, "Linter/formatter enforced in CI (ruff/eslint/biome/prettier)",
     lambda r: runs_tool(r, r"ruff|eslint|biome|prettier|flake8|black|(?:npm|pnpm|yarn|bun) (?:run )?lint|next lint")
     or bool(re.search(r"^\s*-?\s*uses:\s*['\"]?(?:astral-sh/ruff-action|biomejs/setup-biome|super-linter/)", workflows(r), re.MULTILINE))),
    ("QA-3", "SHOULD", CODE, {"active"}, "pre-commit hooks mirror CI",
     lambda r: exists(r, ".pre-commit-config.yaml")),
    ("QA-4", "SHOULD", {"app"}, {"active"}, "Type checking in CI (mypy/pyright/tsc)",
     lambda r: ci_runs(r, TYPECHECK_TOOLS)),
    ("QA-5", "SHOULD", {"app"}, {"active"}, "Browser-level test or contrast gate in CI (playwright / contrast)",
     lambda r: ci_runs(r, BROWSER_GATES)),
    # ---- product kit / docs ----
    ("DOC-1", "MUST", ALL - {"meta", "profile", "docs"}, {"active"}, "README has a quickstart",
     lambda r: has_section(readme(r), r"quick ?start", r"快速开始", r"getting started", r"30 ?秒", r"30-second")),
    ("DOC-2", "MUST", {"app", "library", "skill", "tool"}, {"active"}, "Product one-pager docs/PRODUCT.md",
     lambda r: substantive(r, "docs/PRODUCT.md")),
    ("DOC-3", "MUST", {"app", "library", "skill", "tool"}, {"active"}, "CHANGELOG.md (Keep a Changelog)",
     lambda r: substantive(r, "CHANGELOG.md")),
    ("DOC-4", "SHOULD", {"app", "library", "tool"}, {"active"}, "Architecture doc or diagram",
     lambda r: substantive(r, "ARCHITECTURE.md", "docs/ARCHITECTURE.md", "docs/architecture.md") or exists(r, "docs/assets/architecture.png")),
    ("DOC-5", "SHOULD", {"app", "library", "skill", "tool"}, {"active"}, "Visual proof (screenshot/GIF) in README",
     lambda r: bool(re.search(r"!\[[^\]]*\]\([^)]+\.(png|gif|jpg|webp|svg)\)", readme(r)))),
    ("DOC-6", "MUST", ALL - {"profile", "meta"}, {"active"}, "README links back to vertciti.com",
     lambda r: "vertciti.com" in readme(r)),
    ("DOC-7", "SHOULD", {"app", "library", "skill", "tool"}, {"active"}, "README has security + license section",
     lambda r: has_section(readme(r), r"secur", r"安全") and has_section(readme(r), r"licen", r"许可")),
    ("DOC-8", "MUST", ALL - {"profile", "meta"}, {"active", "archive", "placeholder"}, "README is left-aligned (no align=center / <center>)",
     lambda r: not re.search(r"align=[\"']?center|<center>", readme(r), re.IGNORECASE)),
    ("DOC-9", "MUST", ALL - {"profile", "meta"}, {"active", "archive", "placeholder"}, "README has no badge strip (shields.io / badge.svg render as '?' in private repos and the mobile app)",
     lambda r: not re.search(r"img\.shields\.io|badge\.svg|badgen\.net", readme(r), re.IGNORECASE)),
    ("DOC-10", "MUST", ALL - {"profile", "meta"}, {"active", "archive", "placeholder"}, "README images are public https URLs (relative images break in private repos and the mobile app)",
     lambda r: not re.search(r"!\[[^\]]*\]\((?!https://)[^)]+\)|<img[^>]+src=[\"'](?!https://)", readme(r), re.IGNORECASE)),
    ("DOC-11", "SHOULD", {"app", "skill", "tool", "site"}, {"active"}, "Bilingual (zh + en) README or localised UI",
     lambda r: bilingual(r)),
    # ---- design (UI repos) ----
    ("UI-1", "MUST", {"app", "skill", "site"}, {"active"}, "Vendored vertciti DNA stylesheet (dna.css / dna-tailwind.css)",
     lambda r: ui_repo(r) is False or any(r.rglob("dna*.css"))),
    ("UI-2", "SHOULD", {"app", "site"}, {"active"}, "dna-drift check wired in CI (vendored DNA cannot silently diverge)",
     lambda r: ui_repo(r) is False or uses_tool(r, "huiiim/.github/.github/workflows/dna-drift.yml")
     or bool(re.search(r"^\s*uses:\s*['\"]?\./\.github/workflows/dna-drift\.ya?ml", workflows(r), re.MULTILINE))),
    # ---- ops / reliability (apps and sites) ----
    ("OPS-1", "MUST", {"app"}, {"active"}, "Health endpoint (/healthz or /health)",
     health_endpoint),
    ("OPS-2", "SHOULD", {"app"}, {"active"}, "Container HEALTHCHECK or compose healthcheck",
     lambda r: not exists(r, "Dockerfile", "backend/Dockerfile", "docker-compose.yml") or grep(r, r"HEALTHCHECK|healthcheck:", ("Dockerfile", ".yml", ".yaml"))),
    ("OPS-3", "SHOULD", {"app"}, {"active"}, "Security response headers set in code (CSP / X-Content-Type-Options / frame-ancestors)",
     lambda r: code_grep(r, HEADER_SET, (".py", ".ts", ".js", ".mjs", ".json", "_headers"))),
    ("OPS-4", "SHOULD", {"app"}, {"active"}, "Container runs as non-root",
     lambda r: not exists(r, "Dockerfile", "backend/Dockerfile", "frontend/Dockerfile") or grep(r, r"^\s*USER\s+(?!root)", ("Dockerfile",))),
    ("OPS-5", "SHOULD", {"app"}, {"active"}, "Structured logs with a request/trace id (OpenTelemetry-style)",
     lambda r: code_grep(r, r"request_id|trace_id|structlog|JsonFormatter|json.*log|opentelemetry", (".py", ".ts", ".js"))),
    ("REL-1", "MUST", {"app", "site"}, {"active"}, "[live] Deployed URL answers (2xx/3xx) within 12 s",
     probe_ok),
    ("REL-2", "SHOULD", {"app"}, {"active"}, "[live] Health endpoint returns 200 on the deployment",
     health_ok),
    ("PERF-1", "SHOULD", {"app", "site"}, {"active"}, "[live] Landing response within 800 ms from the assessor",
     ttfb_ok),
    ("PUB-1", "SHOULD", {"site"}, {"active"}, "[live] robots.txt, sitemap.xml and llms.txt served (search + AI discoverability)",
     discoverability_ok),
    ("PUB-2", "SHOULD", {"app"}, {"active"}, "Public demo or product URL registered and named in README (outsiders can see it run)",
     demo_link_ok),
    # ---- continuity, privacy, AI, legal ----
    ("CONT-1", "SHOULD", {"app"}, {"active"}, "Runbook (docs/RUNBOOK.md): deploy, rollback, backup, restore, key rotation",
     lambda r: substantive(r, "docs/RUNBOOK.md", "RUNBOOK.md", "docs/ops/RUNBOOK.md", "deploy/RUNBOOK.md")),
    ("CONT-2", "SHOULD", {"app"}, {"active"}, "Backup and restore are written down (a restore never tested is not a backup)",
     lambda r: grep(r, r"restore|恢复演练|恢复步骤|backup|备份", ("RUNBOOK.md", "DOCKER_VERIFY.md", "DEPLOY.md", "MUSE-DEPLOY.md"))),
    ("PRIV-1", "SHOULD", {"app"}, {"active"}, "Data handling stated: retention / what is stored / redaction (PRIVACY.md or a section)",
     lambda r: exists(r, "PRIVACY.md", "docs/PRIVACY.md") or grep(r, r"retention|保留期|redact|脱敏|data handling|数据处理", ("SECURITY.md", "README.md", "PRODUCT.md"))),
    ("AI-1", "SHOULD", {"app"}, {"active"}, "LLM-using app has evals with recorded results (not claims)",
     lambda r: (not uses_llm(r)) or any(d.is_dir() and d.name in ("evals", "benchmarks") and not skipped(r, d) for d in r.rglob("*")) or grep(r, r"\beval(s|uation)?\b", ("CHANGELOG.md", "PRODUCT.md"))),
    ("AI-2", "SHOULD", {"app"}, {"active"}, "LLM-using app tests prompt-injection / untrusted-content handling",
     lambda r: (not uses_llm(r)) or code_grep(r, r"injection|untrusted|prompt.?inject", (".py", ".ts", ".tsx", ".js"), is_test_file)),
    ("LEGAL-1", "MUST", ALL - {"profile", "meta"}, {"active"}, "Third-party code copied into the repo (repos.json third_party) carries THIRD_PARTY_NOTICES / ATTRIBUTION",
     lambda r: (not meta_of(r).get("third_party")) or exists(r, "THIRD_PARTY_NOTICES.md", "ATTRIBUTION.md", "NOTICE", "NOTICE.md")),
]


# ----------------------------------------------------------------------------- scoring

def grade_of(score):
    for g, lo in GRADES:
        if score >= lo:
            return g
    return "C"


def audit(root, meta):
    kind, status = meta["kind"], meta["status"]
    results = []
    for cid, level, kinds, statuses, desc, fn in CHECKS:
        if kind not in kinds or status not in statuses:
            continue
        is_live = desc.startswith("[live]")
        if (is_live or cid == "PUB-2") and meta.get("public") is False:
            # Private deployment by design (repos.json "public": false): the live
            # checks do not apply. Recorded, not scored -- and the reason is shown.
            results.append({"id": cid, "level": level, "desc": desc, "ok": "n/a",
                            "evidence": "n/a: " + meta.get("public_reason", "private deployment by design")})
            continue
        if is_live and not LIVE["enabled"]:
            results.append({"id": cid, "level": level, "desc": desc, "ok": None, "evidence": "live probes disabled (run with --live)"})
            continue
        try:
            out = fn(root)
        except Exception as exc:  # noqa: BLE001 -- a broken check must not hide the rest of the report
            out = (False, f"check error: {exc}")
        ok, ev = (out if isinstance(out, tuple) else (bool(out), ""))
        results.append({"id": cid, "level": level, "desc": desc, "ok": ok, "evidence": ev})
    scored = [r for r in results if r["ok"] != "n/a"]
    earned = sum(WEIGHT[r["level"]] for r in scored if r["ok"] is True)
    possible = sum(WEIGHT[r["level"]] for r in scored) or 1
    score = round(earned / possible * 100, 1)
    must_fail = [r["id"] for r in scored if r["level"] == "MUST" and r["ok"] is not True]
    safety_fail = [r["id"] for r in scored if r["id"] in SAFETY_MUST and r["ok"] is False]  # measured failure, not "unprobed"
    unprobed = [r["id"] for r in scored if r["ok"] is None]
    severity = None
    if score < 70 or safety_fail:
        severity = "P0"
    elif score < 85 or must_fail:
        severity = "P1"
    elif score < BAR_MIN:
        severity = "P2"
    return {
        "repo": root.name, "kind": kind, "status": status, "product": meta.get("product", ""),
        "url": meta.get("url", ""), "score": score, "grade": grade_of(score), "bar": BAR,
        "meets_bar": score >= BAR_MIN and not must_fail,
        "severity": severity, "must_failing": must_fail, "unprobed": unprobed,
        "failing": [r["id"] for r in scored if r["ok"] is not True],
        "not_applicable": [r["id"] for r in results if r["ok"] == "n/a"],
        "checks": results,
    }


def missing_row(name, meta, base):
    """A registered repository the assessor could not read (clone failed, not found).

    It is not left out of the card: an unread repository is graded MISSING --
    score 0, grade C, severity P0 -- so the denominator stays the whole
    registry and the gap is published, never hidden (STANDARDS.md §考核 2).
    """
    return {
        "repo": name, "kind": meta["kind"], "status": meta["status"], "product": meta.get("product", ""),
        "url": meta.get("url", ""), "score": 0.0, "grade": "C", "bar": BAR, "meets_bar": False,
        "severity": "P0", "missing": True, "must_failing": ["MISSING"], "unprobed": [],
        "failing": ["MISSING"], "not_applicable": [],
        "checks": [{"id": "MISSING", "level": "MUST", "ok": False,
                    "desc": "Registered repository could not be read by the assessor (clone failed or not found): not graded, counted as failing",
                    "evidence": f"not found under {base}"}],
    }


# Fields of a private repository's row that name its weaknesses (#87, option B). The public card
# keeps score, grade, bar and severity (red grades are still published, STANDARDS §考核 6); which
# checks fail, with their evidence, goes only to the repository's own incident issue.
DETAIL_FIELDS = ("must_failing", "failing", "unprobed", "not_applicable", "checks")


def is_private(name, visibility):
    """Fail-safe: a repository whose visibility could not be read is treated as private."""
    if name == ".github":
        return False  # this repository, public by construction
    return (visibility or {}).get(name, "UNKNOWN").upper() != "PUBLIC"


def redact(row, visibility):
    """The public form of a row: unchanged for public repositories, detail-free for the rest."""
    if row.get("missing") or not is_private(row["repo"], visibility):
        return row
    out = {k: v for k, v in row.items() if k not in DETAIL_FIELDS}
    out.update({"private": True, "must_failing_count": len(row["must_failing"]),
                "failing_count": len(row["failing"])})
    return out


def to_markdown(rows, generated):
    out = []
    out.append("# Portfolio scorecard · 组合记分卡\n")
    out.append(f"Generated {generated} by `standards/audit.py` (independent assessor; live probes {'on' if LIVE['enabled'] else 'off'}). "
               f"Bar = **{BAR}** (score ≥ {BAR_MIN} and no failing MUST). Below the bar is an incident with the severity shown. "
               f"Grades: S ≥95 · A++ ≥90 · A ≥85 · B ≥70 · C <70. Unprobed checks count as failed.\n")
    out.append("| repo | kind/status | score | grade | bar | incident | failing (MUST in bold) |")
    out.append("|---|---|---:|---|---|---|---|")
    for r in rows:
        if r.get("private"):
            fails = (f"{r['failing_count']} failing ({r['must_failing_count']} MUST); private repo: detail in its own incident issue"
                     if r["failing_count"] else "—")
        else:
            fails = ", ".join((f"**{c}**" if c in r["must_failing"] else c) for c in r["failing"]) or "—"
        out.append(f"| {r['repo']} | {r['kind']}/{r['status']} | {r['score']} | {r['grade']} | {'✓' if r['meets_bar'] else '✗'} | {r['severity'] or '—'} | {fails} |")
    below = [r for r in rows if not r["meets_bar"]]
    missing = [r["repo"] for r in rows if r.get("missing")]
    out.append("")
    out.append(f"**{len(rows) - len(below)} of {len(rows)} at or above the bar; {len(below)} incident(s).**\n")
    if missing:
        out.append(f"**{len(missing)} registered repo(s) could not be read by the assessor and are graded MISSING "
                   f"(score 0, C, P0): {', '.join(missing)}.**\n")
    if below:
        out.append("## Incidents · 事故\n")
        for r in sorted(below, key=lambda x: (x["severity"], -x["score"])):
            out.append(f"### {r['severity']} · {r['repo']} · {r['score']} ({r['grade']})\n")
            if r.get("private"):
                out.append(f"- Private repository: {r['failing_count']} failing check(s), {r['must_failing_count']} of them MUST. "
                           "Which checks, with evidence, is recorded only in the repository's own `standards-incident` issue "
                           "(STANDARDS.md §考核 6).")
                out.append("")
                continue
            for c in r["checks"]:
                if c["ok"] is not True and c["ok"] != "n/a":
                    state = "unprobed" if c["ok"] is None else "FAIL"
                    ev = f" — {c['evidence']}" if c["evidence"] else ""
                    out.append(f"- `{c['id']}` {c['level']} {state}: {c['desc']}{ev}")
            out.append("")
    return "\n".join(out)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    args = sys.argv[1:]
    base = Path(args[0]).expanduser()
    only = args[args.index("--only") + 1] if "--only" in args else None
    json_out = args[args.index("--json") + 1] if "--json" in args else None
    json_full = args[args.index("--json-full") + 1] if "--json-full" in args else None
    vis_file = args[args.index("--visibility") + 1] if "--visibility" in args else None
    visibility = json.loads(Path(vis_file).read_text(encoding="utf-8")) if vis_file else None
    md = "--md" in args
    incidents = "--incidents" in args
    LIVE["enabled"] = "--live" in args
    generated = _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%d %H:%MZ")

    rows, missing = [], []
    for name, meta in REGISTRY.items():
        if only and name != only:
            continue
        if meta["status"] == "fork":
            continue
        root = base / name
        if not root.is_dir():
            missing.append(name)
            print(f"{name}: not found under {base} -- graded MISSING (0, C, P0)", file=sys.stderr)
            rows.append(missing_row(name, meta, base))
            continue
        rows.append(audit(root, meta))

    failed_must = sum(len(r["must_failing"]) for r in rows)
    # Without --visibility every repository's detail is shown (local use); with it, the
    # published outputs (--json, --md, --incidents, stdout) carry only the redacted rows.
    public = [redact(r, visibility) for r in rows] if visibility is not None else rows

    def card(rs):
        return json.dumps({
            "generated": generated, "bar": BAR, "bar_min": BAR_MIN, "live": LIVE["enabled"],
            "grades": dict(GRADES), "weights": WEIGHT, "missing_repos": missing,
            "summary": {"repos": len(rs), "at_bar": sum(1 for r in rs if r["meets_bar"]),
                        "incidents": sum(1 for r in rs if not r["meets_bar"])},
            "repos": rs,
        }, ensure_ascii=False, indent=1) + "\n"
    if json_out:
        Path(json_out).write_text(card(public), encoding="utf-8")
    if json_full:
        Path(json_full).write_text(card(rows), encoding="utf-8")
    if incidents:
        keys = ("repo", "score", "grade", "severity", "must_failing", "failing", "unprobed",
                "private", "must_failing_count", "failing_count")
        print(json.dumps([{k: r[k] for k in keys if k in r} for r in public if not r["meets_bar"]],
                         ensure_ascii=False, indent=1))
    elif md:
        print(to_markdown(public, generated))
    else:
        for r in public:
            print(f"\n{r['repo']}  [{r['kind']}/{r['status']}]  {r['score']} {r['grade']}  "
                  f"{'at bar' if r['meets_bar'] else 'INCIDENT ' + r['severity']}")
            for c in r.get("checks", []):
                if c["ok"] is not True and c["ok"] != "n/a":
                    state = "?" if c["ok"] is None else "✗"
                    print(f"  {state} {c['id']:7} {c['level']:6} {c['desc']}" + (f"  [{c['evidence']}]" if c["evidence"] else ""))
    # 2 = registered repositories could not be read (the card is incomplete);
    # 1 = at least one MUST failing; 0 = clean.
    sys.exit(2 if missing else 1 if failed_must else 0)


if __name__ == "__main__":
    main()
