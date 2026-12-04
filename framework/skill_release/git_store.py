import os
from pathlib import Path, PurePosixPath
import subprocess
from tempfile import TemporaryDirectory


class ReleaseError(Exception):
    """An operator-visible failure that did not pass the release policy."""


def relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (not path.parts or path.as_posix() != value or path.is_absolute()
            or "\\" in value or any(part.casefold() in {".git", ".."} for part in path.parts)):
        raise ReleaseError(f"Unsafe relative path: {value!r}")
    return path


class GitStore:
    def __init__(self, repository: Path, ref: str):
        self.repository = repository
        self.ref = ref
        if not ref.startswith("refs/heads/"):
            raise ReleaseError("The release ref must be under refs/heads/.")
        if self.git("rev-parse", "--is-bare-repository").strip() != b"true":
            raise ReleaseError("The release repository must be bare.")
        self.git("check-ref-format", ref)

    def git(self, *args: str, data: bytes | None = None, index: Path | None = None) -> bytes:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        result = subprocess.run(
            [
                "git", f"--git-dir={self.repository}", "-c", "core.hooksPath=/dev/null",
                "-c", "user.name=Skill Release", "-c", "user.email=skill-release@local",
                *args,
            ],
            input=data if data is not None else b"", capture_output=True, env=env,
        )
        if result.returncode:
            raise ReleaseError(result.stderr.decode(errors="replace").strip() or f"Git {args[0]} failed.")
        return result.stdout

    def current(self) -> str:
        return self.git("rev-parse", "--verify", f"{self.ref}^{{commit}}").decode().strip()

    def _files(self, version: str, scope: PurePosixPath) -> list[tuple[PurePosixPath, str, bool]]:
        entries = self.git("ls-tree", "-rz", "--full-tree", version, "--", f"{scope}/")
        files = []
        for record in entries.split(b"\0")[:-1]:
            metadata, name = record.decode().split("\t", 1)
            mode, kind, oid = metadata.split()
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise ReleaseError(f"Only regular files may appear in a skill snapshot: {name!r}")
            files.append((relative_path(name).relative_to(scope), oid, mode == "100755"))
        if not files:
            raise ReleaseError(f"Skill directory {scope} must contain at least one file.")
        return files

    def create_candidate(self, proposal: str, base: str, scope: PurePosixPath, patch: bytes) -> str:
        self._files(base, scope)
        with TemporaryDirectory(prefix="skill-release-index-") as scratch:
            index = Path(scratch) / "index"
            self.git("read-tree", base, index=index)
            self.git("apply", "--cached", "--whitespace=nowarn", "-", data=patch, index=index)
            tree = self.git("write-tree", index=index).decode().strip()
        diff = self.git("diff", "--name-only", "--no-renames", "-z", base, tree, "--")
        changed = [relative_path(path.decode()) for path in diff.split(b"\0")[:-1]]
        if not changed or any(scope not in path.parents for path in changed):
            raise ReleaseError(f"The patch must change files only inside {scope}/.")
        self._files(tree, scope)
        commit = self.git(
            "commit-tree", tree, "-p", base, data=f"Skill candidate {proposal}\n".encode(),
        ).decode().strip()
        self.git("update-ref", f"refs/skill-release/candidates/{proposal}", commit, "")
        return commit

    def snapshot(self, version: str, scope: PurePosixPath) -> dict:
        return {path: (self.git("cat-file", "blob", oid), executable)
                for path, oid, executable in self._files(version, scope)}

    def export(self, version: str, scope: PurePosixPath, destination: Path) -> None:
        for path, oid, executable in self._files(version, scope):
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.git("cat-file", "blob", oid))
            if executable:
                target.chmod(0o755)

    def change_release(self, base: str, candidate: str) -> None:
        self.git("update-ref", self.ref, candidate, base)
