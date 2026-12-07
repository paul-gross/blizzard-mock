"""Lever routes — the forge's first-class edge-state control surface.

Namespaced under ``/_levers``. State levers arm and persist; action levers
(``externally_merged``, ``comment_midflight``, ``ref_checks``, ``rate_budget``) fire on POST. Exempt from the
request-bending levers so a test can always clear a lever it armed.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from blizzard_mock.forge.api import serialization as ser
from blizzard_mock.forge.api.deps import get_service
from blizzard_mock.forge.domain.errors import ValidationError
from blizzard_mock.forge.domain.levers import ACTION_LEVERS, STATE_LEVERS, LeverKind, LeverParams
from blizzard_mock.forge.domain.service import ForgeService

router = APIRouter(prefix="/_levers", tags=["levers"])

_CATALOG: dict[str, str] = {
    LeverKind.EXTERNALLY_MERGED.value: "action: land the PR's head on base directly (D-065)",
    LeverKind.COMMENT_MIDFLIGHT.value: "action: append a comment to a live thread (D-074)",
    LeverKind.MERGE_CONFLICT.value: "state (per PR): mergeable=false, merge → 405",
    LeverKind.MERGE_REJECTED.value: "state (per PR): merge → 405 rejected by policy",
    LeverKind.RATE_LIMITED.value: "state (global/repo): requests → 403 rate-limit",
    LeverKind.TOKEN_REJECTED.value: "state (global/repo): requests → 401 bad credentials",
    LeverKind.UNREACHABLE.value: "state (global/repo): requests → 503 unreachable",
    LeverKind.STALE_BRANCH.value: "state (per PR): mergeable_state=behind, self-heals via update-branch",
    LeverKind.CHECKS_PENDING.value: "state (per PR): mergeable_state=blocked, required checks/reviews not green yet",
    LeverKind.CHECKS_FAILED.value: "state (per PR): failed check run on the PR head; mergeable_state=blocked",
    LeverKind.BASE_CHECKS_FAILED.value: "state (per repo): one completed/failure check run on the default branch",
    LeverKind.REF_STATUSES.value: "action: replace a revision's status history",
    LeverKind.STATUS_READ_ERROR.value: "action: set or clear a revision's status read error",
    LeverKind.REF_CHECKS.value: "action: arm named check runs (pending/failed/success) against a ref, or none",
    LeverKind.BRANCH_PROTECTED.value: "state (per repo+branch): PATCH git/refs on the branch → 422 protected",
    LeverKind.RULESET.value: "state (per repo+pattern): POST git/refs and POST /merges on a matching branch → 422",
    LeverKind.BRANCH_RULES.value: "state (per repo+branch): rules read on rules/branches and branches; merge → 405",
    LeverKind.REBASE_MERGE_DISALLOWED.value: "state (per repo): rebase disabled",
    LeverKind.SQUASH_MERGE_DISALLOWED.value: "state (per repo): squash disabled",
    LeverKind.MERGE_METHOD_REFUSED.value: "state (per repo and method): merge method refused",
    LeverKind.MERGE_COMMITS_DISALLOWED.value: "state (per repo): merge method `merge` → 405",
    LeverKind.RATE_BUDGET.value: "action: set a token's (or every token's) rate remaining and reset",
    LeverKind.SECONDARY_RATE_LIMITED.value: "state (global/repo): requests → 403 secondary rate limit, remaining kept",
    LeverKind.MERGEABLE_STATE.value: "state (per PR): mergeable_state forced to `state` (unstable/has_hooks/draft)",
    LeverKind.CHECKS_STARTUP_FAILURE.value: "state (per PR): startup_failure check run on the PR head; blocked",
    LeverKind.STRICT_TOKENS.value: "state (global): only registered/minted tokens authenticate; permissions enforced",
    LeverKind.PRIVATE_REPOSITORY.value: "state (per repo): private: true; fine-grained withholdings apply",
    LeverKind.SSO_REQUIRED.value: "state (global/repo): /repos/ requests → 403 SAML enforcement, X-GitHub-SSO",
    LeverKind.LATENCY.value: "state (global/repo): each request waits `seconds` before it is answered",
    LeverKind.REGISTER_TOKEN.value: "action: register a PAT (token, token_kind classic/fine-grained, scopes)",
    LeverKind.REGISTER_APP.value: "action: register an App (app_id, public_key PEM)",
    LeverKind.REGISTER_INSTALLATION.value: "action: register/replace an installation (App, repos, permissions)",
    LeverKind.TOKEN_LIFETIME.value: "action: seconds a minted token lives (default 3600)",
    LeverKind.REVOKE_TOKEN.value: "action: the token, or every installation_id token so far, answers 401 from then on",
    LeverKind.SUSPEND_INSTALLATION.value: "action: mint → 403, minted tokens → 401",
    LeverKind.DELETE_INSTALLATION.value: "action: mint → 404, minted tokens → 401",
    LeverKind.REMOVE_REPOSITORY.value: "action: the installation's tokens → 404 on repo",
    LeverKind.SET_PERMISSIONS.value: "action: replace an installation's granted permissions",
}


def _parse_kind(kind: str) -> LeverKind:
    try:
        return LeverKind(kind)
    except ValueError as exc:
        raise ValidationError(f"unknown lever: {kind}") from exc


@router.get("")
def list_levers(service: Annotated[ForgeService, Depends(get_service)]) -> dict[str, Any]:
    return {
        "catalog": _CATALOG,
        "state_levers": sorted(k.value for k in STATE_LEVERS),
        "action_levers": sorted(k.value for k in ACTION_LEVERS),
        "active": [ser.lever_json(lever) for lever in service.list_levers()],
    }


@router.post("/reset")
def reset_levers(service: Annotated[ForgeService, Depends(get_service)]) -> dict[str, Any]:
    service.clear_all_levers()
    return {"cleared": True}


@router.post("/{kind}")
def arm_lever(
    kind: str,
    params: LeverParams,
    service: Annotated[ForgeService, Depends(get_service)],
) -> dict[str, Any]:
    parsed = _parse_kind(kind)
    lever = service.arm_lever(parsed, params)
    if lever is None:
        return {"fired": parsed.value, "repo": params.repo, "number": params.number}
    return {"armed": ser.lever_json(lever)}


@router.delete("/{kind}")
def clear_lever(
    kind: str,
    service: Annotated[ForgeService, Depends(get_service)],
    repo: str | None = None,
    number: int | None = None,
    branch: str | None = None,
    pattern: str | None = None,
) -> dict[str, Any]:
    parsed = _parse_kind(kind)
    service.clear_lever(parsed, repo, number, branch, pattern)
    return {"cleared": parsed.value, "repo": repo, "number": number}
