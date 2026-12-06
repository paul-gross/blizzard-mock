"""Branch rules — the rules a branch carries, and the merge refusals they raise.

One spec stands in for either a repository ruleset or classic branch protection
(``source``): a ruleset's rules are read from ``GET …/rules/branches/{branch}``, classic
protection's required checks from ``GET …/branches/{branch}``. Either way a merge into
the branch is refused in GitHub's wording.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field

from blizzard_mock.forge.domain.models import MergeMethod

RULE_VIOLATIONS = "Repository rule violations found"
LINEAR_HISTORY = "This branch must not contain merge commits."
SIGNATURES = "Commits must have verified signatures."


class BranchRuleSpec(BaseModel):
    """The rules one branch carries. Every rule is off unless named."""

    #: ``ruleset`` serves the rules on ``GET …/rules/branches/{branch}``; ``classic`` serves the
    #: required checks on ``GET …/branches/{branch}`` and nothing on the rules read.
    source: Literal["ruleset", "classic"] = "ruleset"
    linear_history: bool = False
    required_signatures: bool = False
    required_approving_review_count: int = Field(default=0, ge=0)
    required_checks: list[str] = Field(default_factory=list)


def review_required(count: int) -> str:
    return (
        f"At least {count} approving review{'s are' if count > 1 else ' is'} required by reviewers with write access."
    )


def required_check(name: str, state: str) -> str:
    return f'Required status check "{name}" is {state}.'


def violations(spec: BranchRuleSpec, method: MergeMethod, checks: Mapping[str, str]) -> list[str]:
    """Each rule a merge by ``method`` breaks, in GitHub's words. ``checks`` maps a check or
    status name on the head to ``success``, ``pending``, or ``failure``. The mock's commits
    are never signed and its pulls never reviewed, so those rules always refuse. Linear
    history refuses the ``merge`` method only: a rebase or squash lands no merge commit."""
    found: list[str] = []
    if spec.linear_history and method is MergeMethod.MERGE:
        found.append(LINEAR_HISTORY)
    if spec.required_signatures:
        found.append(SIGNATURES)
    if spec.required_approving_review_count:
        found.append(review_required(spec.required_approving_review_count))
    for name in spec.required_checks:
        state = checks.get(name)
        if state is None:
            found.append(required_check(name, "expected"))
        elif state == "pending":
            found.append(required_check(name, "in progress"))
        elif state != "success":
            found.append(required_check(name, "failing"))
    return found


def refusal(spec: BranchRuleSpec, violated: list[str]) -> str:
    """The 405 message, one paragraph per violated rule: a ruleset's under GitHub's
    ``Repository rule violations found`` header, classic protection's bare."""
    return "\n\n".join([RULE_VIOLATIONS, *violated] if spec.source == "ruleset" else violated)
