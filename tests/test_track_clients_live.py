"""Tests for tracking and untracking clients live, without reloading the entry.

With client coordinators running, ``track_clients`` and ``untrack_clients``
change what the coordinators poll and what the platforms create in place, so
the integration's other entities stay available. Setups the live path can't
cover (no client coordinators yet, auto-discovery, app traffic) keep the reload.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.omada_open_api.const import (
    CONF_AUTO_DISCOVER_CLIENT_TRACKERS,
    CONF_SELECTED_APPLICATIONS,
    CONF_SELECTED_CLIENTS,
    DOMAIN,
)

from .conftest import SAMPLE_CLIENT_WIRED, SAMPLE_CLIENT_WIRELESS, TEST_API_URL
from .test_init import _build_entry, _patch_api_client

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

WIRELESS = SAMPLE_CLIENT_WIRELESS["mac"]
WIRED = SAMPLE_CLIENT_WIRED["mac"]
_BOTH_CLIENTS = {
    "data": [SAMPLE_CLIENT_WIRELESS, SAMPLE_CLIENT_WIRED],
    "totalRows": 2,
    "currentPage": 1,
}


async def _setup(hass: HomeAssistant, options: dict):
    """Set up a loaded entry whose controller lists both sample clients."""
    entry = _build_entry(hass, options=options)
    patcher, client = _patch_api_client(
        get_clients=AsyncMock(return_value=_BOTH_CLIENTS), api_url=TEST_API_URL
    )
    patcher.start()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry, patcher, client


def _client_device(hass: HomeAssistant, entry, mac: str):
    """Return the client's device in this entry, if it has one."""
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, mac) in device.identifiers:
            return device
    return None


def _tracker_entity(hass: HomeAssistant, mac: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, f"{DOMAIN}_{mac}"
    )


async def _call(hass: HomeAssistant, service: str, macs: list[str]):
    return await hass.services.async_call(
        DOMAIN, service, {"macs": macs}, blocking=True, return_response=True
    )


async def test_track_live_adds_client_without_reload(hass: HomeAssistant) -> None:
    """A newly tracked client gets its entities while the entry stays loaded."""
    entry, patcher, _ = await _setup(hass, {CONF_SELECTED_CLIENTS: [WIRELESS]})
    try:
        assert _tracker_entity(hass, WIRED) is None
        with patch.object(
            hass.config_entries, "async_reload", new=AsyncMock()
        ) as mock_reload:
            response = await _call(hass, "track_clients", [WIRED])
            await hass.async_block_till_done()

        mock_reload.assert_not_called()
        assert response == {"added": [WIRED], "tracked": 2}
        assert entry.options[CONF_SELECTED_CLIENTS] == [WIRELESS, WIRED]
        coordinator = entry.runtime_data.client_coordinators[0]
        assert coordinator.selected_client_macs == {WIRELESS, WIRED}
        assert WIRED in coordinator.data
        entity_id = _tracker_entity(hass, WIRED)
        assert entity_id is not None
        assert hass.states.get(entity_id) is not None
    finally:
        patcher.stop()


async def test_untrack_live_removes_client_without_reload(
    hass: HomeAssistant,
) -> None:
    """An untracked client's device and entities go; nothing else reloads."""
    entry, patcher, _ = await _setup(hass, {CONF_SELECTED_CLIENTS: [WIRELESS, WIRED]})
    try:
        assert _client_device(hass, entry, WIRED) is not None
        with patch.object(
            hass.config_entries, "async_reload", new=AsyncMock()
        ) as mock_reload:
            response = await _call(hass, "untrack_clients", [WIRED])
            await hass.async_block_till_done()

        mock_reload.assert_not_called()
        assert response == {"removed": [WIRED], "tracked": 1}
        assert entry.options[CONF_SELECTED_CLIENTS] == [WIRELESS]
        assert _client_device(hass, entry, WIRED) is None
        assert _tracker_entity(hass, WIRED) is None
        assert _tracker_entity(hass, WIRELESS) is not None
        coordinator = entry.runtime_data.client_coordinators[0]
        assert WIRED not in coordinator.data
    finally:
        patcher.stop()


async def test_retrack_after_untrack_recreates_entities(hass: HomeAssistant) -> None:
    """Platforms forget an untracked client, so tracking it again works."""
    _entry, patcher, _ = await _setup(hass, {CONF_SELECTED_CLIENTS: [WIRELESS, WIRED]})
    try:
        with patch.object(hass.config_entries, "async_reload", new=AsyncMock()):
            await _call(hass, "untrack_clients", [WIRED])
            await hass.async_block_till_done()
            assert _tracker_entity(hass, WIRED) is None
            await _call(hass, "track_clients", [WIRED])
            await hass.async_block_till_done()

        entity_id = _tracker_entity(hass, WIRED)
        assert entity_id is not None
        assert hass.states.get(entity_id) is not None
    finally:
        patcher.stop()


async def test_live_change_leaves_nothing_for_the_update_listener(
    hass: HomeAssistant,
) -> None:
    """The listener sees the live change as already applied."""
    entry, patcher, _ = await _setup(hass, {CONF_SELECTED_CLIENTS: [WIRELESS]})
    try:
        with patch.object(hass.config_entries, "async_reload", new=AsyncMock()):
            await _call(hass, "track_clients", [WIRED])
            await hass.async_block_till_done()
        assert entry.runtime_data.prev_options == dict(entry.options)
    finally:
        patcher.stop()


async def test_auto_discovery_keeps_the_reload(hass: HomeAssistant) -> None:
    """With auto-discovery on, tracking still reloads (it owns those trackers)."""
    entry, patcher, _ = await _setup(
        hass,
        {CONF_SELECTED_CLIENTS: [WIRELESS], CONF_AUTO_DISCOVER_CLIENT_TRACKERS: True},
    )
    try:
        with patch.object(
            hass.config_entries, "async_reload", new=AsyncMock()
        ) as mock_reload:
            await _call(hass, "track_clients", [WIRED])
            await hass.async_block_till_done()
        mock_reload.assert_called_once_with(entry.entry_id)
        assert entry.runtime_data.client_coordinators[0].selected_client_macs == {
            WIRELESS
        }
    finally:
        patcher.stop()


async def test_app_traffic_keeps_the_reload(hass: HomeAssistant) -> None:
    """With applications selected, tracking reloads to add their sensors."""
    entry, patcher, _ = await _setup(
        hass,
        {CONF_SELECTED_CLIENTS: [WIRELESS], CONF_SELECTED_APPLICATIONS: ["100"]},
    )
    try:
        with patch.object(
            hass.config_entries, "async_reload", new=AsyncMock()
        ) as mock_reload:
            await _call(hass, "track_clients", [WIRED])
            await hass.async_block_till_done()
        mock_reload.assert_called_once_with(entry.entry_id)
    finally:
        patcher.stop()


async def test_no_client_coordinators_keeps_the_reload(hass: HomeAssistant) -> None:
    """With nothing tracked yet there's no coordinator to change, so reload."""
    entry, patcher, _ = await _setup(hass, {CONF_SELECTED_CLIENTS: []})
    try:
        assert entry.runtime_data.client_coordinators == []
        with patch.object(
            hass.config_entries, "async_reload", new=AsyncMock()
        ) as mock_reload:
            await _call(hass, "track_clients", [WIRED])
            await hass.async_block_till_done()
        mock_reload.assert_called_once_with(entry.entry_id)
    finally:
        patcher.stop()
