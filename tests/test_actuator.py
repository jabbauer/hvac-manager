from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.hvac_manager.actuator import ACK, Actuator, commanded_echo
from custom_components.hvac_manager.inputs import timestamp
from custom_components.hvac_manager.types import ControlState, Demand, Thermostat


@pytest.mark.asyncio
async def test_t08_command_order_delayed_echo_retry_and_fault():
    hass = SimpleNamespace(
        config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°F")),
        services=SimpleNamespace(async_call=AsyncMock()),
    )
    state = ControlState(mode="automatic")
    actual = Thermostat("off", target=84)
    actuator = Actuator(hass, "climate.test", state, lambda: actual, AsyncMock())
    now = timestamp("2026-07-01T11:00:00-05:00")
    desired = Demand("cool", 79, reason="protection")
    await actuator.evaluate(now, desired)
    assert [call.args[1] for call in hass.services.async_call.call_args_list] == [
        "set_temperature",
        "set_hvac_mode",
    ]
    echo = replace(actual, target=79)
    assert commanded_echo(echo, state.pending, None, actual)
    assert not commanded_echo(echo, state.pending, None, replace(actual, mode="cool"))
    await actuator.evaluate(now, desired)
    assert hass.services.async_call.call_count == 2
    await actuator.evaluate(now + ACK, desired)
    assert hass.services.async_call.call_count == 4
    await actuator.evaluate(now + 2 * ACK, desired)
    assert state.fault and state.pending is None
    await actuator.evaluate(now + 3 * ACK, desired)
    assert hass.services.async_call.call_count == 4
    actual = replace(actual, target=79, mode="cool")
    await actuator.evaluate(now + 4 * ACK, desired)
    assert hass.services.async_call.call_count == 4
    state.mode = "shadow"
    await actuator.evaluate(now + 5 * ACK, Demand("off", reason="peak"))
    assert hass.services.async_call.call_count == 4
