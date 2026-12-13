"""Single thermostat service caller, with a persisted command and bounded retry."""

import asyncio
from dataclasses import replace
from datetime import timedelta

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

from .types import Command

ACK = timedelta(seconds=30)
THROTTLE = timedelta(minutes=10)


def same_target(actual, desired, step):
    return (
        desired is None
        or actual is not None
        and abs(actual - desired) < max(0.01, step / 2)
    )


def matches(actual, demand):
    return (
        actual.mode == demand.mode
        and (demand.fan is None or actual.fan == demand.fan)
        and all(
            same_target(getattr(actual, field), getattr(demand, field), actual.step)
            for field in ("target", "low", "high")
        )
    )


def commanded_echo(actual, pending, acknowledged, previous=None):
    if actual.user and not any(
        cmd and actual.context == cmd.id for cmd in (pending, acknowledged)
    ):
        return False
    if pending is not None:
        if (
            actual.mode == "off"
            and pending.demand.mode != "off"
            and (previous is None or previous.mode != "off")
            and pending.id not in (actual.context, actual.parent)
        ):
            return False
        if pending.id in (actual.context, actual.parent) or matches(
            actual, pending.demand
        ):
            return True
        # Devices may report the new target while the prior mode still holds.
        desired = pending.demand
        if desired.target is not None and same_target(
            actual.target, desired.target, actual.step
        ):
            return True
        if (
            desired.low is not None
            and desired.high is not None
            and (
                same_target(actual.low, desired.low, actual.step)
                and same_target(actual.high, desired.high, actual.step)
            )
        ):
            return True
    return acknowledged is not None and (
        acknowledged.id in (actual.context, actual.parent)
        or matches(actual, acknowledged.demand)
    )


class Actuator:
    def __init__(self, hass, entity, control, read, save):
        self.hass = hass
        self.entity = entity
        self.control = control
        self.read = read
        self.save = save
        self.last_write = None
        self.failed = None
        self.busy = False
        self.closed = False
        self.ack_unsub = None
        self.reevaluate = None
        self.allowed = None

    def normalize(self, actual, demand):
        unit = self.hass.config.units.temperature_unit
        anchor = 32 if unit == "°C" else 0

        def rounded(value):
            if value is None:
                return None
            value = anchor + round((value - anchor) / actual.step) * actual.step
            return max(actual.minimum, min(actual.maximum, value))

        fan = (
            demand.fan
            if demand.fan in actual.fan_modes or actual.fan == demand.fan
            else None
        )
        return replace(
            demand,
            target=rounded(demand.target),
            low=rounded(demand.low),
            high=rounded(demand.high),
            fan=fan,
        )

    @staticmethod
    def signature(demand):
        return demand.mode, demand.target, demand.low, demand.high, demand.fan

    async def evaluate(self, now, desired):
        if self.closed or self.busy:
            return
        control = self.control
        if control.mode != "automatic" or control.manual_off:
            if control.pending:
                control.pending = None
                await self.save()
            return
        actual = self.read()
        if desired is not None:
            desired = self.normalize(actual, desired)
            if (
                desired.mode != "off"
                and desired.mode not in actual.modes
                and actual.modes
            ):
                return
        pending = control.pending
        if (
            pending
            and matches(actual, pending.demand)
            and (not actual.user or pending.id in (actual.context, actual.parent))
        ):
            control.acknowledged = pending
            control.pending = None
            control.fault = None
            if (
                pending.demand.reason in ("peak", "door", "peak cycle guard")
                and pending.demand.mode == "off"
            ):
                control.owned_pause = pending.demand.reason
            elif pending.demand.mode != "off":
                control.owned_pause = None
            await self.save()
            pending = None

        if pending:
            urgent = desired and desired.mode == "off" and pending.demand.mode != "off"
            if not urgent and (
                desired is None
                or self.signature(pending.demand) != self.signature(desired)
            ):
                control.pending = None
                await self.save()
                if desired is None:
                    return
            elif not urgent:
                if now < pending.deadline:
                    return
                if not pending.retry and actual.mode != "unavailable":
                    await self.send(now, actual, pending.demand, retry=1)
                else:
                    control.pending = None
                    control.fault = "Thermostat command unacknowledged after one retry"
                    self.failed = self.signature(pending.demand)
                    await self.save()
                return
        if desired is None or actual.mode == "unavailable" or matches(actual, desired):
            return
        if control.fault and not pending and desired.mode != "off":
            return
        if self.failed == self.signature(desired):
            return
        if (
            desired.mode != "off"
            and desired.reason != "protection"
            and self.last_write
            and (now - self.last_write < THROTTLE)
        ):
            return
        await self.send(now, actual, desired)

    async def send(self, now, actual, desired, retry=0):
        self.busy = True
        context = Context()
        self.control.pending = Command(context.id, desired, now + ACK, retry)
        self.last_write = now
        try:
            await self.save()
            async with asyncio.timeout(30):
                await self.write(actual, desired, context)
        except (HomeAssistantError, TimeoutError):
            self.control.fault = "Thermostat service failed · awaiting acknowledgement"
            await self.save()
        finally:
            self.busy = False
            if not self.closed and self.reevaluate:
                if self.ack_unsub:
                    self.ack_unsub()
                from homeassistant.helpers.event import async_call_later

                self.ack_unsub = async_call_later(self.hass, ACK, self.ack_due)

    async def ack_due(self, now):
        self.ack_unsub = None
        if not self.closed and self.reevaluate:
            self.reevaluate()

    async def write(self, actual, desired, context):
        unit = self.hass.config.units.temperature_unit
        cmd = self.control.pending

        async def call(service, values):
            if (
                not self.closed
                and self.control.mode == "automatic"
                and not self.control.manual_off
                and self.control.pending == cmd
                and (self.allowed is None or self.allowed(desired))
            ):
                await self.hass.services.async_call(
                    "climate",
                    service,
                    {"entity_id": self.entity, **values},
                    context=context,
                    blocking=True,
                )

        def native(value):
            return round((value - 32) / 1.8, 3) if unit == "°C" else value

        if desired.mode == "off":
            if actual.mode != "off":
                await call("set_hvac_mode", {"hvac_mode": "off"})
            if desired.fan and desired.fan != actual.fan:
                await call("set_fan_mode", {"fan_mode": desired.fan})
            return
        fields = {
            "target": "temperature",
            "low": "target_temp_low",
            "high": "target_temp_high",
        }
        values = {
            service: native(getattr(desired, field))
            for field, service in fields.items()
            if getattr(desired, field) is not None
        }
        if values and (
            desired.mode != actual.mode
            or any(
                not same_target(
                    getattr(actual, field), getattr(desired, field), actual.step
                )
                for field in fields
            )
        ):
            if desired.low is not None and actual.mode != desired.mode:
                # HomeKit applies a range in heat_cool mode via the combined service.
                await call("set_temperature", {**values, "hvac_mode": desired.mode})
                return
            await call("set_temperature", values)
        if desired.mode != actual.mode:
            await call("set_hvac_mode", {"hvac_mode": desired.mode})
