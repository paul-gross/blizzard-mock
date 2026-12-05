"""Token kinds, GitHub App installations, and per-route permissions (``blizzard-mock:unit-test``)."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from blizzard_mock.forge.domain.clock import FixedClock
from tests.forge_apps_world import (
    APP_ID,
    INSTALLATION,
    OTHER_KEY,
    PUBLIC_PEM,
    app_jwt,
    arm_lever,
    bearer,
    install,
    mint_token,
    tok,
)
from tests.forge_world import REPO, START, forge

URL = f"/repos/{REPO}"


@pytest.fixture
def world(tmp_path: Path) -> Iterator[tuple[TestClient, FixedClock]]:
    clock = FixedClock(START)
    with forge(tmp_path, clock) as client:
        yield client, clock


def test_every_answer_carries_a_request_id_and_off_by_default_nothing_authenticates(
    world: tuple[TestClient, FixedClock],
) -> None:
    client, _ = world
    ok = client.get(URL)
    assert ok.status_code == 200
    assert ok.json()["private"] is False
    assert ok.headers["X-GitHub-Request-Id"]
    assert client.get(URL, headers=tok("anything")).status_code == 200
    ids = {client.get("/healthz").headers["X-GitHub-Request-Id"], client.get("/healthz").headers["X-GitHub-Request-Id"]}
    assert len(ids) == 2
    arm_lever(client, "unreachable")
    assert client.get(URL).headers["X-GitHub-Request-Id"]


def test_strict_tokens_refuse_unregistered_absent_and_revoked(world: tuple[TestClient, FixedClock]) -> None:
    client, _ = world
    arm_lever(client, "strict_tokens")
    assert client.get(URL).status_code == 401
    bad = client.get(URL, headers=tok("nope"))
    assert bad.status_code == 401
    assert bad.json()["message"] == "Bad credentials"
    arm_lever(client, "register_token", token="c1", token_kind="classic", scopes=["repo", "read:org"])
    ok = client.get(URL, headers=tok("c1"))
    assert ok.status_code == 200
    assert ok.headers["X-OAuth-Scopes"] == "repo, read:org"
    arm_lever(client, "revoke_token", token="c1")
    assert client.get(URL, headers=tok("c1")).status_code == 401
    assert client.get("/healthz").status_code == 200


def test_strict_tokens_clear_like_any_state_lever(world: tuple[TestClient, FixedClock]) -> None:
    client, _ = world
    arm_lever(client, "strict_tokens")
    assert client.get(URL).status_code == 401
    client.delete("/_levers/strict_tokens")
    assert client.get(URL).status_code == 200


def test_classic_reaches_every_route_and_fine_grained_is_withheld_checks_on_a_private_repo(
    world: tuple[TestClient, FixedClock],
) -> None:
    client, _ = world
    arm_lever(client, "strict_tokens")
    arm_lever(client, "register_token", token="classic", token_kind="classic", scopes=["repo"])
    arm_lever(client, "register_token", token="fine", token_kind="fine-grained")
    checks = f"{URL}/commits/main/check-runs"
    assert client.get(checks, headers=tok("classic")).status_code == 200
    assert client.get(checks, headers=tok("fine")).status_code == 200
    arm_lever(client, "private_repository", repo=REPO)
    assert client.get(URL, headers=tok("fine")).json()["private"] is True
    assert client.get(checks, headers=tok("classic")).status_code == 200
    denied = client.get(checks, headers=tok("fine"))
    assert denied.status_code == 403
    assert denied.json()["message"] == "Resource not accessible by personal access token"
    assert client.get(f"{URL}/pulls", headers=tok("fine")).status_code == 200


def test_the_app_routes_check_the_jwt(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    path = f"/app/installations/{INSTALLATION}"
    ok = client.get(path, headers=bearer(app_jwt(clock)))
    assert ok.status_code == 200
    assert ok.json() == {
        "id": INSTALLATION,
        "app_id": APP_ID,
        "permissions": {"metadata": "read", "contents": "read"},
        "suspended_at": None,
    }
    bad = {
        "other key": app_jwt(clock, key=OTHER_KEY),
        "expired": app_jwt(clock, iat=-700, exp=-100),
        "too long": app_jwt(clock, exp=601),
        "future iat": app_jwt(clock, iat=120),
        "unknown app": app_jwt(clock, iss=1),
    }
    for name, token in bad.items():
        assert client.get(path, headers=bearer(token)).status_code == 401, name
        assert client.post(f"{path}/access_tokens", json={}, headers=bearer(token)).status_code == 401, name
    assert client.get(path).status_code == 401
    assert client.get("/app/installations/999", headers=bearer(app_jwt(clock))).status_code == 404


def test_a_jwt_is_judged_against_the_injected_clock(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    token = app_jwt(clock)
    clock.tick(600)
    assert client.get(f"/app/installations/{INSTALLATION}", headers=bearer(token)).status_code == 401


def test_another_apps_installation_is_not_found(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "register_app", app_id=9, public_key=PUBLIC_PEM)
    resp = client.get(f"/app/installations/{INSTALLATION}", headers=bearer(app_jwt(clock, iss=9)))
    assert resp.status_code == 404


def test_mint_narrows_to_what_was_asked_and_refuses_what_is_not_granted(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client, {"metadata": "read", "contents": "write"})
    path = f"/app/installations/{INSTALLATION}/access_tokens"
    full = client.post(path, json={}, headers=bearer(app_jwt(clock)))
    assert full.json()["permissions"] == {"metadata": "read", "contents": "write"}
    assert full.json()["token"].startswith("ghs_")
    assert full.json()["expires_at"] == "2026-07-13T01:00:00Z"
    narrowed = client.post(path, json={"permissions": {"contents": "read"}}, headers=bearer(app_jwt(clock)))
    assert narrowed.status_code == 201
    assert narrowed.json()["permissions"] == {"contents": "read"}
    refused = client.post(path, json={"permissions": {"issues": "read"}}, headers=bearer(app_jwt(clock)))
    assert refused.status_code == 422
    assert "issues" in refused.json()["message"]
    assert (
        client.post(path, json={"permissions": {"contents": "admin"}}, headers=bearer(app_jwt(clock))).status_code
        == 422
    )


def test_a_suspended_installation_reads_but_will_not_mint(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "suspend_installation", installation_id=INSTALLATION)
    read = client.get(f"/app/installations/{INSTALLATION}", headers=bearer(app_jwt(clock)))
    assert read.json()["suspended_at"] == "2026-07-13T00:00:00Z"
    mint = client.post(f"/app/installations/{INSTALLATION}/access_tokens", json={}, headers=bearer(app_jwt(clock)))
    assert mint.status_code == 403
    install(client)  # registering again replaces the record, restoring it
    assert mint_token(client, clock)


def test_a_deleted_installation_is_not_found(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "delete_installation", installation_id=INSTALLATION)
    assert client.get(f"/app/installations/{INSTALLATION}", headers=bearer(app_jwt(clock))).status_code == 404


def test_a_minted_token_is_bounded_by_its_permissions(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client, {"metadata": "read", "contents": "write", "issues": "read"})
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock, {"contents": "read"})
    assert client.get(URL, headers=tok(token)).status_code == 200
    assert client.get(f"{URL}/commits/main", headers=tok(token)).status_code == 200
    pulls = client.get(f"{URL}/pulls", headers=tok(token))
    assert pulls.status_code == 403
    assert pulls.headers["X-Accepted-GitHub-Permissions"] == "pull_requests=read"
    assert pulls.json()["message"] == "Resource not accessible by integration"
    write = client.post(f"{URL}/git/refs", json={"ref": "refs/heads/x", "sha": "0" * 40}, headers=tok(token))
    assert write.status_code == 403
    assert write.headers["X-Accepted-GitHub-Permissions"] == "contents=write"
    assert "X-OAuth-Scopes" not in pulls.headers


def test_write_covers_read_and_metadata_is_always_held(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client, {"issues": "write"})
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock)
    assert client.get(f"{URL}/issues", headers=tok(token)).status_code == 200
    assert client.get(URL, headers=tok(token)).status_code == 200


def test_a_minted_token_expires_on_the_clock_and_honours_token_lifetime(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "strict_tokens")
    arm_lever(client, "token_lifetime", seconds=120)
    token = mint_token(client, clock)
    clock.tick(119)
    assert client.get(URL, headers=tok(token)).status_code == 200
    clock.tick(1)
    assert client.get(URL, headers=tok(token)).status_code == 401


def test_default_lifetime_is_an_hour(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock)
    clock.tick(3599)
    assert client.get(URL, headers=tok(token)).status_code == 200
    clock.tick(1)
    assert client.get(URL, headers=tok(token)).status_code == 401


@pytest.mark.parametrize("lever", ["suspend_installation", "delete_installation"])
def test_minted_tokens_die_with_their_installation(world: tuple[TestClient, FixedClock], lever: str) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock)
    arm_lever(client, lever, installation_id=INSTALLATION)
    assert client.get(URL, headers=tok(token)).status_code == 401


def test_a_removed_repository_is_not_found_to_the_installations_tokens(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock)
    arm_lever(client, "remove_repository", installation_id=INSTALLATION, repo=REPO)
    assert client.get(URL, headers=tok(token)).status_code == 404


def test_withdrawing_a_permission_refuses_tokens_already_minted(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client, {"metadata": "read", "contents": "read"})
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock)
    assert client.get(f"{URL}/commits/main", headers=tok(token)).status_code == 200
    arm_lever(client, "set_permissions", installation_id=INSTALLATION, permissions={"metadata": "read"})
    assert client.get(f"{URL}/commits/main", headers=tok(token)).status_code == 403
    assert client.get(URL, headers=tok(token)).status_code == 200


def test_a_revoked_minted_token_answers_401(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "strict_tokens")
    token = mint_token(client, clock)
    arm_lever(client, "revoke_token", token=token)
    assert client.get(URL, headers=tok(token)).status_code == 401


def test_revoking_an_installation_revokes_every_token_minted_for_it_so_far(
    world: tuple[TestClient, FixedClock],
) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "strict_tokens")
    tokens = [mint_token(client, clock), mint_token(client, clock)]
    arm_lever(client, "revoke_token", installation_id=INSTALLATION)
    assert [client.get(URL, headers=tok(t)).status_code for t in tokens] == [401, 401]
    assert client.get(URL, headers=tok(mint_token(client, clock))).status_code == 200


def test_reset_clears_the_registry_and_the_lifetime(world: tuple[TestClient, FixedClock]) -> None:
    client, clock = world
    install(client)
    arm_lever(client, "token_lifetime", seconds=5)
    client.post("/_levers/reset")
    assert client.get(f"/app/installations/{INSTALLATION}", headers=bearer(app_jwt(clock))).status_code == 401
    install(client)
    assert mint_token(client, clock)
    arm_lever(client, "strict_tokens")
    # default lifetime is back
    token = mint_token(client, clock)
    clock.tick(60)
    assert client.get(URL, headers=tok(token)).status_code == 200


def test_the_levers_validate_their_params(world: tuple[TestClient, FixedClock]) -> None:
    client, _ = world
    for kind, body in [
        ("register_token", {"token": "x"}),
        ("register_app", {"app_id": 1}),
        ("register_installation", {"installation_id": 1}),
        ("token_lifetime", {}),
        ("revoke_token", {"token": "ghost"}),
        ("suspend_installation", {"installation_id": 99}),
        ("private_repository", {}),
    ]:
        assert client.post(f"/_levers/{kind}", json=body).status_code == 422, kind


def _api_routes(routes: Iterable[Any]) -> Iterator[APIRoute]:
    """Every ``APIRoute`` under the app, through the routers it includes."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        else:
            included = getattr(route, "original_router", None)
            if included is not None:
                yield from _api_routes(included.routes)


def test_every_repos_route_declares_its_permission(world: tuple[TestClient, FixedClock]) -> None:
    client, _ = world
    app = cast(FastAPI, client.app)
    undeclared: list[str] = []
    seen = 0
    for route in _api_routes(app.routes):
        if not route.path.startswith("/repos/"):
            continue
        seen += 1
        declared = [getattr(d.dependency, "requires", None) for d in route.dependencies]
        if not any(declared):
            undeclared.append(f"{sorted(route.methods or ())} {route.path}")
    assert seen >= 25
    assert undeclared == []
