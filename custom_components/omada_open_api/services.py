"""Services that manage which Omada clients are tracked.

``rename_client`` sets a client's name on the controller; the client's device
is renamed after the next poll, which it runs straight away (and names changed
in the Omada app follow on the poll after they're made, see devices.py).

``track_clients`` adds clients to the tracked-client option (by MAC, or every
currently connected client with ``all_connected``) and ``untrack_clients``
removes them, so clients can be tracked without opening the options flow.

While client coordinators are running, a change is applied live: the
coordinators poll the new selection, the platforms add the new clients'
entities from that poll, and an untracked client's device (with its entities)
is removed, so the rest of the integration stays available. The stored option
is updated too, marked as already applied so the update listener doesn't
reload. Setups the live path doesn't cover (no client coordinators yet,
auto-discovered trackers, application traffic sensors) keep the reload through
the update listener. An unchanged option is left alone so nothing reloads.
"""

from __future__ import annotations

from functools import partial
import logging
import re
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
import probatio as vol

from .api import OmadaApiError
from .clients import normalize_client_mac
from .const import CONF_AUTO_DISCOVER_CLIENT_TRACKERS, CONF_SELECTED_CLIENTS, DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.util.json import JsonValueType

    from .types import OmadaConfigEntry, OmadaRuntimeData

_LOGGER = logging.getLogger(__name__)

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_MACS = "macs"
ATTR_ALL_CONNECTED = "all_connected"

SERVICE_TRACK_CLIENTS = "track_clients"
SERVICE_UNTRACK_CLIENTS = "untrack_clients"
SERVICE_RENAME_CLIENT = "rename_client"
ATTR_MAC = "mac"
ATTR_NAME = "name"

_MAC_HEX = re.compile(r"^[0-9A-F]{12}$")
# The controller's rule: empty (clears it), or 1-128 characters, not starting
# with a space, +, -, @ or = and not ending with a space.
_CLIENT_NAME = re.compile(r"^$|^[^ +\-@=]$|^[^ +\-@=].{0,126}[^ ]$")

TRACK_CLIENTS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_MACS, default=list): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_ALL_CONNECTED, default=False): cv.boolean,
    }
)
RENAME_CLIENT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_MAC): cv.string,
        vol.Required(ATTR_NAME): vol.Any(None, cv.string),
    }
)

UNTRACK_CLIENTS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_MACS): vol.All(cv.ensure_list, [cv.string]),
    }
)


def async_get_loaded_entry(
    hass: HomeAssistant, config_entry_id: str | None
) -> OmadaConfigEntry:
    """Return the requested loaded Omada entry, or the first loaded one.

    Raises:
        ServiceValidationError: No loaded entry, an unknown entry, or an entry
            that isn't loaded.

    """
    if not config_entry_id:
        loaded = hass.config_entries.async_loaded_entries(DOMAIN)
        if not loaded:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_loaded_entry",
            )
        config_entry_id = loaded[0].entry_id
    entry = hass.config_entries.async_get_entry(config_entry_id)
    if not entry or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_found",
            translation_placeholders={"config_entry_id": config_entry_id},
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_loaded",
            translation_placeholders={"config_entry_id": config_entry_id},
        )
    return entry


def _option_mac(mac: str) -> str:
    """Return a MAC in the option's format (AA-BB-CC-DD-EE-FF).

    Raises:
        ServiceValidationError: The value isn't a MAC address.

    """
    hexed = normalize_client_mac(mac.strip())
    if not _MAC_HEX.match(hexed):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_mac",
            translation_placeholders={"mac": mac},
        )
    return "-".join(hexed[i : i + 2] for i in range(0, 12, 2))


def _connected_macs(entry: OmadaConfigEntry) -> list[str]:
    """Return the MACs of every client the sites' last poll saw connected."""
    macs: list[str] = []
    for coordinator in entry.runtime_data.coordinators.values():
        for client in (coordinator.data or {}).get("all_clients", []):
            mac = client.get("mac")
            if isinstance(mac, str) and mac:
                macs.append(_option_mac(mac))
    return macs


def _can_apply_live(entry: OmadaConfigEntry) -> bool:
    """Return whether a tracked-client change can be applied without a reload.

    Needs running client coordinators, and no auto-discovered trackers or
    application traffic sensors, whose entities are only built at setup.
    """
    rd = entry.runtime_data
    manager = rd.auto_client_manager
    return (
        bool(rd.client_coordinators)
        and not rd.app_traffic_coordinators
        and not entry.options.get(CONF_AUTO_DISCOVER_CLIENT_TRACKERS, False)
        and not (manager is not None and manager.records)
    )


def _set_selected(
    hass: HomeAssistant, entry: OmadaConfigEntry, selected: list[str]
) -> bool:
    """Store a new tracked-client list, applying it live where possible.

    Returns:
        True when the change was applied live (the caller refreshes the
        coordinators); False when the update listener reloads the entry.

    """
    live = _can_apply_live(entry)
    options = {**entry.options, CONF_SELECTED_CLIENTS: selected}
    if live:
        for coordinator in entry.runtime_data.client_coordinators:
            coordinator.selected_client_macs = set(selected)
        # Mark it applied before storing it: the update listener starts at
        # once, compares against this snapshot, finds nothing left to do and
        # doesn't reload.
        entry.runtime_data.prev_options = dict(options)
    hass.config_entries.async_update_entry(entry, options=options)
    return live


async def _refresh_clients(entry: OmadaConfigEntry) -> None:
    """Poll the client coordinators so the platforms see the new selection."""
    for coordinator in entry.runtime_data.client_coordinators:
        await coordinator.async_refresh()


def _remove_client_devices(
    hass: HomeAssistant, entry: OmadaConfigEntry, macs: set[str]
) -> None:
    """Remove the devices (and so the entities) of untracked clients."""
    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if any(
            domain == DOMAIN and normalize_client_mac(value) in macs
            for domain, value in device.identifiers
        ):
            device_registry.async_remove_device(device.id)


def _client_site(entry: OmadaConfigEntry, mac: str) -> tuple[str, str]:
    """Return the site and the controller's spelling of a known client's MAC.

    Raises:
        ServiceValidationError: The client isn't tracked or connected.

    """
    wanted = normalize_client_mac(mac)
    rd = entry.runtime_data
    for coordinator in rd.client_coordinators:
        for client_mac in coordinator.data or {}:
            if normalize_client_mac(client_mac) == wanted:
                return coordinator.site_id, client_mac
    for site_id, site_coordinator in rd.coordinators.items():
        for client in (site_coordinator.data or {}).get("all_clients", []):
            client_mac = client.get("mac")
            if (
                isinstance(client_mac, str)
                and normalize_client_mac(client_mac) == wanted
            ):
                return site_id, client_mac
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="client_not_found",
        translation_placeholders={"mac": mac},
    )


async def _debug_ssid_switches(hass: HomeAssistant, call: ServiceCall) -> None:
    """Service to dump SSID switch diagnostic information."""
    target_entry = async_get_loaded_entry(hass, call.data.get("config_entry_id"))
    config_entry_id = target_entry.entry_id
    runtime_data: OmadaRuntimeData = target_entry.runtime_data
    coordinators = runtime_data.coordinators
    has_write_access = runtime_data.has_write_access
    site_devices = runtime_data.site_devices
    _LOGGER.info("=== SSID Switch Diagnostic Info ===")
    _LOGGER.info("Config Entry: %s (%s)", target_entry.title, config_entry_id)
    _LOGGER.info("Write Access: %s", has_write_access)
    _LOGGER.info("Coordinators: %d", len(coordinators))
    _LOGGER.info("Site Devices: %d", len(site_devices))
    total_ssids = 0
    for site_id, coordinator in coordinators.items():
        ssids = coordinator.data.get("ssids", [])
        total_ssids += len(ssids)
        _LOGGER.info(
            "  Site '%s': %d SSIDs",
            site_id,
            len(ssids),
        )
        for ssid in ssids:
            _LOGGER.info(
                "    - ID: %s, wlanId: %s, name: %s, broadcast: %s",
                ssid.get("id", "missing"),
                ssid.get("wlanId", "missing"),
                ssid.get("name", "missing"),
                ssid.get("broadcast", "missing"),
            )
    _LOGGER.info("Total SSIDs across all sites: %d", total_ssids)
    entity_reg = er.async_get(hass)
    ssid_switches = [
        ent
        for ent in entity_reg.entities.values()
        if ent.config_entry_id == config_entry_id
        and ent.domain == "switch"
        and "ssid" in ent.unique_id
    ]
    _LOGGER.info("SSID switch entities created: %d", len(ssid_switches))
    for ent in ssid_switches:
        _LOGGER.info("  - %s (%s)", ent.entity_id, ent.unique_id)
    _LOGGER.info("=== End SSID Switch Diagnostic Info ===")


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's services (action-setup rule)."""

    async def track_clients(call: ServiceCall) -> ServiceResponse:
        """Add clients to the tracked-client option."""
        entry = async_get_loaded_entry(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        requested = [_option_mac(mac) for mac in call.data[ATTR_MACS]]
        if call.data[ATTR_ALL_CONNECTED]:
            requested += _connected_macs(entry)
        elif not requested:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_clients_given",
            )
        selected: list[str] = list(entry.options.get(CONF_SELECTED_CLIENTS, []))
        known = {normalize_client_mac(mac) for mac in selected}
        added: list[str] = []
        for mac in requested:
            if normalize_client_mac(mac) not in known:
                known.add(normalize_client_mac(mac))
                added.append(mac)
        if added and _set_selected(hass, entry, selected + added):
            await _refresh_clients(entry)
        added_json: list[JsonValueType] = list(added)
        return {"added": added_json, "tracked": len(selected) + len(added)}

    async def untrack_clients(call: ServiceCall) -> ServiceResponse:
        """Remove clients from the tracked-client option."""
        entry = async_get_loaded_entry(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        drop = {normalize_client_mac(_option_mac(m)) for m in call.data[ATTR_MACS]}
        selected: list[str] = list(entry.options.get(CONF_SELECTED_CLIENTS, []))
        kept = [m for m in selected if normalize_client_mac(m) not in drop]
        removed = [m for m in selected if normalize_client_mac(m) in drop]
        if removed and _set_selected(hass, entry, kept):
            _remove_client_devices(hass, entry, drop)
            await _refresh_clients(entry)
        removed_json: list[JsonValueType] = list(removed)
        return {"removed": removed_json, "tracked": len(kept)}

    hass.services.async_register(
        DOMAIN,
        SERVICE_TRACK_CLIENTS,
        track_clients,
        schema=TRACK_CLIENTS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def rename_client(call: ServiceCall) -> None:
        """Set a client's name on the controller and rename its device."""
        entry = async_get_loaded_entry(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        mac = _option_mac(call.data[ATTR_MAC])
        name = (call.data[ATTR_NAME] or "").strip()
        if not _CLIENT_NAME.match(name):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_client_name",
                translation_placeholders={"name": name},
            )
        site_id, client_mac = _client_site(entry, mac)
        try:
            await entry.runtime_data.api_client.set_client_name(
                site_id, client_mac, name
            )
        except OmadaApiError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="rename_failed",
                translation_placeholders={"mac": client_mac},
            ) from err
        # Renaming here is an explicit choice, so it replaces a name the device
        # was given in HA (which would otherwise keep showing instead).
        registry = dr.async_get(hass)
        device = registry.async_get_device_by_identifier(
            (DOMAIN, client_mac), entry.entry_id
        )
        if device is not None and device.name_by_user:
            registry.async_update_device(device.id, name_by_user=None)
        # Poll now: the device is renamed from the controller's answer.
        await _refresh_clients(entry)

    hass.services.async_register(
        DOMAIN,
        SERVICE_RENAME_CLIENT,
        rename_client,
        schema=RENAME_CLIENT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UNTRACK_CLIENTS,
        untrack_clients,
        schema=UNTRACK_CLIENTS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        "debug_ssid_switches",
        partial(_debug_ssid_switches, hass),
    )
