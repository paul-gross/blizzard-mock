"""Shared GitHub App test helpers."""

from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from blizzard_mock.forge.domain.clock import FixedClock
from tests.forge_world import REPO

APP_ID = 4242
INSTALLATION = 77


def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY = _key()
OTHER_KEY = _key()
PUBLIC_PEM = (
    KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
)


def app_jwt(
    clock: FixedClock, *, key: rsa.RSAPrivateKey = KEY, iat: int = -60, exp: int = 540, iss: int = APP_ID
) -> str:
    now = int(clock.now().timestamp())
    return jwt.encode({"iss": str(iss), "iat": now + iat, "exp": now + exp}, key, algorithm="RS256")


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def tok(token: str) -> dict[str, str]:
    return {"Authorization": f"token {token}"}


def arm_lever(client: TestClient, kind: str, **body: Any) -> None:
    assert client.post(f"/_levers/{kind}", json=body).status_code == 200


def install(
    client: TestClient,
    permissions: dict[str, str] | None = None,
    repositories: list[str] | None = None,
) -> None:
    arm_lever(client, "register_app", app_id=APP_ID, public_key=PUBLIC_PEM)
    arm_lever(
        client,
        "register_installation",
        installation_id=INSTALLATION,
        app_id=APP_ID,
        repositories=[REPO] if repositories is None else repositories,
        permissions=permissions if permissions is not None else {"metadata": "read", "contents": "read"},
    )


def mint_token(client: TestClient, clock: FixedClock, permissions: dict[str, str] | None = None) -> str:
    body = {} if permissions is None else {"permissions": permissions}
    resp = client.post(f"/app/installations/{INSTALLATION}/access_tokens", json=body, headers=bearer(app_jwt(clock)))
    assert resp.status_code == 201, resp.text
    return str(resp.json()["token"])
