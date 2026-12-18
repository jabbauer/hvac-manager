"""Small Recorder-friendly public entity surface."""

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.entity import Entity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    manager = entry.runtime_data
    async_add_entities(
        [
            Metric(manager, "status"),
            Metric(manager, "cost", "USD", SensorDeviceClass.MONETARY),
            Metric(
                manager, "kwh", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL
            ),
            Metric(manager, "therms", "therm", state_class=SensorStateClass.TOTAL),
            Metric(manager, "readiness", device_class=SensorDeviceClass.TIMESTAMP),
            Metric(
                manager,
                "prediction_error",
                "°F",
                state_class=SensorStateClass.MEASUREMENT,
            ),
        ]
    )


class ManagerEntity(Entity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, manager, key):
        self.manager = manager
        self._attr_unique_id = f"{manager.entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = {
            "identifiers": {(DOMAIN, manager.entry.entry_id)},
            "name": "HVAC Manager",
            "manufacturer": "HVAC Manager",
        }

    async def async_added_to_hass(self):
        self.manager.listeners.add(self.async_write_ha_state)
        self.async_on_remove(
            lambda: self.manager.listeners.discard(self.async_write_ha_state)
        )


class Metric(ManagerEntity, SensorEntity):
    def __init__(self, manager, key, unit=None, device_class=None, state_class=None):
        super().__init__(manager, key)
        self.key = key
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class

    @property
    def native_value(self):
        manager = self.manager
        if self.key == "status":
            return manager.control.fault or manager.status
        if self.key == "readiness":
            return manager.snapshot.ready.time if manager.snapshot.ready else None
        if self.key == "prediction_error":
            error = manager.model.errors.get(manager.snapshot.intended_mode)
            return round(error, 3) if error is not None else None
        totals = manager.metrics.totals(manager.snapshot.now, manager.prices)
        value = totals.get(self.key)
        return round(value, 4) if value is not None else None

    @property
    def extra_state_attributes(self):
        if self.key not in ("cost", "kwh", "therms"):
            return None
        manager = self.manager
        totals = manager.metrics.totals(manager.snapshot.now, manager.prices)
        attrs = {
            "accounting_status": totals.get("status"),
            "quality": totals["quality"],
        }
        if "coverage" in totals:
            attrs["coverage"] = (
                totals["coverage"]
                if self.key == "cost"
                else totals["coverage"]["electric" if self.key == "kwh" else "gas"]
            )
            attrs["known_value"] = totals["known"][self.key]
        return attrs
