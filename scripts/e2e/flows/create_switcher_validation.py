# noqa: E402  # pylint: disable=wrong-import-position,import-error
"""Manual, real-account end-to-end validation flow for the create_switcher tool.

Not part of the pytest suite. Runs against the real switcher-api configured in
scripts/e2e/.env.e2e. Unlike tools_validation.py this flow WRITES data (one feature flag per run,
plus the group if missing) and does not clean up: delete them manually.

Usage:
    pipenv run python scripts/e2e/flows/create_switcher_validation.py

Configuration: see scripts/e2e/README.md and scripts/e2e/.env.e2e.example.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import E2EConfig, E2EConfigError, load_config, require_create_config
from mcp import ClientSession
from mcp_runner import McpToolError, call_tool, leaf_exceptions, mcp_client_session
from oauth_bootstrap import OAuthBootstrapError, bootstrap_credentials


class ValidationError(RuntimeError):
    """Raised when a validation assertion against the live MCP server fails."""


@dataclass
class FlowState:
    """Unique names for this run and values produced by earlier steps."""

    suffix: str
    key: str = ''
    normalized_key: str = ''
    group_existed: bool = False


Step = Callable[[ClientSession, E2EConfig, FlowState], Awaitable[None]]


def _request(config: E2EConfig, **overrides: Any) -> dict[str, Any]:
    request = {
        'domain': config.domain_name,
        'group': config.create_group,
        'key': 'UNSET',
        'component': config.create_component,
    }
    request.update(overrides)
    return request


async def _expect_error(
    session: ClientSession, arguments: dict[str, Any], *expected_fragments: str
) -> None:
    """Call create_switcher and assert it fails with a message containing every fragment (case-insensitive)."""

    try:
        result = await call_tool(session, 'create_switcher', arguments)
    except McpToolError as error:
        message = str(error).lower()
        missing = [fragment for fragment in expected_fragments if fragment.lower() not in message]
        if missing:
            raise ValidationError(f'Error message lacks {missing}: {error}') from error
        print(f'      rejected as expected: {error}')
        return
    raise ValidationError(f'Expected create_switcher to fail but it succeeded: {result}')


async def _group_names(session: ClientSession, config: E2EConfig) -> list[str]:
    domains = await call_tool(session, 'list_domains')
    domain = next((item for item in domains if item.get('name') == config.domain_name), None)
    if domain is None:
        raise ValidationError(f"Domain '{config.domain_name}' not found for this account.")
    groups = await call_tool(session, 'list_groups', {'domain_id': domain['id']})
    return [group.get('name') for group in groups]


def _assert_created(result: dict[str, Any], config: E2EConfig, key: str, group: str, group_created: bool) -> None:
    checks = {
        'domain.name': (result.get('domain', {}).get('name'), config.domain_name),
        'group.name': (result.get('group', {}).get('name'), group),
        'group.created': (result.get('group', {}).get('created'), group_created),
        'config.key': (result.get('config', {}).get('key'), key),
        'component.name': (result.get('component', {}).get('name'), config.create_component),
    }
    for field, (actual, expected) in checks.items():
        if actual != expected:
            raise ValidationError(f'Unexpected {field}.\n  Expected: {expected!r}\n  Actual:   {actual!r}')
    for field in ('domain', 'group', 'config', 'component'):
        if not result.get(field, {}).get('id'):
            raise ValidationError(f"Missing id for '{field}' in response: {result}")


async def step_list_tools(session: ClientSession, _config: E2EConfig, _state: FlowState) -> None:
    """Server advertises create_switcher."""

    tool_names = {tool.name for tool in (await session.list_tools()).tools}
    if 'create_switcher' not in tool_names:
        raise ValidationError(f'create_switcher not advertised. Available: {sorted(tool_names)}')


async def step_blank_field(session: ClientSession, config: E2EConfig, _state: FlowState) -> None:
    """A blank required field is rejected."""

    await _expect_error(session, {'create_request': _request(config, key='  ')}, 'key')


async def step_unknown_component(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """An unknown component is rejected before anything is written."""

    arguments = {
        'create_request': _request(config, key=state.key, component=f'missing-component-{state.suffix}'),
        'create_group': True,
    }
    await _expect_error(session, arguments, 'component', 'does not exist')


async def step_missing_group_without_flag(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """A missing group is rejected without create_group and is not created."""

    group = f'{config.create_key_prefix}_NOGROUP_{state.suffix}'
    await _expect_error(
        session, {'create_request': _request(config, key=state.key, group=group)}, 'does not exist', 'create_group'
    )
    if group in await _group_names(session, config):
        raise ValidationError(f"Group '{group}' was created even though create_group was false.")


async def step_create_flag(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """With create_group=true the group is created only if it does not exist yet."""

    state.group_existed = config.create_group in await _group_names(session, config)
    result = await call_tool(
        session,
        'create_switcher',
        {
            'create_request': _request(
                config,
                key=state.key,
                config_description='Created by MCP e2e',
                group_description='Created by MCP e2e',
            ),
            'create_group': True,
        },
    )
    _assert_created(result, config, state.normalized_key, config.create_group or '', not state.group_existed)
    outcome = 'existing group' if state.group_existed else 'newly created group'
    print(f"      created '{result['config']['key']}' (id={result['config']['id']}) in {outcome} '{config.create_group}'")

async def step_verify_created_flag(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """The created flag is retrievable and belongs to the expected group."""

    flag = await call_tool(
        session,
        'get_feature_flag',
        {'key': state.normalized_key, 'domain': config.domain_name, 'environment': config.environment},
    )
    if (flag.get('config') or {}).get('key') != state.normalized_key:
        raise ValidationError(f'Created flag not returned by get_feature_flag: {flag}')
    group_name = (flag.get('group') or {}).get('name')
    if group_name != config.create_group:
        raise ValidationError(f'Flag is in group {group_name!r}, expected {config.create_group!r}')
    print(f"      flag '{state.normalized_key}' found in group '{group_name}'")


async def step_duplicate_key(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """Re-creating the same key is rejected."""

    await _expect_error(session, {'create_request': _request(config, key=state.key)}, 'already exists')


STEPS: list[tuple[str, Step]] = [
    ('Checking create_switcher is advertised', step_list_tools),
    ('Rejecting a blank required field', step_blank_field),
    ('Rejecting an unknown component', step_unknown_component),
    ('Rejecting a missing group without create_group', step_missing_group_without_flag),
    ('Creating a flag with create_group=true (group created only if missing)', step_create_flag),
    ('Verifying the created flag with get_feature_flag', step_verify_created_flag),
    ('Rejecting a duplicate key', step_duplicate_key),
]


def _print_config(config: E2EConfig, state: FlowState) -> None:
    print(f'switcher-api:        {config.switcher_api_url}')
    print(f'account:             {config.account_email}')
    print(f'domain:              {config.domain_name}')
    print(f'existing group:      {config.create_group}')
    print(f'component:           {config.create_component}')
    print(f'new flag key:        {state.key}')
    print('NOTE: created data is not cleaned up by this flow.\n')


async def _run() -> None:
    config = load_config()
    require_create_config(config)

    suffix = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    prefix = config.create_key_prefix
    state = FlowState(
        suffix=suffix,
        key=f'{prefix}_{suffix}',
        normalized_key=f'{prefix}_{suffix}'.upper().replace(' ', '_'),
    )
    _print_config(config, state)

    total = len(STEPS) + 2
    print(f'[1/{total}] Bootstrapping OAuth credentials headlessly...')
    bootstrap_credentials(config)
    print('      credentials cached ok')

    async with mcp_client_session(config) as session:
        print(f'[2/{total}] switcher_mcp_server started and MCP session initialized')
        for index, (description, step) in enumerate(STEPS, start=3):
            print(f'[{index}/{total}] {description}...')
            await step(session, config, state)

    print('\nE2E VALIDATION PASSED')


def main() -> None:
    """Entrypoint: run the async validation flow and map failures to a non-zero exit code."""

    try:
        asyncio.run(_run())
    except Exception as error:  # pylint: disable=broad-exception-caught
        known = (E2EConfigError, OAuthBootstrapError, McpToolError, ValidationError)
        leaves = leaf_exceptions(error)
        if not all(isinstance(leaf, known) for leaf in leaves):
            raise
        for leaf in leaves:
            print(f'\nE2E VALIDATION FAILED: {leaf}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
