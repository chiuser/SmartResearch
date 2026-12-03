"""Test adapter. Run two unrelated tasks using the files handed to each arm."""

import hashlib
import json
from pathlib import Path
import sys


def execute(skill, directory, sample):
    entry = (directory / "SKILL.md").read_bytes()
    _, mode = entry.decode().strip().split("=")
    value = sample["value"]
    if skill == "arithmetic":
        output = int(mode) * value
    else:
        output = getattr(str, mode)(value.strip())
    return output, hashlib.sha256(entry).hexdigest()


def main(feed_path, action):
    request = json.load(sys.stdin)
    if action == "discover":
        samples = json.loads(Path(feed_path).read_text()).get(request["skill"], [])
        return next((sample for sample in samples if sample["id"] not in request["used_ids"]), None)

    case = request["case"]["input"]
    if marker := case.get("fail_once"):
        flag = Path(marker)
        if not flag.exists():
            flag.touch()
            sys.exit("Simulated interrupted evaluation.")
    result = {}
    answers = {}
    for arm in ("baseline", "candidate"):
        target = request[arm]
        answers[arm], file_hash = execute(request["skill"], Path(target["path"]), case)
        result[arm] = {
            "revision": "wrong" if case.get("bad_revision") and arm == "candidate" else target["revision"],
            "evidence": f"SKILL.md sha256 {file_hash}",
        }
    status = "pass" if answers["candidate"] == case["expected"] else "fail"
    result["checks"] = [{"id": "expected-output", "status": status, "evidence": json.dumps(answers)}]
    return result


if __name__ == "__main__":
    print(json.dumps(main(*sys.argv[1:])))
