"""Translate staged Hermes Markdown writes into a single reviewable Git diff."""

from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
from urllib.parse import unquote, urlsplit

from skill_release.git_store import ReleaseError, relative_path

MAIN = PurePosixPath("SKILL.md")
NATIVE_ID = re.compile(r"[0-9a-f]{8}")
MARKDOWN_LINK = re.compile(r"\[[^\]\n]*\]\(([^)\n]+)\)")
REFERENCE_MENTION = re.compile(r"\x60(references/[^\x60\n]+\.md(?:#[^\x60\n]*)?)\x60")


@dataclass(frozen=True)
class NativeWrite:
    path: Path
    raw: bytes
    record: dict

    @classmethod
    def read(cls, path):
        if not NATIVE_ID.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
            raise ReleaseError("原生提案记录不存在。")
        raw = path.read_bytes()
        try:
            record = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise ReleaseError("原生提案不是有效的 JSON。") from error
        if (not isinstance(record, dict) or record.get("id") != path.stem
                or record.get("subsystem") != "skills" or not isinstance(record.get("payload"), dict)):
            raise ReleaseError("原生提案的编号、类型或内容无效。")
        return cls(path, raw, record)

    @property
    def fingerprint(self):
        return sha256(self.raw).hexdigest()

    @property
    def evidence(self):
        return f"hermes-pending:{self.path.stem}:{self.fingerprint}"

    def operations(self):
        payload = self.record["payload"]
        operations = payload.get("operations") if payload.get("action") == "batch" else [payload]
        if not isinstance(operations, list) or not operations or any(not isinstance(op, dict) for op in operations):
            raise ReleaseError("原生提案没有有效的操作列表。")
        return operations


def markdown_path(value):
    if not isinstance(value, str) or any(ord(char) < 32 for char in value):
        raise ReleaseError("修改路径必须是有效的 Markdown 文件路径。")
    path = relative_path(value)
    if path != MAIN and (len(path.parts) < 2 or path.parts[0] != "references" or path.suffix != ".md"):
        raise ReleaseError("当前只接收 SKILL.md 和 references 下的 Markdown 文件。")
    return path


def review_snapshot(native, baseline, skill):
    proposed = dict(baseline)
    for index, operation in enumerate(native.operations(), 1):
        try:
            if operation.get("name") != skill:
                raise ReleaseError(f"目标 Skill 必须是当前登记的 {skill}。")
            action = operation.get("action")
            path = markdown_path(operation.get("file_path", "SKILL.md") or "SKILL.md")
            if action == "write_file":
                value = operation.get("file_content")
                if path == MAIN or path in proposed:
                    raise ReleaseError("write_file 只用于新增参考文件。修改已有文件请用精确 patch。")
                if not isinstance(value, str) or not value.strip():
                    raise ReleaseError("参考文件内容为空。")
                if any(parent in proposed for parent in path.parents) or any(path in child.parents for child in proposed):
                    raise ReleaseError(f"参考文件路径和现有文件或目录冲突：{path}。")
                proposed[path] = (value.encode(), False)
            elif action == "patch":
                old, new = operation.get("old_string"), operation.get("new_string")
                if (operation.get("replace_all") or operation.get("content") is not None
                        or not isinstance(old, str) or not old or not isinstance(new, str)):
                    raise ReleaseError("patch 需要唯一旧文本和替换内容。")
                if path not in proposed:
                    raise ReleaseError(f"待修改文件不存在：{path}。")
                data, executable = proposed[path]
                doc = data.decode()
                if doc.count(old) != 1:
                    raise ReleaseError(f"旧文本在候选基线中没有唯一匹配：{path}。请按正式版重提。")
                proposed[path] = (doc.replace(old, new, 1).encode(), executable)
            else:
                raise ReleaseError(f"当前连接暂不支持操作 {action!r}。")
        except ReleaseError as error:
            raise ReleaseError(f"操作 {index}：{error}") from error
    return proposed


def check_reference_links(snapshot, changed):
    for path in changed:
        source = snapshot[path][0].decode()
        references = [(match.strip().strip("<>"), False) for match in MARKDOWN_LINK.findall(source)]
        references.extend((match, True) for match in REFERENCE_MENTION.findall(source))
        for href, explicit in references:
            try:
                url = urlsplit(href)
            except ValueError:
                continue
            local = unquote(url.path)
            if url.scheme or url.netloc or not local:
                continue
            target = PurePosixPath(posixpath.normpath(str(path.parent / local)))
            if explicit and target.parts[0] != "references":
                target = PurePosixPath(local)
            if target.parts and target.parts[0] == "references" and target not in snapshot:
                raise ReleaseError(f"{path} 引用了不存在的文件 {target}。请在同一提案中提供。")


def markdown_diff(scope, before, after, changed):
    lines = []
    for path in sorted(changed):
        old = before[path][0].decode() if path in before else ""
        new = after[path][0].decode()
        for line in unified_diff(StringIO(old).readlines(), StringIO(new).readlines(),
                                 fromfile=f"a/{scope / path}\t" if path in before else "/dev/null",
                                 tofile=f"b/{scope / path}\t"):
            lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(lines).encode()
