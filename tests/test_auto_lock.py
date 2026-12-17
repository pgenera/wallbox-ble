"""Auto-lock entity tests with Home Assistant installed, no BLE hardware required."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.wallbox_ble.coordinator import WallboxState, _apply_g_alo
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
