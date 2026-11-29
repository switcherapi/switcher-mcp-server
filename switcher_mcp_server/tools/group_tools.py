"""MCP tools for Switcher group discovery."""

from __future__ import annotations

from typing import Any

from switcher_mcp_server.errors import RequiredParameterError
from switcher_mcp_server.tools.shared import _get_api_client, mcp


@mcp.tool(description='List the groups (id, name, description, activated) of a ' \
    'Switcher domain id returned by list_domains.')
async def list_groups(domain_id: str) -> list[dict[str, Any]]:
    """Return all groups available for a specific Switcher domain."""

    if not domain_id:
        raise RequiredParameterError('domain_id')

    api_client = _get_api_client()
    groups = await api_client.list_groups(domain_id)
    return sorted(
        [
            {
                'id': str(group['_id']),
                'name': group.get('name'),
                'description': group.get('description'),
                'activated': group.get('activated'),
            }
            for group in groups
            if group.get('_id') is not None
        ],
        key=lambda group: str(group['name'] or '').lower(),
    )


@mcp.prompt(description="List a Switcher domain's groups.")
def switcher_groups(domain_id: str) -> str:
    """Build a guided message that drives the list_groups tool."""

    return (
        f"Call the list_groups tool with domain_id='{domain_id}'. "
        "List the returned groups with their name, description and activation status"
    )
