---
name: review
description: 'Start a review loop with a separate reviewer session on existing work (the current diff, a branch, or a plan/design doc) from any session, including one that did not begin with /brief or /build. Use when the user says review this, review the diff, review this branch, start a review loop, or wants another agent to check existing work.'
---

# Review

An entry point into the `converge` loop for work this session did not author:
changes the user wrote, a branch from an earlier session, or a document that
never went through `/brief`. You orient, then run the loop.

Order: **target -> orient -> stance -> loop -> finish -> report**.

## 1. Pick the target

From the arguments:

- A `.md` path -> plan mode on that file.
- A git ref -> code mode with that ref as `--base`.
- Nothing -> code mode against the repo's main branch named in `AGENTS.md`, or
  `git symbolic-ref refs/remotes/origin/HEAD`. Confirm the diff is non-empty
  (`git diff <base>...HEAD --stat`).

Code mode reviews the commit at `HEAD`, and `agent-review` refuses to start
while tracked files have uncommitted changes, because the reviewer would read
content no commit holds (see `converge`, "Code rounds review a commit"). If
`git status --short --untracked-files=no` shows changes, they have to be
committed first: in Fix stance commit them on the branch yourself; in Report
stance ask the user before committing their work.

When the branch has an open PR (`gh pr view --json number,isDraft`), note its
number for step 4. Reviewing a PR that is not checked out is out of scope; ask
the user to check out the branch.

## 2. Orient before round 1

You will be the responding agent in the loop and cannot evaluate or dispute a
finding about code you do not understand. Before round 1:

- Read the diff (or document) end to end plus enough surrounding code to know
  what the change does.
- Read the repo's `AGENTS.md` / `CLAUDE.md` and the area guides for the touched
  code.
- If the intent is not recoverable from the work itself, ask one clarifying
  question. Skip this when intent is obvious.

## 3. Stance: fix or report

Pick from the user's phrasing and the repo's docs; ask only if both leave it
open. When the repo's PR doc says every pull request is reviewed before it is
marked ready, the stance for a branch with a PR is **Fix**, with no question.

- **Fix** ("review and fix", "get this ready"): adopt authorship, verify each
  finding against the code, fix accepted ones between rounds, dispute wrong
  ones, and run fresh validation before round 1 and after every round of fixes.
- **Report** ("what does Codex/Gemini/Claude think", "review this", default for
  the user's own changes): edit nothing. Run round 1, verify each finding
  against the code, then run round 2 disputing false positives. Cap at two
  rounds; deliver what survives.

In Fix stance on work you did not write, never revert or rewrite beyond what
accepted findings require, and list every file you touched. Commit each round's
fixes before the next round.

## 4. Run the loop

Follow the `converge` skill; it owns routing, fallback, lenses, stopping rules,
and the disagreement rule. Use a fresh out-dir per loop so stale session IDs or
`round-N.json` files from an earlier loop in the same repo never mix:

```bash
OUT="$(git rev-parse --show-toplevel)/.agents/converge/review-$(date +%Y%m%d-%H%M%S)" && mkdir -p "$OUT"
~/.agents/skills/converge/bin/agent-review \
  --mode code --base <base> --round 1 --out "$OUT" --workdir "$PWD" \
  --author <claude|codex|gemini>
```

Pass `--reviewer <provider>[:<model>]` and `--effort <level>` when the user
specified a reviewer or model. For a document target, use
`--mode plan --input <file>`.

Checkpointing follows `converge`: plan mode pauses after each round; code mode
runs its rounds and reports, interrupting early only for a contested finding or
a stalemate.

## 5. Finish what the repo's process asks

An approval ends the loop. It does not end the task. In Fix stance on a branch
with a PR, when the repo's `AGENTS.md` or PR process doc says what follows an
approved review (shaping the commits, finishing the PR body, marking the PR
ready, watching the checks, merging or waiting for human approval), take those
steps in the doc's order without asking, then report. Shape the commits before
you mark the PR ready. Stop early only where the doc says the next step is the
user's.

In Report stance, or in a repo with no such process, go straight to the report.

## 6. Report

- Reviewer(s) and model(s) used (including any automatic fallback)
- Verdict and standing findings with `file:line` and status (fixed, disputed,
  or contested with both arguments stated fairly)
- In Fix stance: files changed and actual fresh validation results
- Deliberately unaddressed `minor`/`nit` items
- Path to the round files
- The steps of section 5 you took, and the state the PR is in now

Whether to push and publish follows the repo's docs first and the user's
request second. When the repo's PR doc says the review runs on the PR, do both
without asking: push before each round, publish each round with
`publish-review` (`--new-only` from round 2 on), commit and push fixes as new
commits, and post replies with
`publish-reply --author "<Your Harness> (<Your Model>)"`. `publish-review`
posts the review on the commit the round reviewed and refuses one the PR does
not contain.
