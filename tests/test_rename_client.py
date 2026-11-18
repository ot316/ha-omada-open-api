"""Tests for renaming clients on the controller and keeping device names in step."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
import pytest

from custom_components.omada_open_api.api import OmadaApiClient
from custom_components.omada_open_api.const import (
    CONF_ACCESS_TOKEN,
    CONF_API_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_OMADA_ID,
    CONF_REFRESH_TOKEN,
    CONF_SELECTED_CLIENTS,
    DOMAIN,
)

from .conftest import (
    SAMPLE_CLIENT_WIRED,
    SAMPLE_CLIENT_WIRELESS,
    TEST_API_URL,
    TEST_SITE_ID,
)
from .test_init import _build_entry, _patch_api_client

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

WIRELESS = SAMPLE_CLIENT_WIRELESS["mac"]
WIRED = SAMPLE_CLIENT_WIRED["mac"]


def _clients(**renamed: str) -> dict:
    """Controller client list, with optional new names by MAC."""
    rows = []
    for client in (SAMPLE_CLIENT_WIRELESS, SAMPLE_CLIENT_WIRED):
        row = dict(client)
        if client["mac"] in renamed:
            row["name"] = renamed[client["mac"]]
        rows.append(row)
    return {"data": rows, "totalRows": len(rows), "currentPage": 1}


async def _setup(hass: HomeAssistant):
    """A loaded entry tracking both sample clients."""
    entry = _build_entry(hass, options={CONF_SELECTED_CLIENTS: [WIRELESS, WIRED]})
    patcher, client = _patch_api_client(
        get_clients=AsyncMock(return_value=_clients()),
        set_client_name=AsyncMock(),
        api_url=TEST_API_URL,
    )
    patcher.start()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, patcher, client


def _device(hass: HomeAssistant, entry, mac: str):
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, mac), entry.entry_id
    )


async def _rename(hass: HomeAssistant, mac: str, name: str) -> None:
    await hass.services.async_call(
        DOMAIN, "rename_client", {"mac": mac, "name": name}, blocking=True
    )


async def test_set_client_name_patches_the_name(
    hass: HomeAssistant, mock_config_entry_data: dict
) -> None:
    """The API call is a PATCH of the client's name."""
    session = MagicMock()
    data = mock_config_entry_data
    api_client = OmadaApiClient(
        session=session,
        token_update_callback=AsyncMock(),
        api_url=data[CONF_API_URL],
        omada_id=data[CONF_OMADA_ID],
        client_id=data[CONF_CLIENT_ID],
        client_secret=data[CONF_CLIENT_SECRET],
        access_token=data[CONF_ACCESS_TOKEN],
        refresh_token=data[CONF_REFRESH_TOKEN],
        token_expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
    )
    response = AsyncMock()
    response.status = 200
    response.json.return_value = {"errorCode": 0}
    session.patch.return_value.__aenter__.return_value = response

    await api_client.set_client_name("site_001", "11-22-33-44-55-AA", "Kitchen tablet")

    url = session.patch.call_args[0][0]
    assert url.endswith("/sites/site_001/clients/11-22-33-44-55-AA/name")
    assert session.patch.call_args[1]["json"] == {"name": "Kitchen tablet"}


async def test_rename_sets_controller_name_and_device_name(
    hass: HomeAssistant,
) -> None:
    """The name goes to the controller and the device is renamed at once."""
    entry, patcher, client = await _setup(hass)
    try:
        client.get_clients.return_value = _clients(**{WIRED: "Kitchen tablet"})
        with patch.object(
            hass.config_entries, "async_reload", new=AsyncMock()
        ) as mock_reload:
            await _rename(hass, "11:22:33:44:55:bb", "Kitchen tablet")
            await hass.async_block_till_done()

        client.set_client_name.assert_awaited_once_with(
            TEST_SITE_ID, WIRED, "Kitchen tablet"
        )
        mock_reload.assert_not_called()
        assert _device(hass, entry, WIRED).name == "Kitchen tablet"
    finally:
        patcher.stop()


async def test_rename_empty_clears_to_host_name(hass: HomeAssistant) -> None:
    """An empty name clears it; the device falls back to the host name."""
    entry, patcher, client = await _setup(hass)
    try:
        client.get_clients.return_value = _clients(**{WIRED: ""})
        await _rename(hass, WIRED, "")
        await hass.async_block_till_done()

        client.set_client_name.assert_awaited_once_with(TEST_SITE_ID, WIRED, "")
        expected = SAMPLE_CLIENT_WIRED.get("hostName") or WIRED
        assert _device(hass, entry, WIRED).name == expected
    finally:
        patcher.stop()


async def test_renamed_in_omada_follows_on_next_poll(hass: HomeAssistant) -> None:
    """A name changed in the Omada app reaches the device on the next poll."""
    entry, patcher, client = await _setup(hass)
    try:
        client.get_clients.return_value = _clients(**{WIRELESS: "Oli's phone"})
        await entry.runtime_data.client_coordinators[0].async_refresh()
        await hass.async_block_till_done()

        assert _device(hass, entry, WIRELESS).name == "Oli's phone"
        client.set_client_name.assert_not_awaited()
    finally:
        patcher.stop()


async def test_name_set_in_home_assistant_wins(hass: HomeAssistant) -> None:
    """A name the user gave the device in HA is left alone."""
    entry, patcher, client = await _setup(hass)
    try:
        device = _device(hass, entry, WIRELESS)
        dr.async_get(hass).async_update_device(device.id, name_by_user="Mine")
        client.get_clients.return_value = _clients(**{WIRELESS: "Oli's phone"})
        await entry.runtime_data.client_coordinators[0].async_refresh()
        await hass.async_block_till_done()

        device = _device(hass, entry, WIRELESS)
        assert device.name_by_user == "Mine"
        assert device.name == "Oli's phone"
    finally:
        patcher.stop()


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"mac": WIRED, "name": "-starts with a dash"}, "invalid_client_name"),
        ({"mac": WIRED, "name": "=starts with an equals sign"}, "invalid_client_name"),
        ({"mac": WIRED, "name": "x" * 129}, "invalid_client_name"),
        ({"mac": "not-a-mac", "name": "Fine"}, "invalid_mac"),
        ({"mac": "AA-BB-CC-00-00-01", "name": "Fine"}, "client_not_found"),
    ],
)
async def test_rename_validates(hass: HomeAssistant, data: dict, key: str) -> None:
    """Bad names, bad MACs and unknown clients are refused before any API call."""
    _entry, patcher, client = await _setup(hass)
    try:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, "rename_client", data, blocking=True)
        assert err.value.translation_key == key
        client.set_client_name.assert_not_awaited()
    finally:
        patcher.stop()


async def test_rename_replaces_a_name_set_in_home_assistant(
    hass: HomeAssistant,
) -> None:
    """Renaming from HA is an explicit choice, so it clears an HA-only name."""
    entry, patcher, client = await _setup(hass)
    try:
        device = _device(hass, entry, WIRED)
        dr.async_get(hass).async_update_device(device.id, name_by_user="Old HA name")
        client.get_clients.return_value = _clients(**{WIRED: "Kitchen tablet"})
        await _rename(hass, WIRED, "Kitchen tablet")
        await hass.async_block_till_done()

        device = _device(hass, entry, WIRED)
        assert device.name_by_user is None
        assert device.name == "Kitchen tablet"
    finally:
        patcher.stop()
