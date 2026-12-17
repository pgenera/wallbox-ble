"""Auto-lock entity tests with Home Assistant installed, no BLE hardware required."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components.wallbox_ble import async_remove_entry
from custom_components.wallbox_ble.const import DOMAIN
from custom_components.wallbox_ble.coordinator import (
    WallboxBleCoordinator,
    WallboxState,
    _apply_g_alo,
)
from custom_components.wallbox_ble.number import AutoLockTime
from custom_components.wallbox_ble.switch import AutoLockSwitch


@pytest.fixture
def coordinator():
    return SimpleNamespace(
        address="test",
        entry=SimpleNamespace(title="test"),
        last_update_success=True,
        state=WallboxState(connected=True),
        async_send=AsyncMock(),
    )


async def test_scalar_seconds(coordinator):
    state = coordinator.state
    timeout = AutoLockTime(coordinator)
    switch = AutoLockSwitch(coordinator)
    _apply_g_alo(state, 120)
    assert timeout.native_value == 120
    assert switch.is_on
    await timeout.async_set_native_value(180)
    _apply_g_alo(state, 180)
    await switch.async_turn_off()
    _apply_g_alo(state, 0)
    assert not switch.is_on
    assert not timeout.available
    with pytest.raises(HomeAssistantError):
        await timeout.async_set_native_value(240)
    await switch.async_turn_on()
    assert coordinator.async_send.await_args_list == [
        call("s_alo", 180),
        call("s_alo", 0),
        call("s_alo", 180),
    ]


@pytest.mark.parametrize("response", [False, {"enabled": 0, "time": 60}])
async def test_legacy_payload(coordinator, response):
    _apply_g_alo(coordinator.state, response)
    await AutoLockTime(coordinator).async_set_native_value(180)
    await AutoLockSwitch(coordinator).async_turn_on()
    assert coordinator.async_send.await_args_list == [
        call("s_alo", {"enabled": 0, "time": 180}),
        call("s_alo", {"enabled": 1, "time": 60}),
    ]


def setup_coordinator(hass, entry):
    with patch.object(DataUpdateCoordinator, "__init__", return_value=None):
        coordinator = WallboxBleCoordinator(hass, entry)
    coordinator.async_send = AsyncMock()
    return coordinator


async def test_scalar_timeout_survives_reload_only_for_same_entry():
    hass = SimpleNamespace(data={DOMAIN: {}})
    entry = Mock(entry_id="first", unique_id="device-a", data={}, options={})
    old = setup_coordinator(hass, entry)
    _apply_g_alo(old.state, 120)
    _apply_g_alo(old.state, 0)
    entry.async_on_unload.call_args.args[0]()

    other = Mock(entry_id="second", unique_id="device-b", data={}, options={})
    independent = setup_coordinator(hass, other)
    _apply_g_alo(independent.state, 0)
    await AutoLockSwitch(independent).async_turn_on()
    independent.async_send.assert_awaited_once_with("s_alo", 60)

    new = setup_coordinator(hass, entry)
    _apply_g_alo(new.state, 0)
    assert new.state.auto_lock_enabled is False
    await AutoLockSwitch(new).async_turn_on()
    new.async_send.assert_awaited_once_with("s_alo", 120)
    entry.async_on_unload.call_args.args[0]()
    await async_remove_entry(hass, entry)
    fresh = setup_coordinator(hass, entry)
    _apply_g_alo(fresh.state, 0)
    assert fresh.state.auto_lock_time_s is None


@pytest.mark.parametrize("reply", [False, {"enabled": 0}])
def test_switch_to_legacy_format_drops_scalar_seconds(reply):
    state = WallboxState()
    _apply_g_alo(state, 120)
    _apply_g_alo(state, reply)
    assert not state.auto_lock_scalar
    assert state.auto_lock_time_s is None
