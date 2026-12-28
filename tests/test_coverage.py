"""Dated PJM / combined template acceptance tests, including both DST folds."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from custom_components.hvac_manager import api, coordinator
from custom_components.hvac_manager.const import CHICAGO, DEFAULTS
from custom_components.hvac_manager.coverage import publication_policy, starts, validate
from custom_components.hvac_manager.inputs import HOUR, MINUTE, peak_report
from custom_components.hvac_manager.price_learning import collect_hour
from custom_components.hvac_manager.rates import Prices, day_ahead
from custom_components.hvac_manager.supervisor import peak_declarations


def sample(day="2026-12-18", h=11, minute=0):
    intervals = starts(date.fromisoformat(day))
    now = (
        datetime.fromisoformat(day)
        .replace(hour=h, minute=minute, tzinfo=CHICAGO)
        .astimezone(intervals[0].tzinfo)
    )
    raw = {
        "lmp_day": day,
        "as_of": now.isoformat(),
        "hourly_prices": [{"start_utc": t.isoformat(), "price": 0} for t in intervals],
    }
    combined = {
        f"h{i}": (
            4.401
            if 6 <= i < 13
            else 11.654
            if 13 <= i < 19
            else 4.117
            if 19 <= i < 21
            else 3.291
        )
        for i in range(24)
    }
    return now, raw, combined, intervals


def run(now, raw, combined, prior=None):
    return validate(now, combined, raw, now, now, DEFAULTS, prior)


@pytest.mark.parametrize(
    ("h", "m", "status"),
    [
        (12, 59, "pending"),
        (13, 0, "delayed"),
        (13, 59, "delayed"),
        (14, 0, "overdue"),
        (14, 4, "overdue"),
        (23, 0, "unexpected_gap"),
    ],
)
def test_cutoffs(h, m, status):
    now, raw, c, ts = sample(h=h, minute=m)
    raw["hourly_prices"].pop()
    da, masked, coverage, _ = run(now, raw, c)
    assert masked and ts[-1] not in da and len(da) == 23
    assert coverage["status"] == status
    assert coverage["warning"] == (h >= 14)
    assert coverage["missing"] == [int(ts[-1].timestamp())]


@pytest.mark.parametrize(
    ("price", "combined"),
    [(53.4591, 8.637), (-40, -0.709), (0, 3.291), (24.255006, 5.716)],
)
def test_publication_orders_and_rounding(price, combined):
    now, raw, c, ts = sample()
    row = raw["hourly_prices"].pop()
    row["price"] = price
    gap = run(now, raw, c)[0]
    assert ts[-1] not in gap
    assert ts[-1] not in run(now, raw, {**c, "h23": combined})[0]
    raw["hourly_prices"].extend([row, row])
    if price:
        da, _, coverage, wait = run(now, raw, c)
        assert ts[-1] not in da and not coverage["warning"]
        assert run(now + 6 * MINUTE, raw, c, wait)[2]["warning"]
    c["h23"] = combined
    da, _, coverage, _ = run(now, raw, c)
    assert coverage["status"] == "complete"
    assert da[ts[-1]] == pytest.approx(combined / 100)
    assert da == day_ahead(now, c, raw, now, now)[0]


@pytest.mark.parametrize(("day", "size"), [("2026-03-08", 23), ("2026-11-01", 25)])
def test_dst(day, size):
    now, raw, c, ts = sample(day)
    da, _, meta, _ = run(now, raw, c)
    assert meta["raw"] == meta["expected"] == size
    assert len(da) == (23 if size == 25 else size)
    assert len(set(ts)) == size
    exact = {
        "prices": [
            {"start": t.isoformat(), "price": c[f"h{t.astimezone(CHICAGO).hour}"]}
            for t in ts
        ]
    }
    if size == 25:
        raw["hourly_prices"][2]["price"] = 10
        exact["prices"][2]["price"] = 4.291
    da, _, meta, _ = run(now, raw, exact)
    assert len(da) == size and meta["status"] == "complete"
    if size == 25:
        assert da[ts[1]] != da[ts[2]]


def test_outages_conflicts_and_interior_holes():
    now, raw, c, ts = sample()
    for bad in [
        {},
        {**raw, "hourly_prices": []},
        {**raw, "lmp_day": "2026-12-17"},
        {**raw, "pnode_id": -1},
        {**raw, "price_stale": True},
    ]:
        da, _, meta, _ = run(now, bad, c)
        assert not da and meta["warning"]
    row = raw["hourly_prices"].pop(3)
    raw["hourly_prices"].pop()
    for extra in [
        [],
        [row, {**row, "price": 1}],
        [{**row, "price": float("nan")}],
        [{**row, "start_utc": (ts[3] + MINUTE).isoformat()}],
        [{**row, "start_utc": "2026-12-18T03:00:00"}],
    ]:
        da, _, meta, _ = run(
            now, {**raw, "hourly_prices": raw["hourly_prices"] + extra}, c
        )
        assert ts[3] not in da and meta["status"] == "unexpected_gap"
    raw["hourly_prices"].append(row)
    assert run(now + 13 * MINUTE, raw, c)[2]["warning"]


def test_rollover_and_legacy():
    now, raw, c, ts = sample(h=0)
    tomorrow = ts[-1] + HOUR
    assert run(tomorrow, raw, c)[2]["status"] == "synchronizing"
    assert run(tomorrow + 6 * MINUTE, raw, c)[2]["warning"]
    assert not run(tomorrow, raw, c)[0]
    assert (
        validate(now, c, {}, now, None, {"raw_da": ""})[0]
        == day_ahead(now, c, {}, now, None)[0]
    )


def test_repair_idempotence_and_restart():
    m = SimpleNamespace(hass=object(), settings=DEFAULTS)
    now, raw, c, _ = sample(h=14)
    raw["hourly_prices"].pop()
    with patch.object(coordinator, "ir") as ir:
        for minute in range(5):
            coordinator.Manager._coverage_repair(
                m, run(now + minute * MINUTE, raw, c)[2], True
            )
        ir.async_create_issue.assert_called_once()
        for _ in range(2):
            coordinator.Manager._coverage_repair(
                m, {"warning": False, "status": "complete"}, False
            )
        ir.async_delete_issue.assert_called_once()
        m.coverage_checked = False
        coordinator.Manager._coverage_repair(
            m, {"warning": False, "status": "complete"}, False
        )
        assert ir.async_delete_issue.call_count == 2


def test_training_and_forecast_revoke_unconfirmed_future_only():
    now, raw, c, ts = sample()
    da = run(now, raw, c)[0]
    prices = Prices()
    prior = ts[-1] - 7 * 24 * HOUR
    prices.history[prior] = (0.09, "observed")
    book = {"hours": {}}
    collect_hour(book, now, da, None, None, None, {})
    raw["hourly_prices"].pop()
    valid, _, meta, _ = run(now, raw, c)
    collect_hour(book, now, valid, None, None, None, {}, revoked=meta["missing"])
    assert str(int(ts[-1].timestamp())) not in book["hours"]
    slots = prices.update(now, valid, None, None, None, [])
    slot = next(s for s in slots if s.start == ts[-1])
    assert (
        slot.da is None
        and slot.price == 0.09
        and slot.price_quality == "historical estimate"
    )
    assert prices.history[prior] == (0.09, "observed")


def test_opt_in_snapshot():
    manager = SimpleNamespace(
        settings=DEFAULTS, coverage={"version": 1}, snapshot=SimpleNamespace(revision=4)
    )
    c = Mock()
    with (
        patch.object(api, "authorize_view", return_value=manager),
        patch.object(api, "view", side_effect=lambda _: {}),
    ):
        api.snapshot(None, c, {"id": 1})
        c.send_result.assert_called_with(1, {})
        api.snapshot(None, c, {"id": 2, "price_coverage": True})
        c.send_result.assert_called_with(
            2, {"price_coverage": {"version": 1, "revision": 4}}
        )
        c.user.permissions.check_entity.return_value = False
        api.snapshot(None, c, {"id": 4, "price_coverage": True})
        c.send_result.assert_called_with(4, {})
    with patch.object(api, "authorize_view", return_value=None):
        api.snapshot(None, c, {"id": 3, "price_coverage": True})
    assert c.send_result.call_count == 3


@pytest.mark.parametrize("version", ["2.3.1", "2.4.0b1", "2.4.0", "2.4.1"])
def test_pjm_budget_compatibility(version):
    now = sample("2026-07-01")[0]
    data = dict(
        integration_version=version,
        peak_hour_active=True,
        high_risk_day=True,
        actual_activation_time=now.isoformat(),
        max_daily_curtailment_minutes=60,
        predicted_peak_time=now.isoformat(),
        curtailment_minutes_used=60,
    )
    state = SimpleNamespace(state="ok", attributes=data, last_reported=now)
    assert "exhausted" in peak_report(now, state)
    assert not peak_declarations(now, [("pjm", data, True)], 10 * MINUTE)
    data.update(curtailment_minutes_used=0, actual_activation_time="bad")
    assert "invalid" in peak_report(now, state)
    assert not peak_declarations(now, [("pjm", data, True)], 10 * MINUTE)


@pytest.mark.parametrize(("h", "m", "wait"), [(4, 0, 30), (10, 55, 5), (10, 57, 3)])
def test_optimized_deadline(h, m, wait):
    now, raw, combined, ts = sample(h=h, minute=m)
    raw.update(zone="COMED", price_stale=False)
    raw["hourly_prices"].pop()
    meta = dict(
        version=1,
        zone="COMED",
        policy="optimized",
        failed=False,
        day=raw["lmp_day"],
        as_of=raw["as_of"],
        due=(now + wait * MINUTE).isoformat(),
    )

    def check(age, evidence):
        return validate(
            now + age * MINUTE, combined, raw, now, now, DEFAULTS, evidence=evidence
        )[2]["warning"]

    assert not check(wait + 7, meta)
    assert check(wait + 7.01, meta)
    for change in (
        {"policy": "compatibility"},
        {"failed": True},
        {"as_of": "bad"},
        {"due": (now + 90 * MINUTE).isoformat()},
        {"day": "wrong"},
        {"zone": "AEP"},
        {"version": 2},
    ):
        assert check(13, {**meta, **change})
    assert check(13, None)
    raw["hourly_prices"].pop(h)
    assert check(1, meta)


def test_match_pjm_entry_generation():
    from custom_components.hvac_manager.coverage import polling_evidence

    entity = DEFAULTS["raw_da"]
    row = SimpleNamespace(
        platform="pjm",
        config_entry_id="pjm_entry",
        disabled_by=None,
        unique_id="pjm_da_hrl_lmp_COMED",
    )
    registry = SimpleNamespace(async_get=lambda _: row)
    data = {
        "entity": entity,
        "entry": "pjm_entry",
        "generation": "one",
        "zone": "COMED",
    }
    runtime = SimpleNamespace(
        generation="one", prices={entity: data}, is_set=lambda: True
    )
    entry = SimpleNamespace(
        domain="pjm",
        options={"polling": "optimized"},
        data={"zone": "COMED"},
        runtime_data=runtime,
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry=lambda _: entry)
    )
    assert polling_evidence(hass, registry, entity) == data
    for field in data:
        runtime.prices[entity] = {**data, field: "wrong"}
        assert polling_evidence(hass, registry, entity) is None
    runtime.prices[entity] = data
    entry.runtime_data = None
    assert polling_evidence(hass, registry, entity) is None


@pytest.mark.parametrize("version", ["2.4.0", "2.4.1"])
def test_stable_pjm_contract(version):
    from custom_components.hvac_manager.inputs import PEAK_HEARTBEAT

    now = sample("2026-07-01")[0]
    data = dict(
        integration_version=version,
        peak_hour_active=True,
        high_risk_day=True,
        actual_activation_time=now.isoformat(),
        max_daily_curtailment_minutes=60,
        curtailment_minutes_used=0,
        predicted_peak_time=now.isoformat(),
    )
    state = SimpleNamespace(state="ok", attributes=data, last_reported=now)
    assert peak_report(now, state) == PEAK_HEARTBEAT
    assert peak_declarations(
        now, [("pjm", data, True)], 10 * MINUTE, report_times={"pjm": now}
    )
    assert peak_report(now + 31 * MINUTE, state) == "stale"
    for bad in [
        dict(integration_version="2.4.2"),
        dict(high_risk_day="false"),
        dict(curtailment_minutes_used=-1),
        dict(max_daily_curtailment_minutes=True),
        dict(locked_peak_time="2026-07-01T10:00:00"),
    ]:
        state.attributes = {**data, **bad}
        assert peak_report(now, state) not in ("fresh", PEAK_HEARTBEAT)
        assert not peak_declarations(
            now,
            [("pjm", state.attributes, True)],
            10 * MINUTE,
            report_times={"pjm": now},
        )


@pytest.mark.parametrize("h", [12, 13, 14])
def test_publication_window(h):
    now, raw, c, ts = sample(h=h)
    raw["hourly_prices"].pop()
    c["h23"] = None
    da, masked, coverage, _ = run(now, raw, c)
    assert not masked
    prices = Prices()
    prices.history[ts[-1] - 24 * HOUR] = (-0.02, "partial")
    slots = prices.update(now, da, 0, None, None, ())
    q = {"running": "fresh"}
    result = publication_policy(
        now, slots, q, coverage, configured=True, live=True, seen=True
    )
    assert result[0].price == 0 and "live provisional" in q["running"]
    assert result[23 - h].price == (-0.02 if h < 14 else None)
    assert ("historical estimate" in q["day_ahead"]) == (h < 14)
    assert result[24 - h :] == slots[24 - h :]


def test_expected_rollover_and_loss():
    now, raw, c, ts = sample(h=11)
    da, _, coverage, _ = run(now, raw, c)
    prices = Prices()
    prices.update(now - MINUTE, da, -0.01, now - MINUTE, 12, ())

    def check(m, reason="missing", value=None):
        stamp = now + m * MINUTE
        slots = prices.update(stamp, da, value, None, None, ())
        q = {"running": reason}
        result = publication_policy(
            stamp,
            slots,
            q,
            coverage,
            configured=True,
            live=value is not None,
            seen=prices.realtime is not None,
        )
        assert result[1:] == slots[1:]
        return result[0].price, q["running"]

    assert check(0, "previous billing hour")[0] == da[now]
    assert prices.history[now - HOUR][0] == -0.01
    assert check(1, "invalid")[0] is None
    assert "awaiting" in check(14)[1]
    assert check(15)[0] is None
    prices = Prices()
    assert check(6, "fresh", -0.05)[0] == -0.05
    assert check(7)[0] is None
    assert prices.realtime == -0.05
