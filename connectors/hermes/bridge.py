"""Connect Hermes pending Skill writes to the standalone release workflow."""
import argparse
from contextlib import contextmanager, suppress
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

repository = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(repository / "framework"), str(repository)]
from skill_release.git_store import ReleaseError, relative_path
from skill_release.workflow import Workflow
from connectors.hermes.native import (
    MAIN, NATIVE_ID, NativeWrite, check_reference_links, markdown_diff, markdown_path, review_snapshot,
)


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


def installed_snapshot(root):
    if root.is_symlink() or not root.is_dir():
        raise ReleaseError("已安装 Skill 必须是普通目录。")
    files = {}
    stack = [root]
    while stack:
        for path in stack.pop().iterdir():
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                stack.append(path)
            elif stat.S_ISREG(mode):
                files[relative_path(path.relative_to(root).as_posix())] = (path.read_bytes(), bool(mode & stat.S_IXUSR))
            else:
                raise ReleaseError(f"Skill 中存在非普通文件：{path.relative_to(root)}。")
    return files


def swap_directories(staged, installed):
    # Atomic exchange keeps one intact, readable directory throughout installation.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        swap = libc.renamex_np
        swap.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = swap(os.fsencode(staged), os.fsencode(installed), 0x00000002)  # RENAME_SWAP
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        swap = libc.renameat2
        swap.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = swap(-100, os.fsencode(staged), -100, os.fsencode(installed), 2)  # AT_FDCWD, RENAME_EXCHANGE
    else:
        raise ReleaseError("当前系统不支持原子替换 Skill 目录。")
    if result != 0:
        raise ReleaseError(f"原子替换 Skill 目录失败：{os.strerror(ctypes.get_errno())}。")


class Bridge:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.control = json.loads((self.directory / "control.json").read_bytes())
        self.profile = Path(self.control["profile"])
        self.skill = self.control["skill"]
        if len(relative_path(self.skill).parts) != 1:
            raise ReleaseError("登记的 Skill 必须是单个目录名。")
        self.installed = self.profile / "skills" / self.skill
        self.flow = Workflow(self.directory / "workflow.json")
        self.target = relative_path(self.flow.plans[self.skill]["path"])
        self.outbox = self.directory / "imported"
        self.pending = self.profile / "pending" / "skills"
        self.holds = self.control.get("native_review_holds", {})

    def show_status(self):
        release = self.flow.git.current()
        return {
            "profile": str(self.profile), "skill": self.skill,
            "operator_key_registered": any(
                line.strip() and not line.lstrip().startswith("#")
                for line in self.flow.signers.read_text().splitlines()
            ),
            "release": release, "proposals": self.flow.list_proposals(),
            "installed_matches_release": installed_snapshot(self.installed) == self.release_snapshot(release),
        }

    def show_status(self):
        release = self.flow.git.current()
        return {
            "profile": str(self.profile), "skill": self.skill,
            "operator_key_registered": any(
                line.strip() and not line.lstrip().startswith("#")
                for line in self.flow.signers.read_text().splitlines()
            ),
            "release": release, "proposals": self.flow.list_proposals(),
            "installed_matches_release": installed_snapshot(self.installed) == self.release_snapshot(release),
        }

    def release_snapshot(self, revision):
        return self.flow.git.snapshot(revision, self.target)

    def _hermes_path(self):
        source = self.control["hermes_source"]
        if source not in sys.path:
            sys.path.insert(0, source)

    def install_release(self):
        self._hermes_path()
        from tools.skill_usage import skill_file_lock

        key = hashlib.sha256(self.skill.encode()).hexdigest()
        # The same lock location used by Hermes skill_manage for this Profile and Skill.
        lock = self.installed.parent / ".locks" / f"{key}.lock"
        with skill_file_lock(lock):
            return self._install()

    def _install(self):
        revision = self.flow.git.current()
        desired = self.release_snapshot(revision)
        actual = installed_snapshot(self.installed)
        receipt = self.directory / "installed.json"
        if desired == actual:
            with suppress(FileNotFoundError, ValueError):
                if json.loads(receipt.read_bytes()).get("installed") == revision:
                    return None
        matching = [p for p in self.flow.list_proposals() if p["candidate"] == revision]
        records = [p for p in matching if p["status"] == "published"]
        if not records and any(p["status"] == "publishing" for p in matching):
            return None
        if not records and desired == actual:
            return None
        if len(records) != 1:
            raise ReleaseError("正式 Git 版本没有对应的已批准发布记录。")
        previous = self.release_snapshot(records[0]["base"])
        if actual != previous and actual != desired:
            raise ReleaseError("已安装目录与上一版及获批版本均不一致。请核对本机修改。")
        changed = {p for p in previous.keys() | desired.keys() if previous.get(p) != desired.get(p)}
        for path in changed:
            markdown_path(path.as_posix())
        if MAIN not in desired:
            raise ReleaseError("获批的 Skill 缺少 SKILL.md。")
        if actual != desired:
            if changed == {MAIN} and previous[MAIN][1] == desired[MAIN][1]:
                file = self.installed / MAIN
                write_file(file, desired[MAIN][0], stat.S_IMODE(file.stat().st_mode))
            else:
                with TemporaryDirectory(dir=self.directory, prefix="install-skill-") as directory:
                    staged = Path(directory) / self.skill
                    staged.mkdir(mode=stat.S_IMODE(self.installed.stat().st_mode))
                    self.flow.git.export(revision, self.target, staged)
                    if installed_snapshot(staged) != desired or installed_snapshot(self.installed) != previous:
                        raise ReleaseError("安装前文件已变化。请重新核对版本。")
                    swap_directories(staged, self.installed)
        if installed_snapshot(self.installed) != desired:
            raise ReleaseError("安装读回的文件与获批版本不一致。")
        installed = {
            "installed": revision,
            "sha256": hashlib.sha256(desired[MAIN][0]).hexdigest(),
            "previous_sha256": hashlib.sha256(previous[MAIN][0]).hexdigest(),
        }
        write_file(receipt, json.dumps(installed).encode() + b"\n")
        return installed

    def _candidate(self, native, base):
        if reason := self.holds.get(native.evidence):
            raise ReleaseError(reason)
        before = self.release_snapshot(base)
        if installed_snapshot(self.installed) != before:
            raise ReleaseError("已安装目录与正式 Git 版本不一致。请核对基线。")
        after = review_snapshot(native, before, self.skill)
        changed = {p for p, value in after.items() if value != before.get(p)}
        if not changed:
            raise ReleaseError("提案没有改变 Skill 文件。")
        self._hermes_path()
        import hermes_yaml as yaml
        from tools.skill_manager_tool import _validate_frontmatter
        content = after[MAIN][0].decode()
        if error := _validate_frontmatter(content):
            raise ReleaseError(error)
        _, metadata, _ = re.split(r"(?m)^---[ \t]*$", content.lstrip("\ufeff"), maxsplit=2)
        if yaml.safe_load(metadata)["name"] != self.skill:
            raise ReleaseError("提案必须保留登记的 Skill 名称。")
        check_reference_links(after, changed)
        return markdown_diff(self.target, before, after, changed)

    def _paths(self):
        return (path for path in sorted(self.pending.glob("*.json"))
                if NATIVE_ID.fullmatch(path.stem) and not path.is_symlink())

    def _existing_proposal(self, native):
        return next((row["id"] for row in self.flow.list_proposals()
                     if row["skill"] == self.skill and native.evidence in self.flow.show(row["id"])["evidence"]), None)

    def _view(self, native, detail=False):
        result = {
            "id": native.path.stem, "skill": self.skill,
            "status": "native_waiting", "proposed_at": native.record.get("created_at"),
            "summary": native.record.get("summary", ""), "fingerprint": native.fingerprint,
        }
        try:
            if existing := self._existing_proposal(native):
                result.update(status="native_imported", proposal=existing)
            else:
                patch = self._candidate(native, self.flow.git.current())
                if detail:
                    result["patch"] = patch.decode()
        except (ReleaseError, ValueError, KeyError, TypeError, AttributeError) as error:
            result.update(status="native_blocked", reason=str(error))
        if detail:
            result["payload"] = native.record["payload"]
        return result

    def native_queue(self):
        result = []
        for path in self._paths():
            try:
                result.append(self._view(NativeWrite.read(path)))
            except FileNotFoundError:
                continue
            except (ReleaseError, OSError) as error:
                result.append({"id": path.stem, "skill": self.skill,
                               "status": "native_unreadable", "reason": str(error)})
        return result

    def native_detail(self, identifier):
        if not NATIVE_ID.fullmatch(identifier):
            raise ReleaseError("原生提案编号无效。")
        return self._view(NativeWrite.read(self.pending / f"{identifier}.json"), detail=True)

    def _archive(self, native, destination):
        if native.path.read_bytes() != native.raw:
            raise ReleaseError("原生提案已变化，请刷新后核对。")
        destination.mkdir(exist_ok=True)
        native.path.replace(destination / f"{native.path.stem}-{native.fingerprint}.json")

    def reject_native(self, identifier, fingerprint):
        if not isinstance(identifier, str) or not NATIVE_ID.fullmatch(identifier):
            raise ReleaseError("原生提案编号无效。")
        with self._lock() as locked:
            if not locked:
                raise ReleaseError("正在导入提案，请刷新后再试。")
            try:
                native = NativeWrite.read(self.pending / f"{identifier}.json")
                if native.fingerprint != fingerprint or self._existing_proposal(native):
                    raise ReleaseError("原生提案已变化或已导入，请刷新后核对。")
                self._archive(native, self.directory / "native-rejected")
            except FileNotFoundError as error:
                raise ReleaseError("原生提案已经移出待审队列。") from error
        return {"status": "native_rejected"}

    def _import(self, native):
        existing = self._existing_proposal(native)
        if existing is None:
            base = self.flow.git.current()
            existing = self.flow.propose(
                self.skill, base, self._candidate(native, base),
                native.record.get("summary") or "Hermes 原生 Skill 提案", [native.evidence],
            )["id"]
        self._archive(native, self.outbox)
        return {"native_pending": native.path.stem, "proposal": existing}

    def intake(self):
        errors = []
        for path in self._paths():
            try:
                native = NativeWrite.read(path)
                if native.evidence not in self.holds:
                    return {"imported": self._import(native), "retained": errors}
            except (ReleaseError, ValueError, KeyError, TypeError, AttributeError) as error:
                errors.append({"native_pending": path.stem, "reason": str(error)})
            except FileNotFoundError:
                continue
        return {"retained": errors} if errors else {}

    @contextmanager
    def _lock(self):
        with (self.directory / "bridge.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def advance(self, do_tick=True):
        with self._lock() as locked:
            if not locked:
                return {}
            if not do_tick:
                return self.intake()
            result = {}
            if installed := self.install_release():
                result["installed"] = installed
            result.update(self.intake())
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
    except (ReleaseError, OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
