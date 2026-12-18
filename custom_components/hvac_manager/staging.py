"""Explicit furnace trigger settings shared by setup and projections."""

from math import isfinite

COMBINED = "temperature_or_runtime"
STAGING_FIELDS = {
    "temperature": ("heat_stage_2_temp_delta",),
    "runtime": ("heat_stage_1_max_runtime",),
    COMBINED: ("heat_stage_2_temp_delta", "heat_stage_1_max_runtime"),
}


def thresholds_known(native):
    fields = STAGING_FIELDS.get(native.get("staging_rule"))
    return bool(fields) and all(
        type(value := native.get(key)) in (int, float) and isfinite(value) and value > 0
        for key in fields
    )
