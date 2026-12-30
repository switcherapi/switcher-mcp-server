"""Tests for the create_switcher MCP tool."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from switcher_mcp_server.api_client import SwitcherApiError
from switcher_mcp_server.tools import create_tools

WRITES = ('create_group', 'create_config', 'add_component')


def _fake_client(group=None, key=None, component=None):
    client = AsyncMock()
    client.resolve_domain_id.return_value = 'domain-1'
    client.resolve_group.return_value = {'_id': 'g1', 'name': 'Group A'} if group is None else group or None
    client.find_config_key.return_value = key
    client.find_component.return_value = {'_id': 'comp-1', 'name': 'app'} if component is None else component or None
    client.create_group.return_value = {'_id': 'g-new', 'name': 'Group A'}
    client.create_config.return_value = {'_id': 'c1', 'key': 'MY_FLAG'}
    client.add_component.return_value = {'_id': 'c1'}
    return client


def _run(monkeypatch, client, create_group=False, **overrides):
    monkeypatch.setattr(create_tools, 'get_api_client', lambda: client)
    fields = {'domain': 'Main', 'group': 'Group A', 'key': 'my flag', 'component': 'app', **overrides}
    request = create_tools.CreateSwitcherRequest(**fields)
    return asyncio.run(create_tools.create_switcher(request, create_group=create_group))


def _assert_no_writes(client) -> None:
    for name in WRITES:
        getattr(client, name).assert_not_awaited()


def _prompt_text(result) -> str:
    """Extract the plain text payload from a GetPromptResult's single message."""

    return result.messages[0].content.text


def test_creates_config_in_existing_group(monkeypatch) -> None:
    """Happy path with an existing group creates the config and attaches the component only."""

    client = _fake_client()

    result = _run(monkeypatch, client, config_description='A flag')

    client.create_group.assert_not_awaited()
    client.create_config.assert_awaited_once_with('g1', 'MY_FLAG', 'A flag')
    client.add_component.assert_awaited_once_with('c1', 'comp-1')
    assert result['group'] == {'id': 'g1', 'name': 'Group A', 'created': False}
    assert result['config']['id'] == 'c1'
    assert result['component'] == {'id': 'comp-1', 'name': 'app'}


def test_creates_missing_group_when_requested(monkeypatch) -> None:
    """A missing group is created first when create_group is true."""

    client = _fake_client(group=False)

    result = _run(monkeypatch, client, create_group=True, group_description='G')

    client.create_group.assert_awaited_once_with('domain-1', 'Group A', 'G')
    client.create_config.assert_awaited_once_with('g-new', 'MY_FLAG', None)
    assert result['group']['created'] is True


def test_missing_group_without_flag_fails_without_writes(monkeypatch) -> None:
    """A missing group without create_group fails before any write."""

    client = _fake_client(group=False)

    with pytest.raises(ToolError, match='create_group=true'):
        _run(monkeypatch, client)

    _assert_no_writes(client)


def test_duplicate_key_fails_without_writes(monkeypatch) -> None:
    """A key already present in the domain is rejected using its normalized form."""

    client = _fake_client(key={'_id': 'x', 'key': 'MY_FLAG'})

    with pytest.raises(ToolError, match='MY_FLAG'):
        _run(monkeypatch, client, create_group=True)

    _assert_no_writes(client)


def test_missing_component_fails_without_writes(monkeypatch) -> None:
    """A missing component is rejected before the group is created."""

    client = _fake_client(group=False, component=False)

    with pytest.raises(ToolError, match="Component 'app'"):
        _run(monkeypatch, client, create_group=True)

    _assert_no_writes(client)


def test_ambiguous_domain_fails_without_writes(monkeypatch) -> None:
    """Domain resolution errors propagate and nothing is written."""

    client = _fake_client()
    client.resolve_domain_id.side_effect = SwitcherApiError('ambiguous', status_code=409)

    with pytest.raises(ToolError, match='ambiguous'):
        _run(monkeypatch, client)

    _assert_no_writes(client)


def test_partial_failure_reports_config_id(monkeypatch) -> None:
    """If attaching the component fails, the error reports the created config id."""

    client = _fake_client()
    client.add_component.side_effect = SwitcherApiError('boom', status_code=500)

    with pytest.raises(ToolError, match='Partial success.*id: c1'):
        _run(monkeypatch, client)


@pytest.mark.parametrize('field', ['domain', 'group', 'key', 'component'])
def test_required_arguments(monkeypatch, field) -> None:
    """Blank required arguments are rejected before any API call."""

    client = _fake_client()

    with pytest.raises(ToolError, match=f'{field} is required'):
        _run(
            monkeypatch, client,
            domain=' ' if field == 'domain' else 'Main',
            group=' ' if field == 'group' else 'Group A',
            key=' ' if field == 'key' else 'my flag',
            component=' ' if field == 'component' else 'app',
        )

    client.resolve_domain_id.assert_not_awaited()


def test_tool_and_prompt_are_registered() -> None:
    """The tool and its prompt are exposed on the shared MCP server."""

    assert 'create_switcher' in {tool.name for tool in asyncio.run(create_tools.mcp.list_tools())}

    result = asyncio.run(create_tools.mcp.get_prompt(
        'switcher_create_feature',
        {'domain': 'Main', 'group': 'G', 'key': 'K', 'component': 'app', 'create_group': True},
    ))
    text = _prompt_text(result)

    assert 'create_switcher' in text
    assert 'create_group=true' in text
    assert 'config_description=' not in text


def test_prompt_includes_description_and_omits_create_group_by_default() -> None:
    """The prompt passes the description through and leaves create_group out unless requested."""

    result = asyncio.run(create_tools.mcp.get_prompt(
        'switcher_create_feature',
        {'domain': 'Main', 'group': 'G', 'key': 'K', 'component': 'app', 'config_description': 'A flag'},
    ))
    text = _prompt_text(result)

    assert "config_description='A flag'" in text
    assert 'create_group' not in text.split('. ')[0]
