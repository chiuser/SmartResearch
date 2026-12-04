from datetime import timedelta
import json
import os
from pathlib import Path
import importlib.util
from types import SimpleNamespace
import shutil
import unittest
from unittest.mock import patch

from connectors.hermes import bridge as connector
from connectors.hermes.native import NativeWrite
from approval_ui.service import ApprovalService
from skill_release.git_store import ReleaseError
from skill_release.workflow import Workflow
import test_workflow

command = test_workflow.command


class NativeQueueTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workflow.WorkflowTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root
        self.profile = self.root / "profile"
        self.installed = self.profile / "skills/arithmetic"
        self.pending = self.profile / "pending/skills"
        self.pending.mkdir(parents=True)
        self.source = self.fixture.source
        self.base_doc = "---\nname: arithmetic\ndescription: Calculate a fixture result.\n---\n\nfactor=2\n"
        target = self.source / "skills/arithmetic/SKILL.md"
        target.write_text(self.base_doc)
        command("git", "add", "--", str(target.relative_to(self.source)), cwd=self.source)
        command("git", "-c", "user.name=Tester", "-c", "user.email=test@local", "commit", "-qm", "Native baseline", cwd=self.source)
        command("git", "push", "-q", str(self.fixture.repo), "skills", cwd=self.source)
        shutil.copytree(target.parent, self.installed)
        self.config = self.root / "workflow.json"
        settings = json.loads(self.fixture.config.read_bytes())
        evaluator = self.root / "evaluator.py"
        evaluator_source = (Path(__file__).resolve().parents[3] / "framework/tests/evaluator.py").read_text()
        evaluator.write_text(evaluator_source.replace('entry.decode().strip().split("=")',
            'next(line for line in entry.decode().splitlines() if line.startswith("factor=")).split("=")'))
        plan = settings["skills"]["arithmetic"]
        plan["adapter"][2] = str(evaluator)
        plan["future_minimum"] = 1
        plan["historical"] = [{"id": "old", "input": {"value": 3, "expected": 9}}]
        self.config.write_text(json.dumps(settings))
        self.control = {
            "skill": "arithmetic", "profile": str(self.profile),
            "hermes_source": os.environ["HERMES_SOURCE"],
        }
        self.control_path = self.root / "control.json"
        self.control_path.write_text(json.dumps(self.control))
        self.bridge = connector.Bridge(self.root)
        self.bridge.flow = Workflow(self.config, clock=lambda: self.fixture.now)
        self.fixture.flow = self.bridge.flow
        self.base = self.bridge.flow.git.current()

    def raw(self, ops, identifier="abcdef01", flat=False):
        payload = ops[0] if flat else {"action": "batch", "operations": ops}
        path = self.pending / (identifier + ".json")
        record = {"id": identifier, "subsystem": "skills", "action": payload["action"],
                  "summary": "Native test", "origin": "foreground",
                  "created_at": self.fixture.now.isoformat(), "payload": payload}
        path.write_text(json.dumps(record))
        return path

    def operations(self):
        return [
            {"action": "patch", "name": "arithmetic", "old_string": "factor=2", "new_string": "factor=3"},
            {"action": "patch", "name": "arithmetic", "old_string": "factor=3", "new_string":
                "factor=3\n\n[Evidence](<references/sample notes.md>)"},
            {"action": "write_file", "name": "arithmetic", "file_path": "references/sample notes.md",
             "file_content": "# Verified fixture notes"},
        ]

    def authorize_and_publish(self, proposal):
        self.fixture.authorize(proposal, "candidate")
        self.assertEqual(self.bridge.flow.tick()["status"], "future")
        self.fixture.now += timedelta(minutes=2)
        self.fixture.feed.write_text(json.dumps({"arithmetic": [
            {"id": "new", "input": {"value": 4, "expected": 12},
             "available_at": (self.fixture.now - timedelta(minutes=1)).isoformat()}
        ]}))
        self.assertEqual(self.bridge.flow.tick()["status"], "awaiting_release")
        self.fixture.authorize(proposal, "release")
        self.assertEqual(self.bridge.flow.tick()["status"], "published")

    def test_batch_import_deduplicates_and_installs_full_signed_snapshot(self):
        native = self.raw(self.operations())
        original = native.read_bytes()
        self.assertEqual(self.bridge.native_detail(native.stem)["status"], "native_waiting")
        identifier = self.bridge.advance(False)["imported"]["proposal"]
        proposal = self.bridge.flow.show(identifier)
        self.assertEqual(proposal["base"], self.base)
        self.assertIn("references/sample notes.md", proposal["patch"])
        self.assertEqual(next((self.root / "imported").glob("*.json")).read_bytes(), original)
        self.assertFalse(native.exists())
        self.assertEqual((self.installed / "SKILL.md").read_text(), self.base_doc)
        self.assertFalse((self.installed / "references").exists())
        native.write_bytes(original)  # Restore the queue file as if archiving was interrupted.
        self.assertEqual(self.bridge.advance(False)["imported"]["proposal"], identifier)
        self.assertEqual(len(self.bridge.flow.list_proposals()), 1)
        service = ApprovalService(self.config, None, self.bridge)
        self.assertEqual(service.detail(identifier)["native_sources"], ["abcdef01"])
        self.authorize_and_publish(proposal)

        with patch.object(connector, "swap_directories", side_effect=ReleaseError("swap failed")):
            with self.assertRaisesRegex(ReleaseError, "swap failed"):
                self.bridge.install_release()
        self.assertEqual((self.installed / "SKILL.md").read_text(), self.base_doc)
        self.assertFalse((self.installed / "references").exists())

        with patch.object(connector, "write_file", side_effect=OSError("receipt interrupted")):
            with self.assertRaisesRegex(OSError, "receipt interrupted"):
                self.bridge.install_release()
        self.assertIn("factor=3", (self.installed / "SKILL.md").read_text())
        self.assertEqual((self.installed / "references/sample notes.md").read_text(), "# Verified fixture notes")
        self.assertFalse((self.root / "installed.json").exists())
        self.assertEqual(self.bridge.install_release()["installed"], proposal["candidate"])
        self.assertIsNone(self.bridge.install_release())
        self.assertTrue(self.bridge.show_status()["installed_matches_release"])

    def test_incomplete_or_stale_batches_do_not_create_candidates(self):
        cases = [
            (self.operations()[:2], "引用了不存在的文件"),
            ([self.operations()[0], {**self.operations()[1], "old_string": "does not exist"}], "没有唯一匹配"),
            ([self.operations()[0], {**self.operations()[2], "file_path": "references/../../other.md"}], "Unsafe relative path"),
            ([self.operations()[0], {**self.operations()[2], "name": "different"}], "目标 Skill"),
        ]
        for ops, error in cases:
            with self.subTest(error=error):
                native = self.raw(ops)
                self.assertIn(error, self.bridge.native_detail(native.stem)["reason"])
                self.assertIn(error, self.bridge.advance(False)["retained"][0]["reason"])
                self.assertTrue(native.is_file())
                self.assertEqual(self.bridge.flow.list_proposals(), [])
        self.raw(self.operations())
        (self.installed / "local-only.md").write_text("untracked")
        self.assertIn("与正式 Git 版本不一致", self.bridge.advance(False)["retained"][0]["reason"])

    def test_held_original_is_visible_and_rejected_by_exact_digest(self):
        native_path = self.raw(self.operations())
        original = native_path.read_bytes()
        native = NativeWrite.read(native_path)
        self.bridge.holds[native.evidence] = "管理员要求先退回这份建议。"
        service = ApprovalService(self.config, unittest.mock.Mock(key=self.root / "unused"), self.bridge)
        self.assertEqual(service.list()["native_writes"][0]["reason"], self.bridge.holds[native.evidence])
        self.assertEqual(self.bridge.advance(False), {})
        self.assertEqual(len(self.bridge.native_detail(native_path.stem)["payload"]["operations"]), 3)
        with self.assertRaisesRegex(ReleaseError, "已变化"):
            self.bridge.reject_native(native_path.stem, "0" * 64)
        self.assertTrue(native_path.is_file())
        self.assertEqual(self.bridge.reject_native(native_path.stem, native.fingerprint)["status"], "native_rejected")
        self.assertEqual(next((self.root / "native-rejected").glob("*.json")).read_bytes(), original)
        self.assertFalse(native_path.exists())
        self.assertEqual(self.bridge.flow.git.current(), self.base)

    def test_evaluator_installs_the_reference_from_each_arm_snapshot(self):
        source = Path(__file__).resolve().parents[3] / "market-agents/evals/hermes_concept_evaluator.py"
        spec = importlib.util.spec_from_file_location("concept_eval", source)
        evaluator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(evaluator)
        settings = self.control | {"model": "fixture", "python": "not-used", "arm_timeout_seconds": 5}
        reference = self.installed / "references/evidence.md"
        reference.parent.mkdir()
        reference.write_text("candidate evidence")

        def simulate(*args, env, input, **kwargs):
            home = Path(env["HERMES_HOME"])
            installed = home / "skills/arithmetic/references/evidence.md"
            self.assertEqual(installed.read_text(), reference.read_text())
            self.assertIn("skill_view", input.decode())
            return SimpleNamespace(returncode=0, stdout=b'BEGIN_EVAL_JSON {"boards": []} END_EVAL_JSON')

        with patch.object(evaluator, "isolated_env", return_value={}), patch.object(evaluator.subprocess, "run", simulate):
            before = evaluator.run_arm(settings, self.installed / "SKILL.md", {}, "base")
            reference.write_text("corrected candidate evidence")
            after = evaluator.run_arm(settings, self.installed / "SKILL.md", {}, "candidate")
        self.assertNotEqual(before["sha256"], after["sha256"])

    def test_hermes_native_writer_produces_an_importable_batch(self):
        self.bridge._hermes_path()
        from approval import write_approval
        from hermes_constants import get_hermes_home

        with patch.dict(os.environ, {"HERMES_HOME": str(self.profile)}):
            self.assertEqual(get_hermes_home().resolve(), self.profile.resolve())
            record = write_approval.stage_write(
                "skills", {"action": "batch", "operations": self.operations()},
                summary="Native Hermes format", origin="foreground",
            )
        item, = self.bridge.native_queue()
        self.assertEqual(item["id"], record["id"])
        self.assertIsInstance(item["proposed_at"], (int, float))
        self.assertEqual(self.bridge.advance(False)["imported"]["native_pending"], record["id"])

    def test_flat_legacy_patch_can_still_be_imported(self):
        path = self.raw(self.operations()[:1], flat=True)
        self.assertEqual(self.bridge.advance(False)["imported"]["native_pending"], path.stem)
        self.assertEqual(self.bridge.flow.list_proposals()[0]["status"], "proposed")


if __name__ == "__main__":
    unittest.main()
