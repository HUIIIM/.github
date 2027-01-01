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
# A backtick fence has no other backtick on its opening line: ```x``` on one line is inline code.
FENCE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
# The signature Claude Code adds to descriptions. It says who wrote the text, so it is no evidence.
SIGNATURE = re.compile(
    r"^[\W_]*Generated (?:by|with) \[Claude Code\]\(\S+\)[\W_]*$"
    r"|^\s*https://claude\.ai/code/session_\w+\s*$")


def comment_start(line, closes_below):
    """Where a hidden comment starts on this line, or -1.

    closes_below: a later line of the same paragraph holds "-->".
    """
    spans = [m.span() for m in CODE_SPAN.finditer(line)]
    for mark in re.finditer("<!--", line):
        at = mark.start()
        if any(a <= at < b for a, b in spans):
            continue
        if at <= 3 and not line[:at].strip():
            return at  # starts the line: hidden up to "-->", or to the end of the description
        # Inside a paragraph GitHub shows an unclosed "<!--" as plain text.
        if closes_below or "-->" in line[at:]:
            return at
    return -1


def visible(body):
    """Yield (line, is_code) for what a reader sees: no comments and no Claude Code signature."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    closes_below = [False] * len(lines)
    for i in range(len(lines) - 2, -1, -1):
        closes_below[i] = bool(lines[i + 1].strip()) and ("-->" in lines[i + 1] or closes_below[i + 1])
    fence, hidden = "", False
    for number, line in enumerate(lines):
        if fence:
            mark = FENCE.match(line)
            if mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            yield line, True
            continue
        shown = ""
        while True:
            if hidden:
                end = line.find("-->")
                if end < 0:
                    break
                line, hidden = line[end + 3:], False
            start = comment_start(line, closes_below[number])
            if start < 0:
                shown += line
                break
            shown, line, hidden = shown + line[:start], line[start + 4:], True
        mark = FENCE.match(shown)
        if mark:
            fence = mark[1]
            yield shown, True
        elif not SIGNATURE.match(shown):
            yield shown, False


def sections(body):
    """Map each required section found in the description to the text under its heading."""
    found: dict[str, list[str]] = {}
    current, level = None, 0
    for line, is_code in visible(body):
        heading = None if is_code else HEADING.match(line)
        if heading:
            name = next((r for r in REQUIRED if heading[2].startswith(r)), None)
            if name:
                current, level = name, len(heading[1])
                found.setdefault(name, [])
            elif len(heading[1]) <= level:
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
