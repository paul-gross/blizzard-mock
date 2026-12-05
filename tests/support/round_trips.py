"""Round-trip observers for fixture persistence proofs."""

from types import TracebackType
from typing import Self

import httpx2 as httpx
from sqlalchemy import Engine, event


class SQLObserver:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.statements: list[str] = []

    def _record(
        self, conn: object, cursor: object, statement: str, parameters: object, context: object, many: bool
    ) -> None:
        self.statements.append(statement)

    def __enter__(self) -> Self:
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        event.remove(self.engine, "before_cursor_execute", self._record)


class HTTPObserver(httpx.BaseTransport):
    def __init__(self, transport: httpx.BaseTransport) -> None:
        self.transport = transport
        self.requests: list[tuple[str, str]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        return self.transport.handle_request(request)

    def close(self) -> None:
        self.transport.close()
