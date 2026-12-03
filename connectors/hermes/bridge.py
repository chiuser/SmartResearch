"""Connect Hermes pending skill writes to the standalone release workflow."""
import argparse
import difflib
from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "framework"))
from skill_release.git_store import ReleaseError
from skill_release.workflow import Workflow


def write_file(path, data, mode=0o600):
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as f:
        stage = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            stage.chmod(mode)
            stage.replace(path)
        finally:
            stage.unlink(missing_ok=True)


class Bridge:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.control = json.loads((self.directory / "control.json").read_bytes())
        self.profile = Path(self.control["profile"])
        self.skill = self.control["skill"]
        self.installed = self.profile / "skills" / self.skill / "SKILL.md"
        self.flow = Workflow(self.directory / "workflow.json")
        self.target = str(Path(self.flow.plans[self.skill]["path"]) / "SKILL.md")
        self.outbox = self.directory / "imported"

    def show_status(self):
        return {
            "profile": str(self.profile), "skill": self.skill,
            "operator_key_registered": any(
                line.strip() and not line.lstrip().startswith("#")
                for line in self.flow.signers.read_text().splitlines()
            ),
            "release": self.flow.git.current(), "proposals": self.flow.list_proposals(),
            "installed_matches_release": self.installed.read_bytes() == self.release_file(self.flow.git.current()),
        }

    def release_file(self, revision):
        return self.flow.git.git("show", f"{revision}:{self.target}")

    def install_release(self):
        revision = self.flow.git.current()
        desired = self.release_file(revision)
        actual = self.installed.read_bytes()
        receipt = self.directory / "installed.json"
        if desired == actual:
            with suppress(FileNotFoundError, ValueError):
                if json.loads(receipt.read_bytes()).get("installed") == revision:
                    return None
        matching = [p for p in self.flow.list_proposals() if p["candidate"] == revision]
        records = [p for p in matching if p["status"] == "published"]
        if not records and any(p["status"] == "publishing" for p in matching):
            return None  # Let the framework finish recording interrupted publication.
        if not records and desired == actual:
            return None  # The initial snapshot has no publication receipt.
        if len(records) != 1:
            raise ReleaseError("The Git release has no matching approved publication.")
        record = records[0]
        previous = self.release_file(record["base"])
        if actual not in (previous, desired):
            raise ReleaseError("Installed Skill drifted from the releasable Git baseline.")
        delta = self.flow.git.git("diff", "--name-only", "-z", record["base"], revision)
        if delta != self.target.encode() + b"\0":
            raise ReleaseError("This Hermes installer accepts SKILL.md-only releases.")
        if self.installed.is_symlink():
            raise ReleaseError("Cannot install over a symbolic link.")
        if actual != desired:
            write_file(self.installed, desired)
        if self.installed.read_bytes() != desired:
            raise ReleaseError("The installed Skill does not match the release.")
        installed = {
            "installed": revision,
            "sha256": hashlib.sha256(desired).hexdigest(),
            "previous_sha256": hashlib.sha256(previous).hexdigest(),
        }
        write_file(receipt, json.dumps(installed).encode() + b"\n")
        return installed

    def _patch(self, record, base):
        patch = record["payload"]
        if (patch.get("action") != "patch" or patch.get("file_path") not in (None, "SKILL.md")
                or patch.get("replace_all") or patch.get("operations") is not None):
            raise ReleaseError("Only a single exact SKILL.md patch is supported by this connection.")
        old = patch.get("old_string")
        new = patch.get("new_string")
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ReleaseError("A patch requires old_string and new_string.")
        path = self.target
        content = self.release_file(base).decode()
        if self.installed.read_bytes() != content.encode() or content.count(old) != 1:
            raise ReleaseError("Patch anchor does not match the released and installed Skill exactly once.")
        updated = content.replace(old, new, 1)
        if updated == content:
            raise ReleaseError("The patch does not change the Skill.")
        if not content.endswith("\n") or not updated.endswith("\n"):
            raise ReleaseError("Both Skill versions must end with a newline for this connector.")
        sys.path.insert(0, self.control["hermes_source"])
        import hermes_yaml as yaml
        from tools.skill_manager_tool import _validate_frontmatter
        if error := _validate_frontmatter(updated):
            raise ReleaseError(error)
        _, metadata, _ = re.split(r"(?m)^---[ \t]*$", updated.lstrip("\ufeff"), maxsplit=2)
        if yaml.safe_load(metadata)["name"] != self.skill:
            raise ReleaseError("The patch must preserve the registered Skill name.")
        return "".join(difflib.unified_diff(
            content.splitlines(keepends=True), updated.splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}",
        )).encode()

    def _import(self, path, raw, record):
        fingerprint = hashlib.sha256(raw).hexdigest()
        evidence = f"hermes-pending:{path.stem}:{fingerprint}"
        existing = next((
            row["id"] for row in self.flow.list_proposals()
            if row["skill"] == self.skill and evidence in self.flow.show(row["id"])["evidence"]
        ), None)
        if existing is None:
            base = self.flow.git.current()
            existing = self.flow.propose(
                self.skill, base, self._patch(record, base),
                record.get("summary") or "Hermes staged a Skill patch.", [evidence],
            )["id"]
        if path.read_bytes() != raw:
            raise ReleaseError("The pending record changed during import.")
        archive = self.outbox / f"{path.stem}-{fingerprint}.json"
        path.replace(archive)
        return {"native_pending": path.stem, "proposal": existing}

    def intake(self):
        errors = []
        for path in sorted((self.profile / "pending/skills").glob("*.json")):
            if not re.fullmatch(r"[0-9a-f]{8}", path.stem) or path.is_symlink():
                continue
            try:
                raw = path.read_bytes()
                record = json.loads(raw)
                payload = record["payload"]
                if payload.get("name") != self.skill:
                    continue
                if record.get("id") != path.stem or record.get("subsystem") != "skills":
                    raise ReleaseError("Malformed Hermes pending record.")
                return {"imported": self._import(path, raw, record), "retained": errors}
            except (ReleaseError, ValueError, KeyError, TypeError, AttributeError) as exc:
                errors.append({"native_pending": path.stem, "reason": str(exc)})
            except FileNotFoundError:
                continue  # The operator removed the pending record in Hermes.
        return {"retained": errors} if errors else {}

    def advance(self, do_tick=True):
        with (self.directory / "bridge.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {}
            result = {}
            if installed := self.install_release():
                result["installed"] = installed
            result.update(self.intake())
            if do_tick:
                step = self.flow.tick()
                if step["status"] not in {"idle", "waiting", "busy"}:
                    result["step"] = step
                if installed := self.install_release():
                    result["installed"] = installed
            return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--control", required=True, type=Path)
    parser.add_argument("action", choices=("status", "intake", "tick"))
    args = parser.parse_args()
    try:
        bridge = Bridge(args.control)
        result = bridge.show_status() if args.action == "status" else bridge.advance(args.action == "tick")
        if result:
            print(json.dumps(result, ensure_ascii=False))
    except (ReleaseError, OSError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
