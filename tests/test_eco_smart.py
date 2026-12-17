"""Eco Smart control tests with Home Assistant and a simulated coordinator."""

from asyncio import Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.wallbox_ble.bapi import ECO_MODE_LABELS
from custom_components.wallbox_ble.coordinator import (
    WallboxBleCoordinator,
    WallboxState,
    _apply_g_ecos,
)
from custom_components.wallbox_ble.number import EcoSmartPercent
from custom_components.wallbox_ble.select import EcoModeSelect
from custom_components.wallbox_ble.switch import EcoSmartSwitch


@pytest.fixture
def coordinator():
    obj = object.__new__(WallboxBleCoordinator)
    obj.address = "test"
    obj.entry = SimpleNamespace(title="test")
    obj.state = WallboxState()
    obj._eco_lock = Lock()
    obj._released = False
    obj.client = SimpleNamespace(is_connected=True, read=AsyncMock())
    obj.async_send = AsyncMock()
    return obj


async def test_saved_mode_does_not_enable_eco(coordinator):
    _apply_g_ecos(coordinator.state, {"ese": 0, "esm": 1, "esp": 100})
    assert EcoSmartSwitch(coordinator).is_on is False
    assert EcoModeSelect(coordinator).current_option == ECO_MODE_LABELS[0]
    await EcoSmartPercent(coordinator).async_set_native_value(50)
    coordinator.async_send.assert_awaited_once_with("s_ecos", {"ese": 0, "esm": 1, "esp": 50})


@pytest.mark.parametrize("mode", [0, 1, 2])
async def test_legacy_modes_without_flag(coordinator, mode):
    _apply_g_ecos(coordinator.state, {"esm": mode, "esp": 0})
    select = EcoModeSelect(coordinator)
    assert select.current_option == ECO_MODE_LABELS[mode]
    await select.async_select_option(ECO_MODE_LABELS[mode])
    coordinator.async_send.assert_awaited_once_with(
        "s_ecos", {"esm": mode, "ese": int(bool(mode)), "esp": 0}
    )


async def test_zero_can_mean_mixed(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    raw = {"ese": 1, "esm": 0, "esp": 50}
    coordinator.client.read.return_value = raw
    _apply_g_ecos(coordinator.state, raw)
    select = EcoModeSelect(coordinator)
    assert EcoSmartSwitch(coordinator).is_on is True
    assert select.current_option == ECO_MODE_LABELS[2]
    await select.async_select_option(ECO_MODE_LABELS[2])
    coordinator.async_send.assert_awaited_once_with("s_ecos", raw)


async def test_disable_active_full_green(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.return_value = {"ese": 1, "esm": 1, "esp": 50}
    await EcoSmartSwitch(coordinator).async_turn_off()
    assert coordinator.async_send.await_args_list == [
        call("s_ecos", {"ese": 1, "esm": 0, "esp": 50}),
        call("s_ecos", {"ese": 0, "esm": 0, "esp": 50}),
    ]


async def test_no_intermediate_enable_when_already_off(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    _apply_g_ecos(coordinator.state, {"ese": 1, "esm": 1, "esp": 50})
    coordinator.client.read.return_value = {"ese": 0, "esm": 1, "esp": 50}
    await EcoModeSelect(coordinator).async_select_option(ECO_MODE_LABELS[0])
    coordinator.async_send.assert_awaited_once_with("s_ecos", {"ese": 0, "esm": 0, "esp": 50})


async def test_missing_flag_on_variant(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.return_value = {"esm": 0, "esp": 50}
    with pytest.raises(HomeAssistantError):
        await EcoSmartPercent(coordinator).async_set_native_value(70)
    coordinator.async_send.assert_not_awaited()
