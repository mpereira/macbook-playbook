---
name: build
description: 'Implement a feature and loop with a cross-model reviewer until the code converges. Resolves open questions first, implements, runs fresh repo validation commands, then reviews the diff with another model family until no blocking findings remain. Use when the user says build, build it, implement this, ship this, or hands over a plan produced by /brief.'
---

# Build

Phase two. Implement, validate on the exact tree, then let another model family
try to break it before a human sees it.

Order: **plan -> questions -> implement -> validate -> loop -> ship or report**.

## 1. Find the plan

If the user named one, use it. Otherwise look for a plan from `/brief`:

```bash
ls -t "$(git rev-parse --show-toplevel)/.agents/plans/"*.md 2>/dev/null | head
```

If a plan exists and matches the request, state which one you are using and
continue. If several match, ask which. If none exists, treat the user's message
as the spec, or suggest `/brief` first if the design is genuinely open.

A plan's **Non-goals** section is binding. Do not quietly expand past it.

## 2. Ask only what is still open

Ask only for what the plan genuinely left open. Never re-ask a question the
plan or the code already answers. If working without a plan, follow `/brief`
step 2 (design-tree grilling with concrete options).

## 3. Read the repo's rules before writing code

Read `AGENTS.md` / `CLAUDE.md` and the area guides for every directory you will
touch. Check worktree requirements, generated-file rules, configuration rules,
and PR autonomy rules up front. Match the surrounding code's naming, idioms,
and module seams.

## 4. Implement

Work through the plan's vertical slices in order. Where reality contradicts the
plan, reality wins; record the divergence clearly for the report.

Commit before every review round. A code round reviews the commit at `HEAD`,
and `agent-review` refuses to start while tracked files have uncommitted
changes, because the reviewer would read content no commit holds (see
`converge`, "Code rounds review a commit"). Work on a branch, not the main
branch.

- When the repo's docs say every change goes through a draft PR with published
  review rounds (such as `mpereira-org`'s `agent_docs/pr_review_process.md`),
  push and open the draft PR before running the review loop, and commit and
  push fixes as new commits between rounds, so each round's commit is on the
  PR before the round starts.
- When the repo has no such doc, commit locally between rounds and leave
  pushing and history shaping to the repo's docs or the user.

## 5. Fresh validation before every review round

Run the repo's own checks on the exact working tree: formatter, linter, type
checker, and scoped tests. Never rely on a test result from an earlier edit.

This is the cheap gate. A cross-model review round costs real time and tokens,
and local tooling catches syntax, lint, and type errors in seconds. Never open
a review round on code that fails local validation.

## 6. Loop with a cross-model reviewer

Follow the `converge` skill in code mode, passing your own provider as
`--author`:

```bash
OUT="$(git rev-parse --show-toplevel)/.agents/converge" && mkdir -p "$OUT"
~/.agents/skills/converge/bin/agent-review \
  --mode code --base origin/main --round 1 \
  --out "$OUT" --workdir "$PWD" --author <claude|codex|gemini>
```

Pass `--reviewer <provider>[:<model>]` and `--effort <level>` if the user
requested a specific reviewer or model.

Code mode runs all rounds without checkpointing, stopping early only for a
contested finding or a stalemate.

Between rounds: verify every finding against the actual code before accepting
it, fix what holds up, re-run local validation on the updated tree, commit the
fixes (and push them if the repo publishes rounds), write `reply-N.md` marking
each finding `FIXED` (with the commit SHA) or `DISPUTED` (with file:line
evidence), publish replies if the repo publishes rounds, then run the next
round. Do not commit while a round runs: `agent-review` rejects a round whose
`HEAD` or tracked files changed before the reviewer returned.

`converge` owns the stopping rules and the disagreement rule: **never make a
change you believe is wrong just to end the loop.**

## 7. Ship or report

Follow the repo's docs first and the user's request second:

- If the repo's `AGENTS.md` / PR process doc defines an autonomous flow
  (shaping commits, updating the PR body, running `make pr_mark_ready`, watching
  checks, merging or waiting for `approved-by-human`, rolling out), execute
  those steps in the doc's order without asking and report the final state.
  Shape the commits before you mark the PR ready.
- Otherwise, stop after the loop and report:
  - What was built against the plan and any divergences
  - Exact validation commands and actual results (never claim green on a failed check)
  - Reviewer(s) and model(s) used, findings fixed, contested items, and unfixed `minor`/`nit` items
