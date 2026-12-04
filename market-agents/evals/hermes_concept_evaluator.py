"""Hermes evaluator for frozen leading-concept cases and admitted future cases."""
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
from datetime import datetime
from tempfile import NamedTemporaryFile, TemporaryDirectory

BOOTSTRAP = (
    "import runpy,sys;"
    "sys.path.insert(0,sys.argv.pop(1));"
    "import hermes_bootstrap;"
    "runpy.run_module('hermes_cli.main',run_name='__main__',alter_sys=True)"
)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("The case timestamp must include a time zone.")
    return result


def discover(control_dir, request):
    for path in sorted((control_dir / "future-cases").glob("*.json")):
        if path.is_symlink():
            continue
        case = json.loads(path.read_bytes())
        if (
            case["id"] not in request["used_ids"]
            and timestamp(request["not_before"]) < timestamp(case["available_at"]) <= timestamp(request["now"])
        ):
            return case
    return None


def isolated_env(settings):
    from dotenv import dotenv_values
    operator_profile = Path(settings["profile"])
    values = dotenv_values(operator_profile / ".env", interpolate=False)
    # The CLI sees the same provider, with unrelated channels and secrets excluded.
    credential = values.get("DEEPSEEK_API_KEY")
    if not credential:
        raise RuntimeError("The Hermes Profile has no DeepSeek credential.")
    env = {k: v for k, v in os.environ.items()
           if k in {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ"}}
    env["DEEPSEEK_API_KEY"] = credential
    return env


def run_arm(settings, path, facts, revision):
    skill = path.read_bytes()
    prompt = (
        "请基于下面冻结的事实，执行随附的领涨概念复盘规则。本题只比较输入中的候选板块，"
        "数据已给齐，请直接回答。遇到缺证据或歧义时可在 notes 说明。"
        "在 BEGIN_EVAL_JSON 和 END_EVAL_JSON 之间输出一个 JSON 对象，"
        "包含 boards 数组，数组按名次排列，每一项有 code（板块代码）和 stocks"
        "（按名次排列的最多三只股票代码字符串）两个字段。\n\n"
        "<skill>\n" + skill.decode() + "\n</skill>\n\n<facts>\n"
        + json.dumps(facts, ensure_ascii=False) + "\n</facts>\n"
    )
    hashes = {file.relative_to(path.parent).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
              for file in path.parent.rglob("*") if file.is_file()}
    snapshot_hash = hashlib.sha256(json_bytes(hashes)).hexdigest() if len(hashes) > 1 else hashes["SKILL.md"]
    with TemporaryDirectory(prefix="smartresearch-eval-") as directory:
        if len(hashes) > 1:
            name = settings["skill"]
            shutil.copytree(path.parent, Path(directory) / "skills" / name)
            prompt += f"\n需要正文引用的参考文档时，用 skill_view 加载 {name} 对应的文件。"
        env = isolated_env(settings)
        env["HERMES_HOME"] = directory
        env["HERMES_INSTALL_STATE_DIR"] = str(Path(directory) / "install-state")
        (Path(directory) / "config.yaml").write_text(json.dumps({
            "model": {"default": settings["model"], "provider": "deepseek"},
            "mcp_servers": {},
            "skills": {"project_discovery": False, "write_approval": True, "inline_shell": False},
            "auxiliary": {"background_review": {"enabled": False}},
            "agent": {"run_budget_seconds": settings["arm_timeout_seconds"]},
        }))
        completed = subprocess.run(
            [settings["python"], "-IB", "-c", BOOTSTRAP, settings["hermes_source"],
             "chat", "-Q", "--query-file", "-", "--oneshot", "--toolsets", "skills",
             "--provider", "deepseek", "--model", settings["model"]],
            cwd=directory, env=env, input=prompt.encode(), capture_output=True,
            timeout=settings["arm_timeout_seconds"],
        )
    if completed.returncode:
        raise RuntimeError(f"Hermes evaluation exited with code {completed.returncode}.")
    reply = completed.stdout.decode(errors="replace")
    try:
        payload = reply.split("BEGIN_EVAL_JSON", 1)[1].split("END_EVAL_JSON", 1)[0]
        output = json.loads(payload.strip().removeprefix("```json").removesuffix("```").strip())
        boards = output["boards"]
    except (IndexError, KeyError, TypeError, ValueError):
        boards = None
    return {"revision": revision, "sha256": snapshot_hash, "boards": boards}


def evaluate(control_dir, settings, request, runner=run_arm):
    case = request["case"]["input"]
    facts = case["facts"]
    expected = case["expected"]
    answers = {}
    output = {}
    for arm in ("baseline", "candidate"):
        snapshot = request[arm]
        answers[arm] = runner(settings, Path(snapshot["path"]) / "SKILL.md", facts, snapshot["revision"])
    evidence = json_bytes({"case": request["case"], "facts": facts, "answers": answers})
    evidence_name = hashlib.sha256(evidence).hexdigest() + ".json"
    path = control_dir / "evaluation-evidence" / evidence_name
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(evidence)
            temporary.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    for arm, answer in answers.items():
        output[arm] = {
            "revision": answer["revision"],
            "evidence": f"{evidence_name}:{arm}:{answer['sha256']}",
        }
    rankings = [answer["boards"] for answer in answers.values()]
    if all(isinstance(ranking, list) and all(
        isinstance(item, dict) and isinstance(item.get("code"), str)
        and isinstance(item.get("stocks"), list) for item in ranking
    ) for ranking in rankings):
        comparable = [{"code": item["code"], "stocks": item["stocks"]} for item in answers["candidate"]["boards"]]
        verdict = "pass" if comparable == expected else "fail"
    else:
        verdict = "inconclusive"
    output["checks"] = [{"id": "boards-and-stocks", "status": verdict, "evidence": path.name}]
    return output


if __name__ == "__main__":
    base, action = Path(sys.argv[1]), sys.argv[2]
    try:
        settings = json.loads((base / "control.json").read_bytes())
        request = json.load(sys.stdin)
        if request["skill"] != settings["skill"]:
            raise ValueError("The evaluation request must target the registered Skill.")
        if action == "discover":
            result = discover(base, request)
        elif action == "evaluate":
            result = evaluate(base, settings, request)
        else:
            raise ValueError("Unknown evaluator action.")
        print(json.dumps(result, ensure_ascii=False))
    except (RuntimeError, OSError, KeyError, ValueError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
