---
name: brief
description: 'Turn a rough feature request into an implementation plan that has survived review by a separate agent session. Interviews down the decision tree, writes a vertical-slice plan, then loops with that reviewer until the plan converges. Use when the user says brief, brief me, plan this, write a plan, spec this out, or asks to think through an approach before any code is written. Pairs with /build, which implements the resulting plan.'
---

# Brief

Phase one of a two-phase workflow. Produce a plan that a separate reviewer session
has already tried to break. `/build` implements what comes out of this.

Order: **recon -> grill -> plan -> loop**.

## 1. Recon before you ask anything

Spend a bounded pass on the actual code first: enough to know which parts of
the request the repo already answers.

- Read the repo's `AGENTS.md` / `CLAUDE.md` and the area guides they point to.
- Find the exact files and module seams the request touches.
- Check for existing patterns or helpers doing something similar so the plan
  deepens an existing seam instead of adding a shallow wrapper or a second
  convention.

Keep it proportionate: a few targeted searches and file reads, not a full audit.

## 2. Grill down the decision tree

Use `AskUserQuestion` (or direct structured questions if the harness has no
question tool). Resolve upstream forks before asking downstream questions that
depend on them. Aim to finish in one or two focused rounds rather than
drip-feeding.

Cover the branches that actually shape the design:

- **Scope edges:** what is explicitly not in this change.
- **Approach forks:** where two designs are defensible and the choice changes
  everything downstream.
- **Module seams:** which existing module owns the behavior and what interface
  stays clean.
- **Done criteria and constraints:** tests, migrations, backwards compatibility,
  rollout risk.

Rules:

- **Never ask what the code answers.** If recon settles it, settle it.
- **Never ask what the user already said.**
- Give 2 to 4 concrete options per question. Put your recommendation first and
  mark it `(Recommended)`.
- Stop once the remaining unknowns would not invalidate the plan.

If the request is unambiguous, say so and skip straight to step 3.

## 3. Write the plan

```bash
mkdir -p "$(git rev-parse --show-toplevel)/.agents/plans"
```

Write to `.agents/plans/<slug>.md` (persists across sessions so `/build` can pick
it up later). Verify an artifact path is ignored from the repo root
(`git -C "$(git rev-parse --show-toplevel)" check-ignore -q .agents/plans/check.md`),
or append `.agents/` to `"$(git rev-parse --git-path info/exclude)"` (which
works in linked worktrees too) so draft plans are never staged. Slug from the
feature, e.g. `reddit-alert-date-range.md`.

Structure:

```markdown
# <Feature>

## Goal
One paragraph. What is true after this ships that is not true now.

## Non-goals
Explicit. This stops scope creep during /build.

## Decisions
Each fork resolved in step 2, with the chosen option and the reason.

## Module seams
Which existing modules absorb this change, and why no parallel abstraction is
needed (or why a new boundary is justified).

## Steps
Ordered vertical slices. Name real files and functions. Each step states the
behavior delta and how to verify it on its own.

## Verification
The exact commands that prove it works. Read the repo's agent docs for the real
targets rather than guessing.

## Review
Expected PR label (`needs-human-review` or `does-not-need-human-review`) with a
one-sentence reason, plus target reviewer(s) if specified by the user.

## Risks
What could make this plan wrong, and the cheapest signal that it has.
```

Name real paths and symbols. A plan that says "update the API layer" cannot be
reviewed, and the reviewer will reject it.

## 4. Loop with a reviewer

Follow the `converge` skill in plan mode, passing your own provider as
`--author` so the runner picks the reviewer (never review the plan yourself):

```bash
OUT="$(git rev-parse --show-toplevel)/.agents/converge" && mkdir -p "$OUT"
~/.agents/skills/converge/bin/agent-review \
  --mode plan --input .agents/plans/<slug>.md --round 1 \
  --out "$OUT" --workdir "$PWD" --author <claude|codex|gemini>
```

Pass `--reviewer <provider>[:<model>]` and `--effort <level>` when the user
named a specific reviewer or model. If the user asked for multiple reviewers,
run them in parallel with `--tag <reviewer>` and complementary lenses
(`--lens skeptic`, `--lens architect`).

Plan mode is **checkpointed**: after each round, show the user the findings and
what you intend to change, then continue. Edit the plan file in place between
rounds so `/build` reads the final agreed version.

`converge` owns the stopping rules and the disagreement rule. Do not weaken the
plan just to make the reviewer approve it. A contested finding goes to the user
with both arguments.

## 5. Hand off

Report:

- Path to the converged plan
- What changed across rounds (findings that actually improved the plan)
- Anything contested and still open
- The suggested next command:

```bash
/build .agents/plans/<slug>.md
```

Do not start implementing. The split between `/brief` and `/build` is the
checkpoint between deciding and doing.
