"""Charge status and command tests with Home Assistant and simulated BLE."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak.exc import BleakError

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components.wallbox_ble import coordinator as module
from custom_components.wallbox_ble.bapi import PULSAR_MAX_LAYOUT, W_CHA_START, W_CHA_STOP
from custom_components.wallbox_ble.client import WallboxBleClient
from custom_components.wallbox_ble.const import DOMAIN
from custom_components.wallbox_ble.coordinator import (
    WallboxBleCoordinator,
    WallboxState,
    _apply_r_dat,
)
from custom_components.wallbox_ble.switch import ChargeSwitch


def build_coordinator(hass, entry):
    with patch.object(DataUpdateCoordinator, "__init__", return_value=None):
        obj = WallboxBleCoordinator(hass, entry)
    obj.hass = hass
    obj.state.layout_name = "pulsar_max"
    obj.client = SimpleNamespace(is_connected=True, read=AsyncMock(), send=AsyncMock())
    obj.async_update_listeners = Mock()
    return obj


@pytest.fixture
def coordinator(monkeypatch):
    monkeypatch.setattr(module, "_CHARGE_CHECK_DELAYS", (0, 0, 0), raising=False)
    entry = Mock(
        title="test", entry_id="test", unique_id="test", data={}, options={"use_plus_status": True}
    )
    return build_coordinator(SimpleNamespace(data={DOMAIN: {}}), entry)


@pytest.mark.parametrize(
    "st,cp,label,active,charging",
    [
        (1, 1.42, "Charging", True, True),
        (2, 0, "Connected (waiting for car)", True, False),
        (4, 0, "Paused", False, False),
        (11, 0, "Discharging", False, False),
    ],
)
def test_opt_in_status(coordinator, st, cp, label, active, charging):
    state = coordinator.state
    _apply_r_dat(state, {"st": st, "cp": cp})
    assert state.layout_name == "pulsar_max"
    assert state.status == label
    assert ChargeSwitch(coordinator).is_on is active
    assert state.is_charging is charging


def test_default_mapping():
    state = WallboxState(layout_name="pulsar_max")
    _apply_r_dat(state, {"st": 2})
    assert state.charge_active and state.is_charging


@pytest.mark.parametrize("status,enabled", [(1, True), (2, True), (4, False)])
async def test_redundant_command_uses_fresh_status(coordinator, status, enabled):
    coordinator.client.read.return_value = {"st": status, "cp": 0}
    await coordinator.async_set_charge(enabled)
    coordinator.client.send.assert_not_awaited()


@pytest.mark.parametrize(
    "sample", [None, {}, {"st": True}, {"st": 7}, {"st": 4}, {"st": 4, "cp": 1}]
)
async def test_unsafe_start(coordinator, sample):
    coordinator.client.read.return_value = sample
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_charge(True)
    coordinator.client.send.assert_not_awaited()


@pytest.mark.parametrize(
    "before,after,enabled,command", [(4, 2, True, W_CHA_START), (1, 4, False, W_CHA_STOP)]
)
async def test_change_with_readback(coordinator, before, after, enabled, command):
    coordinator.client.read.side_effect = [{"st": before, "cp": 0}, {"st": after}]
    await coordinator.async_set_charge(enabled)
    coordinator.client.send.assert_awaited_once_with("w_cha", command)
    assert not coordinator._charge_guards


async def test_lost_acknowledgement(coordinator):
    coordinator.client.read.return_value = {"st": 4, "cp": 0}
    coordinator.client.send.side_effect = BleakError("timeout")
    with pytest.raises(BleakError):
        await coordinator.async_set_charge(True)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_charge(True)
    coordinator.client.send.assert_awaited_once()


async def test_no_transport_retry_for_toggle():
    client = WallboxBleClient(SimpleNamespace(address="test"))
    write = AsyncMock(side_effect=BleakError("outcome unknown"))
    client._connected = True
    client._client = SimpleNamespace(is_connected=True, write_gatt_char=write)
    client._layout = PULSAR_MAX_LAYOUT
    with pytest.raises(BleakError):
        await client.send("w_cha", W_CHA_START)
    write.assert_awaited_once()


@pytest.mark.parametrize("enabled,before,after,seconds", [(True, 4, 2, 20), (False, 1, 4, 15)])
async def test_failed_toggle_guard_survives_reload_then_expires(
    coordinator, enabled, before, after, seconds, monkeypatch
):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock))
    client = coordinator.client
    client.read.return_value = {"st": before, "cp": 0}
    client.send.side_effect = BleakError("lost ack")
    with pytest.raises(BleakError):
        await coordinator.async_set_charge(enabled)

    fresh = build_coordinator(coordinator.hass, coordinator.entry)
    fresh.client = client
    client.send.side_effect = None
    clock.return_value += seconds - 0.1
    for _ in range(3):
        with pytest.raises(HomeAssistantError, match="unconfirmed"):
            await fresh.async_set_charge(enabled)
    client.send.assert_awaited_once()
    clock.return_value = 100.0 + seconds
    client.read.side_effect = [{"st": before, "cp": 0}, {"st": after, "cp": 0}]
    await fresh.async_set_charge(enabled)
    assert client.send.await_count == 2


async def test_expired_guard_does_not_override_power_check(coordinator, monkeypatch):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock))
    coordinator.client.read.return_value = {"st": 4, "cp": 0}
    coordinator.client.send.side_effect = BleakError("lost ack")
    with pytest.raises(BleakError):
        await coordinator.async_set_charge(True)
    clock.return_value += 30
    coordinator.client.read.return_value = {"st": 4, "cp": 1.4}
    with pytest.raises(HomeAssistantError, match="0 kW"):
        await coordinator.async_set_charge(True)
    coordinator.client.send.assert_awaited_once()


@pytest.mark.parametrize("enabled,st", [(True, 4), (False, 1)])
async def test_ack_without_state_change_is_not_success(coordinator, enabled, st):
    coordinator.client.read.return_value = {"st": st, "cp": 0}
    with pytest.raises(HomeAssistantError, match="unconfirmed"):
        await coordinator.async_set_charge(enabled)
    assert coordinator.client.read.await_count == 4
    coordinator.client.send.assert_awaited_once()


async def test_delayed_confirmation_and_concurrent_start_only_write_once(coordinator):
    paused = {"st": 4, "cp": 0}
    waiting = {"st": 2, "cp": 0}
    coordinator.client.read.side_effect = [paused, paused, waiting, waiting]
    await asyncio.gather(coordinator.async_set_charge(True), coordinator.async_set_charge(True))
    coordinator.client.send.assert_awaited_once_with("w_cha", W_CHA_START)


async def test_readback_timeout_then_state_confirms_start(coordinator):
    coordinator.client.read.side_effect = [
        {"st": 4, "cp": 0},
        BleakError("timeout"),
        {"st": 2, "cp": 0},
    ]
    with pytest.raises(HomeAssistantError, match="unconfirmed"):
        await coordinator.async_set_charge(True)
    await coordinator.async_set_charge(True)
    coordinator.client.send.assert_awaited_once()
    assert not coordinator._charge_guards


async def test_failed_stop_with_power_is_not_confirmed(coordinator):
    coordinator.client.read.side_effect = [{"st": 1, "cp": 1.4}] + [{"st": 4, "cp": 1.4}] * 3
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_charge(False)
    coordinator.client.send.assert_awaited_once_with("w_cha", W_CHA_STOP)


async def test_changed_connection_before_write(coordinator):
    client = coordinator.client

    async def disconnect(met):
        client.is_connected = False
        return {"st": 4, "cp": 0}

    client.read.side_effect = disconnect
    with pytest.raises(HomeAssistantError, match="connection changed"):
        await coordinator.async_set_charge(True)
    client.send.assert_not_awaited()


async def test_uncertain_start_is_cleared_only_by_valid_confirmation(coordinator):
    coordinator.client.read.return_value = {"st": 4, "cp": 0}
    coordinator.client.send.side_effect = BleakError("timeout")
    with pytest.raises(BleakError):
        await coordinator.async_set_charge(True)
    for invalid in (None, {}, {"st": True}, {"st": 14}, {"st": "1"}):
        coordinator._confirm_charge(invalid)
        assert coordinator._charge_guards
    coordinator._confirm_charge({"st": 2, "cp": 0})
    assert not coordinator._charge_guards


async def test_legacy_command_keeps_its_mapping_and_uses_shared_lock(coordinator):
    coordinator.state.use_plus_status = False
    coordinator.client.read.return_value = {"st": 2, "cp": 1.4}
    async with coordinator._command_lock:
        task = asyncio.create_task(coordinator.async_set_charge(True))
        await asyncio.sleep(0)
        coordinator.client.send.assert_not_awaited()
    await asyncio.wait_for(task, 1)
    coordinator.client.send.assert_awaited_once_with("w_cha", W_CHA_START)
    assert coordinator.state.is_charging
