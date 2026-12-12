"""Independent mirror of the runner's claim-refusal discriminator."""

from typing import Any, Literal

from pydantic import BaseModel, ValidationError

ClaimRefusal = Literal["terminal", "dependency", "incompatible", "conflict", "paused", "unexpected"]


class _Claim(BaseModel):
    title: str
    detail: str
    instance: str
    status: int


class _Terminal(_Claim):
    chunk_status: str


class _Dependency(_Claim):
    pass


class _Incompatible(_Claim):
    reason: str


class _Conflict(_Claim):
    pass


class _Paused(_Claim):
    pass


_MODELS: dict[str, type[_Claim]] = {
    "terminal": _Terminal,
    "dependency": _Dependency,
    "incompatible": _Incompatible,
    "conflict": _Conflict,
    "paused": _Paused,
}
_TYPES: dict[str, ClaimRefusal] = {
    "urn:blizzard:problem:claim-terminal": "terminal",
    "urn:blizzard:problem:claim-not-ready": "terminal",
    "urn:blizzard:problem:claim-dependency": "dependency",
    "urn:blizzard:problem:claim-incompatible": "incompatible",
    "urn:blizzard:problem:claim-conflict": "conflict",
    "urn:blizzard:problem:claim-paused": "paused",
    "urn:blizzard:problem:claim-runner-retired": "paused",
    "urn:blizzard:problem:claim-runner-unregistered": "paused",
    "urn:blizzard:problem:claim-runner-version-refused": "paused",
}


def classify_claim_refusal(status: int, body: dict[str, Any]) -> ClaimRefusal:
    """Classify a canonical problem on a non-success, non-server-error response."""
    kind = body.get("type")
    refusal = (
        _TYPES.get(kind, "unexpected")
        if isinstance(kind, str) and not 200 <= status < 300 and status < 500
        else "unexpected"
    )
    if refusal != "unexpected":
        try:
            _MODELS[refusal].model_validate(body)
        except ValidationError:
            return "unexpected"
    return refusal
