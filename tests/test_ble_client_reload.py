"""Exercise entry reloads with a simulated BLE connection and Home Assistant installed."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components import wallbox_ble as integration
from custom_components.wallbox_ble.client import WallboxBleClient
from custom_components.wallbox_ble.coordinator import WallboxBleCoordinator, WallboxState


def coordinator(client):
    obj = object.__new__(WallboxBleCoordinator)
    obj.address = "test"
    obj.state = WallboxState(connected=True)
    obj.client = client
    obj._released = False
    obj._command_lock = asyncio.Lock()
    obj._retired = False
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


async def test_unload_drains_write_and_readback_before_handoff(entry_setup):
    hass, entry, owner, cache, client = entry_setup
    reading = asyncio.Event()
    finish = asyncio.Event()
    client.send = AsyncMock(return_value={"r": 1})

    async def read(_):
        reading.set()
        await finish.wait()
        return {"st": 4}

    client.read = read
    sending = asyncio.create_task(owner.async_send("w_cha", 2))
    await asyncio.wait_for(reading.wait(), 1)
    unloading = asyncio.create_task(integration.async_unload_entry(hass, entry))
    await asyncio.sleep(0)
    try:
        assert not unloading.done()
        assert owner.client is client and not cache
    finally:
        finish.set()
        await sending
        await unloading
    assert cache["test"] is client
    assert owner.released
    with pytest.raises(RuntimeError, match="released"):
        await owner.async_send("w_cha", 1)
    client.send.assert_awaited_once()


async def test_unload_waits_for_poll_and_transfers_its_new_client(entry_setup):
    hass, entry, owner, cache, _ = entry_setup
    polling = asyncio.Event()
    finish = asyncio.Event()
    replacement = Mock(is_connected=True)

    async def poll():
        polling.set()
        await finish.wait()
        owner.client = replacement
        return True

    owner._poll_once = poll
    task = asyncio.create_task(owner._async_update_data())
    await asyncio.wait_for(polling.wait(), 1)
    unloading = asyncio.create_task(integration.async_unload_entry(hass, entry))
    await asyncio.sleep(0)
    finish.set()
    await task
    await unloading
    assert owner.client is None
    assert cache["test"] is replacement


@pytest.mark.parametrize("stage", ["refresh", "platforms", "cancel", "rollback"])
async def test_failed_setup_drops_connection_and_entry(entry_setup, stage):
    hass, entry, _, cache, client = entry_setup
    await integration.async_unload_entry(hass, entry)
    new = coordinator(None)
    error = asyncio.CancelledError() if stage == "cancel" else RuntimeError("failed")
    if stage == "refresh":
        new.async_config_entry_first_refresh.side_effect = error
    else:
        hass.config_entries.async_forward_entry_setups.side_effect = error
    if stage == "rollback":
        hass.config_entries.async_unload_platforms.side_effect = RuntimeError("unload failed")
    with (
        patch.object(integration, "WallboxBleCoordinator", return_value=new),
        patch.object(DataUpdateCoordinator, "async_shutdown", new_callable=AsyncMock),
        pytest.raises(type(error)),
    ):
        await integration.async_setup_entry(hass, entry)
    assert "entry" not in hass.data[integration.DOMAIN]
    assert not cache and new.client is None
    assert client._on_disconnect is None
    client.disconnect.assert_awaited_once()


async def test_release_waits_for_active_command(entry_setup):
    _, _, owner, _, client = entry_setup
    async with owner._command_lock:
        task = asyncio.create_task(owner.async_release())
        await asyncio.sleep(0)
        client.disconnect.assert_not_awaited()
    await task
    client.disconnect.assert_awaited_once()
    assert owner.released and owner.client is None
