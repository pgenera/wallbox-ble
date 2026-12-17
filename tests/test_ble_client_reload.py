"""Exercise entry reloads with a simulated BLE connection and Home Assistant installed."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("homeassistant")
from custom_components import wallbox_ble as integration
from custom_components.wallbox_ble.client import WallboxBleClient
from custom_components.wallbox_ble.coordinator import WallboxBleCoordinator, WallboxState


def coordinator(client):
    obj = object.__new__(WallboxBleCoordinator)
    obj.address = "test"
    obj.state = WallboxState(connected=True)
    obj.client = client
    obj._released = False
    obj.async_update_listeners = Mock()
    obj.async_config_entry_first_refresh = AsyncMock()
    return obj


@pytest.fixture
def entry_setup():
    client = WallboxBleClient(SimpleNamespace(address="test"))
    client._connected = True
    client._client = Mock(is_connected=True)
    client.disconnect = AsyncMock()
    owner = coordinator(client)
    client.set_disconnect_callback(owner._on_disconnect)
    entry = Mock(entry_id="entry", unique_id="test")
    cache = {}
    hass = SimpleNamespace(
        data={integration.DOMAIN: {"entry": owner, integration.CLIENTS_KEY: cache}},
        config_entries=AsyncMock(),
    )
    hass.config_entries.async_unload_platforms.return_value = True
    return hass, entry, owner, cache, client


async def test_reload_transfers_replacement_client(entry_setup):
    hass, entry, old, cache, client = entry_setup
    cache["test"] = Mock(is_connected=False)  # stale connection before reconnect
    assert await integration.async_unload_entry(hass, entry)
    assert old.client is None
    assert cache["test"] is client
    assert client._on_disconnect is None
    new = coordinator(None)
    with patch.object(integration, "WallboxBleCoordinator", return_value=new):
        await integration.async_setup_entry(hass, entry)
    assert new.client is client
    assert not cache
    client.disconnect.assert_not_awaited()
    client._handle_disconnect(client._client)
    assert not new.state.connected
    assert old.state.connected


async def test_failed_unload_keeps_current_owner(entry_setup):
    hass, entry, owner, cache, client = entry_setup
    hass.config_entries.async_unload_platforms.return_value = False
    assert not await integration.async_unload_entry(hass, entry)
    assert owner.client is client
    assert not cache


async def test_remove_after_unload(entry_setup):
    hass, entry, _, cache, client = entry_setup
    await integration.async_unload_entry(hass, entry)
    await integration.async_remove_entry(hass, entry)
    client.disconnect.assert_awaited_once()
    assert not cache


async def test_options_change_closes_active_connection(entry_setup):
    hass, entry, owner, cache, client = entry_setup
    await integration._async_options_updated(hass, entry)
    assert owner.client is None
    client.disconnect.assert_awaited_once()
    assert not cache
    hass.config_entries.async_reload.assert_awaited_once_with("entry")
