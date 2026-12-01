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
ls -t "$(git rev-parse --show-toplevel)/.agents/plans/"*.md \
      "$(git rev-parse --show-toplevel)/.claude/plans/"*.md 2>/dev/null | head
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

Check the repo's pull request doc for when to commit:

- When the repo's docs say every change goes through a draft PR with published
  review rounds (such as `mpereira-org`'s `agent_docs/pr_review_process.md`),
  commit, push, and open the draft PR before running the review loop, and push
  fixes as new commits between rounds.
- When the repo has no such doc and the user did not ask to commit, leave the
  changes uncommitted during the loop so history stays clean.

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
it, fix what holds up, re-run local validation on the updated tree, write
`reply-N.md` marking each finding `FIXED` (with commit SHA when committed) or
`DISPUTED` (with file:line evidence), publish replies if the repo publishes
rounds, then run the next round.

`converge` owns the stopping rules and the disagreement rule: **never make a
change you believe is wrong just to end the loop.**

## 7. Ship or report

Follow the repo's docs first and the user's request second:

- If the repo's `AGENTS.md` / PR process doc defines an autonomous flow
  (shaping commits, updating the PR body, running `make pr_mark_ready`, watching
  checks, merging or waiting for `approved-by-human`, rolling out), execute
  those steps without asking and report the final state.
- Otherwise, stop after the loop and report:
  - What was built against the plan and any divergences
  - Exact validation commands and actual results (never claim green on a failed check)
  - Reviewer(s) and model(s) used, findings fixed, contested items, and unfixed `minor`/`nit` items
