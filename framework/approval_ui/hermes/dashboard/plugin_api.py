"""Profile-scoped review routes for Hermes Desktop."""
import hashlib
import json
from pathlib import Path
import sys

from fastapi import APIRouter, Depends
from hermes_cli.web_server import _require_token
from hermes_constants import get_hermes_home

settings = json.loads((Path(__file__).resolve().parents[1] / "installation.json").read_bytes())
sys.path.insert(0, settings["framework"])

from approval_ui.service import ApprovalService, MacSigner
from skill_release.git_store import ReleaseError

router = APIRouter(dependencies=[Depends(_require_token)])


def open_service():
    profile = get_hermes_home().resolve()
    scope = hashlib.sha256(str(profile).encode()).hexdigest()
    root = profile / "skill-release"
    config = root / "workflow.json"
    if not config.is_file():
        raise ReleaseError("当前 Profile 尚未接入 Skill 补丁发布框架。")
    return ApprovalService(config, MacSigner(Path(settings["signer"]), root / "approval-macos.key")), scope


def check_scope(current, requested):
    if current != requested:
        raise ReleaseError("Profile 已切换，请重新打开这份提案。")


@router.get("/queue")
def pending():
    try:
        service, scope = open_service()
        return {**service.list(), "scope": scope}
    except ReleaseError as error:
        return {"error": str(error)}


@router.get("/proposal/{proposal}")
def detail(proposal: str, scope: str):
    try:
        service, current = open_service()
        check_scope(current, scope)
        return service.detail(proposal)
    except ReleaseError as error:
        return {"error": str(error)}


@router.post("/enroll")
def enroll(body: dict):
    try:
        service, scope = open_service()
        check_scope(scope, body.get("scope"))
        return service.enroll()
    except ReleaseError as error:
        return {"error": str(error)}


@router.post("/decide")
def decide(body: dict):
    try:
        service, scope = open_service()
        check_scope(scope, body.get("scope"))
        return service.decide(body["proposal"], body["stage"], body["decision"], body["reviewed"])
    except ReleaseError as error:
        return {"error": str(error)}
