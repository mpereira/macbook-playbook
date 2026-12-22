"""Run with: python3 files/cloud-pr-review/tests/test_cloud_pr_review.py"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parent.parent / "cloud-pr-review"
loader = importlib.machinery.SourceFileLoader("cloud_pr_review", str(SCRIPT))
job = importlib.util.module_from_spec(importlib.util.spec_from_loader("cloud_pr_review", loader))
loader.exec_module(job)

NAME = "me/repo"


def git(cwd: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


class JobTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        origin = self.root / "origin"
        origin.mkdir()
        git(origin, "init", "-q", "-b", "main")
        git(origin, "commit", "-q", "--allow-empty", "-m", "first")
        git(origin, "branch", "claude/project-thread-a")
        self.checkout = self.root / "checkout"
        git(self.root, "clone", "-q", str(origin), str(self.checkout))
        self.head = git(origin, "rev-parse", "HEAD")
        self.repository = {
            "name": NAME,
            "checkout": str(self.checkout),
            "base": "main",
            "first_check": "First",
            "human_review_check": "Human",
            "human_review_label": "needs-human-review",
        }
        self.config = {
            "repositories": [self.repository],
            "author": "me",
            "branch_prefixes": ["claude/project-thread-"],
            "skip_label": "no-mac-review",
            "quiet_minutes": 30,
            "model": "m",
            "session_timeout_minutes": 1,
            "retry_minutes": 60,
            "max_attempts": 2,
            "checks_start_minutes": 20,
            "worktree_directory": str(self.root / "worktrees"),
            "state_directory": str(self.root),
        }
        self.state_file = self.root / "state.json"
        self.pull = self.make_pull()
        self.notices: list[str] = []

    def make_pull(self, **changes: object) -> dict:
        pull = {
            "number": 7,
            "state": "open",
            "merged": False,
            "body": "",
            "draft": True,
            "user": {"login": "me"},
            "head": {"ref": "claude/project-thread-a", "sha": self.head, "repo": {"full_name": NAME}},
            "base": {"ref": "main"},
            "labels": [],
            "html_url": "https://github.com/me/repo/pull/7",
        }
        return {**pull, **changes}

    def work_on(self, state: dict, result: tuple[bool, str], after: dict, problems: list[str] | None = None) -> None:
        with (
            mock.patch.object(job, "run_claude", return_value=result),
            mock.patch.object(job, "github", return_value=after),
            mock.patch.object(job, "send_notice", side_effect=lambda *a: self.notices.append(a[4])),
            mock.patch.object(job, "log"),
        ):
            job.work_on(self.repository, self.pull, problems or [], self.config, state, self.state_file)

    def test_only_own_cloud_drafts_into_the_base_are_candidates(self) -> None:
        def candidate(**changes: object) -> bool:
            return job.is_candidate(self.make_pull(**changes), self.repository, self.config)

        head = self.pull["head"]
        self.assertTrue(candidate())
        self.assertFalse(candidate(draft=False))
        self.assertFalse(candidate(user={"login": "other"}))
        self.assertFalse(candidate(head={**head, "repo": {"full_name": "other/repo"}}))
        self.assertFalse(candidate(head={**head, "repo": None}))
        self.assertFalse(candidate(head={**head, "ref": "org/by-hand"}))
        self.assertFalse(candidate(base={"ref": "claude/project-thread-b"}))
        self.assertFalse(candidate(labels=[{"name": "no-mac-review"}]))

    def test_a_recent_commit_waits(self) -> None:
        def answer(path: str) -> object:
            if "/pulls?" in path:
                return [self.pull]
            return {"commit": {"committer": {"date": "2026-12-22T12:00:00Z"}}}

        noon = 1797940800.0
        with mock.patch.object(job, "github", side_effect=answer), mock.patch.object(job, "log"):
            self.assertIsNone(job.next_draft(self.config, {}, noon + 29 * 60))
            found = job.next_draft(self.config, {}, noon + 30 * 60)
        self.assertEqual(found, (self.repository, self.pull))

    def test_ready_pull_request_needs_no_notice(self) -> None:
        state: dict = {}
        self.work_on(state, (True, "Outcome: ready"), self.make_pull(draft=False))
        self.assertEqual(self.notices, [])
        self.assertTrue(state["me/repo#7"]["watching"])
        self.assertEqual(git(Path(state["me/repo#7"]["worktree"]), "rev-parse", "HEAD"), self.head)

    def test_draft_left_by_a_session_gets_one_notice_and_waits_for_a_new_commit(self) -> None:
        state: dict = {}
        # The session pushed fixes before it stopped, so the head is a new one.
        after = self.make_pull(head={**self.pull["head"], "sha": "new"})
        self.work_on(state, (True, "Outcome: a finding is contested"), after)
        self.assertEqual(len(self.notices), 1)
        entry = job.load_state(self.state_file)["me/repo#7"]
        self.assertFalse(job.is_due(entry, "new", 1e12, self.config))
        self.assertTrue(job.is_due(entry, "newer", 0, self.config))

    def test_failed_sessions_are_tried_again_up_to_the_limit(self) -> None:
        state: dict = {}
        self.work_on(state, (False, "usage limit"), self.pull)
        entry = state["me/repo#7"]
        self.assertEqual(self.notices, [])
        self.assertFalse(job.is_due(entry, self.head, entry["last_end"] + 59 * 60, self.config))
        self.assertTrue(job.is_due(entry, self.head, entry["last_end"] + 60 * 60, self.config))
        self.work_on(state, (False, "usage limit"), self.pull)
        self.assertEqual(self.notices, ["usage limit"])
        self.assertFalse(job.is_due(entry, self.head, 1e12, self.config))

    def test_a_branch_that_exists_locally_is_left_alone(self) -> None:
        git(self.checkout, "branch", "claude/project-thread-a")
        state: dict = {}
        self.work_on(state, (True, "not reached"), self.pull)
        self.assertEqual(state["me/repo#7"]["attempts"], 1)
        self.assertNotIn("worktree", state["me/repo#7"])

    def test_clean_up_removes_only_what_the_pull_request_has(self) -> None:
        state: dict = {}
        self.work_on(state, (True, "Outcome: ready"), self.make_pull(draft=False))
        worktree = Path(state["me/repo#7"]["worktree"])

        def clean_up(pull: dict) -> None:
            with mock.patch.object(job, "github", return_value=pull), mock.patch.object(job, "log"):
                job.clean_up(self.config, state, self.state_file)

        clean_up(self.pull)
        self.assertTrue(worktree.exists())
        closed = self.make_pull(state="closed")
        (worktree / "notes").write_text("unsaved")
        clean_up(closed)
        self.assertTrue(worktree.exists())
        (worktree / "notes").unlink()
        git(worktree, "commit", "-q", "--allow-empty", "-m", "not pushed")
        clean_up(closed)
        self.assertTrue(worktree.exists())
        git(worktree, "reset", "-q", "--soft", "HEAD~1")
        clean_up(closed)
        self.assertFalse(worktree.exists())
        self.assertEqual(state, {})
        self.assertEqual(git(self.checkout, "branch", "--list", "claude/*"), "")

    def checks(self, *runs: tuple[str, str | None], statuses: tuple[str, ...] = (), waited: float = 0, **pull: object):
        answers = {
            "check-runs": {"check_runs": [
                {"id": i, "name": n, "conclusion": c, "status": "completed" if c else "queued", "html_url": f"u{i}"}
                for i, (n, c) in enumerate(runs)
            ]},
            "status": {"statuses": [
                {"id": i, "context": "Vercel", "state": state, "description": "d"} for i, state in enumerate(statuses)
            ]},
        }  # fmt: skip
        with mock.patch.object(job, "github", side_effect=lambda path: answers[path.split("/")[-1].split("?")[0]]):
            return job.check_problems(self.repository, self.make_pull(draft=False, **pull), waited, self.config)

    def test_checks(self) -> None:
        human = {"labels": [{"name": "needs-human-review"}]}
        passed = ("First", "success")
        self.assertEqual(self.checks(passed, ("Rust", "skipped"), statuses=("success",)), [])
        self.assertIsNone(self.checks(passed, ("Rust", None)))
        self.assertIsNone(self.checks(passed, statuses=("pending",)))
        self.assertEqual(self.checks(passed, ("Human", "failure"), **human), [])
        self.assertEqual(len(self.checks(passed, ("Human", "failure"))), 1)
        self.assertEqual(self.checks(passed, ("Rust", "failure"), ("Rust", "success")), [])
        self.assertIn("u2", self.checks(passed, ("Rust", "success"), ("Rust", "failure"))[0])
        self.assertEqual(len(self.checks(passed, statuses=("failure",))), 1)
        self.assertIn("preview", self.checks(passed, body="x\nMerge: hold. The preview needs a look.\n")[0])
        # Only the draft's skipped run, or none.
        self.assertIsNone(self.checks(("First", "skipped"), waited=19 * 60))
        self.assertIn("No checks", self.checks(("First", "skipped"), waited=20 * 60)[0])

    def test_a_failed_check_brings_a_session_back_up_to_the_limit(self) -> None:
        ready = self.make_pull(draft=False)
        state: dict = {}
        self.work_on(state, (True, "Outcome: ready"), ready)
        entry = state["me/repo#7"]

        def next_problems(problems: list[str] | None, minutes: float) -> list[str] | None:
            with (
                mock.patch.object(job, "github", return_value=ready),
                mock.patch.object(job, "check_problems", return_value=problems),
                mock.patch.object(job, "send_notice", side_effect=lambda *a: self.notices.append(a[4])),
                mock.patch.object(job, "log"),
            ):
                found = job.next_problems(self.config, state, self.state_file, entry["last_end"] + minutes * 60)
            return found and found[2]

        self.assertIsNone(next_problems(None, 5))
        self.assertEqual(next_problems(["a"], 5), ["a"])
        self.work_on(state, (True, "Outcome: rerun"), ready, ["a"])
        # The same failure waits, since the rerun may not have started. Another one doesn't.
        self.assertIsNone(next_problems(["a"], 5))
        self.assertEqual(next_problems(["a"], 60), ["a"])
        self.assertEqual(next_problems(["b"], 5), ["b"])
        self.work_on(state, (True, "Outcome: rerun"), ready, ["b"])
        self.assertEqual(self.notices, [])
        self.assertIsNone(next_problems(["c"], 5))
        self.assertEqual(self.notices, ["after 2 tries: c"])
        self.assertFalse(entry["watching"])

    def test_passed_checks_end_the_watch(self) -> None:
        ready = self.make_pull(draft=False)
        state: dict = {}
        self.work_on(state, (True, "Outcome: ready"), ready)
        with (
            mock.patch.object(job, "github", return_value=ready),
            mock.patch.object(job, "check_problems", return_value=[]),
            mock.patch.object(job, "log"),
        ):
            self.assertIsNone(job.next_problems(self.config, state, self.state_file, 0))
        self.assertFalse(state["me/repo#7"]["watching"])

    def test_a_merge_that_needs_a_rollout_gets_one_notice(self) -> None:
        state: dict = {}
        self.work_on(state, (True, "Outcome: ready\nRollout: deploy the api\n"), self.make_pull(draft=False))
        merged = self.make_pull(state="closed", merged=True, draft=False)
        (Path(state["me/repo#7"]["worktree"]) / "notes").write_text("keeps the entry")
        for _ in range(2):
            with (
                mock.patch.object(job, "github", return_value=merged),
                mock.patch.object(job, "send_notice", side_effect=lambda *a: self.notices.append(a[4])),
                mock.patch.object(job, "log"),
            ):
                job.clean_up(self.config, state, self.state_file)
        self.assertEqual(self.notices, ["deploy the api"])

    def test_results(self) -> None:
        self.assertEqual(job.read_result(0, '{"result": "done", "is_error": false}'), (True, "done"))
        self.assertEqual(job.read_result(0, '{"result": "limit", "is_error": true}'), (False, "limit"))
        self.assertEqual(job.read_result(1, "not logged in"), (False, "not logged in"))
        self.assertEqual(job.read_result(1, ""), (False, ""))
        self.assertEqual(job.outcome("text\n\n**Outcome:** ready for you.\n"), "ready for you")
        self.assertEqual(job.outcome("no such line"), "no such line")
        self.assertEqual(len(job.outcome("Outcome: " + "x" * 500)), 200)

    def run_fake_claude(self, script: str, **config: object) -> tuple[tuple[bool, str], list[str]]:
        fake = self.root / "claude"
        fake.write_text("#!/bin/sh\n" + script)
        fake.chmod(0o755)
        popen = subprocess.Popen
        with (
            mock.patch.object(job.subprocess, "Popen", side_effect=lambda argv, **k: popen([str(fake)], **k)),
            mock.patch.object(job, "STOP_GRACE_SECONDS", 0.2),
            mock.patch.object(job, "log") as log,
        ):
            result = job.run_claude(self.repository, self.pull, self.root, {**self.config, **config}, [])
        return result, [call.args[0].strip() for call in log.call_args_list]

    def test_the_log_shows_a_running_session(self) -> None:
        events = [
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Round 1\nstarts."}]}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "git push"}},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "a"}},
            ]}},
            {"type": "user", "message": {"content": "output"}},
            {"type": "result", "result": "Outcome: ready", "is_error": False},
        ]  # fmt: skip
        (self.root / "events").write_text("a warning\n" + "\n".join(map(json.dumps, events)) + "\n")
        result, log = self.run_fake_claude("cat > prompt; cat events")
        self.assertEqual(result, (True, "Outcome: ready"))
        self.assertEqual(log, ["a warning", "Round 1 starts.", "$ git push", "claude exited with 0"])
        self.assertIn("#7 of me/repo", (self.root / "prompt").read_text())

    def test_a_session_that_ends_at_once_fails(self) -> None:
        result, _ = self.run_fake_claude("echo not logged in; exit 1")
        self.assertEqual(result, (False, "not logged in"))

    def test_timeout_stops_what_the_session_started(self) -> None:
        (ended, message), _ = self.run_fake_claude(
            "trap '' TERM\nsleep 60 &\necho $! > pid\nwait\nsleep 60\n", session_timeout_minutes=0.01
        )
        self.assertFalse(ended)
        self.assertIn("stopped after", message)
        self.assert_child_is_gone()

    def test_ending_the_job_stops_the_session(self) -> None:
        with self.assertRaises(SystemExit), mock.patch.object(job, "progress", side_effect=SystemExit):
            self.run_fake_claude("sleep 60 &\necho $! > pid\necho started\nwait\n")
        self.assert_child_is_gone()

    def assert_child_is_gone(self) -> None:
        child = (self.root / "pid").read_text().strip()
        state = subprocess.run(["ps", "-o", "stat=", "-p", child], capture_output=True, text=True).stdout.strip()
        self.assertTrue(state == "" or state.startswith("Z"), state)

    def test_git_uses_https_for_github(self) -> None:
        environment = dict(os.environ)
        job.use_https_for_github(environment)
        git(self.checkout, "remote", "add", "github", "git@github.com:me/repo.git")
        url = subprocess.run(
            ["git", "remote", "get-url", "--push", "github"],
            cwd=self.checkout, env=environment, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip
        self.assertEqual(url, "https://github.com/me/repo.git")

    def prepare(self) -> tuple[Path, list[str]]:
        with mock.patch.object(job, "log") as log:
            worktree = job.prepare_worktree(self.repository, self.pull, self.config)
        return worktree, [call.args[0] for call in log.call_args_list]

    def force_push(self) -> str:
        """Replace the branch on the remote with a commit that adds a protected path."""
        origin = self.root / "origin"
        git(origin, "checkout", "-q", "-B", "claude/project-thread-a", "main")
        skill = origin / ".claude/skills/verify"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text("skill")
        git(origin, "add", ".")
        git(origin, "commit", "-q", "-m", "rebased")
        git(origin, "checkout", "-q", "main")
        return git(origin, "rev-parse", "claude/project-thread-a")

    def test_an_old_worktree_moves_to_the_new_head(self) -> None:
        worktree, _ = self.prepare()
        newest = self.force_push()
        self.prepare()
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), newest)
        self.assertTrue((worktree / ".claude/skills/verify").exists())
        self.assertEqual(git(worktree, "status", "--porcelain"), "")

    def test_pushed_commits_give_way_to_a_force_push(self) -> None:
        worktree, _ = self.prepare()
        git(worktree, "commit", "-q", "--allow-empty", "-m", "a fix")
        git(worktree, "push", "-q", "origin", "claude/project-thread-a")
        newest = self.force_push()
        self.prepare()
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), newest)

    def test_work_in_an_old_worktree_stays(self) -> None:
        worktree, _ = self.prepare()
        skill = worktree / ".claude/skills/verify"
        newest = self.force_push()

        git(worktree, "commit", "-q", "--allow-empty", "-m", "not pushed")
        local = git(worktree, "rev-parse", "HEAD")
        _, logged = self.prepare()
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), local)
        self.assertIn("never pushed", logged[0])
        git(worktree, "reset", "-q", "--soft", "HEAD~1")

        # An untracked file in the way, also when Git ignores it.
        skill.parent.mkdir(parents=True)
        skill.write_text("mine")
        exclude = self.checkout / ".git/info/exclude"
        for ignored in ("", ".claude/skills\n"):
            exclude.write_text(ignored)
            _, logged = self.prepare()
            self.assertEqual(git(worktree, "rev-parse", "HEAD"), self.head)
            self.assertEqual(skill.read_text(), "mine")
            self.assertIn("left on its old commit", logged[0])
        skill.unlink()

        git(worktree, "checkout", "-q", "--detach")
        _, logged = self.prepare()
        self.assertIn("isn't on", logged[0])
        git(worktree, "checkout", "-q", "claude/project-thread-a")

        # A file that is in nobody's way stays through the move.
        (worktree / "notes").write_text("round 1")
        self.prepare()
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), newest)
        self.assertEqual((worktree / "notes").read_text(), "round 1")


if __name__ == "__main__":
    unittest.main()
