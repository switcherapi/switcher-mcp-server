"""Tests for Switcher MCP group tools."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from switcher_mcp_server.errors import RequiredParameterError
from switcher_mcp_server.tools import group_tools


def test_list_groups_returns_sorted_group_summaries(monkeypatch) -> None:
    """Groups should be mapped to summaries, sorted by name, skipping entries without an id."""

    fake_api_client = AsyncMock()
    fake_api_client.list_groups.return_value = [
        {'_id': 'g2', 'name': 'beta', 'description': 'B', 'activated': {'default': True}, 'owner': 'x'},
        {'name': 'no id'},
        {'_id': 'g1', 'name': 'Alpha'},
    ]
    monkeypatch.setattr(group_tools, '_get_api_client', lambda: fake_api_client)

    groups = asyncio.run(group_tools.list_groups('domain-1'))

    assert groups == [
        {'id': 'g1', 'name': 'Alpha', 'description': None, 'activated': None},
        {'id': 'g2', 'name': 'beta', 'description': 'B', 'activated': {'default': True}},
    ]
    fake_api_client.list_groups.assert_awaited_once_with('domain-1')


def test_list_groups_requires_domain_id() -> None:
    """An empty domain id is rejected before any API call."""

    with pytest.raises(RequiredParameterError, match='domain_id is required'):
        asyncio.run(group_tools.list_groups(''))


def test_tool_and_prompt_are_registered_on_the_shared_mcp_server() -> None:
    """Shared MCP server should expose list_groups and switcher_groups."""

    tool_names = {tool.name for tool in asyncio.run(group_tools.mcp.list_tools())}
    prompt_names = {prompt.name for prompt in asyncio.run(group_tools.mcp.list_prompts())}

    assert 'list_groups' in tool_names
    assert 'switcher_groups' in prompt_names


def _prompt_text(result) -> str:
    """Extract the plain text payload from a GetPromptResult's single message."""

    return result.messages[0].content.text


def test_switcher_groups_prompt_mentions_tool_and_domain() -> None:
    """switcher_groups prompt should instruct the model to call list_groups with the domain id."""

    result = asyncio.run(group_tools.mcp.get_prompt('switcher_groups', {'domain_id': 'domain-1'}))
    text = _prompt_text(result)

    assert 'list_groups' in text
    assert 'domain-1' in text
