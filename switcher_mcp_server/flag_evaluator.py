"""Best-effort local evaluation of a feature flag using the Switcher Client SDK resolver."""

from __future__ import annotations

import json
from typing import Any

from switcher_client.errors import LocalCriteriaError
from switcher_client.lib.resolver import Resolver
from switcher_client.lib.snapshot import StrategiesType
from switcher_client.lib.types import Snapshot
from switcher_client.switcher_data import SwitcherData
from switcher_client.lib.globals.global_context import Context

STRATEGY_TYPES = tuple(item.value for item in StrategiesType)


def normalize_inputs(inputs: dict[str, Any] | None) -> dict[str, str]:
    """Validate strategy types and serialize input values to the strings the SDK expects."""

    normalized: dict[str, str] = {}

    for strategy_type, value in (inputs or {}).items():
        if strategy_type not in STRATEGY_TYPES:
            raise ValueError(f"Unknown strategy type '{strategy_type}'. Supported: {', '.join(STRATEGY_TYPES)}.")

        normalized[strategy_type] = value if isinstance(value, str) else json.dumps(value)

    return normalized


def build_snapshot(flag: dict[str, Any]) -> Snapshot:
    """Build the SDK snapshot tree (domain > group > config > strategies) from a shaped flag response."""

    domain, group, config = flag['domain'], flag['group'], flag['config']
    relay = config.get('relay')

    return Snapshot({
        'name': domain.get('name'),
        'version': domain.get('version'),
        'activated': domain.get('activated') is True,
        'group': [{
            'name': group.get('name'),
            'activated': group.get('activated') is True,
            'config': [{
                'key': config.get('key'),
                'activated': config.get('activated') is True,
                'strategies': [
                    {
                        'strategy': item.get('strategy'),
                        'activated': item.get('activated') is True,
                        'operation': item.get('operation'),
                        'values': item.get('values') or [],
                    }
                    for item in flag.get('strategies') or []
                ],
                'relay': {'type': relay.get('type'), 'activated': relay.get('activated') is True} if relay else None,
            }],
        }],
    })


def evaluate_flag(flag: dict[str, Any], inputs: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve a shaped flag against the given strategy inputs; relay restriction is not applied."""

    switcher = SwitcherData(Context.empty(), flag['config']['key'])
    switcher.restrict_relay(False)

    for strategy_type, value in normalize_inputs(inputs).items():
        switcher.check(strategy_type, value)

    try:
        detail = Resolver.check_criteria(build_snapshot(flag), switcher)
    except LocalCriteriaError as error:
        return {'result': None, 'reason': f'Could not evaluate: {error}'}

    relay = flag['config'].get('relay')
    reason = detail.reason
    if relay and relay.get('activated') is True:
        reason = f'{reason} (relay is enabled and was not evaluated)'

    return {'result': detail.result, 'reason': reason}
