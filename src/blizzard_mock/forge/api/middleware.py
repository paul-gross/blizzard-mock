"""Request middleware for coordination, control-plane exemptions, levers and rate limits.

Control routes (including ``/_seed``, ``/_levers``, ``/_journal``, ``/_clock`` and
``/_repos``), health and API docs bypass lever, authentication, journal and rate handling.
``RateHeaderMiddleware`` handles the public repo and GraphQL rate windows and conditional reads;
``LeverMiddleware`` handles request-bending levers and the journal. ``RequestIdMiddleware``
stamps every response, including control routes and lever refusals.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterable
from typing import cast

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import ASGIApp

from blizzard_mock.forge.domain.app_service import AppService
from blizzard_mock.forge.domain.errors import BadCredentials
from blizzard_mock.forge.domain.journal import IRequestJournal
from blizzard_mock.forge.domain.levers import ILeverStore, LeverKind
from blizzard_mock.forge.domain.rate import ANONYMOUS_BUCKET, IRateLedger, RateWindow

_EXEMPT_PREFIXES = (
    "/_seed",
    "/_clock",
    "/_journal",
    "/_levers",
    "/_repos",
    "/healthz",
    "/docs",
    "/openapi.json",
    "/redoc",
)

_GRAPHQL_BUCKET_PREFIX = "graphql:"

REQUEST_ID_HEADER = "X-GitHub-Request-Id"


class ForgeCoordinationMiddleware(BaseHTTPMiddleware):
    """Exclude seed transactions from other stateful request handlers."""

    def __init__(self, app: ASGIApp, levers: ILeverStore, serialize_mutations: bool = False) -> None:
        super().__init__(app)
        self._levers = levers
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        self._mutation_lock = asyncio.Lock()
        self._serialize_mutations = serialize_mutations

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if path.startswith(("/healthz", "/docs", "/openapi.json", "/redoc", "/_journal", "/_clock")):
            return await call_next(request)
        seed = path == "/_seed" or path.startswith("/_seed/")
        if not seed and not any(path.startswith(prefix) for prefix in _EXEMPT_PREFIXES):
            async with self._condition:
                await self._condition.wait_for(lambda: not self._writer and self._waiting_writers == 0)
                latency = self._levers.find(LeverKind.LATENCY, _repo_from_path(path), None)
                seconds = latency.seconds if latency is not None else None
            if seconds:
                await asyncio.sleep(seconds)
        async with self._condition:
            if seed:
                self._waiting_writers += 1
                try:
                    await self._condition.wait_for(lambda: not self._writer and self._readers == 0)
                    self._writer = True
                finally:
                    self._waiting_writers -= 1
                    self._condition.notify_all()
            else:
                await self._condition.wait_for(lambda: not self._writer and self._waiting_writers == 0)
                self._readers += 1
        try:
            if self._serialize_mutations and not seed and request.method not in ("GET", "HEAD", "OPTIONS"):
                async with self._mutation_lock:
                    return await call_next(request)
            return await call_next(request)
        finally:
            async with self._condition:
                if seed:
                    self._writer = False
                else:
                    self._readers -= 1
                self._condition.notify_all()


_SSO_MESSAGE = (
    "Resource protected by organization SAML enforcement. You must grant your Personal Access token access to this"
    " organization."
)

_SECONDARY_LIMIT_MESSAGE = "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."


def _repo_from_path(path: str) -> str | None:
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "repos":
        return f"{parts[1]}/{parts[2]}"
    return None


def _bucket(request: Request) -> str:
    """The credential in ``Authorization`` (``token X`` or ``Bearer X``); one anonymous
    bucket when there is none."""
    _, _, credential = request.headers.get("authorization", "").partition(" ")
    return credential.strip() or ANONYMOUS_BUCKET


def _rate_headers(window: RateWindow, remaining: int | None = None, resource: str = "core") -> dict[str, str]:
    return {
        "X-RateLimit-Limit": str(window.limit),
        "X-RateLimit-Remaining": str(window.remaining if remaining is None else remaining),
        "X-RateLimit-Reset": str(window.reset),
        "X-RateLimit-Resource": resource,
    }


def _error(status: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"message": message, "documentation_url": "https://docs.github.com/rest"},
        headers=headers,
    )


async def _read_body(response: Response) -> bytes:
    """The fully drained body of a response returned by ``call_next``, which is always a streaming response."""
    stream = cast(AsyncIterable[bytes], cast(StreamingResponse, response).body_iterator)
    return b"".join([chunk async for chunk in stream])


class LeverMiddleware(BaseHTTPMiddleware):
    """Applies the request-scoped levers held in ``app.state.levers``."""

    def __init__(
        self, app: ASGIApp, levers: ILeverStore, rate: IRateLedger, apps: AppService, journal: IRequestJournal
    ) -> None:
        super().__init__(app)
        self._levers = levers
        self._rate = rate
        self._apps = apps
        self._journal = journal

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if any(path.startswith(prefix) for prefix in _EXEMPT_PREFIXES):
            response = await call_next(request)
        else:
            slot = self._journal.arrive(request.method, path)
            response = await self._apply_levers(request, call_next)
            slot.answer(response.status_code)
        response.headers[REQUEST_ID_HEADER] = uuid.uuid4().hex.upper()
        return response

    async def _apply_levers(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        repo = _repo_from_path(path)

        if self._levers.find(LeverKind.UNREACHABLE, repo, None) is not None:
            return _error(503, "the forge is unreachable")

        if self._levers.find(LeverKind.TOKEN_REJECTED, repo, None) is not None:
            return _error(401, "Bad credentials", headers={"WWW-Authenticate": "Bearer"})

        if repo is not None and self._levers.find(LeverKind.SSO_REQUIRED, repo, None) is not None:
            owner = repo.partition("/")[0]
            url = f"{request.app.state.base_url}/orgs/{owner}/sso?authorization_request=mock"
            return _error(403, _SSO_MESSAGE, headers={"X-GitHub-SSO": f"required; url={url}"})

        scopes: str | None = None
        if path == "/graphql" or path.startswith("/repos/"):
            try:
                token = self._apps.authenticate(request.headers.get("authorization"))
            except BadCredentials as exc:
                return _error(exc.status, exc.message, headers=exc.headers)
            if token is not None and token.kind == "classic":
                scopes = ", ".join(token.scopes)

        window = self._rate.peek(_bucket(request))

        rate = self._levers.find(LeverKind.RATE_LIMITED, repo, None)
        if rate is not None:
            self._levers.consume(rate)
            headers = {**_rate_headers(window, remaining=0), "Retry-After": "60"}
            return _error(403, "API rate limit exceeded", headers=headers)

        secondary = self._levers.find(LeverKind.SECONDARY_RATE_LIMITED, repo, None)
        if secondary is not None:
            self._levers.consume(secondary)
            headers = {**_rate_headers(window), "Retry-After": "60"}
            return _error(403, secondary.message or _SECONDARY_LIMIT_MESSAGE, headers=headers)

        response = await call_next(request)
        if scopes is not None:
            response.headers["X-OAuth-Scopes"] = scopes
        return response


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Stamps ``X-GitHub-Request-Id`` on every answer. Added last, so it is outermost and reaches
    lever refusals, ``304``s, and the exempt routes too."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers["X-GitHub-Request-Id"] = uuid.uuid4().hex.upper()
        return response


class RateHeaderMiddleware(BaseHTTPMiddleware):
    """Conditional reads and the rate headers, over the ``/repos/`` surface only."""

    def __init__(self, app: ASGIApp, rate: IRateLedger) -> None:
        super().__init__(app)
        self._rate = rate

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path == "/graphql":
            return await self._graphql(request, call_next)
        if not request.url.path.startswith("/repos/"):
            return await call_next(request)

        response = await call_next(request)
        body = await _read_body(response)
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        bucket = _bucket(request)

        if request.method == "GET" and response.status_code == 200:
            etag = f'"{hashlib.sha256(body).hexdigest()}"'
            headers["ETag"] = etag
            if _matches(request.headers.get("if-none-match"), etag):
                # Uncounted: the window is read, not spent.
                return Response(status_code=304, headers={"ETag": etag, **_rate_headers(self._rate.peek(bucket))})

        headers.update(_rate_headers(self._rate.count(bucket)))
        return Response(content=body, status_code=response.status_code, headers=headers)

    async def _graphql(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """``/graphql`` draws from its own ``graphql`` window per credential. An exhausted window answers
        ``200`` with a ``RATE_LIMITED`` error, as GitHub's GraphQL does, and spends nothing."""
        bucket = f"{_GRAPHQL_BUCKET_PREFIX}{_bucket(request)}"
        window = self._rate.peek(bucket)
        if window.remaining <= 0:
            refusal = {
                "data": None,
                "errors": [{"type": "RATE_LIMITED", "message": "API rate limit already exceeded for user ID."}],
            }
            return JSONResponse(content=refusal, headers=_rate_headers(window, resource="graphql"))
        response = await call_next(request)
        body = await _read_body(response)
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        headers.update(_rate_headers(self._rate.count(bucket), resource="graphql"))
        return Response(content=body, status_code=response.status_code, headers=headers)


def _matches(if_none_match: str | None, etag: str) -> bool:
    if if_none_match is None:
        return False
    candidates = [c.strip().removeprefix("W/") for c in if_none_match.split(",")]
    return "*" in candidates or etag in candidates
