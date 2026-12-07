"""File-based shell application against an isolated, provisioned hub and forge."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import (
    FixtureApplyEnvironment,
    persistence_failure_driver,
    provisioned_target,
    write_observation_driver,
)

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]
MOCK = Path(__file__).resolve().parents[1]


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK) as environment:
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


def observed_apply(
    target: FixtureApplyEnvironment, document: Path, writes: Path, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            write_observation_driver(writes),
            "fixture",
            "apply",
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


def people_document(target: FixtureApplyEnvironment, people: str, invitations: str = "[]") -> Path:
    document = target.scratch / "people.yaml"
    document.write_text(f"fixture: 1\nname: people\nkind: shell\npeople:\n{people}\ninvitations: {invitations}\n")
    return document


def person(key: str, username: str, email: str, role: str = "contributor") -> str:
    return f"  - {{key: {key}, username: {username}, display_name: {username}, email: {email}, role: {role}}}"


def hub_rows(target: FixtureApplyEnvironment) -> dict[str, list[tuple[Any, ...]]]:
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in ("users", "membership_facts", "invitations", "invitation_facts")
        }


def test_people_invitations_live_idempotence_and_isolation(target: FixtureApplyEnvironment) -> None:
    document = people_document(
        target,
        person("alice", "alice", "alice@example.com"),
        "[{key: invite-bob, email: bob@example.com, role: guest, at: '2025-01-01T00:00:00Z', expires: '2030-01-01T00:00:00Z'}]",
    )
    first = get(target, "/api/me")["tenants"][0]["tenant_id"]
    response = httpx.post(target.env["BZ_HUB_URL"] + "/api/admin/tenants", json={"name": "second"}, trust_env=False)
    response.raise_for_status()
    second = response.json()["tenant_id"]
    before = hub_rows(target)
    second_before = get(target, "/api/invitations", second)
    second_members_before = get(target, "/api/members", second)
    report(command(target, "check", document))
    assert hub_rows(target) == before
    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    report(observed_apply(target, document, writes))
    recorded = writes.read_text().lower()
    assert all(table in recorded for table in ("users", "membership_facts", "invitations", "fixture_keys"))
    invitations = get(target, "/api/invitations", first)["invitations"]
    assert [(item["email"], item["role"]) for item in invitations] == [("bob@example.com", "guest")]
    assert get(target, "/api/invitations", second) == second_before
    assert get(target, "/api/members", second) == second_members_before
    after = hub_rows(target)
    user_id = next(row[0] for row in after["users"] if row[1] == "alice")
    member = next(item for item in get(target, "/api/members", first) if item["username"] == "alice")
    assert (member["user_id"], member["role"]) == (user_id, "contributor")
    invitation = invitations[0]
    assert invitation["created_by"] == "operator"
    assert datetime.fromisoformat(invitation["created_at"]) == datetime.fromisoformat("2025-01-01T00:00:00+00:00")
    assert datetime.fromisoformat(invitation["expires_at"]) == datetime.fromisoformat("2030-01-01T00:00:00+00:00")
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    with sqlite3.connect(database) as db:
        stored = db.execute(
            "SELECT invitation_id, tenant_id, email, role, created_by, created_at, expires_at "
            "FROM invitations WHERE invitation_id = ?",
            (invitation["invitation_id"],),
        ).fetchone()
    assert stored is not None
    assert stored[:5] == (invitation["invitation_id"], first, "bob@example.com", "guest", "operator")
    for stored_time, field in zip(stored[5:], ("created_at", "expires_at"), strict=True):
        assert datetime.fromisoformat(stored_time).replace(tzinfo=None) == datetime.fromisoformat(
            invitation[field]
        ).replace(tzinfo=None)
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    ledger_before = ledger.read_bytes()
    writes.write_text("")
    with target.failing_hub("/never") as requests:
        report(observed_apply(target, document, writes))
        assert not any(method != "GET" for method, _, _ in requests)
    assert writes.read_text() == ""
    assert hub_rows(target) == after
    assert ledger.read_bytes() == ledger_before
    assert not Path(target.env["BZ_RUNNER_RUNTIME"]).exists()


def test_people_adoption_missing_membership_and_role_difference(target: FixtureApplyEnvironment) -> None:
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO users (id, username, display_name, email, created_at) VALUES (?, ?, ?, ?, ?)",
            ("usr_existing", "alice", "alice", "alice@example.com", "2025-01-01 00:00:00"),
        )
    document = people_document(target, person("alice", "alice", "alice@example.com"))
    report(command(target, "apply", document))
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT id FROM users WHERE username = 'alice'").fetchall() == [("usr_existing",)]
        assert db.execute(
            "SELECT role FROM membership_facts WHERE tenant_id = ? AND user_id = ?", (tenant, "usr_existing")
        ).fetchall() == [("contributor",)]
    before = hub_rows(target)
    document = people_document(target, person("alice", "alice", "alice@example.com", "admin"))
    for verb in ("check", "apply"):
        result = report(command(target, verb, document), 3)
        assert any(item["kind"] == "person" and item["field"] == "role" for item in result["unreconciled"])
        assert hub_rows(target) == before


def test_people_email_collision_refused_before_effects(target: FixtureApplyEnvironment) -> None:
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO users (id, username, display_name, email, created_at) VALUES (?, ?, ?, ?, ?)",
            ("usr_existing", "other", "other", "collision-alice@example.com", "2025-01-01 00:00:00"),
        )
    document = shell(target)
    with document.open("a") as out:
        out.write("\npeople:\n" + person("alice", "alice", "alice@example.com") + "\n")
    before = hub_rows(target)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    config_before = export(target, tenant)
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    with target.failing_hub("/never") as requests:
        for verb in ("check", "apply"):
            result = command(target, verb, document, "--prefix", "collision-")
            assert result.returncode == 2, (result.stdout, result.stderr)
            assert "alice" in result.stderr and "other" in result.stderr
        assert not any(method != "GET" for method, _, _ in requests)
    assert hub_rows(target) == before
    assert export(target, tenant) == config_before
    for repo in ("toy-api", "toy-web"):
        response = httpx.get(target.env["BZ_FORGE_URL"] + f"/repos/blizzard/collision-{repo}", trust_env=False)
        assert response.status_code == 404
    assert not ledger.exists()


@pytest.mark.parametrize("boundary", ["after_pending", "after_store_commit"])
def test_people_retry_reserved_ids_after_failure(target: FixtureApplyEnvironment, boundary: str) -> None:
    document = people_document(
        target,
        person("alice", "alice", "alice@example.com"),
        "[{key: invite-bob, email: bob@example.com, role: guest, at: '2025-01-01T00:00:00Z', expires: '2030-01-01T00:00:00Z'}]",
    )
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    before = hub_rows(target)
    failed = subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            persistence_failure_driver(boundary),
            "fixture",
            "apply",
            str(document),
            "--env",
            "work",
            "--report",
            "json",
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert failed.returncode == 4, (failed.stdout, failed.stderr)
    with sqlite3.connect(ledger) as db:
        reserved = db.execute(
            "SELECT kind, key, minted_id, state FROM fixture_keys WHERE kind IN ('person', 'invitation') ORDER BY kind"
        ).fetchall()
    assert {row[0] for row in reserved} == {"person", "invitation"}
    assert all(row[2] and row[3] == "pending" for row in reserved)
    after_failure = hub_rows(target)
    assert (after_failure == before) == (boundary == "after_pending")
    ledger_before = ledger.read_bytes()
    report(command(target, "check", document))
    assert hub_rows(target) == after_failure
    assert ledger.read_bytes() == ledger_before
    report(command(target, "apply", document))
    with sqlite3.connect(ledger) as db:
        done = db.execute(
            "SELECT kind, key, minted_id, state FROM fixture_keys WHERE kind IN ('person', 'invitation') ORDER BY kind"
        ).fetchall()
    assert done == [(kind, key, minted_id, "done") for kind, key, minted_id, _ in reserved]
    after = hub_rows(target)
    identities = {kind: minted_id for kind, _, minted_id, _ in reserved}
    assert sum(row[0] == identities["person"] for row in after["users"]) == 1
    assert sum(row[0] == identities["invitation"] for row in after["invitations"]) == 1
    ledger_before = ledger.read_bytes()
    report(command(target, "apply", document))
    assert hub_rows(target) == after
    assert ledger.read_bytes() == ledger_before
    assert not Path(target.env["BZ_RUNNER_RUNTIME"]).exists()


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


def tenants_named(target: FixtureApplyEnvironment, name: str) -> list[str]:
    return [t["tenant_id"] for t in get(target, "/api/admin/tenants") if t["name"] == name and t["state"] == "open"]


def ledger_rows(target: FixtureApplyEnvironment) -> list[tuple[object, ...]]:
    with sqlite3.connect(Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db") as db:
        return sorted(db.execute("SELECT * FROM fixture_keys").fetchall())


def test_named_tenant_is_created_applied_ingested_and_found_again(target: FixtureApplyEnvironment) -> None:
    document = shell(target)
    first = get(target, "/api/me")["tenants"][0]["tenant_id"]
    first_before = export(target, first)
    tenants_before = get(target, "/api/admin/tenants")
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"

    prospective = report(command(target, "check", document, "--tenant", "fresh"))
    assert prospective["created"]["tenant"] == 1
    assert get(target, "/api/admin/tenants") == tenants_before
    assert not ledger.exists()

    applied = report(command(target, "apply", document, "--tenant", "fresh"))
    assert (applied["created"], applied["unchanged"]) == (prospective["created"], prospective["unchanged"])
    [fresh] = tenants_named(target, "fresh")
    state = export(target, fresh)
    assert [f["slug"] for f in state["forges"]] == ["mock"]
    assert [c["slug"] for c in state["credentials"]] == ["mock-forge"]
    assert {s["slug"] for s in state["work_sources"]} == {"toy-api", "toy-web"}
    assert {r["slug"] for r in state["repositories"]} == {"toy-api", "toy-web"}
    project = next(p for p in state["projects"] if p["slug"] == "default")
    assert set(project["sources"]) == {"toy-api", "toy-web"}
    assert project["landing_order"][0] == "toy-api"
    assert export(target, first) == first_before

    issue = httpx.post(
        target.env["BZ_FORGE_URL"] + "/repos/blizzard/toy-api/issues",
        json={"title": "fresh work", "body": "ingested into the named tenant"},
        trust_env=False,
    )
    assert issue.status_code == 201, issue.text
    chunk = httpx.post(
        target.env["BZ_HUB_URL"] + "/api/chunks",
        headers={"X-Blizzard-Tenant": fresh},
        json={"tokens": [f"toy-api#{issue.json()['number']}"]},
        trust_env=False,
    )
    assert chunk.status_code == 201, chunk.text
    assert chunk.json()["project_slug"] == "default"
    assert chunk.json()["project_id"] == next(
        p["project_id"] for p in get(target, "/api/projects", fresh)["projects"] if p["slug"] == "default"
    )

    rows = ledger_rows(target)
    after = export(target, fresh)
    again = report(command(target, "apply", document, "--tenant", "fresh"))
    assert not any(again["created"].values())
    assert again["unchanged"]["tenant"] == 1
    assert tenants_named(target, "fresh") == [fresh]
    assert ledger_rows(target) == rows
    assert export(target, fresh) == after


def test_two_tenants_apply_side_by_side_and_each_rerun_is_unchanged(target: FixtureApplyEnvironment) -> None:
    document = shell(target)
    first = get(target, "/api/me")["tenants"][0]["tenant_id"]
    report(command(target, "apply", document, "--tenant", "fresh"))
    [fresh] = tenants_named(target, "fresh")

    report(command(target, "apply", document))
    assert {row[0] for row in ledger_rows(target) if row[1] == "project"} == {first, fresh}
    exports = {tenant: export(target, tenant) for tenant in (first, fresh)}
    rows = ledger_rows(target)
    for options in ((), ("--tenant", "fresh")):
        rerun = report(command(target, "apply", document, *options))
        assert not any(rerun["created"].values()), options
        assert ledger_rows(target) == rows
        assert {tenant: export(target, tenant) for tenant in (first, fresh)} == exports
    assert tenants_named(target, "fresh") == [fresh]


EXPECTED = [("first", "alice"), ("second", "alice")]


def codebase_document(target: FixtureApplyEnvironment, name: str = "toy", second: str = "two") -> Path:
    document = target.scratch / f"codebase-{name}.yaml"
    document.write_text(
        f"fixture: 1\nkind: codebase\nname: {name}\n"
        f"repo: {{owner: blizzard, name: {name}, default_branch: main}}\n"
        "history:\n"
        "  - {message: first, author: alice, at: -2d, files: {a.txt: one}}\n"
        f"  - {{message: second, author: alice, at: -1d, files: {{a.txt: {second}}}}}\n"
    )
    return document


def forge_commits(target: FixtureApplyEnvironment, name: str) -> list[tuple[str, str]]:
    """The repository's (message, author) pairs, oldest first, read through the forge's commit route."""
    commits: list[tuple[str, str]] = []
    ref = "main"
    while True:
        response = httpx.get(target.env["BZ_FORGE_URL"] + f"/repos/blizzard/{name}/commits/{ref}", trust_env=False)
        response.raise_for_status()
        body = response.json()
        commits.append((body["commit"]["message"], body["commit"]["author"]["name"]))
        if not body["parents"]:
            return commits[::-1]
        ref = body["parents"][0]["sha"]


def test_codebase_apply_is_idempotent_and_reports_a_changed_history(target: FixtureApplyEnvironment) -> None:
    document = codebase_document(target)
    checked = report(command(target, "check", document))
    assert checked["created"] == {"codebase": 1}
    assert httpx.get(target.env["BZ_FORGE_URL"] + "/repos/blizzard/toy", trust_env=False).status_code == 404
    report(command(target, "apply", document))
    assert forge_commits(target, "toy") == EXPECTED
    assert report(command(target, "apply", document))["unchanged"] == {"codebase": 1}
    changed = codebase_document(target, second="three")
    result = report(command(target, "apply", changed), 3)
    assert [(item["kind"], item["field"]) for item in result["unreconciled"]] == [("codebase", "history")]
    assert forge_commits(target, "toy") == EXPECTED
    checked = report(command(target, "check", changed), 3)
    assert [item["field"] for item in checked["unreconciled"]] == ["history"]


def test_prefixed_codebase_copies_each_hold_the_history(target: FixtureApplyEnvironment) -> None:
    document = codebase_document(target)
    report(command(target, "apply", document, "--prefix", "a-"))
    report(command(target, "apply", document, "--prefix", "b-"))
    assert forge_commits(target, "a-toy") == EXPECTED
    assert forge_commits(target, "b-toy") == EXPECTED


def test_prefixed_shell_and_codebase_together_make_no_extra_commit(target: FixtureApplyEnvironment) -> None:
    codebase = codebase_document(target, "toy-api")
    directory = target.scratch / "together"
    directory.mkdir()
    (directory / "shell.yaml").write_text(shell(target).read_text())
    (directory / "codebase.yaml").write_text(codebase.read_text())
    report(command(target, "apply", directory, "--prefix", "p-"))
    assert forge_commits(target, "p-toy-api") == EXPECTED
    report(command(target, "apply", directory, "--prefix", "p-"))
    assert forge_commits(target, "p-toy-api") == EXPECTED


RUNNERS = """\
fixture: 1
kind: runners
name: fleet
hosts:
  - key: rack-a
    name: rack-a
    presence: online
    workspaces: [{workspace_id: rack-a-ws, env_capacity: 4}]
    subscriptions: [{slug: team-max, name: Team Max, provider: anthropic}]
    usage_samples:
      - {subscription: team-max, at: -10m, windows: [{window: 5h, utilization_pct: 42.0, resets_at: +3h}]}
runners:
  - key: box-1
    name: box-1
    host: rack-a
    presence: online
    capabilities: [{harness_id: claude_code, version: 2.4.1, default: true}]
    subscription: team-max
    bindings: [{project: default, workspace: rack-a-ws}]
    agents: 2
  - key: box-2
    name: box-2
    host: rack-a
    presence: offline
    last_seen: -8h
    subscription: team-max
    bindings: [{project: default, workspace: rack-a-ws}]
    agents: 1
  - {key: spare, name: spare, presence: never-connected}
  - key: gpu
    name: gpu
    presence: online
    fleet_paused: {at: -2h, by: dana}
    subscriptions: []
  - key: night
    name: night
    presence: online
    local_paused: {at: -30m, reason: Spend ceiling reached}
    subscriptions: [{slug: solo, name: Solo, provider: anthropic}]
    projects: [default]
    usage_misses: [{subscription: solo, at: -20m, reason: credential_lapsed}]
  - key: old
    name: old
    presence: offline
    last_seen: -30d
    retired: {at: -21d, by: dana}
"""


def runners_document(target: FixtureApplyEnvironment, text: str = RUNNERS) -> Path:
    directory = target.scratch / "world"
    directory.mkdir(exist_ok=True)
    (directory / "people.yaml").write_text(
        "fixture: 1\nname: people\nkind: shell\npeople:\n" + person("dana", "dana", "dana@example.com") + "\n"
    )
    (directory / "runners.yaml").write_text(text)
    return directory


def runner_rows(target: FixtureApplyEnvironment) -> dict[str, list[tuple[Any, ...]]]:
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    tables = (
        "hosts",
        "runner_registrations",
        "runner_pause_facts",
        "runner_local_pause_facts",
        "runner_lifecycle_facts",
        "runner_external_usage",
        "runner_external_usage_misses",
        "host_external_usage",
        "host_external_usage_misses",
    )
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in tables}


def ledger_bytes(target: FixtureApplyEnvironment) -> bytes | None:
    ledger = Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db"
    return ledger.read_bytes() if ledger.exists() else None


def listed_runners(target: FixtureApplyEnvironment) -> dict[str, dict[str, Any]]:
    return {item["runner_name"]: item for item in get(target, "/api/runners?include_retired=true")["runners"]}


def test_runners_read_back_through_the_runner_and_host_lists(target: FixtureApplyEnvironment) -> None:
    applied = report(command(target, "apply", runners_document(target)))
    assert applied["created"] == {"person": 1, "host": 1, "runner": 6}
    assert applied["unreconciled"] == []
    runners = listed_runners(target)
    assert {name: item["connection"] for name, item in runners.items()} == {
        "box-1": "online",
        "box-2": "offline",
        "spare": "never_connected",
        "gpu": "online",
        "night": "online",
        "old": "offline",
    }
    assert {name for name, item in runners.items() if item["online"]} == {"box-1", "gpu", "night"}
    assert {name for name, item in runners.items() if item["hub_paused"]} == {"gpu"}
    assert runners["night"]["locally_paused"] is True
    assert runners["night"]["locally_paused_reason"] == "Spend ceiling reached"
    assert (runners["old"]["retired"], runners["old"]["retired_by"]) == (True, "dana")
    assert runners["gpu"]["declared_subscriptions"] == []
    assert runners["spare"]["declared_subscriptions"] is None
    assert [item["slug"] for item in runners["night"]["declared_subscriptions"]] == ["solo"]
    assert runners["spare"]["registered_at"] is None and runners["spare"]["last_seen_at"] is None
    assert runners["box-1"]["registered_at"] == runners["box-1"]["last_seen_at"]
    assert runners["box-1"]["subscription"] == "team-max"
    assert runners["box-1"]["agents"] == 2
    assert [item["slug"] for item in runners["night"]["projects"]] == ["default"]
    hosts = get(target, "/api/hosts")["hosts"]
    assert [(host["host_name"], host["connection"], host["enrolled"]) for host in hosts] == [("rack-a", "online", True)]
    assert sorted(hosts[0]["runner_ids"]) == sorted(runners[name]["runner_id"] for name in ("box-1", "box-2"))
    assert all(runners[name]["host_id"] == hosts[0]["host_id"] for name in ("box-1", "box-2"))

    before, ledger = runner_rows(target), ledger_bytes(target)
    again = report(command(target, "apply", runners_document(target)))
    assert again["created"] == {}
    assert again["unchanged"] == {"person": 1, "host": 1, "runner": 6}
    assert again["unreconciled"] == []
    assert runner_rows(target) == before
    assert ledger_bytes(target) == ledger


def test_runners_held_presence_or_brake_difference_is_unreconciled(target: FixtureApplyEnvironment) -> None:
    report(command(target, "apply", runners_document(target)))
    before, ledger = runner_rows(target), ledger_bytes(target)
    listed = listed_runners(target)
    for changed, field in (
        (
            RUNNERS.replace(
                "{key: spare, name: spare, presence: never-connected}", "{key: spare, name: spare, presence: online}"
            ),
            "presence",
        ),
        (RUNNERS.replace("    agents: 2\n", "    agents: 2\n    fleet_paused: {at: -1h}\n"), "fleet_paused"),
    ):
        for verb in ("check", "apply"):
            result = report(command(target, verb, runners_document(target, changed)), 3)
            assert [(d["kind"], d["field"]) for d in result["unreconciled"]] == [("runner", field)]
        assert runner_rows(target) == before
        assert ledger_bytes(target) == ledger
        assert listed_runners(target) == listed


def raise_offline_cutoff(target: FixtureApplyEnvironment, seconds: int) -> None:
    url = target.env["BZ_HUB_URL"] + "/api/admin/settings"
    revision = httpx.get(url, trust_env=False).json()["revision"]
    response = httpx.patch(
        url,
        json={"set": {"runner_offline_after_seconds": seconds}},
        headers={"If-Match": str(revision)},
        trust_env=False,
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "original,refused",
    [
        ("", "    last_seen: -8h"),
        ("    subscription: team-max\n    bindings", "    subscription: other-sub\n    bindings"),
        ("    projects: [default]\n", "    projects: [default]\n    bindings: [{project: default, workspace: ws-x}]\n"),
    ],
    ids=["offline-younger-than-cutoff", "subscription-outside-host-roster", "hostless-bindings"],
)
def test_runners_step_three_refusals_write_nothing(
    target: FixtureApplyEnvironment, original: str, refused: str
) -> None:
    if original:
        text = RUNNERS.replace(original, refused, 1)
        needle = next(line for line in refused.splitlines() if line not in original.splitlines())
    else:
        # Eight hours is younger than a ten-hour cutoff: the setting is read, not a constant.
        raise_offline_cutoff(target, 36000)
        text, needle = RUNNERS, refused
    document = runners_document(target, text)
    expected = (document / "runners.yaml").read_text().splitlines().index(needle) + 1
    before, ledger = runner_rows(target), ledger_bytes(target)
    with target.failing_hub("/never") as requests:
        for verb in ("check", "apply"):
            result = command(target, verb, document)
            assert result.returncode == 2, (result.stdout, result.stderr)
            assert f"runners.yaml:{expected}:" in result.stderr, result.stderr
        assert not any(method != "GET" for method, _, _ in requests)
    assert runner_rows(target) == before
    assert ledger_bytes(target) == ledger


def test_runners_resolve_a_same_apply_project_and_an_earlier_applys_person(target: FixtureApplyEnvironment) -> None:
    report(command(target, "apply", people_document(target, person("dana", "dana", "dana@example.com"))))
    directory = target.scratch / "later"
    directory.mkdir()
    (directory / "projects.yaml").write_text(
        "fixture: 1\nname: projects\nkind: shell\nprojects: [{slug: billing, name: Billing}]\n"
    )
    text = RUNNERS.replace("    projects: [default]\n", "    projects: [default, billing]\n").replace(
        "    bindings: [{project: default, workspace: rack-a-ws}]\n    agents: 2",
        "    bindings: [{project: billing, workspace: rack-a-ws}]\n    agents: 2",
    )
    (directory / "runners.yaml").write_text(text)
    applied = report(command(target, "apply", directory))
    assert applied["created"] == {"project": 1, "host": 1, "runner": 6}
    runners = listed_runners(target)
    assert [item["slug"] for item in runners["night"]["projects"]] == ["default", "billing"]
    assert [item["slug"] for item in runners["box-1"]["projects"]] == ["billing"]
    assert (runners["old"]["retired_by"], runners["gpu"]["hub_paused"]) == ("dana", True)
    before = runner_rows(target)
    again = report(command(target, "apply", directory))
    assert (again["created"], again["unreconciled"]) == ({}, [])
    assert runner_rows(target) == before
