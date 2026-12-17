"""Wallbox BLE custom component."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import WallboxBleCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


CLIENTS_KEY = "_clients"  # shared across reloads, keyed by BLE address


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a Wallbox BLE config entry."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    clients: dict = domain_data.setdefault(CLIENTS_KEY, {})

    coordinator = WallboxBleCoordinator(hass, entry)
    # The cache only owns clients between unload and setup. A reconnect
    # during normal operation can replace the coordinator's client.
    cached = clients.pop(coordinator.address, None)
    if cached is not None and cached.is_connected:
        coordinator.attach_client(cached)

    try:
        await coordinator.async_config_entry_first_refresh()
        domain_data[entry.entry_id] = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    except BaseException:
        # Platform setup can fail or be cancelled after the first refresh.
        try:
            if domain_data.get(entry.entry_id) is coordinator:
                await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        except Exception:
            _LOGGER.exception("Failed to unload partially set up platforms")
        finally:
            if domain_data.get(entry.entry_id) is coordinator:
                domain_data.pop(entry.entry_id)
            await coordinator.async_shutdown()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: WallboxBleCoordinator = hass.data[DOMAIN][entry.entry_id]
        client = await coordinator.async_retire()
        hass.data[DOMAIN].pop(entry.entry_id)
        if client is not None and client.is_connected:
            hass.data[DOMAIN][CLIENTS_KEY][coordinator.address] = client
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Called when the config entry is removed permanently."""
    clients: dict = hass.data.get(DOMAIN, {}).get(CLIENTS_KEY, {})
    await _async_disconnect_clients(hass, entry, clients)


async def _async_disconnect_clients(hass: HomeAssistant, entry: ConfigEntry, clients: dict) -> None:
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        await coordinator.async_release()
    address = entry.unique_id or entry.data.get("address")
    client = clients.pop(address, None) if address else None
    if client is not None:
        await client.disconnect()


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # Do not let a reload reuse a connection authenticated with the old options.
    clients: dict = hass.data.get(DOMAIN, {}).get(CLIENTS_KEY, {})
    await _async_disconnect_clients(hass, entry, clients)
    await hass.config_entries.async_reload(entry.entry_id)
