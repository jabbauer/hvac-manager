"""Display evidence must remain independent from control freshness."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Obj

from custom_components.hvac_manager.dashboard import Dashboard, loss_points, reading
from custom_components.hvac_manager.inputs import freshness
from custom_components.hvac_manager.model import Model

NOW = datetime(2026, 12, 18, 18, tzinfo=UTC)


async def test_display_can_keep_stale_unchanged_homekit_value(hass):
    stamp = NOW - timedelta(hours=3)
    state = Obj(
        attributes={"unit_of_measurement": "%"}, state="38", last_reported=stamp
    )
    assert freshness(NOW, state, 90) == "stale"
    display = Dashboard(hass, {"humidity": "sensor.rh"})
    display.hass = Obj(states={"sensor.rh": state})
    snap = Obj(now=NOW, humidity=None)
    display.observe(snap, {NOW: -0.02})
    assert display.last["rh"] == [stamp.timestamp(), 38]
    assert display.quotes[NOW.timestamp()] == -0.02
    state.state = "unavailable"
    snap.now += timedelta(minutes=1)
    display.observe(snap, {})
    assert display.series["rh"][-1][1] is None
    assert display.last["rh"] == [stamp.timestamp(), 38]
    assert not display.quotes
    assert snap.humidity is None


def test_weather_units_and_missing_values():
    state = Obj(state="sunny", attributes={"wind_speed": 1, "wind_speed_unit": "m/s"})
    assert reading("wind", state) == 2.237
    state.attributes.pop("wind_speed_unit")
    assert reading("wind", state) is None
    assert (
        reading("rain", Obj(state="0.5", attributes={"unit_of_measurement": "in"}))
        == 12.7
    )
    assert reading("rh", None) is None
    assert reading("wind", None) is None


async def test_idle_trace_excludes_warm_tail_and_breaks_at_invalid_intervals(hass):
    rows = [
        dict(
            time=NOW.timestamp() - 900 + i * 300,
            air=air,
            outdoor=33,
            action="idle",
            valid=True,
            small=0,
            large=0,
            cool=0,
        )
        for i, air in enumerate([68, 69, 68.9, 68.8])
    ]
    history = {"observations": rows}
    manager = Obj(
        records=Obj(history=history),
        snapshot=Obj(now=NOW),
        model=Model(thermal={"outdoor": 0.05, "small": 4}),
    )
    display = Dashboard(hass, {})
    data = display.view(manager)
    assert data["loss"] == [[33, 1.2, 69]]
    assert data["curves"]["69"][0] == [33, 1.8]
    rows[2]["small"] = 0.2
    assert not loss_points(history, NOW.timestamp())
    rows[2].update(small=0, valid=False)
    assert not loss_points(history, NOW.timestamp())
