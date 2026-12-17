"""Eco Smart control tests with Home Assistant and a simulated coordinator."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.wallbox_ble import coordinator as module
from custom_components.wallbox_ble.bapi import ECO_MODE_LABELS
from custom_components.wallbox_ble.coordinator import (
    WallboxBleCoordinator,
    WallboxState,
    _apply_g_ecos,
)
from custom_components.wallbox_ble.number import EcoSmartPercent
from custom_components.wallbox_ble.select import EcoModeSelect
from custom_components.wallbox_ble.switch import ChargeSwitch, EcoSmartSwitch


@pytest.fixture
def coordinator(monkeypatch):
    monkeypatch.setattr(module, "_ECO_CHECK_DELAYS", (0, 0, 0), raising=False)
    obj = object.__new__(WallboxBleCoordinator)
    obj.address = "test"
    obj.entry = SimpleNamespace(title="test")
    obj.state = WallboxState()
    obj._command_lock = asyncio.Lock()
    obj._released = False
    obj.client = SimpleNamespace(is_connected=True, read=AsyncMock(), send=AsyncMock())
    obj.async_update_listeners = Mock()
    obj._pending_readbacks = set()
    return obj


async def test_saved_mode_does_not_enable_eco(coordinator):
    _apply_g_ecos(coordinator.state, {"ese": 0, "esm": 1, "esp": 100})
    assert EcoSmartSwitch(coordinator).is_on is False
    assert EcoModeSelect(coordinator).current_option == ECO_MODE_LABELS[0]
    coordinator.client.read.side_effect = [
        {"ese": 0, "esm": 1, "esp": 100},
        {"ese": 0, "esm": 1, "esp": 50},
    ]
    await EcoSmartPercent(coordinator).async_set_native_value(50)
    coordinator.client.send.assert_awaited_once_with("s_ecos", {"ese": 0, "esm": 1, "esp": 50})


@pytest.mark.parametrize("mode", [0, 1, 2])
async def test_legacy_modes_without_flag(coordinator, mode):
    coordinator.client.read.return_value = {"esm": mode, "esp": 0}
    _apply_g_ecos(coordinator.state, {"esm": mode, "esp": 0})
    select = EcoModeSelect(coordinator)
    assert select.current_option == ECO_MODE_LABELS[mode]
    await select.async_select_option(ECO_MODE_LABELS[mode])
    coordinator.client.send.assert_awaited_once_with(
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
    coordinator.client.send.assert_awaited_once_with("s_ecos", raw)


async def test_disable_active_full_green(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.side_effect = [
        {"ese": 1, "esm": 1, "esp": 50},
        {"ese": 0, "esm": 1, "esp": 50},
    ]
    await EcoSmartSwitch(coordinator).async_turn_off()
    assert coordinator.client.send.await_args_list == [
        call("s_ecos", {"ese": 1, "esm": 0, "esp": 50}),
        call("s_ecos", {"ese": 0, "esm": 0, "esp": 50}),
    ]


async def test_no_intermediate_enable_when_already_off(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    _apply_g_ecos(coordinator.state, {"ese": 1, "esm": 1, "esp": 50})
    coordinator.client.read.return_value = {"ese": 0, "esm": 1, "esp": 50}
    await EcoModeSelect(coordinator).async_select_option(ECO_MODE_LABELS[0])
    coordinator.client.send.assert_awaited_once_with("s_ecos", {"ese": 0, "esm": 0, "esp": 50})


async def test_missing_flag_on_variant(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.return_value = {"esm": 0, "esp": 50}
    with pytest.raises(HomeAssistantError):
        await EcoSmartPercent(coordinator).async_set_native_value(70)
    coordinator.client.send.assert_not_awaited()


async def test_charge_cannot_split_eco_writes(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    client = coordinator.client
    middle, resume = asyncio.Event(), asyncio.Event()
    raw = {"ese": 1, "esm": 1, "esp": 50}

    async def send(met, par):
        if met == "s_ecos":
            raw.update(par)
            if par["ese"]:
                middle.set()
                await resume.wait()

    async def read(met):
        return dict(raw) if met == "g_ecos" else {"st": 4, "cp": 0}

    client.read.side_effect = read
    client.send.side_effect = send
    eco = asyncio.create_task(coordinator.async_set_eco(enabled=False))
    await asyncio.wait_for(middle.wait(), 1)
    charge = asyncio.create_task(ChargeSwitch(coordinator).async_turn_on())
    await asyncio.sleep(0)
    try:
        assert not charge.done()
        assert client.send.await_count == 1
    finally:
        resume.set()
        await asyncio.wait_for(asyncio.gather(eco, charge), 1)
    assert [c.args[0] for c in client.send.await_args_list] == ["s_ecos", "s_ecos", "w_cha"]


@pytest.mark.parametrize("change", [{"enabled": False}, {"percent": 75}, {"selection": 2}])
async def test_ignored_setting_is_not_success(coordinator, change):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.return_value = {"ese": 1, "esm": 1, "esp": 50}
    with pytest.raises(HomeAssistantError, match="unconfirmed"):
        await coordinator.async_set_eco(**change)
    assert coordinator.client.read.await_count == 4
    assert coordinator.client.send.await_count == (2 if "enabled" in change else 1)
    assert coordinator.state.eco_active is True


async def test_delayed_readback_repeats_read_only(coordinator):
    old = {"ese": 1, "esm": 0, "esp": 50}
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.side_effect = [old, old, {**old, "esp": 80}]
    await coordinator.async_set_eco(percent=80)
    coordinator.client.send.assert_awaited_once_with("s_ecos", {**old, "esp": 80})
    assert coordinator.state.eco_percent == 80


async def test_lost_intermediate_ack_still_requests_off(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.side_effect = [
        {"ese": 1, "esm": 1, "esp": 50},
        {"ese": 0, "esm": 0, "esp": 50},
    ]
    coordinator.client.send.side_effect = [TimeoutError(), {}]
    await coordinator.async_set_eco(enabled=False)
    assert coordinator.client.send.await_count == 2
    assert coordinator.client.send.await_args.args[1]["ese"] == 0
    assert coordinator.state.eco_active is False


async def test_lost_readback_does_not_confirm_cached_value(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.side_effect = [{"ese": 0, "esm": 1, "esp": 50}, TimeoutError()]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_eco(percent=60)
    assert "g_ecos" in coordinator._pending_readbacks
    coordinator.client.send.assert_awaited_once()


async def test_replaced_link_blocks_second_write(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    original = coordinator.client
    original.read.return_value = {"ese": 1, "esm": 1, "esp": 50}

    async def replace(*_):
        coordinator.client = SimpleNamespace(is_connected=True, send=AsyncMock())

    original.send.side_effect = replace
    with pytest.raises(HomeAssistantError, match="connection changed"):
        await coordinator.async_set_eco(enabled=False)
    original.send.assert_awaited_once()
    coordinator.client.send.assert_not_awaited()


async def test_legacy_string_fields_stay_disabled_on_percent_change(coordinator):
    coordinator.client.read.side_effect = [
        {"ese": "0", "esm": "1", "esp": "50"},
        {"ese": "0", "esm": "1", "esp": "75"},
    ]
    await coordinator.async_set_eco(percent=75)
    coordinator.client.send.assert_awaited_once_with("s_ecos", {"ese": 0, "esm": 1, "esp": 75})


async def test_lost_final_ack_uses_readback_without_resending(coordinator):
    coordinator.state.eco_zero_is_mixed = True
    coordinator.client.read.side_effect = [
        {"ese": 1, "esm": 0, "esp": 60},
        {"ese": 0, "esm": 0, "esp": 60},
    ]
    coordinator.client.send.side_effect = TimeoutError()
    await coordinator.async_set_eco(enabled=False)
    assert coordinator.state.eco_active is False
    coordinator.client.send.assert_awaited_once()
