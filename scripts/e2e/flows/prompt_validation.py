# noqa: E402  # pylint: disable=wrong-import-position,import-error
"""Manual, configurable, real-account end-to-end validation flow for prompts.

Not part of the pytest suite. Assumes the configured Switcher account,
domain, and feature flag already exist (real-world usage) -- this script
does not sign up accounts or create any data.

Unlike tools_validation.py (which calls the tools directly), this flow drives
the switcher_* *prompts*, asserting the generated guidance text correctly
embeds the given arguments and references the tool it is meant to drive.

Usage:
    pipenv run python scripts/e2e/flows/prompt_validation.py

Configuration: see scripts/e2e/README.md and scripts/e2e/.env.e2e.example.

Each validation step is a small ``async def step_*(session, config)``
function registered in ``STEPS``; add a new step by writing one and listing it.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Awaitable, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import E2EConfig, E2EConfigError, load_config
from mcp import ClientSession
from mcp_runner import McpToolError, \
    active_strategy_types, call_tool, get_prompt_text, leaf_exceptions, mcp_client_session
from oauth_bootstrap import OAuthBootstrapError, bootstrap_credentials

EXPECTED_PROMPTS = {
    'switcher_domains', 'switcher_environments', 'switcher_groups',
    'switcher_get_feature', 'switcher_get_group_flags', 'switcher_evaluate_feature', 'switcher_create_feature',
}


class ValidationError(RuntimeError):
    """Raised when a validation assertion against the live MCP server fails."""


Step = Callable[[ClientSession, E2EConfig], Awaitable[None]]


def _assert_contains(text: str, needle: str, prompt_name: str) -> None:
    """Raise a ValidationError if `needle` is missing from a prompt's generated text."""

    if needle not in text:
        raise ValidationError(f"Prompt '{prompt_name}' output did not mention {needle!r}:\n{text}")


async def step_list_prompts(session: ClientSession, _config: E2EConfig) -> None:
    """Server advertises every expected prompt."""

    prompts_result = await session.list_prompts()
    prompt_names = {prompt.name for prompt in prompts_result.prompts}
    missing_prompts = EXPECTED_PROMPTS - prompt_names
    if missing_prompts:
        raise ValidationError(f'Server did not advertise expected prompt(s): {missing_prompts}')
    print(f'      prompts available: {sorted(prompt_names)}')


async def step_domains_prompt(session: ClientSession, _config: E2EConfig) -> None:
    """switcher_domains drives list_domains."""

    text = await get_prompt_text(session, 'switcher_domains', {'include_collaborations': 'true'})
    _assert_contains(text, 'list_domains', 'switcher_domains')
    print(f'      {text}')


async def step_environments_prompt(session: ClientSession, config: E2EConfig) -> None:
    """switcher_environments drives list_environments for the domain."""

    text = await get_prompt_text(session, 'switcher_environments', {'domain_id': config.domain_name})
    _assert_contains(text, 'list_environments', 'switcher_environments')
    _assert_contains(text, config.domain_name, 'switcher_environments')
    print(f'      {text}')


async def step_groups_prompt(session: ClientSession, config: E2EConfig) -> None:
    """switcher_groups drives list_groups for the domain."""

    text = await get_prompt_text(session, 'switcher_groups', {'domain_id': config.domain_name})
    _assert_contains(text, 'list_groups', 'switcher_groups')
    _assert_contains(text, config.domain_name, 'switcher_groups')
    print(f'      {text}')


async def step_get_feature_prompt(session: ClientSession, config: E2EConfig) -> None:
    """switcher_get_feature drives get_feature_flag with key, domain and environment."""

    arguments = {'key': config.switcher_key, 'domain': config.domain_name}
    if config.environment:
        arguments['environment'] = config.environment
    text = await get_prompt_text(session, 'switcher_get_feature', arguments)
    _assert_contains(text, 'get_feature_flag', 'switcher_get_feature')
    _assert_contains(text, config.switcher_key, 'switcher_get_feature')
    _assert_contains(text, config.domain_name, 'switcher_get_feature')
    if config.environment:
        _assert_contains(text, config.environment, 'switcher_get_feature')
    print(f'      {text}')


async def step_get_group_flags_prompt(session: ClientSession, config: E2EConfig) -> None:
    """switcher_get_group_flags drives get_group_flags."""

    text = await get_prompt_text(session, 'switcher_get_group_flags', {'group': 'Group', 'domain': config.domain_name})
    _assert_contains(text, 'get_group_flags', 'switcher_get_group_flags')
    _assert_contains(text, config.domain_name, 'switcher_get_group_flags')
    print(f'      {text}')


async def step_evaluate_feature_prompt(session: ClientSession, config: E2EConfig) -> None:
    """switcher_evaluate_feature drives evaluate_feature_flag with the strategy inputs."""

    if not config.strategy_input:
        print('      skipped (E2E_SWITCHER_STRATEGY_INPUT not set)')
        return

    flag = await call_tool(
        session,
        'get_feature_flag',
        {'key': config.switcher_key, 'domain': config.domain_name, 'environment': config.environment},
    )
    strategy_types = active_strategy_types(flag)
    if not strategy_types:
        raise ValidationError(
            f"Flag '{config.switcher_key}' has no active strategy.\n"
            '  Expected: at least one activated strategy\n'
            f"  Actual:   {flag!r}"
        )

    arguments = {
        'key': config.switcher_key,
        'domain': config.domain_name,
        'inputs': json.dumps({strategy_types[0]: config.strategy_input}),
    }
    if config.environment:
        arguments['environment'] = config.environment
    text = await get_prompt_text(session, 'switcher_evaluate_feature', arguments)
    expected = ['evaluate_feature_flag', config.switcher_key, config.domain_name, strategy_types[0],
                config.strategy_input]
    if config.environment:
        expected.append(config.environment)
    for needle in expected:
        _assert_contains(text, needle, 'switcher_evaluate_feature')
    print(f'      {text}')


# (description, step) executed in order after the MCP session is initialized.
STEPS: list[tuple[str, Step]] = [
    ('Listing prompts', step_list_prompts),
    ('Rendering switcher_domains prompt', step_domains_prompt),
    ('Rendering switcher_environments prompt', step_environments_prompt),
    ('Rendering switcher_groups prompt', step_groups_prompt),
    ('Rendering switcher_get_feature prompt', step_get_feature_prompt),
    ('Rendering switcher_get_group_flags prompt', step_get_group_flags_prompt),
    ('Rendering switcher_evaluate_feature prompt', step_evaluate_feature_prompt),
]


def _print_config(config: E2EConfig) -> None:
    print(f'switcher-api:        {config.switcher_api_url}')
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

        for index, (description, step) in enumerate(STEPS, start=3):
            print(f'[{index}/{total}] {description}...')
            await step(session, config)

    print('\nE2E PROMPT VALIDATION PASSED')


def main() -> None:
    """Entrypoint: run the async validation flow and map failures to a non-zero exit code."""

    try:
        asyncio.run(_run())
    except BaseException as error:
        known = (E2EConfigError, OAuthBootstrapError, McpToolError, ValidationError)
        leaves = leaf_exceptions(error)
        if not all(isinstance(leaf, known) for leaf in leaves):
            raise
        for leaf in leaves:
            print(f'\nE2E PROMPT VALIDATION FAILED: {leaf}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
