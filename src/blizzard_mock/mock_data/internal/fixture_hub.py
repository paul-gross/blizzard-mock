"""Read the selected tenant's fixture planning state through the hub's public API."""

from collections.abc import Collection
from dataclasses import dataclass

import httpx2 as httpx
from pydantic import BaseModel, TypeAdapter, ValidationError


class HubRefusal(ValueError):
    """The hub cannot supply an authorized planning snapshot."""


class _Tenant(BaseModel):
    tenant_id: str
    permissions: list[str]


class _Identity(BaseModel):
    hub_admin: bool
    tenants: list[_Tenant]


class _GraphSyncEntry(BaseModel):
    name: str
    status: str


class _TenantGraphSync(BaseModel):
    tenant_id: str
    name: str
    ok: bool
    entries: list[_GraphSyncEntry]


class _GraphSync(BaseModel):
    ok: bool
    tenants: list[_TenantGraphSync]


@dataclass(frozen=True)
class GraphSync:
    """A packaged-graph reconciliation's verdict: ``failed`` names each ``tenant / graph`` that failed."""

    ok: bool
    failed: tuple[str, ...]


class _Secret(BaseModel):
    name: str
    retired: bool


@dataclass(frozen=True)
class HubSnapshot:
    tenant_id: str
    config: dict[str, object]
    credentials: list[dict[str, object]]
    secrets: dict[str, bool]


_ID_LISTS = {
    "forge": ("/api/forges", "forges", "forge_id"),
    "credential": ("/api/credentials", "credentials", "credential_id"),
    "source": ("/api/work-sources", "sources", "work_source_id"),
    "repository": ("/api/repositories", "repositories", "repository_id"),
    "project": ("/api/projects", "projects", "project_id"),
    "urgency": ("/api/urgencies", "urgencies", "urgency_id"),
}


def read_hub_ids(
    base_url: str, tenant_id: str, kinds: Collection[str], *, transport: httpx.BaseTransport | None = None
) -> dict[tuple[str, str], str]:
    """Read stored configuration identities by slug, scoped to the already selected tenant."""
    identities: dict[tuple[str, str], str] = {}
    with httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False, transport=transport) as client:
        for kind, (path, collection, id_field) in _ID_LISTS.items():
            if kind not in kinds:
                continue
            data = _get(client, path, headers={"X-Blizzard-Tenant": tenant_id})
            try:
                body = TypeAdapter(dict[str, object]).validate_python(data, strict=True)
                rows = TypeAdapter(list[dict[str, object]]).validate_python(body.get(collection), strict=True)
                for row in rows:
                    slug, identifier = row.get("slug"), row.get(id_field)
                    # The built-in source is addressable by its reserved key, not a store ID.
                    if kind == "source" and slug == "hub" and row.get("built_in") is True and identifier is None:
                        identities[("source", "hub")] = "hub"
                        continue
                    if not isinstance(slug, str) or not isinstance(identifier, str) or not identifier:
                        raise HubRefusal(f"invalid hub identity inventory {path}")
                    identities[(kind, slug)] = identifier
            except ValidationError:
                raise HubRefusal(f"invalid hub identity inventory {path}") from None
    return identities


def read_hub(base_url: str, *, transport: httpx.BaseTransport | None = None) -> HubSnapshot:
    """Read an authorized snapshot from an environment-validated hub URL.

    Secret metadata is reduced to names and retirement state; no response body is included in errors.
    """
    with httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False, transport=transport) as client:
        identity_data = _get(client, "/api/me")
        try:
            identity = _Identity.model_validate(identity_data, strict=True)
        except ValidationError:
            raise HubRefusal("invalid hub identity response") from None
        if not identity.hub_admin or not identity.tenants:
            raise HubRefusal("hub administrator and first tenant are required")
        tenant = identity.tenants[0]
        if not tenant.tenant_id or not {"config:edit", "graph:edit", "chunk:control"} <= set(tenant.permissions):
            raise HubRefusal("first tenant lacks required permissions")
        headers = {"X-Blizzard-Tenant": tenant.tenant_id}
        config = _get(client, "/api/config/export", headers=headers, params={"version": "3"})
        inventory = _get(client, "/api/credentials", headers=headers, params={"include_retired": "true"})
        secret_data = _get(client, "/api/secrets", headers=headers, params={"include_retired": "true"})
        try:
            config = TypeAdapter(dict[str, object]).validate_python(config, strict=True)
            inventory = TypeAdapter(dict[str, object]).validate_python(inventory, strict=True)
            credentials = TypeAdapter(list[dict[str, object]]).validate_python(
                inventory.get("credentials"), strict=True
            )
            secrets = TypeAdapter(list[_Secret]).validate_python(secret_data, strict=True)
        except ValidationError:
            raise HubRefusal("invalid hub planning response") from None
        if config.get("version") != 3:
            raise HubRefusal("invalid hub config export")
        return HubSnapshot(tenant.tenant_id, config, credentials, {s.name: s.retired for s in secrets})


def _get(
    client: httpx.Client,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> object:
    try:
        response = client.get(path, headers=headers, params=params)
        if not 200 <= response.status_code < 300:
            raise HubRefusal(f"hub request {path} failed (HTTP {response.status_code})")
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, HubRefusal):
            raise
        raise HubRefusal(f"hub request {path} failed") from None


def sync_graphs(base_url: str, *, transport: httpx.BaseTransport | None = None) -> GraphSync:
    """Reconcile the packaged graphs into every open tenant; a hub-level call, so it sends no tenant header."""
    path = "/api/admin/graphs/sync"
    try:
        with httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False, transport=transport) as client:
            response = client.post(path, json={})
        if not 200 <= response.status_code < 300:
            raise HubRefusal(f"hub request {path} failed (HTTP {response.status_code})")
        body = _GraphSync.model_validate(response.json(), strict=True)
    except ValidationError:
        raise HubRefusal(f"invalid hub response {path}") from None
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, HubRefusal):
            raise
        raise HubRefusal(f"hub request {path} failed") from None
    failed = tuple(
        f"{tenant.name} / {entry.name}"
        for tenant in body.tenants
        for entry in tenant.entries
        if entry.status == "failed"
    )
    return GraphSync(body.ok, failed)


def write_hub(base_url: str, tenant_id: str, path: str, body: object) -> None:
    """Post a public write without exposing request or response bodies in diagnostics."""
    try:
        with httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False) as client:
            response = client.post(path, headers={"X-Blizzard-Tenant": tenant_id}, json=body)
        if not 200 <= response.status_code < 300:
            raise HubRefusal(f"hub request {path} failed (HTTP {response.status_code})")
    except httpx.HTTPError:
        raise HubRefusal(f"hub request {path} failed") from None
