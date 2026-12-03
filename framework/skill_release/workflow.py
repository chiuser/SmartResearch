import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
import uuid

from .git_store import GitStore, ReleaseError, relative_path


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def canonical(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode()


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def positive(value) -> bool:
    return type(value) is int and value > 0


def case_id(case) -> str:
    if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip():
        raise ReleaseError("Each case must supply a nonempty id.")
    if "input" not in case:
        raise ReleaseError("Each case must supply input.")
    return case["id"]


def freeze_plan(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ReleaseError("A skill plan must be an object.")
    scope = relative_path(raw["path"])
    adapter = raw["adapter"]
    timeout = raw["timeout_seconds"]
    history = raw["historical"]
    minimum = raw["future_minimum"]
    window = raw["future_window_seconds"]
    if (not isinstance(adapter, list) or not adapter
            or any(not isinstance(arg, str) or not arg for arg in adapter)
            or not Path(adapter[0]).is_absolute()):
        raise ReleaseError("The adapter must be an argv list with an absolute executable.")
    if type(timeout) not in {int, float} or not math.isfinite(timeout) or timeout <= 0:
        raise ReleaseError("Configure a positive adapter timeout in seconds.")
    if not isinstance(history, list) or not history or len({case_id(c) for c in history}) != len(history):
        raise ReleaseError("Configure at least one historical case with a unique id.")
    if not positive(minimum) or not positive(window):
        raise ReleaseError("Configure a positive future sample count and validation window.")
    return {
        "path": str(scope), "adapter": adapter, "timeout_seconds": timeout,
        "historical": history, "future_minimum": minimum, "future_window_seconds": window,
    }


def parse_timestamp(value) -> datetime:
    try:
        result = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ReleaseError("Sample availability must be an ISO timestamp with a time zone.") from error
    if result.utcoffset() is None:
        raise ReleaseError("Sample availability must include a time zone.")
    return result


def adapter_call(plan: dict, action: str, request: dict):
    with subprocess.Popen(
        [*plan["adapter"], action], start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        try:
            output, diagnostic = process.communicate(canonical(request), timeout=plan["timeout_seconds"])
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            if isinstance(error, KeyboardInterrupt):
                raise
            raise ReleaseError(f"Adapter {action} exceeded its configured timeout.") from error
    if process.returncode:
        raise ReleaseError(
            f"Adapter {action} failed with exit {process.returncode}: "
            + diagnostic.decode(errors="replace").strip(),
        )
    try:
        def reject_constant(value):
            raise ValueError(value)

        return json.loads(output, parse_constant=reject_constant)
    except (ValueError, UnicodeError) as error:
        raise ReleaseError(f"Adapter {action} did not return valid JSON.") from error


def snapshot_manifest(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir():
        raise ReleaseError("An evaluation changed the exported snapshot.")
    files = {}
    for path in directory.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ReleaseError("An evaluation changed the exported snapshot.")
        if path.is_file():
            files[str(path.relative_to(directory))] = (
                hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mode & 0o111,
            )
    return files


def checked_verdict(result, row) -> str:
    if not isinstance(result, dict):
        raise ReleaseError("An evaluation must return an object with version evidence and checks.")
    for arm, revision in (("baseline", row["base"]), ("candidate", row["candidate"])):
        proof = result.get(arm)
        if (not isinstance(proof, dict) or proof.get("revision") != revision
                or not isinstance(proof.get("evidence"), str) or not proof["evidence"].strip()):
            raise ReleaseError(f"The evaluation did not attest the expected {arm} revision.")
    checks = result.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ReleaseError("An evaluation must contain at least one check.")
    by_id = {}
    for check in checks:
        if (not isinstance(check, dict) or not isinstance(check.get("id"), str) or not check["id"].strip()
                or check["id"] in by_id or check.get("status") not in ("pass", "fail", "inconclusive")
                or not isinstance(check.get("evidence"), str) or not check["evidence"].strip()):
            raise ReleaseError("Every check needs a unique id, verdict and evidence.")
        by_id[check["id"]] = check["status"]
    if "fail" in by_id.values():
        return "fail"
    return "pending" if "inconclusive" in by_id.values() else "pass"


class Workflow:
    def __init__(self, config_file: Path, clock=utc_now):
        config = json.loads(config_file.read_text(encoding="utf-8"))
        self.name = config["name"]
        if not isinstance(self.name, str) or not self.name.strip():
            raise ReleaseError("Configure a nonempty workflow name.")
        root = config_file.resolve().parent
        self.database = (root / config["database"]).resolve()
        self.signers = (root / config["allowed_signers"]).resolve()
        self.repository = (root / config["repository"]).resolve()
        self.git = GitStore(self.repository, config["release_ref"])
        self.plans = config["skills"]
        self.clock = clock
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            identity = canonical([self.name, str(self.repository), self.git.ref])
            db.execute("CREATE TABLE IF NOT EXISTS identity (key TEXT PRIMARY KEY, value BLOB NOT NULL)")
            db.execute("INSERT OR IGNORE INTO identity VALUES ('target', ?)", (identity,))
            if db.execute("SELECT value FROM identity WHERE key='target'").fetchone()[0] != identity:
                raise ReleaseError("This state database belongs to a different release target.")
            db.execute(
                """CREATE TABLE IF NOT EXISTS proposals (
                    id TEXT PRIMARY KEY, skill TEXT NOT NULL, status TEXT NOT NULL,
                    base TEXT NOT NULL, candidate TEXT NOT NULL, plan TEXT NOT NULL,
                    patch BLOB NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL,
                    proposed_at TEXT NOT NULL, frozen_at TEXT, deadline TEXT, last_attempt_at TEXT,
                    review_digest TEXT, receipt TEXT
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS decisions (
                    proposal TEXT NOT NULL REFERENCES proposals(id),
                    stage TEXT NOT NULL, payload BLOB NOT NULL,
                    signature BLOB NOT NULL, decided_at TEXT NOT NULL,
                    PRIMARY KEY (proposal, stage)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS cases (
                    proposal TEXT NOT NULL REFERENCES proposals(id),
                    phase TEXT NOT NULL, id TEXT NOT NULL, sample TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT, evaluated_at TEXT,
                    PRIMARY KEY (proposal, phase, id)
                )"""
            )

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _proposal(db, proposal_id):
        row = db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise ReleaseError(f"Unknown proposal: {proposal_id}")
        return row

    @staticmethod
    def _cases(db, proposal_id):
        return db.execute(
            "SELECT * FROM cases WHERE proposal=? ORDER BY phase, id", (proposal_id,),
        ).fetchall()

    def propose(self, skill: str, base: str, patch: bytes, reason: str, evidence: list) -> dict:
        if skill not in self.plans:
            raise ReleaseError(f"Unregistered skill: {skill}")
        if not patch.strip() or not reason.strip() or not evidence or not all(
            isinstance(item, str) and item.strip() for item in evidence
        ):
            raise ReleaseError("A proposal requires a patch, reason and at least one evidence reference.")
        try:
            patch.decode()
        except UnicodeDecodeError as error:
            raise ReleaseError("Supply the Git diff as UTF-8 text.") from error
        plan = freeze_plan(self.plans[skill])
        proposal_id = uuid.uuid4().hex
        with self._transaction() as db:
            if self.git.current() != base:
                raise ReleaseError("The proposal must be based on the current release commit.")
            candidate = self.git.create_candidate(proposal_id, base, relative_path(plan["path"]), patch)
            db.execute(
                """INSERT INTO proposals(id, skill, status, base, candidate, plan, patch, reason, evidence, proposed_at)
                   VALUES (?, ?, 'proposed', ?, ?, ?, ?, ?, ?, ?)""",
                (proposal_id, skill, base, candidate, canonical(plan), patch, reason,
                 canonical(evidence), self.clock().isoformat()),
            )
        return self.show(proposal_id)

    def _decision_payload(self, row, stage: str, decision: str, reviewer: str) -> bytes:
        stages = {"candidate": "proposed", "release": "awaiting_release"}
        if stage not in stages or decision not in {"approve", "reject"} or not reviewer.strip():
            raise ReleaseError("Specify a valid stage, decision and reviewer.")
        if row["status"] != stages[stage]:
            raise ReleaseError(f"Cannot decide {stage} while the proposal is {row['status']}.")
        return canonical({
            "workflow": self.name, "ref": self.git.ref, "stage": stage,
            "decision": decision, "reviewer": reviewer, "proposal": row["id"],
            "skill": row["skill"], "base": row["base"], "candidate": row["candidate"],
            "patch_sha256": hashlib.sha256(row["patch"]).hexdigest(),
            "plan_sha256": digest(json.loads(row["plan"])),
            "proposal_sha256": digest([row["reason"], json.loads(row["evidence"])]),
            "review_sha256": row["review_digest"],
        })

    def decision_request(self, proposal_id: str, stage: str, decision: str, reviewer: str) -> bytes:
        with self._transaction() as db:
            return self._decision_payload(self._proposal(db, proposal_id), stage, decision, reviewer)

    def _verify(self, payload: bytes, reviewer: str, signature: bytes) -> None:
        with NamedTemporaryFile(prefix="skill-release-signature-") as sig:
            sig.write(signature)
            sig.flush()
            completed = subprocess.run(
                ["ssh-keygen", "-Y", "verify", "-f", str(self.signers), "-I", reviewer,
                 "-n", "skill-release", "-s", sig.name],
                input=payload, capture_output=True,
            )
        if completed.returncode:
            raise ReleaseError("The signature does not authorize this exact decision.")

    def decide(self, proposal_id: str, stage: str, decision: str, reviewer: str, signature: bytes) -> dict:
        with self._transaction() as db:
            row = self._proposal(db, proposal_id)
            payload = self._decision_payload(row, stage, decision, reviewer)
            self._verify(payload, reviewer, signature)
            now = self.clock()
            db.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?)",
                (proposal_id, stage, payload, signature, now.isoformat()),
            )
            if decision == "reject":
                db.execute("UPDATE proposals SET status='rejected' WHERE id=?", (proposal_id,))
            elif stage == "candidate":
                plan = json.loads(row["plan"])
                deadline = now + timedelta(seconds=plan["future_window_seconds"])
                db.execute(
                    "UPDATE proposals SET status='historical', frozen_at=?, deadline=? WHERE id=?",
                    (now.isoformat(), deadline.isoformat(), proposal_id),
                )
                db.executemany(
                    "INSERT INTO cases(proposal, phase, id, sample, status) VALUES (?, 'historical', ?, ?, 'pending')",
                    [(proposal_id, case_id(case), canonical(case)) for case in plan["historical"]],
                )
            else:
                db.execute("UPDATE proposals SET status='approved' WHERE id=?", (proposal_id,))
        return self.show(proposal_id)

    def tick(self, proposal_id: str | None = None) -> dict:
        # Hold ownership across adapter calls without keeping a database transaction open.
        with self.database.with_suffix(self.database.suffix + ".tick.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "busy"}
            with self._transaction() as db:
                if proposal_id is not None:
                    ids = [self._proposal(db, proposal_id)["id"]]
                else:
                    ids = [
                        row["id"] for row in db.execute(
                            """SELECT id FROM proposals
                               WHERE status IN ('publishing', 'approved', 'historical', 'future')
                               ORDER BY CASE status WHEN 'publishing' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                                        last_attempt_at, proposed_at, id""",
                        )
                    ]
            for target in ids:
                progressed = self._tick_one(target)
                if progressed is not None:
                    return progressed
        return {"status": "waiting" if ids else "idle", "proposal": proposal_id}

    def _tick_one(self, proposal_id: str) -> dict | None:
        with self._transaction() as db:
            row = self._proposal(db, proposal_id)
            phase = row["status"]
            if phase not in {"approved", "publishing", "historical", "future"}:
                return {"proposal": proposal_id, "status": phase}
            now = self.clock()
            if phase in {"historical", "future"} and now >= parse_timestamp(row["deadline"]):
                db.execute("UPDATE proposals SET status='expired' WHERE id=?", (proposal_id,))
                return {"proposal": proposal_id, "status": "expired"}
            db.execute(
                "UPDATE proposals SET last_attempt_at=? WHERE id=?", (now.isoformat(), proposal_id),
            )
            cases = self._cases(db, proposal_id)
            pending = next((case for case in cases if case["phase"] == phase and case["status"] == "pending"), None)

        if phase in {"approved", "publishing"}:
            return self.publish(proposal_id)
        plan = json.loads(row["plan"])
        if pending is not None:
            sample = json.loads(pending["sample"])
        else:
            sample = self._discover(row, plan, {case["id"] for case in cases})
            if sample is None:
                return None
        result, verdict = self._evaluate(row, plan, phase, sample)
        return self._record_result(row, plan, phase, case_id(sample), result, verdict)

    def _discover(self, row, plan, used: set) -> dict | None:
        sample = adapter_call(plan, "discover", {
            "proposal": row["id"], "skill": row["skill"], "not_before": row["frozen_at"],
            "now": self.clock().isoformat(), "deadline": row["deadline"], "used_ids": sorted(used),
        })
        if sample is None or case_id(sample) in used:
            return None
        available_at = parse_timestamp(sample.get("available_at"))
        if not parse_timestamp(row["frozen_at"]) < available_at <= self.clock():
            raise ReleaseError("Future data must become available after approval and by the current time.")
        # Persist the input before the expensive call. Retries use its exact bytes.
        with self._transaction() as db:
            db.execute(
                "INSERT INTO cases(proposal, phase, id, sample, status) VALUES (?, 'future', ?, ?, 'pending')",
                (row["id"], case_id(sample), canonical(sample)),
            )
        return sample

    def _evaluate(self, row, plan, phase: str, sample: dict):
        scope = relative_path(plan["path"])
        with TemporaryDirectory(prefix="skill-release-evaluation-") as scratch:
            working = Path(scratch)
            request = {"proposal": row["id"], "skill": row["skill"], "phase": phase, "case": sample}
            manifests = {}
            for arm, revision in (("baseline", row["base"]), ("candidate", row["candidate"])):
                directory = working / arm
                self.git.export(revision, scope, directory)
                request[arm] = {"path": str(directory), "revision": revision}
                manifests[directory] = snapshot_manifest(directory)
            result = adapter_call(plan, "evaluate", request)
            if any(snapshot_manifest(path) != manifest for path, manifest in manifests.items()):
                raise ReleaseError("The adapter changed an evaluation snapshot.")
        return result, checked_verdict(result, row)

    def _record_result(self, row, plan, phase, sample_id, result, verdict):
        now = self.clock()
        proposal_id = row["id"]
        status = phase
        with self._transaction() as db:
            db.execute(
                "UPDATE cases SET status=?, result=?, evaluated_at=? WHERE proposal=? AND phase=? AND id=?",
                (verdict, canonical(result), now.isoformat(), proposal_id, phase, sample_id),
            )
            cases = self._cases(db, proposal_id)
            passed = sum(case["phase"] == phase and case["status"] == "pass" for case in cases)
            review_digest = None
            if verdict == "fail":
                status = "failed"
            elif now >= parse_timestamp(row["deadline"]):
                status = "expired"
            elif phase == "historical" and passed == len(plan["historical"]):
                status = "future"
            elif phase == "future" and passed >= plan["future_minimum"]:
                status = "awaiting_release"
                review_digest = digest([self._case_view(case) for case in cases])
            db.execute(
                "UPDATE proposals SET status=?, review_digest=? WHERE id=?",
                (status, review_digest, proposal_id),
            )
        return {"proposal": proposal_id, "status": status, "case": sample_id, "verdict": verdict}

    def _release_approval(self, db, row) -> None:
        approval = db.execute(
            "SELECT payload, signature FROM decisions WHERE proposal=? AND stage='release'", (row["id"],),
        ).fetchone()
        if approval is None:
            raise ReleaseError("The release approval is missing.")
        decision = json.loads(approval["payload"])
        cases = [self._case_view(case) for case in self._cases(db, row["id"])]
        if row["review_digest"] != digest(cases):
            raise ReleaseError("The approval's evaluation evidence has changed.")
        expected = self._decision_payload(
            {**row, "status": "awaiting_release"}, "release", "approve", decision["reviewer"],
        )
        if approval["payload"] != expected:
            raise ReleaseError("The approval does not match this release.")
        self._verify(expected, decision["reviewer"], approval["signature"])

    def publish(self, proposal_id: str) -> dict:
        with self._transaction() as db:
            row = self._proposal(db, proposal_id)
            status = row["status"]
            if status == "published":
                return json.loads(row["receipt"])
            if status not in {"approved", "publishing"}:
                raise ReleaseError(f"Cannot publish while the proposal is {status}.")
            if status == "approved":
                pending = db.execute("SELECT id FROM proposals WHERE status='publishing'").fetchone()
                if pending:
                    raise ReleaseError(f"Complete publication {pending['id']} before publishing another proposal.")
                self._release_approval(db, row)
                db.execute("UPDATE proposals SET status='publishing' WHERE id=?", (proposal_id,))

        # The intent above survives a crash between the Git operation and this transaction.
        with self._transaction() as db:
            row = self._proposal(db, proposal_id)
            if row["status"] == "published":
                return json.loads(row["receipt"])
            if row["status"] != "publishing":
                raise ReleaseError(f"Cannot resume publication while the proposal is {row['status']}.")
            current = self.git.current()
            if current != row["candidate"]:
                if current != row["base"]:
                    db.execute("UPDATE proposals SET status='stale' WHERE id=?", (proposal_id,))
                    return {"proposal": proposal_id, "status": "stale", "current": current}
                self.git.change_release(row["base"], row["candidate"])
            receipt = {
                "proposal": proposal_id, "status": "published", "ref": self.git.ref,
                "base": row["base"], "commit": row["candidate"], "review_sha256": row["review_digest"],
                "published_at": self.clock().isoformat(),
            }
            db.execute(
                "UPDATE proposals SET status='published', receipt=? WHERE id=?",
                (canonical(receipt), proposal_id),
            )
        return receipt

    def show(self, proposal_id: str, *, reviewer: str | None = None) -> dict:
        with self._transaction() as db:
            row = dict(self._proposal(db, proposal_id))
            data = {**row, "patch": row["patch"].decode()}
            for key in ("plan", "evidence", "receipt"):
                if row[key] is not None:
                    data[key] = json.loads(row[key])
            data["decisions"] = [
                {**json.loads(d["payload"]), "decided_at": d["decided_at"],
                 "signature": base64.b64encode(d["signature"]).decode()}
                for d in db.execute(
                    "SELECT * FROM decisions WHERE proposal=? ORDER BY stage", (proposal_id,),
                )
            ]
            data["cases"] = [self._case_view(case) for case in self._cases(db, proposal_id)]
            if reviewer is not None:
                stage = {"proposed": "candidate", "awaiting_release": "release"}.get(row["status"])
                data["review"] = None if stage is None else {
                    "stage": stage,
                    "options": {
                        decision: hashlib.sha256(self._decision_payload(row, stage, decision, reviewer)).hexdigest()
                        for decision in ("approve", "reject")
                    },
                }
        return data

    def list_proposals(self) -> list[dict]:
        with self._transaction() as db:
            return [
                dict(row) for row in db.execute(
                    """SELECT id, skill, status, base, candidate, reason, proposed_at
                       FROM proposals ORDER BY proposed_at DESC, id""",
                )
            ]

    @staticmethod
    def _case_view(case):
        return {
            "phase": case["phase"], "id": case["id"], "status": case["status"],
            "sample": json.loads(case["sample"]),
            "result": json.loads(case["result"]) if case["result"] is not None else None,
            "evaluated_at": case["evaluated_at"],
        }
