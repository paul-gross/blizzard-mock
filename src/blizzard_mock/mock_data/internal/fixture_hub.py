"""Read the selected tenant's fixture planning state through the hub's public API."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import cast

import httpx2 as httpx
import yaml
from pydantic import BaseModel, TypeAdapter, ValidationError

from ..domain.fixture.graph_structure import GraphEdge, GraphNode, GraphStructure, bounce_caps
from ..domain.fixture.tenant import TenantRecord


class HubRefusal(ValueError):
    """The hub cannot supply an authorized planning snapshot."""


class TenantNameRefused(HubRefusal):
    """The hub refused a tenant name's shape; nothing was created."""


class _Tenant(BaseModel):
    tenant_id: str
    name: str = ""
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


class _AdminTenant(BaseModel):
    tenant_id: str
    name: str
    state: str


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
    with _client(base_url, transport) as client:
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


def _client(base_url: str, transport: httpx.BaseTransport | None) -> httpx.Client:
    return httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False, transport=transport)


def _identity(client: httpx.Client) -> _Identity:
    try:
        identity = _Identity.model_validate(_get(client, "/api/me"), strict=True)
    except ValidationError:
        raise HubRefusal("invalid hub identity response") from None
    if not identity.hub_admin or not identity.tenants:
        raise HubRefusal("hub administrator and first tenant are required")
    return identity


def read_identity(base_url: str, *, transport: httpx.BaseTransport | None = None) -> list[TenantRecord]:
    """The operator's tenants, the env's first tenant at their head; a hub-level read, sent with no tenant."""
    with _client(base_url, transport) as client:
        return [TenantRecord(tenant.tenant_id, tenant.name) for tenant in _identity(client).tenants]


def list_open_tenants(base_url: str, *, transport: httpx.BaseTransport | None = None) -> list[TenantRecord]:
    """Every open tenant, in creation order; a hub-level read, sent with no tenant."""
    with _client(base_url, transport) as client:
        data = _get(client, "/api/admin/tenants")
    try:
        tenants = TypeAdapter(list[_AdminTenant]).validate_python(data, strict=True)
    except ValidationError:
        raise HubRefusal("invalid hub tenant inventory") from None
    return [TenantRecord(tenant.tenant_id, tenant.name) for tenant in tenants if tenant.state == "open"]


def create_tenant(base_url: str, name: str, *, transport: httpx.BaseTransport | None = None) -> str:
    """Create a tenant named ``name`` and answer its id; :class:`TenantNameRefused` when the hub refuses the name."""
    path = "/api/admin/tenants"
    try:
        with _client(base_url, transport) as client:
            response = client.post(path, json={"name": name})
        if response.status_code == 422:
            raise TenantNameRefused(f"hub refused tenant name {name}")
        if not 200 <= response.status_code < 300:
            raise HubRefusal(f"hub request {path} failed (HTTP {response.status_code})")
        created = _AdminTenant.model_validate(response.json(), strict=True)
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, HubRefusal):
            raise
        raise HubRefusal(f"hub request {path} failed") from None
    return created.tenant_id


def read_graphs(
    base_url: str, tenant_id: str, names: Collection[str] | None = None, *, transport: httpx.BaseTransport | None = None
) -> dict[str, str]:
    """Read definitions only for the effective graph version of each name."""
    headers = {"X-Blizzard-Tenant": tenant_id}
    with httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False, transport=transport) as client:
        try:
            rows = TypeAdapter(list[dict[str, object]]).validate_python(_get(client, "/api/graphs", headers=headers))
            result: dict[str, str] = {}
            for row in rows:
                if not isinstance(row.get("effective"), bool):
                    raise HubRefusal("invalid hub graph inventory")
                if not row["effective"]:
                    continue
                name, graph_id = row.get("name"), row.get("graph_id")
                if not isinstance(name, str) or not isinstance(graph_id, str) or not graph_id or name in result:
                    raise HubRefusal("invalid hub graph inventory")
                if names is not None and name not in names:
                    result[name] = ""
                    continue
                detail = TypeAdapter(dict[str, object]).validate_python(
                    _get(client, f"/api/graphs/{graph_id}", headers=headers)
                )
                definition = detail.get("definition_yaml")
                if not isinstance(definition, str):
                    raise HubRefusal("invalid hub graph detail")
                result[name] = definition
            return result
        except ValidationError:
            raise HubRefusal("invalid hub graph inventory") from None


def _text(row: Mapping[str, object], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise HubRefusal("invalid hub graph detail")
    return value


def _node(row: Mapping[str, object], caps: Mapping[str, int]) -> GraphNode:
    choices = row.get("choices", [])
    action = row.get("action")
    if not isinstance(choices, list) or not (action is None or isinstance(action, str)):
        raise HubRefusal("invalid hub graph detail")
    name = _text(row, "name")
    return GraphNode(
        _text(row, "node_id"),
        name,
        _text(row, "executor"),
        _text(row, "judged_by"),
        tuple(
            (_text(choice, "name"), _text(choice, "choice_id"))
            for choice in TypeAdapter(list[dict[str, object]]).validate_python(choices)
        ),
        action,
        caps.get(name),
    )


def _declared_caps(detail: Mapping[str, object]) -> dict[str, int]:
    """The node caps a held graph's source declares: the hub's node rows do not serve them."""
    definition = yaml.safe_load(_text(detail, "definition_yaml"))
    if not isinstance(definition, Mapping):
        raise HubRefusal("invalid hub graph detail")
    return bounce_caps(cast(Mapping[str, object], definition))


def read_graph_structures(
    base_url: str, tenant_id: str, names: Collection[str], *, transport: httpx.BaseTransport | None = None
) -> dict[str, GraphStructure]:
    """Read the structure of the effective graph of each of ``names`` the tenant holds; a name it lacks is absent."""
    headers = {"X-Blizzard-Tenant": tenant_id}
    result: dict[str, GraphStructure] = {}
    with _client(base_url, transport) as client:
        try:
            rows = TypeAdapter(list[dict[str, object]]).validate_python(_get(client, "/api/graphs", headers=headers))
            for row in rows:
                name = row.get("name")
                if row.get("effective") is not True or name not in names:
                    continue
                graph_id = _text(row, "graph_id")
                detail = TypeAdapter(dict[str, object]).validate_python(
                    _get(client, f"/api/graphs/{graph_id}", headers=headers)
                )
                nodes = TypeAdapter(list[dict[str, object]]).validate_python(detail.get("nodes", []))
                caps = _declared_caps(detail)
                edges = TypeAdapter(list[dict[str, object]]).validate_python(detail.get("edges", []))
                result[str(name)] = GraphStructure(
                    graph_id,
                    str(name),
                    _text(detail, "entry_node_id"),
                    tuple(_node(node, caps) for node in nodes),
                    tuple(
                        GraphEdge(
                            _text(edge, "from_node_id"),
                            _text(edge, "choice_id"),
                            _text(edge, "to_node_name"),
                            str(edge.get("target_kind", "node")),
                        )
                        for edge in edges
                    ),
                )
        except ValidationError:
            raise HubRefusal("invalid hub graph inventory") from None
    return result


class _SettingRow(BaseModel):
    key: str
    value: object


class _Settings(BaseModel):
    settings: list[_SettingRow]


#: The hub-wide setting a host or runner reads offline after, in seconds since its last contact.
OFFLINE_CUTOFF_KEY = "runner_offline_after_seconds"


def read_offline_cutoff(base_url: str, *, transport: httpx.BaseTransport | None = None) -> int:
    """The hub's effective offline cutoff, in seconds, as ``GET /api/admin/settings`` serves it."""
    path = "/api/admin/settings"
    with _client(base_url, transport) as client:
        data = _get(client, path)
    try:
        settings = _Settings.model_validate(data)
    except ValidationError:
        raise HubRefusal(f"invalid hub response {path}") from None
    value = next((row.value for row in settings.settings if row.key == OFFLINE_CUTOFF_KEY), None)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise HubRefusal(f"hub serves no {OFFLINE_CUTOFF_KEY} setting")
    return value


def read_hub(base_url: str, tenant_id: str, *, transport: httpx.BaseTransport | None = None) -> HubSnapshot:
    """Read an authorized snapshot of ``tenant_id`` from an environment-validated hub URL.

    Secret metadata is reduced to names and retirement state; no response body is included in errors.
    """
    with _client(base_url, transport) as client:
        identity = _identity(client)
        tenant = next((tenant for tenant in identity.tenants if tenant.tenant_id == tenant_id), None)
        if tenant is None or not {"config:edit", "graph:edit", "chunk:control", "chunk:ingest"} <= set(
            tenant.permissions
        ):
            raise HubRefusal("selected tenant lacks required permissions")
        headers = {"X-Blizzard-Tenant": tenant.tenant_id}
        config = _get(client, "/api/config/export", headers=headers, params={"version": "3"})
        inventory = _get(client, "/api/credentials", headers=headers, params={"include_retired": "true"})
        secret_data = _get(client, "/api/secrets", headers=headers, params={"include_retired": "true"})
        settings_view = _get(client, "/api/settings", headers=headers)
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
        config = _with_default_graph(config, settings_view)
        return HubSnapshot(tenant.tenant_id, config, credentials, {s.name: s.retired for s in secrets})


def _with_default_graph(config: dict[str, object], settings_view: object) -> dict[str, object]:
    """``config`` with the tenant's ``default_graph``, which the hub's settings carry and its legacy export leaves out,
    under ``settings``; unchanged when the hub predates the setting."""
    view = cast(dict[str, object], settings_view) if isinstance(settings_view, dict) else {}
    graph = view.get("default_graph")
    if not isinstance(graph, str):
        return config
    settings = config.get("settings")
    held = cast(dict[str, object], settings) if isinstance(settings, dict) else {}
    return {**config, "settings": {**held, "default_graph": graph}}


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


class _MintedHubItem(BaseModel):
    ref: str
    chunk_id: str


@dataclass(frozen=True)
class MintedHubItem:
    """A posted hub item: its ref in the ``hub`` source, and the ``not_ready`` chunk minted with it."""

    ref: str
    chunk_id: str


def post_hub_item(
    base_url: str,
    tenant_id: str,
    project: str,
    body: Mapping[str, object],
    *,
    transport: httpx.BaseTransport | None = None,
) -> MintedHubItem:
    """Mint one hub item, and its chunk, in ``project`` of ``tenant_id``; no body enters a diagnostic."""
    path = "/api/work-sources/hub/items"
    try:
        with _client(base_url, transport) as client:
            response = client.post(
                path, params={"project": project}, headers={"X-Blizzard-Tenant": tenant_id}, json=dict(body)
            )
        if not 200 <= response.status_code < 300:
            raise HubRefusal(f"hub request {path} failed (HTTP {response.status_code})")
        minted = _MintedHubItem.model_validate(response.json(), strict=True)
    except ValidationError:
        raise HubRefusal(f"invalid hub response {path}") from None
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, HubRefusal):
            raise
        raise HubRefusal(f"hub request {path} failed") from None
    return MintedHubItem(minted.ref, minted.chunk_id)


def write_hub(
    base_url: str, tenant_id: str, path: str, body: object, *, transport: httpx.BaseTransport | None = None
) -> None:
    """Post a public write without exposing request or response bodies in diagnostics."""
    try:
        with httpx.Client(base_url=base_url, trust_env=False, follow_redirects=False, transport=transport) as client:
            response = client.post(path, headers={"X-Blizzard-Tenant": tenant_id}, json=body)
        if not 200 <= response.status_code < 300:
            raise HubRefusal(f"hub request {path} failed (HTTP {response.status_code})")
    except httpx.HTTPError:
        raise HubRefusal(f"hub request {path} failed") from None
