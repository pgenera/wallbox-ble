"""Charge status and command tests with Home Assistant and simulated BLE."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from bleak.exc import BleakError

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.wallbox_ble.bapi import PULSAR_MAX_LAYOUT, W_CHA_START, W_CHA_STOP
from custom_components.wallbox_ble.client import WallboxBleClient
from custom_components.wallbox_ble.coordinator import (
    WallboxBleCoordinator,
    WallboxState,
    _apply_r_dat,
)
from custom_components.wallbox_ble.switch import ChargeSwitch


@pytest.fixture
def coordinator():
    obj = object.__new__(WallboxBleCoordinator)
    obj.address = "test"
    obj.entry = SimpleNamespace(title="test")
    obj.state = WallboxState(layout_name="pulsar_max", use_plus_status=True)
    obj.client = SimpleNamespace(is_connected=True, read=AsyncMock(), send=AsyncMock())
    obj._released = False
    obj._pending_charge = None
    obj._charge_lock = asyncio.Lock()
    obj.async_update_listeners = Mock()
    return obj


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
    assert coordinator._pending_charge is None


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
