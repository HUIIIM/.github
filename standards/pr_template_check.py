#!/usr/bin/env python3
"""Check that a pull request description fills in the three required template sections.

    python3 standards/pr_template_check.py "$GITHUB_EVENT_PATH"

Presence only: a section counts when its heading exists and real text follows it. Whether the
text is true is for the independent assessment (standards/IVV.md). The description is read from
the event file as plain data, so the check needs no token and posts no comments.
"""
import json
import re
import sys
from pathlib import Path

REQUIRED = ("文档影响", "结构结论", "证据指针")

# Pull requests opened before this moment used the old template and are not checked.
ENFORCED_SINCE = "2027-01-01T19:00:00Z"

HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.*)$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def sections(body):
    """Map each required section found in the description to the text under its heading."""
    # GitHub hides everything after an unclosed "<!--", so it does not count as text either.
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", (body or "").replace("\r\n", "\n"), flags=re.DOTALL)
    found: dict[str, list[str]] = {}
    current, level, fence = None, 0, ""
    for line in text.split("\n"):
        mark = FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif mark:
            fence = mark[1]
        else:
            heading = HEADING.match(line)
            if heading:
                name = next((r for r in REQUIRED if heading[2].startswith(r)), None)
                if name:
                    current, level = name, len(heading[1])
                    found.setdefault(name, [])
                    continue
                if len(heading[1]) <= level:
                    current = None
                continue  # a sub-heading alone is not content
        if current:
            found[current].append(line)
    return {name: "\n".join(lines) for name, lines in found.items()}


def missing(body):
    """Required sections that are absent, or hold no letter, digit or CJK character."""
    got = sections(body)
    return [name for name in REQUIRED if not re.search(r"[^\W_]", got.get(name, ""))]


def exempt(pull):
    """Why this pull request is not checked, or "" when it is."""
    if pull["user"]["type"] == "Bot":
        return "opened by a bot, which writes its own description"
    if pull["created_at"] < ENFORCED_SINCE:
        return f"opened before {ENFORCED_SINCE}, with the old template"
    return ""


def main(path):
    pull = json.loads(Path(path).read_text(encoding="utf-8"))["pull_request"]
    reason = exempt(pull)
    if reason:
        print(f"Not checked: {reason}.")
        return 0
    lacking = missing(pull["body"])
    if lacking:
        print("::error::PR 模板必填节缺位或为空 / required PR template sections missing or empty: "
              + "、".join(lacking))
        return 1
    print("All required PR template sections are present and filled in.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
