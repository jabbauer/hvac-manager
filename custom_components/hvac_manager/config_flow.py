"""One thermostat per installation, with editable integration-owned settings."""

from datetime import date, time
from decimal import Decimal, InvalidOperation

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import entity_registry, selector

from .const import (
    DEFAULTS,
    DOMAIN,
    ENTITY_DOMAINS,
    EQUIPMENT,
    EQUIPMENT_RATINGS,
    POLICY,
    PROVIDER_PLATFORMS,
)
from .ecobee import (
    IMPORTED_THRESHOLDS,
    THRESHOLDS,
    ecobee_entity,
    imported_thresholds,
    manual_thresholds,
)
from .presence import (
    DEFAULT_TRACKER_AGE_MINUTES,
    PHONE_MODES,
    PRESENCE_MODES,
    SENSOR_MODES,
    WEEKDAYS,
    linked_trackers,
)
from .providers import paired, provider_candidates, supports
from .staging import COMBINED, STAGING_FIELDS, thresholds_known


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
            if key.startswith("door_"):
                minimum, maximum = {
                    "door_width": (1, 120),
                    "door_height": (24, 144),
                    "door_efficiency": (50, 100),
                }[key]
            if key.endswith(("dissipation_time", "cycle_off_time")):
                maximum = 900
            result[field] = vol.All(
                vol.Coerce(float), vol.Range(min=minimum, max=maximum)
            )
    return result


def entity_errors(hass, values):
    errors = {}
    registry = entity_registry.async_get(hass)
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
        if (
            entity
            and key in PROVIDER_PLATFORMS
            and (entry := registry.async_get(entity))
        ):
            if entry.platform not in PROVIDER_PLATFORMS[key]:
                errors[key] = "provider_mismatch"
            elif key == "stage_source" and (
                control := registry.async_get(values.get("thermostat") or "")
            ):
                if not paired(hass, control, entry):
                    errors[key] = "provider_mismatch"
            elif (
                state is not None
                and state.state not in ("unavailable", "unknown")
                and not supports(key, entry, state)
            ):
                errors[key] = "provider_capability"
    if values.get("pjm") and values["pjm"] == values.get("comed"):
        errors["comed"] = "provider_mismatch"
    return errors


def suggested_inputs(hass, saved):
    defaults = dict(saved)
    if "thermostat" not in defaults:
        thermostat = provider_candidates(hass, "")["thermostat"]
        defaults["thermostat"] = thermostat[0] if len(thermostat) == 1 else ""
    for key, candidates in provider_candidates(hass, defaults["thermostat"]).items():
        if key not in defaults and len(candidates) == 1:
            defaults[key] = candidates[0]
    return defaults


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
                    data={
                        key: user_input.get(key, "") for key in DEFAULTS if key != "nws"
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                fields(
                    user_input
                    if user_input is not None
                    else {
                        **{
                            key: value
                            for key, value in DEFAULTS.items()
                            if key not in PROVIDER_PLATFORMS
                        },
                        **suggested_inputs(self.hass, {}),
                    },
                    tuple(key for key in DEFAULTS if key != "nws"),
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
            menu_options=[
                "inputs",
                "policy",
                "equipment",
                "tariff",
                "presence",
                "recovery",
                "return_learning",
            ],
        )

    async def async_step_return_learning(self, user_input=None):
        from .return_learning_options import (
            return_learning_mode,
            return_learning_schema,
            validate_return_learning,
        )

        options = self.config_entry.options
        prior = options.get("return_learning", {})
        errors = {}
        if user_input is not None:
            errors = validate_return_learning(user_input)
            mode = return_learning_mode(user_input)
            if mode != "off" and not set(user_input.get("people", ())).issubset(
                options.get("presence", {}).get("people", ())
            ):
                errors["people"] = "return_learning_people_required"
            if not errors:
                if not user_input.get("work_hours_people"):
                    user_input = dict(user_input)
                    user_input.pop("work_hours_people", None)
                if user_input.get("work_hours") == 12:
                    user_input = {
                        k: v for k, v in user_input.items() if k != "work_hours"
                    }
                return self.async_create_entry(
                    title="",
                    data={
                        **options,
                        "return_learning": {
                            **user_input,
                            "enabled": mode != "off",
                            **{
                                field: {
                                    person: value
                                    for person, value in prior.get(field, {}).items()
                                    if person in user_input.get("people", ())
                                }
                                for field in ("approvals", "approval_bindings")
                            },
                        },
                    },
                )
        return self.async_show_form(
            step_id="return_learning",
            errors=errors,
            data_schema=return_learning_schema(user_input or prior),
        )

    async def async_step_presence(self, user_input=None):
        settings = self.config_entry.options.get("presence", {})
        errors = {}
        if user_input is not None:
            mode = user_input["mode"]
            people = user_input.get("people", [])
            if mode in PHONE_MODES and not people:
                errors["people"] = "presence_people"
            if mode in SENSOR_MODES and not user_input.get("occupancy"):
                errors["occupancy"] = "presence_sensors"
            if not errors:
                self.presence_options = {
                    **{
                        key: settings[key]
                        for key in ("recovery_enabled", "targets", "returns")
                        if key in settings
                    },
                    **user_input,
                    "primary_trackers": {
                        person: entity
                        for person, entity in settings.get(
                            "primary_trackers", {}
                        ).items()
                        if person in people
                    },
                    "exclusions": {
                        person: list(settings.get("exclusions", {}).get(person, ()))
                        for person in people
                    },
                }
                self.presence_people = iter(people if mode in PHONE_MODES else ())
                return self.next_presence_person()
        return self.async_show_form(
            step_id="presence",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "mode", default=settings.get("mode", "disabled")
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=list(PRESENCE_MODES),
                            translation_key="presence_mode",
                        )
                    ),
                    vol.Optional(
                        "people", default=settings.get("people", [])
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="person", multiple=True)
                    ),
                    vol.Optional(
                        "occupancy", default=settings.get("occupancy", [])
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain="binary_sensor",
                            device_class=["occupancy", "presence"],
                            multiple=True,
                        )
                    ),
                    vol.Optional(
                        "motion", default=settings.get("motion", [])
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain="binary_sensor", device_class="motion", multiple=True
                        )
                    ),
                    vol.Optional(
                        "guests",
                        description={"suggested_value": settings["guests"]}
                        if settings.get("guests")
                        else {},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain=["input_boolean", "binary_sensor"]
                        )
                    ),
                    vol.Required(
                        "tracker_age_minutes",
                        default=settings.get(
                            "tracker_age_minutes", DEFAULT_TRACKER_AGE_MINUTES
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=1440)),
                }
            ),
            errors=errors,
        )

    def next_presence_person(self):
        for person in self.presence_people:
            state = self.hass.states.get(person)
            trackers = linked_trackers(state)
            if trackers:
                self.presence_person = person
                return self.presence_device_form(state, trackers)
        return self.async_create_entry(
            title="",
            data={**self.config_entry.options, "presence": self.presence_options},
        )

    def presence_device_form(self, state, trackers, errors=None):
        person = self.presence_person
        primary = self.presence_options["primary_trackers"].get(person)
        choices = list(trackers)
        default = {"default": primary} if primary in choices else {}
        return self.async_show_form(
            step_id="presence_devices",
            description_placeholders={"person": state.name if state else person},
            errors=errors or {},
            data_schema=vol.Schema(
                {
                    vol.Optional("primary", **default): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain="device_tracker", include_entities=choices
                        )
                    ),
                    vol.Optional(
                        "excluded",
                        default=[
                            entity
                            for entity in self.presence_options["exclusions"][person]
                            if entity in trackers
                        ],
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain="device_tracker",
                            include_entities=choices,
                            multiple=True,
                        )
                    ),
                }
            ),
        )

    async def async_step_presence_devices(self, user_input):
        person = self.presence_person
        state = self.hass.states.get(person)
        trackers = linked_trackers(state)
        excluded = user_input.get("excluded", [])
        primary = user_input.get("primary")
        if primary and (primary not in trackers or primary in excluded):
            return self.presence_device_form(
                state, trackers, {"primary": "invalid_primary"}
            )
        self.presence_options["exclusions"][person] = excluded
        if primary:
            self.presence_options["primary_trackers"][person] = primary
        else:
            self.presence_options["primary_trackers"].pop(person, None)
        return self.next_presence_person()

    async def async_step_recovery(self, user_input=None):
        options = self.config_entry.options
        settings = {**POLICY, **self.config_entry.data, **options}
        presence = settings.get("presence", {})
        targets = presence.get("targets", {})
        low, high = settings["normal_low"], settings["normal_high"]
        defaults = {
            "heat_occupied": max(low, min(high, 70)),
            "heat_away": low,
            "cool_occupied": max(low, min(high, 76)),
            "cool_away": high,
        }
        errors = {}
        if user_input is not None:
            values = {key: user_input[key] for key in defaults}
            if not (
                low <= values["heat_away"] <= values["heat_occupied"] <= high
                and low <= values["cool_occupied"] <= values["cool_away"] <= high
            ):
                errors["base"] = "invalid_recovery_targets"
            elif (
                user_input["enabled"] and presence.get("mode", "disabled") == "disabled"
            ):
                errors["base"] = "presence_required"
            else:
                self.recovery_options = {
                    **presence,
                    "recovery_enabled": user_input["enabled"],
                    "targets": values,
                    "returns": dict(presence.get("returns", {})),
                }
                owners = (
                    ("household",)
                    if presence.get("mode") == "occupancy"
                    else presence.get("people", ())
                )
                self.return_owners = iter(owners if user_input["enabled"] else ())
                return self.next_return_owner()
        return self.async_show_form(
            step_id="recovery",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "enabled", default=presence.get("recovery_enabled", False)
                    ): bool,
                    **{
                        vol.Required(key, default=targets.get(key, default)): vol.All(
                            vol.Coerce(float), vol.Range(min=low, max=high)
                        )
                        for key, default in defaults.items()
                    },
                }
            ),
            errors=errors,
        )

    def next_return_owner(self, errors=None):
        if errors is None:
            self.return_owner = next(self.return_owners, None)
        if self.return_owner is None:
            return self.async_create_entry(
                title="",
                data={**self.config_entry.options, "presence": self.recovery_options},
            )
        owner = self.return_owner
        saved = self.recovery_options["returns"].get(owner, {})
        state = self.hass.states.get(owner) if owner != "household" else None
        return self.async_show_form(
            step_id="return_schedule",
            description_placeholders={
                "resident": state.name
                if state
                else ("Household" if owner == "household" else owner)
            },
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        day,
                        description={"suggested_value": saved[day]}
                        if day in saved
                        else {},
                    ): selector.TimeSelector()
                    for day in WEEKDAYS
                }
            ),
            errors=errors or {},
        )

    async def async_step_return_schedule(self, user_input):
        try:
            parsed = {
                day: time.fromisoformat(value)
                for day, value in user_input.items()
                if value
            }
            if any(value.tzinfo is not None for value in parsed.values()):
                raise ValueError("local civil time required")
        except ValueError:
            return self.next_return_owner({"base": "invalid_return_time"})
        self.recovery_options["returns"][self.return_owner] = {
            day: value.isoformat() for day, value in parsed.items()
        }
        return self.next_return_owner()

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
                        **{
                            key: user_input.get(key, "")
                            for key in DEFAULTS
                            if key != "nws" or settings.get("nws")
                        },
                    },
                )
        return self.async_show_form(
            step_id="inputs",
            data_schema=vol.Schema(
                fields(
                    user_input
                    if user_input is not None
                    else suggested_inputs(self.hass, settings),
                    tuple(
                        key for key in DEFAULTS if key != "nws" or settings.get("nws")
                    ),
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
            entry_settings = {**DEFAULTS, **self.config_entry.data, **settings}
            ecobee = (
                ecobee_entity(self.hass, entry_settings)
                if settings.get("ecobee_threshold_source")
                else None
            )
            separation = values["separation"]
            separation = max(
                separation,
                manual_thresholds(settings, ecobee).get("heat_cool_min_delta", 0),
            )
            if not (
                65
                <= values["extreme_low"]
                <= values["normal_low"]
                < values["normal_high"]
                <= values["extreme_high"]
                <= 86
                and 67 <= values["normal_low"]
                and values["normal_high"] <= 84
                and 0 < separation < values["normal_high"] - values["normal_low"] - 2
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
        ecobee = ecobee_entity(
            self.hass, {**DEFAULTS, **self.config_entry.data, **options}
        )
        if ecobee:
            return await self.async_step_ecobee_equipment()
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

    async def async_step_ecobee_equipment(self, user_input=None):
        options = self.config_entry.options
        settings = {**DEFAULTS, **POLICY, **self.config_entry.data, **options}
        ecobee = ecobee_entity(self.hass, settings)
        if ecobee is None:
            return await self.async_step_equipment()
        thresholds = manual_thresholds(options, ecobee)
        automatic = imported_thresholds(self.hass, ecobee)
        shared = (*EQUIPMENT_RATINGS, "run_on_minutes")
        errors = {}
        if user_input is not None:
            if user_input.get("heat_cool_min_delta", 0) >= (
                settings["normal_high"] - settings["normal_low"] - 2
            ):
                errors["heat_cool_min_delta"] = "invalid_bounds"
            elif user_input.get("staging_rule") == COMBINED and not thresholds_known(
                user_input
            ):
                errors["staging_rule"] = "combined_thresholds"
            else:
                return self.async_create_entry(
                    title="",
                    data={
                        **{
                            key: value
                            for key, value in options.items()
                            if key not in shared
                        },
                        **{key: user_input[key] for key in shared if key in user_input},
                        "ecobee_threshold_source": ecobee.entity_id,
                        "ecobee_thresholds": {
                            key: value
                            for key, value in user_input.items()
                            if key not in shared and value != "unverified"
                        },
                    },
                )
        values = {**options, **thresholds} if user_input is None else user_input
        return self.async_show_form(
            step_id="ecobee_equipment",
            data_schema=vol.Schema(
                {
                    **fields(values, shared),
                    vol.Optional(
                        "staging_rule", default=values.get("staging_rule", "unverified")
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["unverified", *STAGING_FIELDS],
                            translation_key="ecobee_staging_rule",
                        )
                    ),
                    **fields(values, THRESHOLDS),
                    vol.Optional(
                        "reverse_staging",
                        default=values.get("reverse_staging", "unverified"),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["unverified", "on", "off"],
                            translation_key="ecobee_reverse_staging",
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                key: f"{automatic[key]:g}" if key in automatic else "—"
                for key in IMPORTED_THRESHOLDS
            },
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
