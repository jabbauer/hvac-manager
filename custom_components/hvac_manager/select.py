"""Persistent controller-mode selector."""

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError

from .const import MODES
from .sensor import ManagerEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([ControllerMode(entry.runtime_data)])


class ControllerMode(ManagerEntity, SelectEntity):
    _attr_options = list(MODES)

    def __init__(self, manager):
        super().__init__(manager, "controller_mode")

    @property
    def current_option(self):
        return self.manager.control.mode

    async def async_select_option(self, option):
        manager = self.manager
        if manager.closed:
            raise HomeAssistantError("HVAC Manager is stopping")
        if option == "automatic" and not manager.settings.get("ownership_verified"):
            raise HomeAssistantError(
                "Complete thermostat ownership commissioning in integration options"
            )
        was_shadow = manager.control.mode == "shadow"
        manager.control.mode = option
        if option != "automatic":
            manager.control.pending = None
        if was_shadow and option != "shadow" and manager.snapshot is not None:
            manager.update_shadow(manager.snapshot)
        await manager.save_control()
        manager.refresh()
