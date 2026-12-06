"""Domain errors the forge raises, each carrying the HTTP status GitHub returns.

The API layer owns one exception handler that renders any ``ForgeError`` into a
GitHub-shaped ``{"message": ...}`` body at ``error.status``. Nothing catches a
raw GitPython or filesystem exception past the boundary that wraps it.
"""

from __future__ import annotations


class ForgeError(Exception):
    """Base class for every forge failure that maps to an HTTP response."""

    status: int = 500

    def __init__(self, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        #: Response headers the error carries beyond the body (e.g. ``X-Accepted-GitHub-Permissions``).
        self.headers = headers


class RepoNotFound(ForgeError):
    """No bare repo backs the requested ``owner/name`` (GitHub 404)."""

    status = 404


class RepoAlreadyExists(ForgeError):
    """A bare repo already backs the requested ``owner/name`` (``POST /_repos``, 409)."""

    status = 409


class IssueNotFound(ForgeError):
    """No issue with the requested number in the repo (GitHub 404)."""

    status = 404


class PullNotFound(ForgeError):
    """No pull request with the requested number in the repo (GitHub 404)."""

    status = 404


class BranchNotFound(ForgeError):
    """A referenced branch/ref does not exist in the bare repo (GitHub 404/422)."""

    status = 422


class CompareRefNotFound(ForgeError):
    """A compare's base or head does not resolve to a commit (GitHub 404)."""

    status = 404


class NotFastForward(ForgeError):
    """A non-force ref update was not a fast-forward — the current ref sha is
    not an ancestor of the target sha (GitHub 422, ``Update is not a fast
    forward``)."""

    status = 422


class ValidationError(ForgeError):
    """A malformed create request — missing head/base, bad state (GitHub 422)."""

    status = 422


class NotMergeable(ForgeError):
    """The pull request cannot be merged — real conflict or ``merge_conflict``
    lever (GitHub 405, ``Pull Request is not mergeable``)."""

    status = 405


class UpdateConflict(ForgeError):
    """``update-branch`` could not merge the base into the head without a conflict
    (GitHub 422, a message naming the merge conflict)."""

    status = 422


class MergeRejected(ForgeError):
    """The merge was refused by policy — the ``merge_rejected`` lever, standing
    in for branch protection / required checks (GitHub 405)."""

    status = 405


class HeadMismatch(ForgeError):
    """The merge's ``sha`` guard did not match the current head — the head branch
    moved since the caller last read it (GitHub 409, ``Head branch was
    modified``)."""

    status = 409


class GitError(ForgeError):
    """An operation against the backing git repo failed unexpectedly."""

    status = 500


class LabelAlreadyExists(ForgeError):
    """A repo-level label with this name already exists (GitHub 422)."""

    status = 422


class LabelNotFound(ForgeError):
    """No such label is set on the issue (GitHub 404, issue-label ``DELETE``)."""

    status = 404


class BranchMissing(ForgeError):
    """``GET …/branches/{branch}`` named a branch that does not exist (GitHub 404,
    ``Branch not found``)."""

    status = 404


class MergeConflict(ForgeError):
    """A branch merge (``POST /merges``) hit a real conflict (GitHub 409,
    ``Merge conflict``)."""

    status = 409


class ProtectedBranch(ForgeError):
    """A ref update was refused by branch protection — the ``branch_protected``
    lever (GitHub 422, ``Protected branch update failed``)."""

    status = 422


class RuleViolation(ForgeError):
    """A ref create or branch merge was refused by a repository ruleset — the
    ``ruleset`` lever (GitHub 422, ``Repository rule violations found``)."""

    status = 422


class MergeMethodNotAllowed(ForgeError):
    """The repository does not allow this merge method — the
    ``merge_commits_disallowed`` lever (GitHub 405)."""

    status = 405


class NotRebaseable(ForgeError):
    """A rebase merge of a head that carries merge commits (GitHub 405,
    ``This branch can't be rebased``)."""

    status = 405


class RefAlreadyExists(ForgeError):
    """``POST git/refs`` named a ref that already exists (GitHub 422,
    ``Reference already exists``)."""

    status = 422


class RefMissing(ForgeError):
    """``DELETE git/refs`` named a ref that does not exist (GitHub 422,
    ``Reference does not exist``)."""

    status = 422


class BadCredentials(ForgeError):
    """The credential does not authenticate — unregistered, absent, revoked, expired, or a bad
    App JWT (GitHub 401, ``Bad credentials``)."""

    status = 401

    def __init__(self, message: str = "Bad credentials") -> None:
        super().__init__(message, {"WWW-Authenticate": "Bearer"})


class InstallationNotFound(ForgeError):
    """No such installation for the calling App (GitHub 404)."""

    status = 404


class InstallationSuspended(ForgeError):
    """The installation is suspended, so it mints no token (GitHub 403)."""

    status = 403


class PermissionNotGranted(ForgeError):
    """A mint asked for a permission the installation was not granted at that level (GitHub 422)."""

    status = 422


class IntegrationForbidden(ForgeError):
    """An installation token lacks the permission the route needs (GitHub 403,
    ``Resource not accessible by integration``), naming the permission it accepts."""

    status = 403

    def __init__(self, permission: str, level: str) -> None:
        super().__init__(
            "Resource not accessible by integration", {"X-Accepted-GitHub-Permissions": f"{permission}={level}"}
        )


class PersonalTokenForbidden(ForgeError):
    """A fine-grained personal access token reached a route GitHub withholds from it (403,
    ``Resource not accessible by personal access token``)."""

    status = 403

    def __init__(self) -> None:
        super().__init__("Resource not accessible by personal access token")
