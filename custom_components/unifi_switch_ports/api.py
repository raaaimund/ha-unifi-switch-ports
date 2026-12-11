"""Client for the UniFi Network API, authenticated with an API key."""

from __future__ import annotations

import asyncio
import json
import socket
from http import HTTPStatus
from typing import Any

import aiohttp

from .const import LOGGER

REQUEST_TIMEOUT = 20

# Consoles occasionally answer with an empty or truncated body, drop the
# connection or return a gateway error while busy. Such requests are retried a
# few times before the poll fails. Timeouts and unreachable hosts are not.
RETRIES = 2
RETRY_DELAY = 1
RETRY_STATUSES = frozenset(
    {
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
    }
)

# UniFi OS consoles (UDM, UCG, UniFi OS Server, ...) serve the Network API
# below /proxy/network, a standalone Network Application serves it at the root.
PATH_PREFIXES = ("/proxy/network", "")


class UnifiApiError(Exception):
    """General UniFi API error."""


class UnifiApiConnectionError(UnifiApiError):
    """The controller cannot be reached."""


class UnifiApiAuthenticationError(UnifiApiError):
    """The API key was rejected."""


class UnifiApiSiteNotFoundError(UnifiApiError):
    """The site does not exist on the controller."""


class UnifiNetworkClient:
    """Read-only client for the UniFi Network API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        api_key: str,
    ) -> None:
        """
        Initialize the client.

        TLS verification is configured on the session (verify_ssl of
        async_get_clientsession).
        """
        self._session = session
        self._url = url.rstrip("/")
        self._api_key = api_key
        self._prefix: str | None = None

    async def async_get_sites(self) -> list[dict[str, Any]]:
        """Return the sites the API key has access to."""
        return await self._request("/api/self/sites")

    async def async_get_devices(self, site: str) -> list[dict[str, Any]]:
        """Return all adopted devices of a site, including their port tables."""
        return await self._request(f"/api/s/{site}/stat/device")

    async def async_get_clients(self, site: str) -> list[dict[str, Any]]:
        """Return the currently connected clients of a site."""
        return await self._request(f"/api/s/{site}/stat/sta")

    async def _request(self, path: str) -> list[dict[str, Any]]:
        """GET a classic API endpoint and return its data list."""
        if self._prefix is not None:
            return await self._get(self._prefix + path)
        # Detect whether this is a UniFi OS console or a standalone application.
        for prefix in PATH_PREFIXES:
            try:
                data = await self._get(prefix + path)
            except _NotFoundError:
                continue
            self._prefix = prefix
            return data
        msg = f"No UniFi Network API found at {self._url}"
        raise UnifiApiConnectionError(msg)

    async def _get(self, path: str) -> list[dict[str, Any]]:
        for _ in range(RETRIES):
            try:
                return await self._get_once(path)
            except _TransientError as err:
                LOGGER.debug("Retrying %s: %s", path, err)
                await asyncio.sleep(RETRY_DELAY)
        return await self._get_once(path)

    async def _get_once(self, path: str) -> list[dict[str, Any]]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                response = await self._session.get(
                    self._url + path,
                    headers={"X-API-KEY": self._api_key, "Accept": "application/json"},
                )
                if response.status == HTTPStatus.NOT_FOUND:
                    raise _NotFoundError
                text = await response.text()
        except TimeoutError as err:
            msg = f"Timeout connecting to {self._url}"
            raise UnifiApiConnectionError(msg) from err
        except (aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError) as err:
            msg = f"Error connecting to {self._url}: {err}"
            raise _TransientError(msg) from err
        except (aiohttp.ClientError, socket.gaierror, ValueError) as err:
            msg = f"Error connecting to {self._url}: {err}"
            raise UnifiApiConnectionError(msg) from err

        status = response.status
        if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            body = _parse(text)
            meta = body.get("meta", {}) if isinstance(body, dict) else {}
            if meta.get("msg") == "api.err.NoSiteContext":
                msg = "Unknown site"
                raise UnifiApiSiteNotFoundError(msg)
            msg = "Invalid API key"
            raise UnifiApiAuthenticationError(msg)
        if status in RETRY_STATUSES:
            msg = f"UniFi API error {status} from {self._url}"
            raise _TransientError(msg)
        try:
            body = json.loads(text)
        except ValueError as err:
            msg = f"Invalid response from {self._url} (HTTP {status}): {err}"
            if status >= HTTPStatus.BAD_REQUEST:
                raise UnifiApiError(msg) from err
            raise _TransientError(msg) from err

        meta = body.get("meta", {}) if isinstance(body, dict) else {}
        if meta.get("msg") == "api.err.NoSiteContext":
            msg = "Unknown site"
            raise UnifiApiSiteNotFoundError(msg)
        if status >= HTTPStatus.BAD_REQUEST or meta.get("rc") != "ok":
            msg = f"UniFi API error {status}: {meta.get('msg', body)}"
            raise UnifiApiError(msg)
        return body.get("data", [])


def _parse(text: str) -> Any:
    """Return the decoded JSON body, or None if it is not JSON."""
    try:
        return json.loads(text)
    except ValueError:
        return None


class _TransientError(UnifiApiConnectionError):
    """A failure that is likely gone when the request is repeated."""


class _NotFoundError(Exception):
    """The endpoint does not exist below this path prefix."""
