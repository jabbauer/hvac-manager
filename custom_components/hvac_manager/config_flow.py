"""One thermostat per installation, with editable integration-owned settings."""

from datetime import date
from decimal import Decimal, InvalidOperation

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from .const import DEFAULTS, DOMAIN, ENTITY_DOMAINS, EQUIPMENT, POLICY


def fields(settings, keys, *, entities=False):
    result = {}
    for key in keys:
        current = settings.get(key)
        field = vol.Optional(
            key,
            description={"suggested_value": current}
            if current not in (None, "")
            else {},
        )
        if entities:
            if key in ("thermostat", "indoor"):
                field = vol.Required(key, description={"suggested_value": current})
            result[field] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain=ENTITY_DOMAINS[key]),
            )
        else:
            minimum = (
                -100
                if key.endswith(("enter", "exit"))
                else (0.1 if key == "hold_hours" else 0)
            )
            maximum = (
                1000000 if key.endswith("btuh") else 24 if key == "hold_hours" else 500
            )
            result[field] = vol.All(
                vol.Coerce(float), vol.Range(min=minimum, max=maximum)
            )
    return result


def entity_errors(hass, values):
    errors = {}
    for key in DEFAULTS:
        entity = values.get(key)
        if entity and not entity.startswith(ENTITY_DOMAINS[key] + "."):
            errors[key] = "entity_domain"
            continue
        state = hass.states.get(entity) if entity else None
        if state is None and key in ("thermostat", "indoor"):
            errors[key] = "entity_missing"
        elif key == "indoor" and state.attributes.get("unit_of_measurement") not in (
            "°F",
            "°C",
            "F",
            "C",
        ):
            errors[key] = "temperature_unit"
    return errors


class HVACConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        self._async_abort_entries_match()
        errors = {}
        if user_input is not None:
            errors = entity_errors(self.hass, user_input)
            if not errors:
                return self.async_create_entry(
                    title="HVAC Manager",
                    data={key: user_input.get(key, "") for key in DEFAULTS},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                fields(
                    user_input or DEFAULTS,
                    DEFAULTS,
                    entities=True,
                )
            ),
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return HVACOptions()


class HVACOptions(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init",
            menu_options=["inputs", "policy", "equipment", "tariff"],
        )

    async def async_step_inputs(self, user_input=None):
        settings = {**self.config_entry.data, **self.config_entry.options}
        errors = {}
        if user_input is not None:
            errors = entity_errors(self.hass, user_input)
            if not errors:
                return self.async_create_entry(
                    title="",
                    data={
                        **self.config_entry.options,
                        **{key: user_input.get(key, "") for key in DEFAULTS},
                    },
                )
        return self.async_show_form(
            step_id="inputs",
            data_schema=vol.Schema(
                fields(
                    user_input or settings,
                    DEFAULTS,
                    entities=True,
                )
            ),
            errors=errors,
        )

    async def async_step_policy(self, user_input=None):
        settings = {**POLICY, **self.config_entry.options}
        errors = {}
        if user_input is not None:
            values = {**POLICY, **user_input}
            if not (
                65
                <= values["extreme_low"]
                <= values["normal_low"]
                < values["normal_high"]
                <= values["extreme_high"]
                <= 86
                and 67 <= values["normal_low"]
                and values["normal_high"] <= 84
                and 0
                < values["separation"]
                < values["normal_high"] - values["normal_low"] - 2
                and values["high_exit"] < values["high_enter"] < values["extreme_enter"]
                and values["high_exit"]
                < values["extreme_exit"]
                < values["extreme_enter"]
            ):
                errors["base"] = "invalid_bounds"
            else:
                return self.async_create_entry(
                    title="",
                    data={
                        **self.config_entry.options,
                        **values,
                        "ownership_verified": user_input.get(
                            "ownership_verified", False
                        ),
                        "peak_verified": user_input.get("peak_verified", False),
                        "pjm_hour_ending": user_input.get("pjm_hour_ending", True),
                        "comed_hour_ending": user_input.get("comed_hour_ending", False),
                    },
                )
        return self.async_show_form(
            step_id="policy",
            errors=errors,
            data_schema=vol.Schema(
                {
                    **fields(
                        user_input or settings,
                        (key for key in POLICY if not key.endswith("_ending")),
                    ),
                    vol.Optional(
                        "ownership_verified",
                        default=settings.get("ownership_verified", False),
                    ): bool,
                    vol.Optional(
                        "peak_verified", default=settings.get("peak_verified", False)
                    ): bool,
                    vol.Optional(
                        "pjm_hour_ending", default=settings.get("pjm_hour_ending", True)
                    ): bool,
                    vol.Optional(
                        "comed_hour_ending",
                        default=settings.get("comed_hour_ending", False),
                    ): bool,
                }
            ),
        )

    async def async_step_equipment(self, user_input=None):
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **{
                        key: value
                        for key, value in options.items()
                        if key not in EQUIPMENT
                    },
                    **user_input,
                },
            )
        return self.async_show_form(
            step_id="equipment",
            data_schema=vol.Schema(fields(options, EQUIPMENT)),
        )

    async def async_step_tariff(self, user_input=None):
        from .nicor import COMPONENTS

        options = self.config_entry.options
        errors = {}
        if user_input is not None:
            try:
                date.fromisoformat(str(user_input["effective_from"]))
                if not user_input["remove"]:
                    rate = Decimal(user_input.get("rate", ""))
                    if not rate.is_finite() or not Decimal("-1") <= rate <= Decimal(
                        "10"
                    ):
                        raise ValueError
                    if rate < 0 and user_input["component"] not in (
                        "balancing",
                        "tax_adjustment",
                    ):
                        raise ValueError
            except (InvalidOperation, ValueError):
                errors["base"] = "invalid_rate"
        if user_input is not None and not errors:
            history = list(options.get("gas_overrides", ()))
            item = dict(user_input)
            item["effective_from"] = str(item["effective_from"])
            history = [
                v
                for v in history
                if (v["component"], v["effective_from"])
                != (
                    item["component"],
                    item["effective_from"],
                )
            ]
            if not item.pop("remove", False):
                history.append(item)
            return self.async_create_entry(
                title="", data={**options, "gas_overrides": history}
            )
        return self.async_show_form(
            step_id="tariff",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("component"): vol.In(COMPONENTS),
                    vol.Required("effective_from"): selector.DateSelector(),
                    vol.Optional("rate"): str,
                    vol.Optional("remove", default=False): bool,
                }
            ),
        )
