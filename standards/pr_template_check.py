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
# List bullets, list numbers and quote marks in front of a line's text.
MARKERS = r"(?:[ \t]*(?:>|(?:[-*+]|\d{1,9}[.)])(?=[ \t]|$)))+"
LEAD = re.compile(rf"^(?:{MARKERS})?[ \t]*(?:\[[ xX]\](?=[ \t]|$))?")
# Where a block may open: at most 3 spaces in, or as the text of a list item (after its box) or quote.
OPENS = rf"^(?:(?P<lead>{MARKERS}(?:\t| {{0,4}}))(?:\[[ xX]\][ \t]+)?| {{0,3}})"
# A backtick fence has no other backtick on its opening line: ```x``` on one line is inline code.
FENCE = re.compile(OPENS + r"(?P<fence>`{3,}(?=[^`]*$)|~{3,})")
COMMENT_BLOCK = re.compile(OPENS + r"<!--")
# What matters inside a paragraph: an escaped character, a code span or a comment mark.
TOKEN = re.compile(r"\\[!-/:-@\[-`{-~]|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<!--")
# The signature Claude Code adds to descriptions. It says who wrote the text, so it is no evidence.
SIGNATURE = re.compile(
    r"^[\W_]*Generated (?:by|with) \[Claude Code\]\([^\s)]+\)[\W_]*$"
    r"|^\s*https://claude\.ai/code/session_\w+\s*$")


def without_comments(line, hidden, closes_below):
    """Remove the comments from one line outside code blocks.

    hidden is "" or the kind of comment still open from the line before: "block" or "inline".
    closes_below: a later line of the same paragraph holds "-->".
    Returns the visible text and the kind of comment left open.
    """
    shown, at = [], 0
    if hidden:
        end = line.find("-->")
        if end < 0:
            return "", hidden
        at, block = end + 3, hidden == "block"
    else:
        block = bool(COMMENT_BLOCK.match(line))
    last_close = line.rfind("-->")
    while True:
        # A line that starts with a comment is raw HTML: no code spans, no escapes.
        start = line.find("<!--", at) if block else -1
        if not block:
            token = TOKEN.search(line, at)
            while token and token[0] != "<!--":
                token = TOKEN.search(line, token.end())
            # GitHub shows a mark that is never closed in its paragraph as plain text.
            if token and (closes_below or last_close >= token.start() + 2):
                start = token.start()
        if start < 0:
            return "".join(shown) + line[at:], ""
        shown.append(line[at:start])
        if last_close < start + 2:
            return "".join(shown), "block" if block else "inline"
        at = line.find("-->", start + 2) + 3


def fence_state(line, lead, fence):
    """Say what one line does to an open code block: "in", "closes" it, or is "past" its list item or quote."""
    text = line.strip()
    if ">" in lead:
        if not text.startswith(">"):
            return "past"
        text = text.lstrip("> \t")
    else:
        flat = line.expandtabs(4)
        indent = len(flat) - len(flat.lstrip()) - len(lead.expandtabs(4))
        if text and indent < 0:
            return "past"
        if indent > 3:
            return "in"
    return "closes" if text.startswith(fence) and not text.strip(fence[0]) else "in"


def visible(body):
    """Yield (line, is_code) for what a reader sees: no comments and no Claude Code signature."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    closes_below = [False] * len(lines)
    for i in range(len(lines) - 2, -1, -1):
        closes_below[i] = bool(lines[i + 1].strip()) and ("-->" in lines[i + 1] or closes_below[i + 1])
    fence = lead = hidden = ""
    for number, line in enumerate(lines):
        state = fence_state(line, lead, fence) if fence else "past"
        if state != "past":
            fence = "" if state == "closes" else fence
            yield line, True
            continue
        mark = None if hidden else FENCE.match(line)
        fence = mark["fence"] if mark else ""
        if mark:
            lead = mark["lead"] or ""
            yield line, True
            continue
        shown, hidden = without_comments(line, hidden, closes_below[number])
        if not SIGNATURE.match(shown):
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
            # A bullet, a list number or a ticked box alone is not content.
            found[current].append(line if is_code else LEAD.sub("", line, count=1))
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
