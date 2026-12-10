"""Independent mirror of the runner's claim-refusal discriminator."""

from typing import Any, Literal

from pydantic import BaseModel, ValidationError

ClaimRefusal = Literal["terminal", "dependency", "incompatible", "conflict", "paused", "unexpected"]


class _Claim(BaseModel):
    title: str
    detail: str
    instance: str
    status: int | None = None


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
_TYPES: dict[tuple[int, str], ClaimRefusal] = {
    (409, "urn:blizzard:problem:claim-terminal"): "terminal",
    (409, "urn:blizzard:problem:claim-not-ready"): "terminal",
    (409, "urn:blizzard:problem:claim-dependency"): "dependency",
    (409, "urn:blizzard:problem:claim-incompatible"): "incompatible",
    (409, "urn:blizzard:problem:claim-conflict"): "conflict",
    (403, "urn:blizzard:problem:claim-paused"): "paused",
    (403, "urn:blizzard:problem:claim-runner-retired"): "paused",
    (403, "urn:blizzard:problem:claim-runner-unregistered"): "paused",
    (403, "urn:blizzard:problem:claim-runner-version-refused"): "paused",
}


def classify_claim_refusal(status: int, body: dict[str, Any]) -> ClaimRefusal:
    """Classify only a recognized status/type pair and canonical problem body."""
    kind = body.get("type")
    refusal = _TYPES.get((status, kind), "unexpected") if isinstance(kind, str) else "unexpected"
    if refusal != "unexpected":
        try:
            _MODELS[refusal].model_validate(body)
        except ValidationError:
            return "unexpected"
    return refusal
