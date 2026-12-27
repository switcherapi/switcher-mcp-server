"""Async API client for Switcher MCP tools."""

from __future__ import annotations

import json
import os
import ssl
import asyncio
from typing import Any, Awaitable, Callable

import httpx

from switcher_mcp_server.errors import RequiredParameterError
from switcher_mcp_server.graphql_queries import CONFIG_KEY_LOOKUP_QUERY
from switcher_mcp_server.oauth_client import (
    DEFAULT_SWITCHER_API_URL,
    SwitcherAuthorizationError,
    SwitcherAuthorizationRequiredError,
    SwitcherOAuthClient,
)

CERT_PATH_ENV = 'SWITCHER_API_CERT_PATH'
INTERNAL_URL_ENV = 'SWITCHER_API_INTERNAL_URL'
GRAPHQL_PATH = '/adm-graphql'
GROUPS_PAGE_SIZE = 50
MAX_GROUP_PAGES = 100


def _build_verify(cert_path: str | None = None) -> bool | ssl.SSLContext:
    """Build the httpx ``verify`` value for the outbound Switcher API connection.

    When no custom certificate is configured, fall back to the default certificate
    verification. When one is provided (matching the certificate used to terminate TLS
    on this server's own uvicorn instance), build an ``SSLContext`` that trusts it so the
    Switcher API connection is verified under the same certification.
    """

    cert_path = cert_path or os.getenv(CERT_PATH_ENV)
    if not cert_path:
        return True

    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=cert_path)
    return context


def normalize_config_key(key: str) -> str:
    """Mirror the API key normalization: upper-case, spaces to underscores, trimmed."""

    return key.upper().replace(' ', '_').strip()


class SwitcherApiError(RuntimeError):
    """Raised when a Switcher API request fails."""

    def __init__(self, message: str, *, status_code: int | None = None, response_body: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class SwitcherApiClient:
    """Authenticated async wrapper around the Switcher API context endpoints."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        token_provider: Callable[[], Awaitable[str]] | None = None,
        oauth_client: SwitcherOAuthClient | None = None,
        base_url: str | None = None,
        timeout: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
        request_token_getter: Callable[[], str | None] | None = None,
        cert_path: str | None = None,
    ) -> None:
        self._request_token_getter = request_token_getter
        owns_oauth_client = token_provider is None and oauth_client is None and request_token_getter is None
        if owns_oauth_client:
            oauth_client = SwitcherOAuthClient(base_url=base_url)

        self._oauth_client = oauth_client
        self._owns_oauth_client = owns_oauth_client
        if token_provider is None and request_token_getter is not None:
            token_provider = self._request_token_provider
        elif token_provider is None and oauth_client is not None:
            token_provider = oauth_client.get_valid_access_token

        self._token_provider = token_provider
        resolved_url = (
            base_url
            or os.getenv(INTERNAL_URL_ENV)
            or os.getenv('SWITCHER_API_URL', DEFAULT_SWITCHER_API_URL)
        )
        self._base_url = resolved_url.rstrip('/')
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(
            base_url=self._base_url, timeout=timeout, verify=_build_verify(cert_path)
        )

    async def aclose(self) -> None:
        """Close the owned HTTP resources."""

        if self._owns_http_client:
            await self._http_client.aclose()

        if self._owns_oauth_client and self._oauth_client is not None:
            await self._oauth_client.aclose()

    async def list_domains(self) -> list[dict[str, Any]]:
        """List domains directly owned by the authenticated user."""

        return await self._request_json('GET', '/domain')

    async def list_domain_collaborations(self) -> list[dict[str, Any]]:
        """List domains accessible through team collaboration."""

        return await self._request_json('GET', '/domain/collaboration')

    async def list_environments(self, domain_id: str) -> list[dict[str, Any]]:
        """List environments for the given Switcher domain identifier."""

        return await self._request_json('GET', '/environment', params={'domain': domain_id})

    async def list_groups(self, domain_id: str, *, page_size: int = GROUPS_PAGE_SIZE) -> list[dict[str, Any]]:
        """List all groups of a domain, paging with limit/skip since the API returns no page metadata."""

        groups: list[dict[str, Any]] = []
        for page in range(MAX_GROUP_PAGES):
            batch = await self._request_json(
                'GET',
                '/groupconfig',
                params={'domain': domain_id, 'limit': str(page_size), 'skip': str(page * page_size)},
            )
            groups.extend(batch)
            if len(batch) < page_size:
                break

        return groups

    async def resolve_group(self, domain_id: str, group_name: str) -> dict[str, Any] | None:
        """Find a group of the domain by exact name, or return None when it does not exist."""

        if not group_name:
            raise RequiredParameterError('group')

        matches = [group for group in await self.list_groups(domain_id) if group.get('name') == group_name.strip()]
        return matches[0] if matches else None

    async def find_component(self, domain_id: str, component_name: str) -> dict[str, Any] | None:
        """Find a component of the domain by name (case-insensitive), or return None when it does not exist."""

        if not component_name:
            raise RequiredParameterError('component')

        components = await self._request_json(
            'GET', '/component', params={'domain': domain_id, 'name': component_name}
        )
        return components[0] if components else None

    async def find_config_key(self, domain_id: str, key: str) -> dict[str, Any] | None:
        """Find a config by key across the whole domain using the key normalization applied by the API."""

        if not key:
            raise RequiredParameterError('key')

        data = await self.graphql(CONFIG_KEY_LOOKUP_QUERY, {'domain': domain_id, 'key': normalize_config_key(key)})
        configuration = data.get('configuration')
        if not isinstance(configuration, dict):
            return None

        return next(iter(configuration.get('config') or []), None)

    async def create_group(
        self, domain_id: str, name: str, description: str | None = None
    ) -> dict[str, Any]:
        """Create a group in the domain."""

        body = {'domain': domain_id, 'name': name}
        if description:
            body['description'] = description

        return await self._request_json('POST', '/groupconfig/create', body=body)

    async def create_config(self, group_id: str, key: str, description: str | None = None) -> dict[str, Any]:
        """Create a config (feature flag) in the group."""

        body = {'group': group_id, 'key': key}
        if description:
            body['description'] = description

        return await self._request_json('POST', '/config/create', body=body)

    async def add_component(self, config_id: str, component_id: str) -> dict[str, Any]:
        """Attach a component to a config."""

        return await self._request_json(
            'PATCH', f'/config/addComponent/{config_id}', body={'component': component_id}
        )

    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a GraphQL query against the admin GraphQL API and return its ``data`` payload."""

        payload = await self._request_json(
            'POST', GRAPHQL_PATH, body={'query': query, 'variables': variables or {}}
        )
        if not isinstance(payload, dict):
            raise SwitcherApiError('Switcher GraphQL response was not a JSON object.', response_body=str(payload))

        errors = payload.get('errors')
        if errors:
            messages = '; '.join(
                str(error.get('message', error)) if isinstance(error, dict) else str(error) for error in errors
            )
            raise SwitcherApiError(
                f'Switcher GraphQL query failed: {messages}',
                status_code=200,
                response_body=json.dumps(errors),
            )

        return payload.get('data') or {}

    async def resolve_domain_id(self, domain_name: str) -> str:
        """Resolve a domain name to its id among owned and collaborative domains (exact match)."""

        if not domain_name:
            raise RequiredParameterError('domain')

        matches: dict[str, dict[str, Any]] = {}
        for domain in [*await self.list_domains(), *await self.list_domain_collaborations()]:
            if domain.get('name') == domain_name and domain.get('_id') is not None:
                matches[str(domain['_id'])] = domain

        if not matches:
            raise SwitcherApiError(f"Domain '{domain_name}' was not found or is not accessible.", status_code=404)

        if len(matches) > 1:
            raise SwitcherApiError(
                f"Domain name '{domain_name}' is ambiguous; it matches {len(matches)} accessible domains.",
                status_code=409,
            )

        return next(iter(matches))

    async def _request_token_provider(self) -> str:
        """Return the bearer token sent by the MCP client; never opens a local browser."""

        token = await asyncio.to_thread(self._request_token_getter) if self._request_token_getter else None
        if not token:
            raise SwitcherApiError(
                'The MCP request did not carry a Switcher access token. '
                'Authorize the MCP client against this server and retry.',
                status_code=401,
            )

        return token

    async def _get_token_with_recovery(self) -> str:
        """Fetch a token, transparently running the browser authorization flow if needed."""

        try:
            return await self._token_provider() # type: ignore
        except SwitcherAuthorizationRequiredError:
            if self._oauth_client is None:
                raise  # no oauth client to recover with (e.g. tests using a bare token_provider)

            try:
                return await self._oauth_client.authorize_if_needed()
            except SwitcherAuthorizationError as error:
                raise SwitcherApiError(
                    f'Switcher authorization was not completed: {error}. '
                    'Retry the tool call to reopen the consent screen.'
                ) from error

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        access_token = await self._get_token_with_recovery()
        response = await self._http_client.request(
            method,
            path,
            params=params,
            json=body,
            headers={'Authorization': f'Bearer {access_token}'},
        )

        if response.status_code == 401 and self._oauth_client is not None:
            # The cached access token looked valid locally (not yet expired) but the API
            # rejected it, which typically means consent was revoked server-side. Invalidate
            # the cached token so the next attempt is forced to refresh or re-run the
            # interactive consent flow, then retry the request once.
            self._oauth_client.invalidate_access_token()
            access_token = await self._get_token_with_recovery()
            response = await self._http_client.request(
                method,
                path,
                params=params,
                json=body,
                headers={'Authorization': f'Bearer {access_token}'},
            )

        if response.is_error:
            response_body = response.text.strip() or '<empty response body>'
            message = (
                f'Switcher API request failed for {method} {path}: '
                f'HTTP {response.status_code} returned {response_body}'
            )
            if response.status_code == 401 and self._request_token_getter is not None:
                message += ' The access token was rejected; re-authorize the MCP client and retry.'
            raise SwitcherApiError(
                message,
                status_code=response.status_code,
                response_body=response_body,
            )

        try:
            return response.json()
        except ValueError as error:
            raise SwitcherApiError(
                f'Switcher API response for {method} {path} was not valid JSON.',
                status_code=response.status_code,
                response_body=response.text,
            ) from error
