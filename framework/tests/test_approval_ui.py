from datetime import timedelta
import json
import unittest
from unittest.mock import Mock

from approval_ui.service import ApprovalService, REVIEWER
from skill_release.git_store import ReleaseError
from skill_release.workflow import digest
import test_workflow


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workflow.WorkflowTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.flow = self.fixture.flow
        self.signer = Mock(key=self.fixture.root / "sealed.key")
        self.signer.sign.side_effect = self.sign_with_fixture_key
        self.public_key = self.fixture.key.with_suffix(".pub").read_text().strip()
        self.signer.enroll.return_value = {"sealed_key": "aXNvbGF0ZWQtdGVzdA==", "public_key": self.public_key}
        self.signer.is_available.return_value = True
        self.flow.signers.write_text("# test\n")
        self.service = ApprovalService(self.fixture.config, self.signer)
        self.service.flow = self.flow
        self.proposal = self.fixture.propose()["id"]

    def sign_with_fixture_key(self, payload):
        return test_workflow.command(
            "ssh-keygen", "-Y", "sign", "-f", str(self.fixture.key), "-n", "skill-release", data=payload,
        )

    def view(self):
        return self.service.detail(self.proposal)

    def approve(self, decision="approve"):
        review = self.view()["review"]
        return self.service.decide(self.proposal, review["stage"], decision, review["options"][decision])

    def test_two_decisions_stay_distinct_and_bind_the_evidence(self):
        self.assertEqual(self.service.list()["key_state"], "unbound")
        self.assertEqual(self.service.enroll()["key_state"], "ready")
        self.assertEqual(self.view()["review"]["stage"], "candidate")
        self.assertIn("+factor=3", self.view()["patch"])
        self.assertEqual(self.approve()["status"], "historical")
        self.assertIsNone(self.view()["review"])
        self.assertEqual(self.flow.tick()["status"], "future")
        self.assertIsNone(self.view()["review"])
        frozen = self.fixture.now
        self.fixture.now += timedelta(minutes=3)
        self.fixture.feed.write_text(json.dumps({"arithmetic": [
            {"id": identifier, "available_at": (frozen + timedelta(minutes=1)).isoformat(),
             "input": {"value": value, "expected": value * 3}}
            for identifier, value in (("new-1", 7), ("new-2", 9))
        ]}))
        self.assertEqual(self.flow.tick()["status"], "future")
        self.assertIsNone(self.view()["review"])
        self.assertEqual(self.flow.tick()["status"], "awaiting_release")
        view = self.view()
        self.assertEqual(view["review"]["stage"], "release")
        self.assertEqual([item["status"] for item in view["cases"]], ["pass", "pass", "pass"])
        token = view["review"]["options"]["approve"]
        with self.flow._transaction() as db:
            db.execute("UPDATE proposals SET review_digest='changed' WHERE id=?", (self.proposal,))
        with self.assertRaisesRegex(ReleaseError, "已变化"):
            self.service.decide(self.proposal, "release", "approve", token)
        self.assertEqual(self.signer.sign.call_count, 1)
        normalized = self.flow.show(self.proposal)["cases"]
        with self.flow._transaction() as db:
            db.execute("UPDATE proposals SET review_digest=? WHERE id=?", (digest(normalized), self.proposal))
        def change_during_confirmation(payload):
            signature = self.sign_with_fixture_key(payload)
            with self.flow._transaction() as db:
                db.execute("UPDATE proposals SET review_digest='changed again' WHERE id=?", (self.proposal,))
            return signature

        self.signer.sign.side_effect = change_during_confirmation
        with self.assertRaisesRegex(ReleaseError, "signature"):
            self.approve()
        self.assertEqual(self.view()["status"], "awaiting_release")
        with self.flow._transaction() as db:
            db.execute("UPDATE proposals SET review_digest=? WHERE id=?", (digest(normalized), self.proposal))
        self.signer.sign.side_effect = self.sign_with_fixture_key
        self.assertEqual(self.approve()["status"], "approved")
        self.assertEqual(self.flow.git.current(), self.fixture.base)
        self.assertEqual(self.flow.tick()["status"], "published")
        self.assertEqual(self.view()["receipt"]["commit"], self.flow.git.current())

    def test_unregistered_cancelled_and_repeat_clicks_never_publish(self):
        with self.assertRaisesRegex(ReleaseError, "先绑定"):
            self.approve()
        self.service.enroll()
        token = self.view()["review"]["options"]["approve"]
        with self.service._operator_action():
            with self.assertRaisesRegex(ReleaseError, "另一项"):
                self.approve()
        self.signer.sign.side_effect = ReleaseError("取消")
        with self.assertRaisesRegex(ReleaseError, "取消"):
            self.approve()
        self.assertEqual(self.view()["status"], "proposed")
        self.signer.sign.side_effect = self.sign_with_fixture_key
        self.assertEqual(self.approve("reject")["status"], "rejected")
        with self.assertRaisesRegex(ReleaseError, "已不能"):
            self.service.decide(self.proposal, "candidate", "approve", token)
        self.assertEqual(self.signer.sign.call_count, 2)
        self.assertEqual(self.flow.git.current(), self.fixture.base)

    def test_existing_key_is_preserved(self):
        self.flow.signers.write_text(f"{REVIEWER} {self.public_key}\n")
        self.assertEqual(self.service.list()["key_state"], "external")
        with self.assertRaisesRegex(ReleaseError, "无法登记"):
            self.service.enroll()
        self.assertFalse(self.signer.enroll.called)
        self.assertFalse(self.signer.key.exists())
