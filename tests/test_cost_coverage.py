from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.hvac_manager.coordinator import Manager
from custom_components.hvac_manager.metrics import Metrics
from custom_components.hvac_manager.rates import Prices


def test_priced_portion_remains_visible_when_daily_totals_are_incomplete():
    now = datetime(2026, 12, 13, 20, tzinfo=UTC)
    hour = {
        "kwh": 0.2,
        "therms": 0.3,
        "gas": 0.21,
        "unknown_electric": True,
        "unknown_gas": True,
        "running": 0.15,
    }
    history = {
        "summaries": {"2026-12-13": {"hours": {now.isoformat(): hour}, "events": {}}}
    }
    metrics = Metrics(history)
    result = metrics.totals(now, Prices())
    assert all(result[key] is None for key in ("cost", "electric", "kwh", "therms"))
    assert result["known"] == pytest.approx(
        {"kwh": 0.2, "therms": 0.3, "electric": 0.03, "gas": 0.21, "cost": 0.24}
    )
    hour["running"] = None
    unpriced = metrics.totals(now, Prices())["known"]
    assert unpriced["kwh"] == 0.2
    assert unpriced["electric"] is None
    assert unpriced["cost"] == 0.21


def test_missing_usage_does_not_appear_as_a_zero_dollar_partial_estimate():
    now = datetime(2026, 12, 13, 20, tzinfo=UTC)
    bucket = {
        "kwh": 0,
        "therms": 0,
        "gas": 0,
        "unknown_electric": True,
        "unknown_gas": True,
        "running": 0.15,
    }
    history = {
        "summaries": {"2026-12-13": {"hours": {now.isoformat(): bucket}, "events": {}}}
    }
    assert Metrics(history).totals(now, Prices())["known"]["cost"] is None


@pytest.mark.asyncio
async def test_minute_tick_retries_failed_weather_on_five_minute_boundaries():
    now = datetime(2026, 12, 13, 20, 5, tzinfo=UTC)
    manager = SimpleNamespace(
        closed=False,
        refresh=Mock(),
        weather_failed=True,
        refresh_weather=AsyncMock(),
        schedule_gas=Mock(),
        schedule_realtime=Mock(),
        last_flush=now,
        fit_at=now.replace(hour=21),
    )
    await Manager.tick(manager, now.replace(minute=4))
    manager.refresh_weather.assert_not_awaited()
    await Manager.tick(manager, now)
    manager.refresh_weather.assert_awaited_once_with(now)
    manager.weather_failed = False
    await Manager.tick(manager, now.replace(minute=10))
    assert manager.refresh_weather.await_count == 1
