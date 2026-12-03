"""Install the concept-blind connector into an explicitly selected Hermes Profile."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import stat
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bridge import Bridge, write_file

JOB = "SmartResearch Skill release"
HISTORICAL = (
    ("2026-12-01", ("BK0816.DC", "BK0578.DC", "BK0890.DC", "BK1787.DC"), (
        ("BK0578.DC", ("920505.BJ", "920061.BJ", "301141.SZ")),
        ("BK0890.DC", ("688260.SH", "002585.SZ", "600549.SH")),
        ("BK1787.DC", ("300618.SZ", "301219.SZ", "000657.SZ")),
    )),
    ("2026-12-02", ("BK0995.DC", "BK0885.DC", "BK1013.DC", "BK1130.DC", "BK1781.DC"), (
        ("BK0995.DC", ("300366.SZ", "300541.SZ", "688636.SH")),
        ("BK1130.DC", ("920564.BJ", "300287.SZ", "300053.SZ")),
        ("BK1781.DC", ("920092.BJ", "920564.BJ", "300366.SZ")),
    )),
)


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True).stdout


def historical_cases(facts):
    snapshots = json.loads(facts.read_bytes())["sessions"]
    columns = ("code", "name", "pct_change", "traded", "up", "down", "limit_up",
               "amount_change", "volume_share", "previous_volume_share", "top_stocks")
    cases = []
    for day, codes, rankings in HISTORICAL:
        session = snapshots[day]
        for board, stocks in rankings:
            actual = [s["code"] for s in session["boards"][board]["top_stocks"]][:3]
            if list(stocks) != actual:
                raise RuntimeError(f"Stored evaluation codes disagree with the replay snapshot for {board}: {actual}")
        cases.append({
            "id": f"replay-{day}",
            "input": {
                "facts": {
                    "report_date": day, "previous_date": session["previous_date"],
                    "candidate_boards": [
                        {key: session["boards"][code][key] for key in columns} for code in codes
                    ],
                },
                "expected": [{"code": code, "stocks": list(stocks)} for code, stocks in rankings],
            },
        })
    return cases


def seed_repository(directory, installed):
    with TemporaryDirectory(prefix="skill-release-seed-") as tmp:
        source = Path(tmp)
        run("git", "init", "-q", "-b", "skills", cwd=source)
        target = source / "skills/concept-review/SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(installed.read_bytes())
        run("git", "add", "--", "skills/concept-review/SKILL.md", cwd=source)
        run("git", "-c", "user.name=SmartResearch", "-c", "user.email=skill-release@local",
            "commit", "-qm", "Snapshot installed concept-review Skill", cwd=source)
        run("git", "clone", "--bare", "-q", str(source), str(directory / "skills.git"))


def setup(profile, source, repo, schedule_job):
    config_path = profile / "config.yaml"
    installed = profile / "skills/concept-review/SKILL.md"
    live = profile / "runtime/active_sessions.json"
    if live.exists() and json.loads(live.read_text()).get("entries"):
        raise RuntimeError("Finish the current Hermes turn before enabling this connector.")
    if not installed.is_file() or installed.is_symlink():
        raise RuntimeError("Expected an installed concept-review Skill.")
    os.environ["HERMES_HOME"] = str(profile)
    sys.path.insert(0, str(source))
    from ruamel.yaml import YAML
    from io import StringIO
    from cron.jobs import create_job, list_jobs

    yaml = YAML()
    old = config_path.read_bytes()
    config_mode = stat.S_IMODE(config_path.stat().st_mode)
    parsed = yaml.load(old.decode())
    if parsed["model"]["provider"] != "deepseek":
        raise RuntimeError("This pilot uses the existing DeepSeek profile model.")
    cases = historical_cases(repo / "market-agents/data/facts.json")
    root = profile / "skill-release"
    if not root.exists():
        root.mkdir(mode=0o700)
        try:
            seed_repository(root, installed)
            for folder in ("imported", "future-cases", "evaluation-evidence"):
                (root / folder).mkdir()
            write_file(root / "config.before.yaml", old)
            write_file(root / "allowed-signers", b"# Add the operator's public signing key: operator ssh-ed25519 ...\n")
            control = {
                "skill": "concept-review", "profile": str(profile), "hermes_source": str(source),
                "python": sys.executable, "model": parsed["model"]["default"],
                "arm_timeout_seconds": 300,
            }
            plan = {
                "name": f"{profile.name}-skill-release", "repository": "skills.git",
                "database": "state.sqlite", "allowed_signers": "allowed-signers",
                "release_ref": "refs/heads/skills",
                "skills": {"concept-review": {
                    "path": "skills/concept-review",
                    "adapter": [sys.executable, "-B", str(repo/"market-agents/evals/hermes_concept_evaluator.py"), str(root)],
                    "timeout_seconds": 2 * control["arm_timeout_seconds"], "historical": cases, "future_minimum": 1,
                    "future_window_seconds": 604800,
                }},
            }
            write_file(root / "control.json", json.dumps(control, indent=2).encode() + b"\n")
            write_file(root / "workflow.json", json.dumps(plan, indent=2).encode() + b"\n")
        except Exception:
            import shutil
            shutil.rmtree(root)
            raise
    bridge = Bridge(root)
    if not bridge.show_status()["installed_matches_release"]:
        raise RuntimeError("Profile Skill differs from the connector's existing Git baseline.")

    if schedule_job:
        scripts = profile / "scripts"
        scripts.mkdir(exist_ok=True)
        script = scripts / "smartresearch-skill-release.sh"
        import shlex
        script_code = "#!/bin/sh\nexec " + shlex.join([
            sys.executable, "-IB", str(repo/"connectors/hermes/bridge.py"), "--control", str(root), "tick",
        ]) + "\n"
        if script.exists() and script.read_text() != script_code:
            raise RuntimeError("Cron launcher already exists with different contents.")
        if not script.exists():
            write_file(script, script_code.encode(), 0o700)
        scheduled = [job for job in list_jobs(include_disabled=True) if job["name"] == JOB]
        if len(scheduled) > 1 or any(j.get("script") != script.name or not j.get("no_agent") for j in scheduled):
            raise RuntimeError("An existing Cron entry conflicts with this connector.")
    parsed.setdefault("skills", {})["write_approval"] = True
    output = StringIO()
    yaml.dump(parsed, output)
    if config_path.read_bytes() != old:
        raise RuntimeError("The Profile configuration changed during installation.")
    write_file(config_path, output.getvalue().encode(), config_mode)
    try:
        if schedule_job and not scheduled:
            scheduled = [create_job(
                name=JOB, prompt=None, schedule="every 1m",
                script=script.name, no_agent=True, workdir=str(repo), deliver="local",
            )]
    except Exception:
        write_file(config_path, old, config_mode)
        raise
    status = bridge.show_status()
    status["native_write_approval"] = True
    if schedule_job:
        status["cron"] = [{"id": j["id"], "enabled": j.get("enabled"), "script": j["script"]} for j in scheduled]
    return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--hermes-source", type=Path, required=True)
    parser.add_argument("--without-cron", action="store_true")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    print(json.dumps(setup(args.profile.resolve(), args.hermes_source.resolve(), repo, not args.without_cron),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
