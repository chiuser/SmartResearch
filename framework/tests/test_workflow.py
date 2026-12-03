from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch as simulate

from skill_release.git_store import ReleaseError
from skill_release.workflow import Workflow


def command(*args, cwd=None, data=None):
    return subprocess.run(args, cwd=cwd, input=data, capture_output=True, check=True).stdout


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="test-skill-release-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "initial"
        self.repo = self.root / "formal.git"
        self.source.mkdir()
        command("git", "init", "-q", "-b", "skills", cwd=self.source)
        for skill, content in {"arithmetic": "factor=2\n", "normalize": "mode=lower\n"}.items():
            folder = self.source / "skills" / skill
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(content)
        (self.source / "README.md").write_text("initial\n")
        command("git", "add", ".", cwd=self.source)
        command("git", "-c", "user.name=Tester", "-c", "user.email=test@local", "commit", "-qm", "initial", cwd=self.source)
        command("git", "clone", "-q", "--bare", str(self.source), str(self.repo))
        self.key = self.root / "reviewer"
        command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key))
        (self.root / "signers").write_text(f"reviewer {self.key.with_suffix('.pub').read_text()}")
        self.config = self.root / "config.json"
        self.feed = self.root / "feed.json"
        self.feed.write_text("{}")
        self.config.write_text(json.dumps({
            "name": "test", "database": "state.sqlite", "repository": "formal.git",
            "release_ref": "refs/heads/skills", "allowed_signers": "signers",
            "skills": {
                name: {
                    "path": f"skills/{name}",
                    "adapter": [sys.executable, "-B", str(Path(__file__).with_name("evaluator.py").resolve()), str(self.feed)],
                    "timeout_seconds": 5, "future_minimum": 2, "future_window_seconds": 7200,
                    "historical": [{"id": "regression", "input": sample}],
                }
                for name, sample in {"arithmetic": {"value": 4, "expected": 12},
                                     "normalize": {"value": " AbC ", "expected": "ABC"}}.items()
            },
        }))
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.flow = Workflow(self.config, lambda: self.now)
        self.base = self.flow.git.current()

    def patch(self, path, contents):
        file = self.source / path
        before = file.read_text()
        file.write_text(contents)
        try:
            return command("git", "diff", "--", path, cwd=self.source)
        finally:
            file.write_text(before)

    def propose(self, skill="arithmetic", content="factor=3\n", base=None):
        return self.flow.propose(
            skill, base or self.base, self.patch(f"skills/{skill}/SKILL.md", content),
            "Improve the checked behavior.", ["review-42"],
        )

    def authorize(self, proposal, stage, decision="approve"):
        target = proposal["id"]
        payload = self.flow.decision_request(target, stage, decision, "reviewer")
        signature = command(
            "ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", "skill-release", data=payload,
        )
        return self.flow.decide(target, stage, decision, "reviewer", signature)

    def test_freezes_patch_and_allows_only_the_signed_decision(self):
        proposal = self.propose()
        self.assertEqual(proposal["status"], "proposed")
        self.assertEqual(self.flow.git.current(), self.base)
        self.assertNotEqual(proposal["candidate"], self.base)
        self.assertEqual(proposal["evidence"], ["review-42"])
        self.assertEqual(
            self.flow.git.git("show", f"{proposal['candidate']}:skills/arithmetic/SKILL.md"),
            b"factor=3\n",
        )
        with self.assertRaisesRegex(ReleaseError, "signature"):
            self.flow.decide(proposal["id"], "candidate", "approve", "reviewer", b"fake")
        with self.assertRaisesRegex(ReleaseError, "Cannot decide"):
            self.flow.decision_request(proposal["id"], "release", "approve", "reviewer")
        self.assertEqual(self.authorize(proposal, "candidate")["status"], "historical")
        with self.assertRaisesRegex(ReleaseError, "Cannot decide"):
            self.authorize(proposal, "candidate")

    def test_rejects_a_patch_outside_the_registered_directory_and_wrong_base(self):
        with self.assertRaisesRegex(ReleaseError, "inside"):
            self.flow.propose(
                "arithmetic", self.base, self.patch("README.md", "new\n"), "Reason", ["evidence"],
            )
        with self.assertRaisesRegex(ReleaseError, "current release"):
            self.propose(base="0" * len(self.base))
        self.assertEqual(self.flow.git.current(), self.base)

    def test_rejection_is_terminal(self):
        proposal = self.propose()
        self.assertEqual(self.authorize(proposal, "candidate", "reject")["status"], "rejected")
        with self.assertRaisesRegex(ReleaseError, "Cannot decide"):
            self.authorize(proposal, "candidate")

    def future_sample(self, case_id, value=2, expected=6, **details):
        return {
            "id": case_id, "available_at": self.now.isoformat(),
            "input": {"value": value, "expected": expected, **details},
        }

    def fill_feed(self, skill, *cases):
        self.feed.write_text(json.dumps({skill: cases}))

    def start_future(self, proposal):
        self.authorize(proposal, "candidate")
        self.assertEqual(self.flow.tick(proposal["id"])["status"], "future")

    def test_history_rejects_a_regression(self):
        proposal = self.propose(content="factor=9\n")
        self.assertEqual(self.flow.tick(proposal["id"])["status"], "proposed")
        self.authorize(proposal, "candidate")
        self.assertEqual(self.flow.tick(proposal["id"])["status"], "failed")
        self.assertEqual(self.flow.git.current(), self.base)

    def test_future_requires_new_distinct_samples_and_correct_version(self):
        proposal = self.propose()
        self.start_future(proposal)
        target = proposal["id"]
        self.fill_feed("arithmetic", self.future_sample("old"))
        with self.assertRaisesRegex(ReleaseError, "after approval"):
            self.flow.tick(target)

        self.now += timedelta(minutes=5)
        fresh = self.future_sample("fresh")
        self.fill_feed("arithmetic", fresh)
        self.assertEqual(self.flow.tick(target)["status"], "future")
        self.assertEqual(self.flow.tick(target)["status"], "waiting")
        with self.assertRaisesRegex(ReleaseError, "Cannot decide"):
            self.flow.decision_request(target, "release", "approve", "reviewer")

        self.now += timedelta(minutes=5)
        self.fill_feed("arithmetic", self.future_sample("wrong-version", bad_revision=True))
        with self.assertRaisesRegex(ReleaseError, "expected candidate revision"):
            self.flow.tick(target)
        cases = self.flow.show(target)["cases"]
        self.assertEqual(
            {case["id"]: case["status"] for case in cases},
            {"regression": "pass", "fresh": "pass", "wrong-version": "pending"},
        )

    def test_restarts_with_same_future_input_and_can_expire(self):
        proposal = self.propose()
        self.start_future(proposal)
        target = proposal["id"]
        self.now += timedelta(minutes=5)
        marker = self.root / "stopped"
        self.fill_feed("arithmetic", self.future_sample("recorded", fail_once=str(marker)))
        with self.assertRaisesRegex(ReleaseError, "interrupted evaluation"):
            self.flow.tick(target)
        self.fill_feed("arithmetic", self.future_sample("different"))
        self.flow = Workflow(self.config, lambda: self.now)
        self.assertEqual(self.flow.tick(target)["case"], "recorded")
        self.now += timedelta(hours=2)
        self.assertEqual(self.flow.tick(target)["status"], "expired")

    def prepare_approved_release(self):
        proposal = self.propose()
        self.start_future(proposal)
        target = proposal["id"]
        with self.assertRaisesRegex(ReleaseError, "Cannot publish"):
            self.flow.publish(target)
        self.now += timedelta(minutes=5)
        self.fill_feed("arithmetic", self.future_sample("one"), self.future_sample("two"))
        self.flow.tick(target)
        self.assertEqual(self.flow.tick(target)["status"], "awaiting_release")
        with self.assertRaisesRegex(ReleaseError, "Cannot publish"):
            self.flow.publish(target)
        self.authorize(proposal, "release")
        return proposal

    def test_publish_recovers_if_git_changes_before_receipt_commit(self):
        proposal = self.prepare_approved_release()
        target = proposal["id"]
        change_release = self.flow.git.change_release

        def interrupted_after_git(base, candidate):
            change_release(base, candidate)
            raise RuntimeError("Process stopped after Git update.")

        with simulate.object(self.flow.git, "change_release", side_effect=interrupted_after_git):
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                self.flow.publish(target)
        self.assertEqual(self.flow.show(target)["status"], "publishing")
        self.assertEqual(self.flow.git.current(), proposal["candidate"])
        self.flow = Workflow(self.config, lambda: self.now)
        receipt = self.flow.tick()
        self.assertEqual(receipt["status"], "published")
        self.assertEqual(receipt["commit"], proposal["candidate"])
        self.assertEqual(self.flow.publish(target), receipt)

    def test_publish_detects_moved_baseline(self):
        proposal = self.prepare_approved_release()
        other = self.flow.git.git(
            "commit-tree", f"{self.base}^{{tree}}", "-p", self.base, data=b"External update\n",
        ).decode().strip()
        self.flow.git.change_release(self.base, other)
        self.assertEqual(self.flow.publish(proposal["id"])["status"], "stale")
        self.assertEqual(self.flow.git.current(), other)

    def test_publish_refuses_evidence_changed_after_approval(self):
        proposal = self.prepare_approved_release()
        with self.flow._transaction() as db:
            db.execute(
                "UPDATE cases SET result=? WHERE proposal=? AND id=?",
                ('{"modified": true}', proposal["id"], "one"),
            )
        with self.assertRaisesRegex(ReleaseError, "evidence has changed"):
            self.flow.publish(proposal["id"])
        self.assertEqual(self.flow.git.current(), self.base)

    def cli(self, *args):
        return command(
            sys.executable, "-B", "-m", "skill_release", "--config", str(self.config), *args,
            cwd=Path(__file__).resolve().parents[1],
        )

    def authorize_cli(self, proposal_id, stage):
        args = (proposal_id, stage, "approve", "--reviewer", "reviewer")
        payload = self.cli("request", *args)
        signature = command(
            "ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", "skill-release", data=payload,
        )
        path = self.root / "signature"
        path.write_bytes(signature)
        return json.loads(self.cli("decide", *args, "--signature", str(path)))

    def test_same_cli_and_release_policy_support_two_distinct_skills(self):
        inputs = [
            ("arithmetic", "factor=3\n", [{"value": 10, "expected": 30}, {"value": 5, "expected": 15}]),
            ("normalize", "mode=upper\n", [{"value": " bat ", "expected": "BAT"},
                                            {"value": "tEst", "expected": "TEST"}]),
        ]
        for skill, content, samples in inputs:
            with self.subTest(skill=skill):
                file = self.root / "change.patch"
                file.write_bytes(self.patch(f"skills/{skill}/SKILL.md", content))
                proposal = json.loads(self.cli(
                    "propose", skill, "--base", self.flow.git.current(), "--patch", str(file),
                    "--reason", "Improve verified example", "--evidence", "case-link",
                ))
                target = proposal["id"]
                self.authorize_cli(target, "candidate")
                self.assertEqual(json.loads(self.cli("tick"))["status"], "future")
                timestamp = datetime.now(timezone.utc).isoformat()
                self.fill_feed(skill, *[
                    {"id": str(index), "available_at": timestamp, "input": sample}
                    for index, sample in enumerate(samples)
                ])
                self.assertEqual(json.loads(self.cli("tick"))["status"], "future")
                self.assertEqual(json.loads(self.cli("tick"))["status"], "awaiting_release")
                self.assertEqual(self.flow.git.current(), proposal["base"])
                self.assertEqual(self.authorize_cli(target, "release")["status"], "approved")
                receipt = json.loads(self.cli("tick"))
                self.assertEqual(receipt["commit"], proposal["candidate"])
                self.assertEqual(
                    self.flow.git.git("show", f"refs/heads/skills:skills/{skill}/SKILL.md"),
                    content.encode(),
                )
                self.assertEqual(json.loads(self.cli("show", target))["receipt"], receipt)
        self.assertEqual([item["status"] for item in json.loads(self.cli("list"))], ["published"] * 2)


if __name__ == "__main__":
    unittest.main()
