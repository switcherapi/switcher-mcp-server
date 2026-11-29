# noqa: E402  # pylint: disable=wrong-import-position,import-error
"""Manual, configurable, real-account end-to-end validation flow.

Not part of the pytest suite. Assumes the configured Switcher account,
domain, and feature flag already exist (real-world usage) -- this script
does not sign up accounts or create any data.

Usage:
    pipenv run python scripts/e2e/flows/tools_validation.py

Configuration: see scripts/e2e/README.md and scripts/e2e/.env.e2e.example.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import E2EConfigError, load_config
from mcp_runner import McpToolError, call_tool, mcp_client_session
from oauth_bootstrap import OAuthBootstrapError, bootstrap_credentials


class ValidationError(RuntimeError):
    """Raised when a validation assertion against the live MCP server fails."""


async def _run() -> None:
    config = load_config()

    print(f'switcher-api:        {config.switcher_api_url}')
    print(f'switcher-management: {config.switcher_management_url} (configured, not called by this flow)')
    print(f'account:              {config.account_email}')
    print(f'domain:               {config.domain_name}')
    print(f'switcher_key:         {config.switcher_key}')
    print(f'environment:          {config.environment or "(server default)"}')
    print(f'credentials cache:    {config.credentials_path}')
    print()

    print('[1/7] Bootstrapping OAuth credentials headlessly...')
    bootstrap_credentials(config)
    print('      credentials cached ok')

    async with mcp_client_session(config) as session:
        print('[2/7] switcher_mcp_server started and MCP session initialized')

        tools_result = await session.list_tools()
        tool_names = {tool.name for tool in tools_result.tools}
        expected_tools = {'list_domains', 'list_environments', 'list_groups', 'get_feature_flag', 'get_group_flags'}
        missing_tools = expected_tools - tool_names
        if missing_tools:
            raise ValidationError(f'Server did not advertise expected tool(s): {missing_tools}')
        print(f'      tools available: {sorted(tool_names)}')

        print('[3/7] Calling list_domains...')
        domains = await call_tool(session, 'list_domains')
        matching_domain = next(
            (domain for domain in domains if domain.get('name') == config.domain_name),
            None,
        )
        if matching_domain is None:
            available = [domain.get('name') for domain in domains]
            raise ValidationError(
                f"Domain '{config.domain_name}' not found for this account. Available domains: {available}"
            )
        print(f"      found domain '{config.domain_name}' (id={matching_domain.get('id')})")

        print('[4/7] Calling list_environments...')
        environments = await call_tool(session, 'list_environments', {'domain_id': matching_domain['id']})
        print(f'      environments: {environments}')

        print('[5/7] Calling list_groups...')
        groups = await call_tool(session, 'list_groups', {'domain_id': matching_domain['id']})
        print(f'      groups: {[group.get("name") for group in groups]}')

        print('[6/7] Calling get_feature_flag...')
        flag = await call_tool(
            session,
            'get_feature_flag',
            {
                'key': config.switcher_key,
                'domain': config.domain_name,
                'environment': config.environment,
            },
        )
        config_info = flag.get('config') or {}
        if config_info.get('key') != config.switcher_key:
            raise ValidationError(f"Unexpected flag key in response: {config_info.get('key')!r}")
        if not isinstance(flag.get('hierarchy_activated'), bool):
            raise ValidationError(f"'hierarchy_activated' field is not a boolean: {flag.get('hierarchy_activated')!r}")
        print(f"      flag '{config_info['key']}' hierarchy_activated={flag['hierarchy_activated']}")

        print('[7/7] Calling get_group_flags...')
        group_name = (flag.get('group') or {}).get('name')
        group_flags = await call_tool(
            session,
            'get_group_flags',
            {'group': group_name, 'domain': config.domain_name, 'environment': config.environment},
        )
        group_keys = [item.get('key') for item in group_flags.get('configs') or []]
        if config.switcher_key not in group_keys:
            raise ValidationError(f"Flag '{config.switcher_key}' missing from group '{group_name}': {group_keys}")
        print(f"      group '{group_name}' has {len(group_keys)} flag(s)")

    print('\nE2E VALIDATION PASSED')


def main() -> None:
    """Entrypoint: run the async validation flow and map failures to a non-zero exit code."""

    try:
        asyncio.run(_run())
    except (E2EConfigError, OAuthBootstrapError, McpToolError, ValidationError) as error:
        print(f'\nE2E VALIDATION FAILED: {error}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
