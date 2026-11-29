"""Tests for the evaluate_feature_flag tool and its SDK resolver adapter."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from switcher_client.errors import LocalCriteriaError

from switcher_mcp_server import flag_evaluator
from switcher_mcp_server.errors import RequiredParameterError
from switcher_mcp_server.tools import switcher_tools


def _configuration(domain=True, group=True, config=True, strategies=None, relay=None):
    return {
        'domain': {'id': 'd1', 'name': 'Main', 'version': 1, 'activated': domain},
        'group': [{'_id': 'g1', 'name': 'Group A', 'activated': group}],
        'config': [{'_id': 'c1', 'key': 'MY_FLAG', 'activated': config, 'components': [], 'relay': relay}],
        'strategies': strategies or [],
    }


def _strategy(strategy='VALUE_VALIDATION', operation='EXIST', values=('user1',), activated=True):
    return {'_id': 's1', 'strategy': strategy, 'operation': operation, 'values': list(values), 'activated': activated}


def _evaluate(monkeypatch, configuration, inputs=None):
    client = AsyncMock()
    client.resolve_domain_id.return_value = 'd1'
    client.graphql.return_value = {'configuration': configuration}
    monkeypatch.setattr(switcher_tools, 'get_api_client', lambda: client)
    return asyncio.run(switcher_tools.evaluate_feature_flag('MY_FLAG', 'Main', inputs))


def test_evaluate_without_strategies_succeeds(monkeypatch) -> None:
    result = _evaluate(monkeypatch, _configuration())

    assert result['resolution']['result'] is True
    assert result['config']['key'] == 'MY_FLAG'


@pytest.mark.parametrize('flags, reason', [
    ({'domain': False}, 'Domain is disabled'),
    ({'group': False}, 'Group disabled'),
    ({'config': False}, 'Config disabled'),
])
def test_evaluate_hierarchy_disabled(monkeypatch, flags, reason) -> None:
    result = _evaluate(monkeypatch, _configuration(**flags))

    assert result['resolution'] == {'result': False, 'reason': reason}


def test_evaluate_strategy_agrees_and_disagrees(monkeypatch) -> None:
    configuration = _configuration(strategies=[_strategy(operation='EQUAL', values=['user1'])])

    agrees = _evaluate(monkeypatch, configuration, {'VALUE_VALIDATION': 'user1'})
    disagrees = _evaluate(monkeypatch, configuration, {'VALUE_VALIDATION': 'user2'})

    assert agrees['resolution']['result'] is True
    assert disagrees['resolution']['result'] is False
    assert 'does not agree' in disagrees['resolution']['reason']


def test_evaluate_missing_input_reports_reason(monkeypatch) -> None:
    result = _evaluate(monkeypatch, _configuration(strategies=[_strategy()]))

    assert result['resolution']['result'] is False
    assert 'did not receive any input' in result['resolution']['reason']


def test_evaluate_ignores_inactive_strategy(monkeypatch) -> None:
    result = _evaluate(monkeypatch, _configuration(strategies=[_strategy(activated=False)]))

    assert result['resolution']['result'] is True


def test_evaluate_payload_object_is_serialized(monkeypatch) -> None:
    configuration = _configuration(strategies=[
        _strategy('PAYLOAD_VALIDATION', 'HAS_ONE', ['user.login'])])

    result = _evaluate(monkeypatch, configuration, {'PAYLOAD_VALIDATION': {'user': {'login': 'a'}}})

    assert result['resolution']['result'] is True


def test_evaluate_relay_is_ignored_and_noted(monkeypatch) -> None:
    relay = {'type': 'VALIDATION', 'method': 'GET', 'endpoint': 'x', 'description': None, 'activated': True}

    result = _evaluate(monkeypatch, _configuration(relay=relay))

    assert result['resolution']['result'] is True
    assert 'relay is enabled and was not evaluated' in result['resolution']['reason']


def test_evaluate_rejects_unknown_strategy_type(monkeypatch) -> None:
    with pytest.raises(ValueError, match='Unknown strategy type'):
        _evaluate(monkeypatch, _configuration(), {'BOGUS': 'x'})

def test_evaluate_reports_sdk_resolution_error(monkeypatch) -> None:
    def _raise(*_args, **_kwargs):
        raise LocalCriteriaError("Config with key 'MY_FLAG' not found in the snapshot")

    monkeypatch.setattr(flag_evaluator.Resolver, 'check_criteria', _raise)

    result = _evaluate(monkeypatch, _configuration())

    assert result['resolution']['result'] is None
    assert result['resolution']['reason'].startswith('Could not evaluate:')


@pytest.mark.parametrize('key, domain, message', [('', 'Main', 'key is required'), ('MY_FLAG', '', 'domain is required')])
def test_evaluate_requires_key_and_domain(key, domain, message) -> None:
    with pytest.raises(RequiredParameterError, match=message):
        asyncio.run(switcher_tools.evaluate_feature_flag(key, domain))
