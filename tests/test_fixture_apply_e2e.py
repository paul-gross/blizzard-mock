"""File-based shell application against an isolated, provisioned hub and forge."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]
MOCK = Path(__file__).resolve().parents[1]


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    winter = Path(os.environ.get("BLIZZARD_MOCK_WINTER_SOURCE", str(MOCK.parents[1])))
    assert (winter / "tools/winter-cli/pyproject.toml").is_file()
    with (
        tempfile.TemporaryDirectory(prefix="fixture-apply-", dir=os.environ.get("BLIZZARD_TMPDIR")) as directory,
        FixtureApplyEnvironment(
            Path(directory) / "env",
            winter,
            MOCK.parent / "blizzard/.venv/bin/blizzard-hub",
            MOCK / ".venv/bin/blizzard-mock-forge",
        ) as environment,
    ):
        yield environment


def command(
    target: FixtureApplyEnvironment, verb: str, document: Path, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(MOCK / ".venv/bin/blizzard-mock-data"),
            "fixture",
            verb,
            str(document),
            "--env",
            "work",
            "--report",
            "json",
            *options,
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def report(result: subprocess.CompletedProcess[str], code: int = 0) -> dict[str, Any]:
    assert result.returncode == code, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    return json.loads(result.stdout)


def get(target: FixtureApplyEnvironment, path: str, tenant: str | None = None) -> Any:
    response = httpx.get(
        target.env["BZ_HUB_URL"] + path,
        headers={"X-Blizzard-Tenant": tenant} if tenant else {},
        trust_env=False,
    )
    response.raise_for_status()
    return response.json()


def export(target: FixtureApplyEnvironment, tenant: str) -> dict[str, Any]:
    return get(target, "/api/config/export?version=3", tenant)


def shell(target: FixtureApplyEnvironment) -> Path:
    document = target.scratch / "shell.yaml"
    document.write_text((MOCK / "fixtures/env/shell.yaml").read_text().replace("${BZ_BASE_BRANCH}", "main"))
    return document


def test_check_apply_adoption_idempotence_and_locator_difference(target: FixtureApplyEnvironment) -> None:
    document = shell(target)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    runner = Path(target.env["BZ_RUNNER_RUNTIME"])
    before = export(target, tenant)
    assert not ledger.exists()
    assert not runner.exists()

    prospective = report(command(target, "check", document))
    assert export(target, tenant) == before
    assert not ledger.exists()
    assert not runner.exists()

    applied = report(command(target, "apply", document))
    assert prospective["created"] == applied["created"]
    assert applied["unreconciled"] == []
    after = export(target, tenant)
    project = next(p for p in after["projects"] if p["slug"] == "default")
    assert project != next(p for p in before["projects"] if p["slug"] == "default")
    assert ledger.exists()
    ledger_before = ledger.read_bytes()
    again = report(command(target, "apply", document))
    assert not any(again["created"].values())
    assert export(target, tenant) == after
    assert ledger.read_bytes() == ledger_before
    assert not runner.exists()

    document.write_text(document.read_text().replace("locator: blizzard/toy-api", "locator: blizzard/other"))
    for verb in ("check", "apply"):
        difference = report(command(target, verb, document), 3)
        assert any(d["field"] == "locator" and d["key"] == "toy-api" for d in difference["unreconciled"])
        assert export(target, tenant) == after
        assert ledger.read_bytes() == ledger_before

    # Extending a fixture creates the new source; removing it from the file does
    # not retire the record the previous apply created.
    document.write_text((MOCK / "fixtures/env/shell.yaml").read_text().replace("${BZ_BASE_BRANCH}", "main"))
    original = document.read_text()
    document.write_text(
        original.replace(
            "repositories:\n",
            "  - {slug: extra, provider: github, locator: blizzard/extra, forge: mock, credential: mock-forge}\n"
            "repositories:\n",
        )
    )
    extended = report(command(target, "apply", document))
    assert extended["created"] == {"source": 1}
    extended_state = export(target, tenant)
    assert {item["slug"] for item in extended_state["work_sources"]} == {"toy-api", "toy-web", "extra"}
    document.write_text(original)
    report(command(target, "apply", document))
    assert export(target, tenant) == extended_state


def test_prefixes_create_distinct_repositories_in_first_tenant(target: FixtureApplyEnvironment) -> None:
    document = shell(target)
    first = get(target, "/api/me")["tenants"][0]["tenant_id"]
    response = httpx.post(
        target.env["BZ_HUB_URL"] + "/api/admin/tenants",
        json={"name": "second"},
        trust_env=False,
    )
    response.raise_for_status()
    second = response.json()["tenant_id"]
    assert second != first
    second_before = export(target, second)

    for prefix in ("p1-", "p2-"):
        report(command(target, "apply", document, "--prefix", prefix))
        for repo in ("toy-api", "toy-web"):
            found = httpx.get(target.env["BZ_FORGE_URL"] + f"/repos/blizzard/{prefix}{repo}", trust_env=False)
            assert found.status_code == 200, found.text

    state = export(target, first)
    slugs = {record["slug"] for record in state["repositories"]}
    assert {"p1-toy-api", "p1-toy-web", "p2-toy-api", "p2-toy-web"} <= slugs
    assert export(target, second) == second_before


def test_adopts_existing_v2_shell_without_duplicate_slugs(target: FixtureApplyEnvironment) -> None:
    document = shell(target)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    headers = {"X-Blizzard-Tenant": tenant}
    secret = httpx.post(
        target.env["BZ_HUB_URL"] + "/api/secrets",
        headers=headers,
        json={"name": "mock-forge", "value": "legacy-token"},
        trust_env=False,
    )
    assert secret.status_code == 201, secret.text
    legacy = {
        "version": 2,
        "forges": [{"slug": "mock", "kind": "github", "api_base": target.env["BZ_FORGE_URL"]}],
        "work_sources": [
            {
                "slug": name,
                "name": name,
                "provider": "github",
                "locator": f"blizzard/{name}",
                "forge": "mock",
                "secret": "mock-forge",
            }
            for name in ("toy-api", "toy-web")
        ],
        "repositories": [
            {
                "slug": name,
                "name": name,
                "forge": "mock",
                "owner": "blizzard",
                "repo": name,
                "base_branch": "main",
                "secret_name": "mock-forge",
            }
            for name in ("toy-api", "toy-web")
        ],
    }
    response = httpx.post(target.env["BZ_HUB_URL"] + "/api/config/apply", headers=headers, json=legacy, trust_env=False)
    assert response.status_code == 200, response.text
    before = export(target, tenant)
    legacy_credential = next(
        item for item in get(target, "/api/credentials", tenant)["credentials"] if item["slug"] == "mock-forge"
    )
    assert any(item["slug"] == "mock-forge" for item in before["credentials"])
    result = report(command(target, "apply", document), 3)
    assert any(d["kind"] == "credential" and d["field"] == "name" for d in result["unreconciled"])
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    with sqlite3.connect(ledger) as db:
        credential = db.execute(
            "SELECT minted_id, state FROM fixture_keys WHERE kind = 'credential' AND key = 'mock-forge' AND store = 'hub'"
        ).fetchone()
    assert credential == (legacy_credential["credential_id"], "done")
    ledger_before = ledger.read_bytes()
    after = export(target, tenant)
    assert any(item["slug"] == "mock-forge" for item in get(target, "/api/credentials", tenant)["credentials"])
    for section in ("forges", "work_sources", "repositories"):
        old = {item["slug"] for item in before[section]}
        new = [item["slug"] for item in after[section]]
        assert old <= set(new)
        assert len(new) == len(set(new))
    again = report(command(target, "apply", document), 3)
    assert not any(again["created"].values())
    assert again["unreconciled"] == result["unreconciled"]
    assert export(target, tenant) == after
    assert ledger.read_bytes() == ledger_before


@pytest.mark.parametrize("failure_path,after_effect", [("/api/config/apply", False), ("/api/secrets", True)])
def test_retry_after_partial_write_or_lost_secret_ack(
    target: FixtureApplyEnvironment, failure_path: str, after_effect: bool
) -> None:
    document = shell(target)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    second = httpx.post(target.env["BZ_HUB_URL"] + "/api/admin/tenants", json={"name": "second"}, trust_env=False)
    second.raise_for_status()
    before = export(target, tenant)
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    with target.failing_hub(failure_path, after_effect=after_effect) as requests:
        failed = command(target, "apply", document)
        assert failed.returncode == 4, (failed.stdout, failed.stderr)
        assert ("POST", "/api/secrets", tenant) in requests
        assert ("POST", failure_path, tenant) in requests
        secrets = get(target, "/api/secrets", tenant)
        assert sum(item["name"] == "mock-forge" for item in secrets) == 1
        assert export(target, tenant) == {**before, "secrets": ["mock-forge"]}
        if after_effect:
            if ledger.exists():
                with sqlite3.connect(ledger) as db:
                    assert not db.execute(
                        "SELECT 1 FROM fixture_keys WHERE kind = 'secret' AND key = 'mock-forge'"
                    ).fetchall()
        else:
            with sqlite3.connect(ledger) as db:
                assert db.execute(
                    "SELECT state FROM fixture_keys WHERE kind = 'secret' AND key = 'mock-forge'"
                ).fetchone() == ("done",)

        requests.clear()
        report(command(target, "apply", document))
        assert ("POST", "/api/secrets", tenant) not in requests
        assert ("POST", "/api/config/apply", tenant) in requests
        assert sum(item["name"] == "mock-forge" for item in get(target, "/api/secrets", tenant)) == 1
        with sqlite3.connect(ledger) as db:
            assert db.execute(
                "SELECT state FROM fixture_keys WHERE kind = 'secret' AND key = 'mock-forge'"
            ).fetchone() == ("done",)
        state = export(target, tenant)
        requests.clear()
        report(command(target, "apply", document))
        assert not any(method == "POST" for method, _, _ in requests)
        assert export(target, tenant) == state
