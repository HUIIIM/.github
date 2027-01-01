# Contributing

Short version: find a task → fork → open a PR → wait for review.

## 1. Find something to work on

Check the repo's open issues. No suitable issue? Open one first describing
the problem — drive-by PRs without context are likely to be closed.

## 2. Fork and branch

Fork the repo, create a branch named after what it does
(e.g. `fix-login-timeout`, `docs-zh-readme`).

## 3. Open a pull request

Fill in the PR template:

- **What changed** — one paragraph, plain language
- **How you verified it** — commands run, tests, screenshots
- **Linked issue** — `Closes #123`
- **Docs impact (文档影响)** — the docs you changed, or "none" with a reason
- **Structure (结构结论)** — what changes in the code structure, or "n/a"
- **Evidence (证据指针)** — test output or CI run for the current head

Keep the last three headings and fill them in: in the `.github` repository, CI fails when one is
missing or empty.

Keep PRs small and focused: one change per PR.

## 4. Wait for review

Every PR gets a human review. Expect questions, not just approvals —
that's how the bar stays high.

## Ground rules

- **No secrets in PRs.** No tokens, keys, or credentials — not even "test" ones.
- Docs fixes are first-class contributions.
- Be kind. See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

This file cascades as the default for every repository under
[@HUIIIM](https://github.com/HUIIIM) that doesn't define its own guide.
