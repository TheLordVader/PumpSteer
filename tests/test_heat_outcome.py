import pytest
from probes.heat_outcome import audit


def quarter(slot, rate, interval):
    return dict(
        slot=slot, rate=rate, meters={"hp": interval}, target=20, low=19.2, brake=1
    )


def test_delay_changes_bounds_not_total_energy():
    rows = [quarter(1, -2, [0, 840, 1, 1]), quarter(2, 2, [-60, 20, 2, 2])]
    result = audit(rows, 0.5)
    t = result["channels"]["hp"]
    assert t["kwh"] == 3 and t["unpriced_kwh"] == 0
    assert (t["cost_low"], t["cost_high"]) == (-4.5, 3.5)
    assert result["observed_quarters"]["below_eco"] == 2
    rows[1]["rate"] = None
    assert audit(rows)["channels"]["hp"]["unpriced_kwh"] == 2


@pytest.mark.parametrize(
    "bad",
    [[-61, 20, 1, 1], [-59, 20, 1, 1], [-60, 20, 1, -1], [-60, 20, float("nan"), 1]],
)
def test_reject_reset_nonfinite_or_discontinuous_meter(bad):
    with pytest.raises(ValueError):
        audit([quarter(1, 1, [0, 840, 1, 1]), quarter(2, 2, bad)])


def test_first_partial_slot_and_exact_price_boundary():
    rows = [quarter(1, 1, [-10, 500, 2, 1]), quarter(2, 2, [-400, 0, 1, 1])]
    t = audit(rows)["channels"]["hp"]
    assert t["unpriced_kwh"] == 2
    assert t["cost_low"] == t["cost_high"] == 1


def test_closed_end_and_missing_quarter():
    r = audit([quarter(1, 1, [0, 900, 2, 1]), quarter(3, 4, [-900, 900, 2, 1])])
    assert r["channels"]["hp"]["cost_high"] == 2
    assert r["channels"]["hp"]["unpriced_kwh"] == 2
    assert r["observed_quarters"]["missing_quarters"] == 1
