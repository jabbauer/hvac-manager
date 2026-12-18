"""HVAC Manager config-entry lifecycle."""

from datetime import UTC, datetime

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .api import apply_return_controls, register
from .const import ASSET, ASSET_MODULE, DEFAULTS, DOMAIN, POLICY
from .coordinator import Manager
from .nicor import DOCUMENTS
from .return_learning_ha import return_learning_store
from .storage import Records

PLATFORMS = ("sensor", "select")
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass, config):
    from pathlib import Path

    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                ASSET,
                str(Path(__file__).parent / "frontend" / "hvac-manager.js"),
                False,
            ),
        ]
    )
    register(hass)
    return True


async def async_setup_entry(hass, entry):
    manager = entry.runtime_data = Manager(hass, entry)
    await manager.start()
    frontend.add_extra_js_url(hass, ASSET_MODULE)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=DOMAIN,
        webcomponent_name="hvac-manager-panel",
        sidebar_title="HVAC Manager",
        sidebar_icon="mdi:home-thermometer",
        module_url=ASSET_MODULE,
        config={"entry_id": entry.entry_id},
    )
    entry.async_on_unload(entry.add_update_listener(_reload))
    manager.dashboard_ready = True
    manager.publish_dashboard()
    return True


async def _reload(hass, entry):
    manager = entry.runtime_data
    previous = manager.configured_settings
    updated = {**DEFAULTS, **POLICY, **entry.data, **entry.options}
    old_learning = previous.get("return_learning", {})
    new_learning = updated.get("return_learning", {})
    control_fields = {"mode", "enabled", "approvals", "approval_bindings"}
    if (
        old_learning != new_learning
        and {
            key: value
            for key, value in previous.items()
            if key not in ("_disabled_roles", "return_learning")
        }
        == {key: value for key, value in updated.items() if key != "return_learning"}
        and {
            key: value
            for key, value in old_learning.items()
            if key not in control_fields
        }
        == {
            key: value
            for key, value in new_learning.items()
            if key not in control_fields
        }
    ):
        previous["return_learning"] = new_learning
        manager.settings["return_learning"] = new_learning
        apply_return_controls(manager, new_learning, datetime.now(UTC))
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.stop()
    frontend.async_remove_panel(hass, DOMAIN)
    frontend.remove_extra_js_url(hass, ASSET_MODULE)
    return True


async def async_remove_entry(hass, entry):
    await Records(hass, entry.entry_id).remove()
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.rates").async_remove()
    await return_learning_store(hass, entry.entry_id).async_remove()
    for issue in (
        "masked_price",
        "peak_source",
        *(f"nicor_{key}" for key in DOCUMENTS),
    ):
        ir.async_delete_issue(hass, DOMAIN, issue)


async def async_migrate_entry(hass, entry):
    return entry.version == 1
