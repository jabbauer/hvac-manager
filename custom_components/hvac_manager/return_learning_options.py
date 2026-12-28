"""Configuration fields for opt-in resident return observation."""

import voluptuous as vol
from homeassistant.helpers import selector

RETURN_MODES = ("off", "observe", "suggest")


def return_learning_mode(settings):
    mode = settings.get("mode")
    return (
        mode
        if mode in RETURN_MODES
        else "observe"
        if settings.get("enabled")
        else "off"
    )


def return_learning_schema(settings):
    return vol.Schema(
        {
            vol.Required(
                "mode", default=return_learning_mode(settings)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(RETURN_MODES), translation_key="return_learning_mode"
                )
            ),
            vol.Optional(
                "people", default=settings.get("people", [])
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="person", multiple=True)
            ),
            vol.Optional("work_hours", default=settings.get("work_hours", 12)): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=16)
            ),
            vol.Optional(
                "work_hours_people", default=settings.get("work_hours_people", [])
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="person", multiple=True)
            ),
            vol.Optional(
                "work_zones", default=settings.get("work_zones", [])
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="zone", multiple=True)
            ),
        }
    )


def validate_return_learning(settings):
    if return_learning_mode(settings) != "off" and not settings.get("people"):
        return {"people": "return_learning_people_required"}
    if not set(settings.get("work_hours_people", ())).issubset(
        settings.get("people", ())
    ):
        return {"work_hours_people": "return_learning_people_required"}
    return {}
