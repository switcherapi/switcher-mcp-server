"""Tests for the Switcher API client."""

from __future__ import annotations

import asyncio
import json
import ssl
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from switcher_mcp_server.api_client import CERT_PATH_ENV, SwitcherApiClient, SwitcherApiError, _build_verify
from switcher_mcp_server.errors import RequiredParameterError
from switcher_mcp_server.oauth_client import SwitcherAuthorizationError, SwitcherAuthorizationRequiredError


async def _static_token_provider() -> str:
    return 'access-token'


def test_list_domains_returns_json_payload(httpx_mock) -> None:
    """Owned domains should be returned as parsed JSON."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/domain',
        json=[{'_id': 'domain-1', 'name': 'Main Domain'}],
    )

    try:
        domains = asyncio.run(client.list_domains())
        assert domains == [{'_id': 'domain-1', 'name': 'Main Domain'}]
    finally:
        asyncio.run(client.aclose())


def test_list_domain_collaborations_returns_json_payload(httpx_mock) -> None:
    """Collaborative domains should be returned as parsed JSON."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/domain/collaboration',
        json=[{'_id': 'domain-2', 'name': 'Shared Domain'}],
    )

    try:
        domains = asyncio.run(client.list_domain_collaborations())
        assert domains == [{'_id': 'domain-2', 'name': 'Shared Domain'}]
    finally:
        asyncio.run(client.aclose())


def test_list_environments_passes_domain_id_query_parameter(httpx_mock) -> None:
    """Environment listing should include the selected domain id."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/environment?domain=domain-1',
        json=[{'_id': 'env-1', 'name': 'default'}],
    )

    try:
        environments = asyncio.run(client.list_environments('domain-1'))
        assert environments == [{'_id': 'env-1', 'name': 'default'}]
    finally:
        asyncio.run(client.aclose())


def test_list_groups_pages_with_limit_and_skip_until_short_page(httpx_mock) -> None:
    """Group listing should request further pages until one returns fewer items than the limit."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/groupconfig?domain=domain-1&limit=2&skip=0',
        json=[{'_id': 'g1'}, {'_id': 'g2'}],
    )
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/groupconfig?domain=domain-1&limit=2&skip=2',
        json=[{'_id': 'g3'}],
    )

    try:
        groups = asyncio.run(client.list_groups('domain-1', page_size=2))
        assert [group['_id'] for group in groups] == ['g1', 'g2', 'g3']
    finally:
        asyncio.run(client.aclose())


def test_list_groups_stops_after_empty_page_when_total_is_multiple_of_page_size(httpx_mock) -> None:
    """A full last page requires one more request that returns an empty list."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/groupconfig?domain=domain-1&limit=1&skip=0',
        json=[{'_id': 'g1'}],
    )
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/groupconfig?domain=domain-1&limit=1&skip=1',
        json=[],
    )

    try:
        assert asyncio.run(client.list_groups('domain-1', page_size=1)) == [{'_id': 'g1'}]
    finally:
        asyncio.run(client.aclose())


def test_list_groups_stops_at_max_pages_when_pages_are_always_full(httpx_mock, monkeypatch) -> None:
    """The safety cap should end paging even if every page is full."""

    monkeypatch.setattr('switcher_mcp_server.api_client.MAX_GROUP_PAGES', 2)
    client = SwitcherApiClient(token_provider=_static_token_provider)
    for skip, group_id in ((0, 'g1'), (1, 'g2')):
        httpx_mock.add_response(
            method='GET',
            url=f'http://127.0.0.1:3000/groupconfig?domain=domain-1&limit=1&skip={skip}',
            json=[{'_id': group_id}],
        )

    try:
        groups = asyncio.run(client.list_groups('domain-1', page_size=1))
        assert [group['_id'] for group in groups] == ['g1', 'g2']
    finally:
        asyncio.run(client.aclose())


def test_api_client_raises_switcher_api_error_for_non_success_responses(httpx_mock) -> None:
    """Non-2xx responses should raise a descriptive API error."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/domain',
        status_code=401,
        json={'error': 'unauthorized'},
    )

    try:
        with pytest.raises(SwitcherApiError, match='HTTP 401'):
            asyncio.run(client.list_domains())
    finally:
        asyncio.run(client.aclose())


def test_api_client_without_oauth_client_propagates_authorization_required(httpx_mock) -> None:
    """A bare token_provider with no oauth_client must keep failing fast on missing auth."""

    token_provider = AsyncMock(side_effect=SwitcherAuthorizationRequiredError('no token'))
    client = SwitcherApiClient(token_provider=token_provider)

    try:
        with pytest.raises(SwitcherAuthorizationRequiredError):
            asyncio.run(client.list_domains())
    finally:
        asyncio.run(client.aclose())


def test_api_client_recovers_via_oauth_client_authorize_if_needed(httpx_mock) -> None:
    """When the token provider needs fresh auth, the client should run authorize_if_needed() and retry."""

    token_provider = AsyncMock(side_effect=SwitcherAuthorizationRequiredError('no token'))
    oauth_client = AsyncMock()
    oauth_client.authorize_if_needed = AsyncMock(return_value='recovered-access-token')

    client = SwitcherApiClient(token_provider=token_provider, oauth_client=oauth_client)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/domain',
        json=[{'_id': 'domain-1', 'name': 'Main Domain'}],
    )

    try:
        domains = asyncio.run(client.list_domains())

        assert domains == [{'_id': 'domain-1', 'name': 'Main Domain'}]
        oauth_client.authorize_if_needed.assert_awaited_once()
    finally:
        asyncio.run(client.aclose())


def test_api_client_retries_once_after_401_by_invalidating_cached_token(httpx_mock) -> None:
    """A 401 from the API (e.g. revoked consent) should invalidate the token and retry once."""

    token_provider = AsyncMock(side_effect=['stale-access-token', 'fresh-access-token'])
    oauth_client = AsyncMock()
    oauth_client.invalidate_access_token = lambda: None

    client = SwitcherApiClient(token_provider=token_provider, oauth_client=oauth_client)
    httpx_mock.add_response(method='GET', url='http://127.0.0.1:3000/domain', status_code=401)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/domain',
        json=[{'_id': 'domain-1', 'name': 'Main Domain'}],
    )

    try:
        domains = asyncio.run(client.list_domains())

        assert domains == [{'_id': 'domain-1', 'name': 'Main Domain'}]
        assert token_provider.await_count == 2
    finally:
        asyncio.run(client.aclose())


def test_api_client_does_not_retry_401_when_second_attempt_also_fails(httpx_mock) -> None:
    """If consent is still missing after re-auth, the second 401 should surface as an error."""

    token_provider = AsyncMock(side_effect=['stale-access-token', 'still-invalid-token'])
    oauth_client = AsyncMock()
    oauth_client.invalidate_access_token = lambda: None

    client = SwitcherApiClient(token_provider=token_provider, oauth_client=oauth_client)
    httpx_mock.add_response(method='GET', url='http://127.0.0.1:3000/domain', status_code=401)
    httpx_mock.add_response(method='GET', url='http://127.0.0.1:3000/domain', status_code=401)

    try:
        with pytest.raises(SwitcherApiError, match='HTTP 401'):
            asyncio.run(client.list_domains())
        assert token_provider.await_count == 2
    finally:
        asyncio.run(client.aclose())


def test_api_client_wraps_authorization_timeout_as_api_error(httpx_mock) -> None:
    """A failed/timed-out interactive authorization should surface as a SwitcherApiError."""

    token_provider = AsyncMock(side_effect=SwitcherAuthorizationRequiredError('no token'))
    oauth_client = AsyncMock()
    oauth_client.authorize_if_needed = AsyncMock(side_effect=SwitcherAuthorizationError('timed out'))

    client = SwitcherApiClient(token_provider=token_provider, oauth_client=oauth_client)

    try:
        with pytest.raises(SwitcherApiError, match='Switcher authorization was not completed'):
            asyncio.run(client.list_domains())
    finally:
        asyncio.run(client.aclose())


def _write_valid_credentials(path) -> None:
    path.write_text(
        json.dumps(
            {
                'client_id': 'client-1',
                'redirect_uri': 'http://127.0.0.1:5555/callback',
                'access_token': 'stored-token',
                'refresh_token': 'refresh-token',
                'expires_at': (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }
        ),
        encoding='utf-8',
    )


def test_api_client_defaults_to_owned_oauth_client_and_closes_it(httpx_mock, monkeypatch, tmp_path) -> None:
    """Without injected auth, the client builds its own OAuth client using stored credentials."""

    credentials_path = tmp_path / 'credentials.json'
    _write_valid_credentials(credentials_path)
    monkeypatch.setenv('SWITCHER_MCP_CREDENTIALS_PATH', str(credentials_path))
    monkeypatch.setenv('SWITCHER_API_URL', 'http://switcher.test/')
    httpx_mock.add_response(
        method='GET',
        url='http://switcher.test/domain',
        match_headers={'Authorization': 'Bearer stored-token'},
        json=[],
    )

    client = SwitcherApiClient()
    try:
        assert asyncio.run(client.list_domains()) == []
    finally:
        asyncio.run(client.aclose())


def test_api_client_does_not_close_injected_http_client(httpx_mock) -> None:
    """Injected HTTP clients stay open after aclose()."""

    http_client = httpx.AsyncClient(base_url='http://127.0.0.1:3000')
    client = SwitcherApiClient(token_provider=_static_token_provider, http_client=http_client)
    httpx_mock.add_response(method='GET', url='http://127.0.0.1:3000/domain', json=[])

    try:
        asyncio.run(client.list_domains())
        asyncio.run(client.aclose())
        assert not http_client.is_closed
    finally:
        asyncio.run(http_client.aclose())


def test_api_client_raises_when_response_is_not_json(httpx_mock) -> None:
    """Successful responses with a non-JSON body should raise a descriptive API error."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(method='GET', url='http://127.0.0.1:3000/domain', content=b'<html>')

    try:
        with pytest.raises(SwitcherApiError, match='not valid JSON') as error_info:
            asyncio.run(client.list_domains())
        assert error_info.value.status_code == 200
    finally:
        asyncio.run(client.aclose())


def test_build_verify_defaults_to_true_without_a_cert(monkeypatch) -> None:
    """With no cert configured (argument or env var), verification uses the default CA bundle."""

    monkeypatch.delenv(CERT_PATH_ENV, raising=False)
    assert _build_verify() is True


def test_build_verify_returns_ssl_context_for_explicit_cert_path(monkeypatch) -> None:
    """An explicit cert path builds an SSLContext pinned to that certificate."""

    monkeypatch.delenv(CERT_PATH_ENV, raising=False)
    seen_certfiles = []

    def fake_load_cert_chain(self, certfile=None, keyfile=None, password=None):  # noqa: ANN001
        seen_certfiles.append(certfile)

    monkeypatch.setattr(ssl.SSLContext, 'load_cert_chain', fake_load_cert_chain)

    context = _build_verify('/etc/certs/ca.crt')

    assert isinstance(context, ssl.SSLContext)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert seen_certfiles == ['/etc/certs/ca.crt']


def test_build_verify_falls_back_to_env_var_cert_path(monkeypatch) -> None:
    """When no explicit cert path is passed, the env var is used instead."""

    monkeypatch.setenv(CERT_PATH_ENV, '/etc/certs/env.crt')
    seen_certfiles = []
    monkeypatch.setattr(
        ssl.SSLContext,
        'load_cert_chain',
        lambda self, certfile=None, keyfile=None, password=None: seen_certfiles.append(certfile),
    )

    context = _build_verify()

    assert isinstance(context, ssl.SSLContext)
    assert seen_certfiles == ['/etc/certs/env.crt']


def test_api_client_uses_cert_path_to_build_owned_http_client(monkeypatch) -> None:
    """The client builds its own http client with verify derived from the given cert path."""

    captured = {}

    class _FakeAsyncClient:
        def __init__(self, *, base_url, timeout, verify):  # noqa: ANN001
            captured['verify'] = verify
            self.base_url = base_url
            self.timeout = timeout

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, 'AsyncClient', _FakeAsyncClient)
    monkeypatch.setattr(
        ssl.SSLContext,
        'load_cert_chain',
        lambda self, certfile=None, keyfile=None, password=None: None,
    )

    client = SwitcherApiClient(token_provider=_static_token_provider, cert_path='/etc/certs/ca.crt')
    try:
        assert isinstance(captured['verify'], ssl.SSLContext)
    finally:
        asyncio.run(client.aclose())


def test_api_client_prefers_internal_url_and_oauth_keeps_public_url(monkeypatch) -> None:
    """Tool requests use the internal URL while an owned OAuth client keeps the public URL."""

    monkeypatch.setenv('SWITCHER_API_URL', 'https://public.example/api')
    monkeypatch.setenv('SWITCHER_API_INTERNAL_URL', 'http://internal:3000/')

    client = SwitcherApiClient()

    assert client._base_url == 'http://internal:3000'
    assert str(client._http_client.base_url).rstrip('/') == 'http://internal:3000'
    assert client._oauth_client is not None
    assert client._oauth_client.base_url == 'https://public.example/api'
    asyncio.run(client.aclose())


def test_api_client_falls_back_to_public_url_without_internal_url(monkeypatch) -> None:
    """Without an internal URL, behavior is unchanged."""

    monkeypatch.setenv('SWITCHER_API_URL', 'https://public.example/api')
    monkeypatch.delenv('SWITCHER_API_INTERNAL_URL', raising=False)

    client = SwitcherApiClient(token_provider=_static_token_provider)

    assert client._base_url == 'https://public.example/api'
    asyncio.run(client.aclose())


def test_api_client_base_url_argument_overrides_internal_url(monkeypatch) -> None:
    """The constructor argument keeps the highest precedence."""

    monkeypatch.setenv('SWITCHER_API_INTERNAL_URL', 'http://internal:3000')

    client = SwitcherApiClient(token_provider=_static_token_provider, base_url='http://explicit:1')

    assert client._base_url == 'http://explicit:1'
    asyncio.run(client.aclose())


def _run(client, coroutine):
    try:
        return asyncio.run(coroutine)
    finally:
        asyncio.run(client.aclose())


def test_resolve_group_matches_exact_name_or_returns_none(httpx_mock) -> None:
    """Group lookup should be an exact name match and return None when absent."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/groupconfig?domain=domain-1&limit=50&skip=0',
        json=[{'_id': 'g1', 'name': 'Release'}, {'_id': 'g2', 'name': 'Release 2'}],
        is_reusable=True,
    )

    assert _run(client, client.resolve_group('domain-1', ' Release ')) == {'_id': 'g1', 'name': 'Release'}
    client = SwitcherApiClient(token_provider=_static_token_provider)
    assert _run(client, client.resolve_group('domain-1', 'release')) is None


def test_find_component_queries_by_name(httpx_mock) -> None:
    """Component lookup should pass domain and name and return the first match or None."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='GET',
        url='http://127.0.0.1:3000/component?domain=domain-1&name=Web',
        json=[{'_id': 'c1', 'name': 'web'}],
    )
    httpx_mock.add_response(
        method='GET', url='http://127.0.0.1:3000/component?domain=domain-1&name=Nope', json=[]
    )

    assert _run(client, client.find_component('domain-1', 'Web')) == {'_id': 'c1', 'name': 'web'}
    client = SwitcherApiClient(token_provider=_static_token_provider)
    assert _run(client, client.find_component('domain-1', 'Nope')) is None


def test_find_config_key_normalizes_key_and_handles_missing(httpx_mock) -> None:
    """Key lookup should send the API-normalized key and treat empty results as not found."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='POST',
        url='http://127.0.0.1:3000/adm-graphql',
        json={'data': {'configuration': {'config': [{'_id': 'cfg-1', 'key': 'MY_FLAG'}]}}},
    )
    httpx_mock.add_response(
        method='POST', url='http://127.0.0.1:3000/adm-graphql', json={'data': {'configuration': []}}
    )

    assert _run(client, client.find_config_key('domain-1', 'my flag')) == {'_id': 'cfg-1', 'key': 'MY_FLAG'}
    sent = json.loads(httpx_mock.get_requests()[0].content)
    assert sent['variables'] == {'domain': 'domain-1', 'key': 'MY_FLAG'}
    client = SwitcherApiClient(token_provider=_static_token_provider)
    assert _run(client, client.find_config_key('domain-1', 'other')) is None


def test_write_calls_send_expected_requests(httpx_mock) -> None:
    """Group, config and component write calls should hit the expected endpoints with the expected bodies."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(method='POST', url='http://127.0.0.1:3000/groupconfig/create', json={'_id': 'g1'})
    httpx_mock.add_response(method='POST', url='http://127.0.0.1:3000/config/create', json={'_id': 'cfg-1'})
    httpx_mock.add_response(
        method='PATCH', url='http://127.0.0.1:3000/config/addComponent/cfg-1', json={'_id': 'cfg-1'}
    )

    async def scenario():
        await client.create_group('domain-1', 'Release', 'Release flags')
        await client.create_config('g1', 'MY_FLAG', 'desc')
        await client.add_component('cfg-1', 'c1')

    _run(client, scenario())
    bodies = [json.loads(request.content) for request in httpx_mock.get_requests()]
    assert bodies == [
        {'domain': 'domain-1', 'name': 'Release', 'description': 'Release flags'},
        {'group': 'g1', 'key': 'MY_FLAG', 'description': 'desc'},
        {'component': 'c1'},
    ]


def test_write_call_surfaces_insufficient_scope(httpx_mock) -> None:
    """A 403 insufficient_scope response should surface as a SwitcherApiError with the status code."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(
        method='POST',
        url='http://127.0.0.1:3000/config/create',
        status_code=403,
        json={'error': 'insufficient_scope'},
    )

    with pytest.raises(SwitcherApiError, match='insufficient_scope') as error_info:
        _run(client, client.create_config('g1', 'MY_FLAG'))

    assert error_info.value.status_code == 403


@pytest.mark.parametrize(
    ('method', 'args', 'parameter'),
    [
        ('resolve_group', ('domain-1', ''), 'group'),
        ('find_component', ('domain-1', ''), 'component'),
        ('find_config_key', ('domain-1', ''), 'key'),
    ],
)
def test_lookups_require_their_parameter_without_calling_the_api(httpx_mock, method, args, parameter) -> None:
    """Lookups should fail fast on an empty required parameter and not issue any request."""

    client = SwitcherApiClient(token_provider=_static_token_provider)

    with pytest.raises(RequiredParameterError, match=parameter):
        _run(client, getattr(client, method)(*args))

    assert not httpx_mock.get_requests()


def test_create_group_omits_description_when_not_provided(httpx_mock) -> None:
    """A group created without a description should not send an empty description."""

    client = SwitcherApiClient(token_provider=_static_token_provider)
    httpx_mock.add_response(method='POST', url='http://127.0.0.1:3000/groupconfig/create', json={'_id': 'g1'})

    _run(client, client.create_group('domain-1', 'Release'))

    assert json.loads(httpx_mock.get_requests()[0].content) == {'domain': 'domain-1', 'name': 'Release'}