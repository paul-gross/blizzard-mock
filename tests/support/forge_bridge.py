"""An HTTP transport onto an in-process mock forge, for applies that run without a socket."""

import httpx2 as httpx
from fastapi.testclient import TestClient


class ForgeBridge(httpx.BaseTransport):
    """Carries each request to an in-process forge app; after ``fail_after`` writes, every write fails."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.fail_after: int | None = None
        self.writes = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/_seed/batch" and b'"check":false' in request.content.replace(b" ", b""):
            if self.fail_after is not None and self.writes >= self.fail_after:
                raise httpx.ConnectError("injected forge failure", request=request)
            self.writes += 1
        response = self.client.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
            headers={"content-type": request.headers.get("content-type", "application/json")},
        )
        return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))
