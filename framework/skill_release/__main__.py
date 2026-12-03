import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .git_store import ReleaseError
from .workflow import Workflow


def parser():
    top = argparse.ArgumentParser(description="Approve, validate and publish versioned Skill patches.")
    top.add_argument("--config", required=True, type=Path, help="Trusted workflow configuration (JSON)")
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List proposals and their current status")
    propose = commands.add_parser("propose", help="Create a candidate from a unified diff")
    propose.add_argument("skill")
    propose.add_argument("--base", required=True)
    propose.add_argument("--patch", type=Path, required=True)
    propose.add_argument("--reason", required=True)
    propose.add_argument("--evidence", action="append", required=True)
    for name, description in (
        ("request", "Print the exact payload to be signed"),
        ("decide", "Record a decision signed by an authorized reviewer"),
    ):
        decision = commands.add_parser(name, help=description)
        decision.add_argument("proposal")
        decision.add_argument("stage", choices=("candidate", "release"))
        decision.add_argument("decision", choices=("approve", "reject"))
        decision.add_argument("--reviewer", required=True)
        if name == "decide":
            decision.add_argument("--signature", type=Path, required=True)
    for name, description in (
        ("show", "Show the proposal, decisions and evaluation evidence"),
        ("publish", "Submit an approved release to the configured Git ref"),
    ):
        sub = commands.add_parser(name, help=description)
        sub.add_argument("proposal")
    tick = commands.add_parser("tick", help="Advance one evaluation or approved release")
    tick.add_argument("--proposal")
    return top


def main():
    args = parser().parse_args()
    try:
        workflow = Workflow(args.config)
        match args.command:
            case "list":
                result = workflow.list_proposals()
            case "propose":
                result = workflow.propose(args.skill, args.base, args.patch.read_bytes(), args.reason, args.evidence)
            case "request":
                sys.stdout.buffer.write(
                    workflow.decision_request(args.proposal, args.stage, args.decision, args.reviewer),
                )
                return 0
            case "decide":
                result = workflow.decide(
                    args.proposal, args.stage, args.decision, args.reviewer, args.signature.read_bytes(),
                )
            case "show":
                result = workflow.show(args.proposal)
            case "tick":
                result = workflow.tick(args.proposal)
            case "publish":
                result = workflow.publish(args.proposal)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ReleaseError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
