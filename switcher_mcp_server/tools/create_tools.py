"""MCP tools for creating Switcher feature flags."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from switcher_mcp_server.api_client import SwitcherApiClient, SwitcherApiError, normalize_config_key
from switcher_mcp_server.errors import RequiredParameterError
from switcher_mcp_server.tools.shared import get_api_client, mcp


def _id_of(entity: dict[str, Any]) -> str | None:
    value = entity.get('_id', entity.get('id'))
    return str(value) if value is not None else None


@dataclass
class CreateSwitcherRequest:
    """Inputs identifying the feature flag to create and where it lives."""

    domain: str
    group: str
    key: str
    component: str
    config_description: str | None = None
    group_description: str | None = None


@dataclass
class _CreationPlan:
    """Validated, resolved state needed to perform the writes."""

    domain_id: str
    group_name: str
    component_name: str
    normalized_key: str
    existing_group: dict[str, Any] | None
    component: dict[str, Any]


def _validate_request(create_request: CreateSwitcherRequest) -> None:
    for name in ('domain', 'group', 'key', 'component'):
        value = getattr(create_request, name)
        if not value or not value.strip():
            raise RequiredParameterError(name)


async def _resolve_plan(
    api_client: SwitcherApiClient, create_request: CreateSwitcherRequest, create_group: bool
) -> _CreationPlan:
    """Resolve and validate everything the request depends on, without writing anything."""

    domain = create_request.domain
    domain_id = await api_client.resolve_domain_id(domain)
    group_name, component_name = create_request.group.strip(), create_request.component.strip()
    existing_group = await api_client.resolve_group(domain_id, group_name)

    if existing_group is None and not create_group:
        raise SwitcherApiError(
            f"Group '{group_name}' does not exist in domain '{domain}'. "
            'Retry with create_group=true to create it, or choose an existing group.',
            status_code=404,
        )

    normalized_key = normalize_config_key(create_request.key)
    if await api_client.find_config_key(domain_id, normalized_key) is not None:
        raise SwitcherApiError(
            f"Key '{normalized_key}' already exists in domain '{domain}'; keys must be unique per domain.",
            status_code=409,
        )

    component = await api_client.find_component(domain_id, component_name)
    if component is None:
        raise SwitcherApiError(f"Component '{component_name}' does not exist in domain '{domain}'.", status_code=404)

    return _CreationPlan(domain_id, group_name, component_name, normalized_key, existing_group, component)


async def _attach_component(api_client: SwitcherApiClient, config: dict[str, Any], plan: _CreationPlan) -> None:
    config_id = _id_of(config)
    try:
        await api_client.add_component(config_id or '', _id_of(plan.component) or '')
    except SwitcherApiError as error:
        raise SwitcherApiError(
            f"Partial success: config '{plan.normalized_key}' was created (id: {config_id}) but component "
            f"'{plan.component_name}' could not be attached: {error}. Attach the component to the existing "
            'config instead of creating it again.',
            status_code=error.status_code,
            response_body=error.response_body,
        ) from error


@mcp.tool(
    description=(
        'Create a Switcher feature flag (config) in a group of a domain and attach a component to it. '
        'create_request holds the domain name, group name, key, and component name (the component must already '
        'exist), plus optional config_description. '
        'Keys are normalized (upper-case, spaces to underscores) and must be unique across the domain. '
        'A missing group is created only when create_group is true (optionally with '
        'create_request.group_description); '
        'otherwise the call fails without changing anything. Everything is validated before any write. '
        'Returns the ids of the domain, group, config, and component.'
    )
)
async def create_switcher(create_request: CreateSwitcherRequest, create_group: bool = False) -> dict[str, Any]:
    """Validate the request, then create the group (if needed), the config, and attach the component."""

    try:
        _validate_request(create_request)

        api_client = get_api_client()
        plan = await _resolve_plan(api_client, create_request, create_group)

        group_entity = plan.existing_group or await api_client.create_group(
            plan.domain_id, plan.group_name, create_request.group_description
        )
        config = await api_client.create_config(
            _id_of(group_entity) or '', plan.normalized_key, create_request.config_description
        )
        await _attach_component(api_client, config, plan)
    except (RequiredParameterError, SwitcherApiError) as error:
        # Only ToolError messages reach the client; anything else is masked as "Error executing tool".
        raise ToolError(str(error)) from error

    return {
        'domain': {'id': plan.domain_id, 'name': create_request.domain},
        'group': {'id': _id_of(group_entity), 'name': plan.group_name, 'created': plan.existing_group is None},
        'config': {
            'id': _id_of(config),
            'key': config.get('key', plan.normalized_key),
            'description': create_request.config_description,
        },
        'component': {
            'id': _id_of(plan.component),
            'name': plan.component.get('name', plan.component_name),
        },
    }


@mcp.prompt(description='Create a Switcher feature flag in a group and attach a component to it.')
def switcher_create_feature(  # pylint: disable=too-many-arguments
    *,
    domain: str,
    group: str,
    key: str,
    component: str,
    config_description: str | None = None,
    create_group: bool = False,
) -> str:
    """Build a guided message that drives the create_switcher tool."""

    request_args = f"domain='{domain}', group='{group}', key='{key}', component='{component}'"
    if config_description:
        request_args += f", config_description='{config_description}'"

    call_args = f'create_request={{{request_args}}}'
    if create_group:
        call_args += ', create_group=true'

    return (
        f'Call the create_switcher tool with {call_args}. '
        'Report the created feature flag (domain, group, key, component and their ids) and whether the group '
        'was created. If the call fails, explain why and that nothing was created unless the error reports '
        'a partial success.'
    )
