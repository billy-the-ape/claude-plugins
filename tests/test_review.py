"""Exercise the reusable workflow with synthetic GitHub responses."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/claude-review.yml"
STEPS = yaml.safe_load(WORKFLOW.read_text())["jobs"]["review"]["steps"]
RUN = {s["id"]: s["run"] for s in STEPS if "run" in s and "id" in s}


def review(n, event="REQUEST_CHANGES", login="github-actions[bot]", policy="v1"):
    return dict(id=n, commit_id=f"{n:040x}", user=dict(login=login),
                body=f"<!-- ape-review:{policy} {event} -->", state="COMMENTED")


class ReviewTest(unittest.TestCase):
    def history(self, rows, manual=False, comments=(), limit=""):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, "outputs")
            env = dict(ROUND_LIMIT=limit, RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(out), PR="1",
                       REPO="example/project", HEAD_SHA="a" * 40,
                       EVENT_NAME="workflow_dispatch" if manual else "workflow_run")
            responses = [json.dumps([rows[:1], rows[1:]]), json.dumps([comments])]
            code = RUN["history"].split("<<'PY'\n")[1].split("\nPY")[0]
            with patch.dict(os.environ, env), patch.object(
                subprocess, "check_output", side_effect=responses
            ):
                try:
                    exec(code, {})
                except SystemExit:
                    self.assertIn("paused=true", out.read_text())
                    self.assertFalse(manual)
            data = Path(tmp, "ape-history.json")
            self.context = json.loads(data.read_text()) if data.exists() else None
            return dict(line.split("=", 1) for line in out.read_text().splitlines())

    def test_initial(self):
        self.assertEqual(self.history([]), dict(mode="full", baseline="", previous="", rounds="0", at_limit="false", would_escalate="false"))

    def test_legacy_and_duplicate(self):
        old = dict(review(1), state="CHANGES_REQUESTED",
                   body="**CI:** passed\n<summary><b>Files read</b>: 1")
        rows = [old, review(2), review(2), review(3, "COMMENT"),
                review(4, login="other"), dict(review(5), body="unrelated")]
        result = self.history(rows, limit="3")
        self.assertEqual(result["mode"], "full")
        self.assertEqual(result["rounds"], "2")
        self.assertEqual(result["previous"], review(2)["commit_id"])
        self.assertEqual(result["would_escalate"], "true")

    def test_migration_preserves_count_and_advances_delta(self):
        rows = [review(i) for i in range(6)]
        self.assertEqual(self.history(rows)["mode"], "full")
        rows.append(review(6, policy="v2 full"))
        result = self.history(rows)
        self.assertEqual(result["mode"], "focused")
        self.assertEqual(result["rounds"], "7")
        self.assertEqual(result["baseline"], rows[-1]["commit_id"])
        rows.append(review(7, policy="v2 focused"))
        self.assertEqual(self.history(rows)["paused"], "true")
        self.assertEqual(self.history(rows, manual=True)["baseline"], rows[-1]["commit_id"])

    def test_incomplete_or_untrusted_baseline(self):
        rows = [review(1, "COMMENT", policy="v2 full"),
                review(2, login="other", policy="v2 full"),
                review(3, policy="v2 focused")]
        self.assertEqual(self.history(rows)["mode"], "full")

    def test_approval_resets_only_rounds(self):
        rows = [review(1), review(2, "APPROVE", policy="v2 full"),
                review(3, "COMMENT", policy="v2 focused")]
        result = self.history(rows)
        self.assertEqual(result["rounds"], "0")
        self.assertEqual(result["mode"], "focused")
        self.assertEqual(result["baseline"], rows[1]["commit_id"])

    def test_pause_and_manual_review(self):
        rows = [review(i) for i in range(8)]
        self.assertEqual(self.history(rows)["paused"], "true")
        manual = self.history(rows, manual=True)
        self.assertNotIn("paused", manual)
        self.assertEqual(manual["mode"], "full")
        self.assertEqual(self.history(rows + [review(9, "COMMENT")])["paused"], "true")
        self.assertEqual(self.history(rows + [review(10, "APPROVE")])["rounds"], "0")

    def test_round_limits(self):
        for limit, n in [("", 8), ("1", 1), ("12", 12)]:
            rows = [review(i) for i in range(n)]
            result = self.history(rows[:-1], limit=limit)
            self.assertEqual(result["at_limit"], "false")
            self.assertEqual(result["would_escalate"], "true")
            self.assertEqual(self.history(rows, limit=limit)["paused"], "true")

    def test_invalid_limits(self):
        for value in ("0", "-1", "2.5", "eight"):
            with self.assertRaisesRegex(ValueError, "CLAUDE_REVIEW_MAX_ROUNDS"):
                self.history([], limit=value)

    def test_replies(self):
        comments = [dict(id=1, pull_request_review_id=2),
                    dict(id=3, pull_request_review_id=4, in_reply_to_id=1),
                    dict(id=5, pull_request_review_id=6)]
        self.history([review(2)], comments=comments)
        self.assertEqual([c["id"] for c in self.context["comments"]], [1, 3])

    def test_invalid_sha(self):
        with self.assertRaises(ValueError):
            self.history([dict(review(1), commit_id="bad\npaused=false")])

    def test_shell_syntax(self):
        for step in STEPS:
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)

    def test_review_body(self):
        script = RUN["submit"]
        payload = script[script.index("PAYLOAD=$("):script.index("# Prints GitHub")]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".claude-review-verdict.json").write_text('{"summary":"test"}')
            for count, event, hold in [(7, "REQUEST_CHANGES", False),
                                       (8, "REQUEST_CHANGES", True), (8, "APPROVE", False)]:
                rows = [review(i) for i in range(count - 1)]
                if count == 8:
                    rows[-1] = review(count - 2, policy="v2 full")
                result = self.history(rows)
                raw = subprocess.check_output(
                    ["bash", "-ec", payload + '\necho "$PAYLOAD"'], cwd=tmp,
                    env=dict(os.environ, MODE=result["mode"], ESCALATE=result["would_escalate"], REVIEW_EVENT=event))
                body = json.loads(raw)["body"]
                self.assertEqual("Escalated" in body, hold)
                self.assertTrue(body.endswith(review(1, event, policy="v2 " + result["mode"])["body"]))
