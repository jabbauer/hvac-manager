from datetime import date
from decimal import Decimal

from custom_components.hvac_manager.nicor import (
    DOCUMENTS,
    Component,
    marginal,
    select_rates,
)


def test_new_installation_requires_local_tariff_inputs():
    day = date(2027, 1, 1)
    riders = [
        Component(key, Decimal("0.10"), day, None, "", "verified")
        for key in DOCUMENTS
    ]
    assert marginal(select_rates(day, riders)) is None
    overrides = [
        {"component": key, "effective_from": day.isoformat(), "rate": rate}
        for key, rate in (
            ("municipal", "0"),
            ("utility_fund", "0.001"),
            ("state_tax", "0.02"),
        )
    ]
    assert marginal(select_rates(day, riders, overrides)) == Decimal("0.62060")


def test_existing_installation_can_read_cached_local_tariff():
    day = date(2027, 1, 1)
    cached = [
        Component(key, Decimal(rate), day, None, "", "verified")
        for key, rate in (
            *((key, "0.10") for key in DOCUMENTS),
            ("municipal", "0.01"),
            ("utility_fund", "0"),
            ("state_tax", "0.02"),
        )
    ]
    assert marginal(select_rates(day, cached)) == Decimal("0.63")
