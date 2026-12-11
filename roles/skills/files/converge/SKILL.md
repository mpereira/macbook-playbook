---
name: converge
description: 'Run an automated cross-model review loop across Claude, Codex, and Gemini (agy) until a plan or code change converges, instead of the human copy-pasting between agents. Use when the user says converge, review loop, run it past Codex/Claude/Gemini, get another agent to review this, iterate with the reviewer, or asks for a second model to check a plan or diff before it ships.'
---

# Converge

A cross-model review loop. You author, another model family reviews in
read-only mode, you verify and respond, and the loop repeats until blocking
findings are resolved or a real disagreement needs a human call.

Invoke as `/converge plan <file>` or `/converge code [base-branch]`.
The base branch defaults to the repo's main branch named in `AGENTS.md`, or
`git symbolic-ref refs/remotes/origin/HEAD`.

## Hard cross-model rule

**Never review your own work using a same-family subagent.** Reviews always run
through an external headless CLI (`codex exec`, `claude -p`, or `agy -p`) via
`bin/agent-review` in read-only mode.

## Reviewer routing, models, and fallback

Default review models and fallback chains live in `~/.agents/converge.json`
(provisioned by `macbook-playbook`):

- **Claude author:** defaults to `codex` (fallback `gemini`)
- **Gemini / Antigravity author:** defaults to `codex` (fallback `claude`)
- **Codex author:** defaults to `gemini` (fallback `claude`)

Default review models:
- `codex`: `gpt-6.2-sol` (`high` reasoning effort)
- `claude`: `claude-opus-5-5` (`high` effort)
- `gemini`: `gemini-4-neon-high` (via `agy`)

When the user specifies a reviewer or model for the task, pass it explicitly:

```bash
--reviewer gemini
--reviewer codex:gpt-6.2-astra --effort xhigh
--reviewer claude:claude-opus-5-5 --effort high
```

If a provider is out of credits/usage, rate-limited, unauthenticated, or
missing, `agent-review` automatically falls back to the next provider in the
chain (including mid-loop Round 2+ handoff using the previous round's JSON) and
records `meta.fallback_from` in `round-N.json`.

For a private GitHub PR reviewed from Codex with the operator's configured
reviewer, replace `--base REF` in each code round with `--configured-pr URL`
and use `--author codex`. Give the full PR URL. Set `OUT=$(mktemp -d)` for the first round and
reuse that directory for later rounds. The runner checks the pushed head, reads the primary
reviewer and model from `~/.agents/converge.json` each round, and stops if that
reviewer cannot run. A request for another reviewer uses the explicit-reviewer
workflow and requires authorization for the private source and destination.

## Setup

Three scripts live in this skill directory:

- `~/.agents/skills/converge/bin/agent-review` (cross-model runner)
- `~/.agents/skills/converge/bin/publish-review` (posts review round + sets `approved-by-<reviewer>`)
- `~/.agents/skills/converge/bin/publish-reply` (posts author replies; `--author` is required)

Run them by these exact paths. Claude Code's sandbox exempts
`~/.agents/skills/converge/bin/agent-review` by matching the command text, and
the reviewer CLIs it starts need to run outside the sandbox.

## Code rounds review a commit

In code mode, `agent-review` reviews the commit at `HEAD`, not your working
tree:

- **Commit before every round.** It refuses to start while tracked files have
  uncommitted changes (staged or not). The reviewer reads the working tree, so
  a verdict on a dirty checkout would cover content that no commit holds.
  Untracked files do not count: no commit holds them, and the loop's own
  artifacts are untracked.
- **Push before the round when the round goes to a PR.** `agent-review`
  records `HEAD` as `meta.commit` in the round file, and `publish-review` posts
  the review on that commit. It refuses a commit the PR does not contain, and
  it refuses a round file with no `meta.commit` (plan rounds have none).
- **Leave the checkout alone while a round runs.** If `HEAD` moves or a
  tracked file changes before the reviewer returns, `agent-review` rejects the
  round and writes nothing. Commit and push the fixes for round N only after
  round N has finished, then run round N+1.

## The loop

Write round artifacts to `.agents/converge/` at the repo root. Before writing
there in an unfamiliar repository, verify an artifact path is ignored from the
repo root (`git -C "$(git rev-parse --show-toplevel)" check-ignore -q .agents/converge/round-1.json`)
or append `.agents/` to `"$(git rev-parse --git-path info/exclude)"` (which
works in linked worktrees too) so transcripts never get staged. Set it once per session:

```bash
OUT="$(git rev-parse --show-toplevel)/.agents/converge" && mkdir -p "$OUT"
```

**Round 1**

In code mode, commit the work first, and push it when the round goes to a PR.

```bash
~/.agents/skills/converge/bin/agent-review \
  --mode code --base origin/main --round 1 \
  --out "$OUT" --workdir "$PWD" --author <claude|codex|gemini>
```

For plan review, swap `--mode code --base origin/main` for
`--mode plan --input PLAN.md`. The script prints the path to `round-N.json`;
read it.

**Rounds 2+**

In code mode, commit your fixes as new commits, and push them when the round
goes to a PR. Write your response to `$OUT/reply-N.md`: one section per
finding, under a heading carrying the finding id and `FIXED` (with the commit
SHA) or `DISPUTED`, such as `## stale-cursor-on-retry: FIXED`. Then:

```bash
~/.agents/skills/converge/bin/agent-review \
  --mode code --base origin/main --round 2 \
  --out "$OUT" --workdir "$PWD" --author <claude|codex|gemini> \
  --reply "$OUT/reply-1.md"
```

Rounds 2+ resume the exact session ID saved in `$OUT/<reviewer>-session-id`, so
concurrent worktrees never collide.

## Multi-agent review (only when requested by the user)

When the user explicitly asks for multiple reviewers on a plan or PR, run them
in parallel with `--tag <reviewer>` and complementary lenses so they do not
duplicate the same nits:

- **2 reviewers:** Reviewer 1 gets `--lens skeptic` (correctness, edge cases,
  concurrency, failure modes, security); Reviewer 2 gets `--lens architect`
  (module seams, repo conventions, config/schema/deploy safety, duplication).
- **3 reviewers:** Add `--lens minimalist` (scope creep, shallow wrappers,
  simpler alternatives).

In Round 2+, only resume the reviewer(s) that still have standing `blocker` or
`major` findings.

## Technical verification and disagreement

1. **Verify before fixing:** Before accepting any finding, re-read the cited
   file and lines, verify the failure scenario actually holds, and confirm the
   suggested fix respects repo invariants. Reply strictly with technical
   evidence (commit SHA + behavior change for `FIXED`, or file:line reasoning
   for `DISPUTED`), never performative agreement.
2. **Never change the work solely to make the loop terminate.** If a finding is
   wrong, dispute it. If the reviewer upholds it and you still believe it is
   wrong after reading its answer, mark it *contested*: stop looping on it,
   resolve the remaining findings, and surface the contested finding to the
   user with both arguments stated fairly and your recommendation.

## Stopping

Stop and report when any of these holds:

1. **Converged:** `verdict` is `approve`, or no finding has severity `blocker`
   or `major`.
2. **Stalemate:** the set of standing `blocker`/`major` finding ids is
   identical to the previous round's, with nothing withdrawn and nothing fixed.
3. **Cap:** four rounds.
4. **Contested twice:** surface the contested finding to the user.

"Converged" ends the loop, not the task. When the repo's `AGENTS.md` or PR
process doc says what follows an approved review (shaping the commits,
finishing the PR body, marking the PR ready), take those steps without asking
before you report, and shape the commits before the ready mark.

## Checkpointing

- **plan mode:** pause after each round and show the user the findings and your
  intended edits before continuing.
- **code mode:** run all rounds, then report. Interrupt early only for a
  contested finding or a stalemate.

## Reporting

Per round, one compact block naming the reviewer and model from `meta`:

```text
Round 2 (codex / gpt-6.2-sol) - revise (2 standing, 1 withdrawn)
  [blocker] stale-cursor-on-retry [upheld]  services/reddit/fetch.py:88
  [major]   missing-tz-normalisation [new]  services/reddit/window.py:31
  [ok]      unbounded-retry-loop [withdrawn]
```

## Publishing to a GitHub PR

`publish-review` reads `meta.reviewer` and `meta.model` from `round-N.json`,
labels the review body with the real reviewer and model, and posts the review
on the commit in `meta.commit`, so the review stays bound to what the reviewer
read even if the PR's head moves before it is posted. It sets that provider's
approval label (`approved-by-codex`, `approved-by-claude`, or
`approved-by-gemini`) when `verdict == "approve"` and the reviewed commit is
still the PR's head, and removes it otherwise. Publish only code rounds, after
pushing the reviewed commit.

```bash
~/.agents/skills/converge/bin/publish-review \
  --pr 123 --round-file "$OUT/round-1.json"
```

From round 2 on, pass `--new-only` so upheld findings keep their original
inline thread instead of spawning duplicate comments:

```bash
~/.agents/skills/converge/bin/publish-review \
  --pr 123 --round-file "$OUT/round-2.json" --new-only
```

Post your replies with `publish-reply`, always passing your real identity in
`--author` (required, no default):

```bash
~/.agents/skills/converge/bin/publish-reply \
  --pr 123 --round-file "$OUT/round-1.json" --reply "$OUT/reply-1.md" \
  --author "<Your Harness> (<Your Model>)"
```

Two publishing modes, chosen by the repo's docs:

- **Publish the outcome** (default when repo docs say nothing): run locally,
  preview with `--dry-run`, and ask before posting. Push the reviewed commit
  before publishing.
- **Publish every round** (when the repo's PR doc says review runs on the PR):
  push before each round, publish each round without `--dry-run` and without
  asking, commit and push fixes as new commits (never amend or force-push
  between rounds, which would drop reviewed commits from the PR), and post
  replies with `publish-reply --author ...`.
