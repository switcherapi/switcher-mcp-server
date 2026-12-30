# noqa: E402  # pylint: disable=wrong-import-position,import-error
"""Manual, configurable, real-account end-to-end validation flow.

Not part of the pytest suite. Assumes the configured Switcher account,
domain, and feature flag already exist (real-world usage) -- this script
does not sign up accounts or create any data.

Usage:
    pipenv run python scripts/e2e/flows/tools_validation.py

Configuration: see scripts/e2e/README.md and scripts/e2e/.env.e2e.example.

Each validation step is a small ``async def step_*(session, config, state)``
function registered in ``STEPS``; add a new step by writing one and listing it.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import E2EConfig, E2EConfigError, load_config
from mcp import ClientSession
from mcp_runner import McpToolError, \
    active_strategy_types, call_tool, leaf_exceptions, mcp_client_session
from oauth_bootstrap import OAuthBootstrapError, bootstrap_credentials

EXPECTED_TOOLS = {
    'list_domains', 'list_environments', 'list_groups', 'get_feature_flag', 'get_group_flags',
    'evaluate_feature_flag', 'create_switcher',
}
SKIP_NO_INPUT = '      skipped (E2E_SWITCHER_STRATEGY_INPUT not set)'


class ValidationError(RuntimeError):
    """Raised when a validation assertion against the live MCP server fails."""


@dataclass
class FlowState:
    """Values produced by earlier steps and consumed by later ones."""

    domain_id: str | None = None
    flag: dict[str, Any] = field(default_factory=dict)
    strategy_type: str | None = None


Step = Callable[[ClientSession, E2EConfig, FlowState], Awaitable[None]]


def _resolution_diff(input_value: str, expected: bool, evaluation: dict[str, Any]) -> str:
    return (
        f'Unexpected evaluation result for input {input_value!r}.\n'
        f'  Expected: result={expected}\n'
        f"  Actual:   result={evaluation.get('result')} (reason: {evaluation.get('reason')})"
    )


async def _evaluate(session: ClientSession, config: E2EConfig, inputs: dict[str, str]) -> dict[str, Any]:
    """Call evaluate_feature_flag and return its resolution."""

    result = await call_tool(
        session,
        'evaluate_feature_flag',
        {
            'key': config.switcher_key,
            'domain': config.domain_name,
            'inputs': inputs,
            'environment': config.environment,
        },
    )
    return result.get('resolution') or {}


async def step_list_tools(session: ClientSession, _config: E2EConfig, _state: FlowState) -> None:
    """Server advertises every expected tool."""

    tools_result = await session.list_tools()
    tool_names = {tool.name for tool in tools_result.tools}
    missing_tools = EXPECTED_TOOLS - tool_names
    if missing_tools:
        raise ValidationError(f'Server did not advertise expected tool(s): {missing_tools}')
    print(f'      tools available: {sorted(tool_names)}')


async def step_list_domains(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """The configured domain is visible to the account."""

    domains = await call_tool(session, 'list_domains')
    matching_domain = next((domain for domain in domains if domain.get('name') == config.domain_name), None)
    if matching_domain is None:
        available = [domain.get('name') for domain in domains]
        raise ValidationError(
            f"Domain '{config.domain_name}' not found for this account. Available domains: {available}"
        )
    state.domain_id = matching_domain['id']
    print(f"      found domain '{config.domain_name}' (id={state.domain_id})")


async def step_list_environments(session: ClientSession, _config: E2EConfig, state: FlowState) -> None:
    """Environments can be listed for the domain."""

    environments = await call_tool(session, 'list_environments', {'domain_id': state.domain_id})
    print(f'      environments: {environments}')


async def step_list_groups(session: ClientSession, _config: E2EConfig, state: FlowState) -> None:
    """Groups can be listed for the domain."""

    groups = await call_tool(session, 'list_groups', {'domain_id': state.domain_id})
    print(f'      groups: {[group.get("name") for group in groups]}')


async def step_get_feature_flag(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """The configured flag is returned with a well-formed shape."""

    flag = await call_tool(
        session,
        'get_feature_flag',
        {'key': config.switcher_key, 'domain': config.domain_name, 'environment': config.environment},
    )
    config_info = flag.get('config') or {}
    if config_info.get('key') != config.switcher_key:
        raise ValidationError(f"Unexpected flag key in response: {config_info.get('key')!r}")
    if not isinstance(flag.get('hierarchy_activated'), bool):
        raise ValidationError(f"'hierarchy_activated' field is not a boolean: {flag.get('hierarchy_activated')!r}")
    state.flag = flag
    print(f"      flag '{config_info['key']}' hierarchy_activated={flag['hierarchy_activated']}")


async def step_get_group_flags(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """The flag is listed under its group."""

    group_name = (state.flag.get('group') or {}).get('name')
    group_flags = await call_tool(
        session,
        'get_group_flags',
        {'group': group_name, 'domain': config.domain_name, 'environment': config.environment},
    )
    group_keys = [item.get('key') for item in group_flags.get('configs') or []]
    if config.switcher_key not in group_keys:
        raise ValidationError(f"Flag '{config.switcher_key}' missing from group '{group_name}': {group_keys}")
    print(f"      group '{group_name}' has {len(group_keys)} flag(s)")


async def step_evaluate_matching_input(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """Active strategies exist and the configured input resolves to true."""

    if not config.strategy_input:
        print(SKIP_NO_INPUT)
        return

    strategy_types = active_strategy_types(state.flag)
    if not state.flag.get('has_active_strategies') or not strategy_types:
        raise ValidationError(
            f"Flag '{config.switcher_key}' has no active strategy to evaluate.\n"
            f'  Expected: at least one activated strategy\n'
            f'  Actual:   active strategy types={strategy_types}; flag={state.flag}'
        )
    state.strategy_type = strategy_types[0]
    print(f'      active strategies: {strategy_types} (using {state.strategy_type})')

    evaluation = await _evaluate(session, config, {state.strategy_type: config.strategy_input})
    if evaluation.get('result') is not True:
        raise ValidationError(_resolution_diff(config.strategy_input, True, evaluation))
    print(f"      input {config.strategy_input!r} -> {evaluation['result']} ({evaluation.get('reason')})")


async def step_evaluate_non_matching_input(session: ClientSession, config: E2EConfig, state: FlowState) -> None:
    """A non-matching input resolves to false."""

    if not config.strategy_input or not state.strategy_type:
        print(SKIP_NO_INPUT)
        return

    invalid_input = f'{config.strategy_input}-invalid-e2e'
    evaluation = await _evaluate(session, config, {state.strategy_type: invalid_input})
    if evaluation.get('result') is not False:
        raise ValidationError(_resolution_diff(invalid_input, False, evaluation))
    print(f"      input {invalid_input!r} -> {evaluation['result']} ({evaluation.get('reason')})")


# (description, step) executed in order after the MCP session is initialized.
STEPS: list[tuple[str, Step]] = [
    ('Listing tools', step_list_tools),
    ('Calling list_domains', step_list_domains),
    ('Calling list_environments', step_list_environments),
    ('Calling list_groups', step_list_groups),
    ('Calling get_feature_flag', step_get_feature_flag),
    ('Calling get_group_flags', step_get_group_flags),
    ('Checking active strategies and evaluating with a matching input', step_evaluate_matching_input),
    ('Evaluating with a non-matching input', step_evaluate_non_matching_input),
]


def _print_config(config: E2EConfig) -> None:
    print(f'switcher-api:        {config.switcher_api_url}')
    print(f'switcher-management: {config.switcher_management_url} (configured, not called by this flow)')
    print(f'account:              {config.account_email}')
    print(f'domain:               {config.domain_name}')
    print(f'switcher_key:         {config.switcher_key}')
    print(f'environment:          {config.environment or "(server default)"}')
    print(f'credentials cache:    {config.credentials_path}')
    print()


async def _run() -> None:
    config = load_config()
    _print_config(config)

    total = len(STEPS) + 2
    print(f'[1/{total}] Bootstrapping OAuth credentials headlessly...')
    bootstrap_credentials(config)
    print('      credentials cached ok')

    async with mcp_client_session(config) as session:
        print(f'[2/{total}] switcher_mcp_server started and MCP session initialized')

        state = FlowState()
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
