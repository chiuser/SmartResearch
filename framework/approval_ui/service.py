"""Human decisions for the existing Skill release workflow."""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from skill_release.git_store import ReleaseError
from skill_release.workflow import Workflow

REVIEWER = "operator"
AUTH_TIMEOUT_SECONDS = 55


def replace_private(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        pending = Path(output.name)
        try:
            output.write(data)
            output.flush()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


class MacSigner:
    def __init__(self, executable, key):
        self.executable = executable
        self.key = key

    def call(self, args, payload=b""):
        try:
            result = subprocess.run(
                [self.executable, *args], input=payload, capture_output=True,
                timeout=AUTH_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ReleaseError("系统确认已超时，可以重试。") from exc
        if result.returncode:
            message = result.stderr.decode(errors="replace").strip()
            raise ReleaseError(message or "本机签名未完成。")
        return result.stdout

    def is_available(self):
        return self.executable.is_file() and self.call(["available"]).strip() == b"true"

    def enroll(self):
        result = json.loads(self.call(["enroll"]))
        key_type, _, contents = result["public_key"].partition(" ")
        if key_type != "ecdsa-sha2-nistp256" or not re.fullmatch(r"[A-Za-z0-9+/=]+", contents):
            raise ReleaseError("未能读回本机签名公钥。")
        return result

    def sign(self, payload):
        return self.call(["sign", str(self.key)], payload)


class ApprovalService:
    def __init__(self, config_file, signer, native=None):
        self.config_file = config_file
        self.root = config_file.parent
        self.flow = Workflow(config_file)
        self.signer = signer
        self.native = native
        self.key_info = self.root / "approval-macos.json"

    def key_state(self):
        allowed = [line.strip() for line in self.flow.signers.read_text().splitlines()
                   if line.strip() and not line.lstrip().startswith("#")]
        identity = json.loads(self.key_info.read_bytes()) if self.key_info.is_file() else {}
        local = f"{REVIEWER} {identity.get('public_key')}"
        if local in allowed and self.signer.key.is_file():
            return "ready"
        if allowed:
            return "external"
        return "unbound" if self.signer.is_available() else "unavailable"

    @contextmanager
    def _operator_action(self):
        with (self.root / "approval-ui.lock").open("a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ReleaseError("另一项审批正在等系统确认。") from exc
            yield

    def enroll(self):
        with self._operator_action():
            if self.key_state() != "unbound":
                raise ReleaseError("当前状态无法登记本机签名。")
            previous = self.flow.signers.read_bytes()
            identity = self.signer.enroll()
            if self.flow.signers.read_bytes() != previous:
                raise ReleaseError("公钥登记已变化，请刷新后核对。")
            replace_private(self.signer.key, base64.b64decode(identity["sealed_key"], validate=True))
            replace_private(self.key_info, json.dumps({"public_key": identity["public_key"]}).encode())
            replace_private(self.flow.signers, previous.rstrip() + b"\n" +
                            f"{REVIEWER} {identity['public_key']}\n".encode())
        return {"key_state": self.key_state()}

    def list(self):
        proposals = self.flow.list_proposals()
        priority = {"awaiting_release": 0, "proposed": 1, "historical": 2, "future": 2}
        return {
            "key_state": self.key_state(),
            "native_writes": self.native.native_queue() if self.native else [],
            "proposals": sorted(proposals, key=lambda item: priority.get(item["status"], 3)),
        }

    def _read_case(self, case):
        result = case["result"] or {}
        evidence = {}
        for check in result.get("checks", ()):
            name = check["evidence"]
            if not re.fullmatch(r"[0-9a-f]{64}\.json", name) or name in evidence:
                continue
            path = self.root / "evaluation-evidence" / name
            if not path.is_file() or path.is_symlink():
                continue
            # Evidence can only add to a review when its exact bytes match the signed reference.
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() == path.stem:
                evidence[name] = json.loads(data)
        return {
            "id": case["id"], "phase": case["phase"], "status": case["status"],
            "evaluated_at": case["evaluated_at"], "result": result, "evidence": evidence,
        }

    def detail(self, proposal):
        row = self.flow.show(proposal, reviewer=REVIEWER)
        plan = row["plan"]
        keys = ("id", "skill", "status", "reason", "patch", "base", "candidate", "proposed_at",
                "deadline", "receipt", "review")
        return {
            **{key: row[key] for key in keys},
            "native_sources": [value.split(":")[1] for value in row["evidence"]
                               if re.fullmatch(r"hermes-pending:[0-9a-f]{8}:[0-9a-f]{64}", value)],
            "plan": {
                "historical": [case["id"] for case in plan["historical"]],
                "future_minimum": plan["future_minimum"],
                "future_window_seconds": plan["future_window_seconds"],
            },
            "cases": [self._read_case(case) for case in row["cases"]],
        }

    def decide(self, proposal, stage, decision, reviewed):
        with self._operator_action():
            if self.key_state() != "ready":
                raise ReleaseError("请先绑定本机签名。")
            try:
                payload = self.flow.decision_request(proposal, stage, decision, REVIEWER)
            except ReleaseError as exc:
                raise ReleaseError("这份提案已不能执行当前决定，请刷新后核对。") from exc
            if hashlib.sha256(payload).hexdigest() != reviewed:
                raise ReleaseError("审批内容已变化，请刷新后重新查看。")
            signature = self.signer.sign(payload)
            result = self.flow.decide(proposal, stage, decision, REVIEWER, signature)
        return {"status": result["status"]}
