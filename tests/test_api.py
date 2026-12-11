"""Tests for the UniFi Network API client."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.unifi_switch_ports.api import (
    RETRIES,
    UnifiApiAuthenticationError,
    UnifiApiConnectionError,
    UnifiApiError,
    UnifiNetworkClient,
)

from .conftest import API, URL

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )

DEVICES = f"{API}/s/default/stat/device"
OK = {"meta": {"rc": "ok"}, "data": [{"mac": "aa:bb"}]}


@pytest.fixture(autouse=True)
def no_retry_delay() -> Any:
    """Retry without waiting."""
    with patch("custom_components.unifi_switch_ports.api.RETRY_DELAY", 0):
        yield


def _client(hass: HomeAssistant) -> UnifiNetworkClient:
    client = UnifiNetworkClient(async_get_clientsession(hass), URL, "secret-key")
    client._prefix = "/proxy/network"
    return client


def _responses(aioclient_mock: AiohttpClientMocker, *responses: Any) -> list[str]:
    """Answer the device endpoint with the given responses, one per request."""
    pending = list(responses)

    async def side_effect(method: str, url: Any, _data: Any) -> Any:
        response = pending.pop(0)
        if isinstance(response, Exception):
            raise response
        status, text = response
        return AiohttpClientMockResponse(method, url, status=status, text=text)

    aioclient_mock.get(DEVICES, side_effect=side_effect)
    return pending


@pytest.mark.parametrize(
    "failure",
    [
        (HTTPStatus.OK, ""),
        (HTTPStatus.OK, '{"meta": {"rc": "ok"}, "data": [{"mac": '),
        (HTTPStatus.BAD_GATEWAY, "<html>Bad Gateway</html>"),
        (HTTPStatus.SERVICE_UNAVAILABLE, ""),
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientPayloadError("truncated"),
    ],
)
async def test_transient_failure_is_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, failure: Any
) -> None:
    """Empty or truncated bodies, gateway errors and dropped connections retry."""
    pending = _responses(aioclient_mock, failure, (HTTPStatus.OK, json.dumps(OK)))
    assert await _client(hass).async_get_devices("default") == OK["data"]
    assert pending == []


async def test_retries_give_up(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """After the retries the error is raised."""
    _responses(aioclient_mock, *[(HTTPStatus.OK, "")] * (RETRIES + 1))
    with pytest.raises(UnifiApiConnectionError, match="Invalid response"):
        await _client(hass).async_get_devices("default")
    assert aioclient_mock.call_count == RETRIES + 1


async def test_unreachable_is_not_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A timeout fails at once, without retries."""
    aioclient_mock.get(DEVICES, exc=TimeoutError)
    with pytest.raises(UnifiApiConnectionError, match="Timeout"):
        await _client(hass).async_get_devices("default")
    assert aioclient_mock.call_count == 1


async def test_http_error_without_json(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An HTTP error with a non-JSON body reports the status, not a JSON error."""
    _responses(aioclient_mock, (HTTPStatus.INTERNAL_SERVER_ERROR, "<html>oops</html>"))
    with pytest.raises(UnifiApiError, match="HTTP 500") as err:
        await _client(hass).async_get_devices("default")
    assert not isinstance(err.value, UnifiApiConnectionError)
    assert aioclient_mock.call_count == 1


async def test_unauthorized_without_json(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 401 with an empty body is an authentication error."""
    _responses(aioclient_mock, (HTTPStatus.UNAUTHORIZED, ""))
    with pytest.raises(UnifiApiAuthenticationError):
        await _client(hass).async_get_devices("default")
