"""Derived statistics must follow the actual complete session sequence."""

from custom_components.pumpsteer import thermal_model as tm


def test_thermal_quantiles_shared_without_crossing_sessions_or_models(monkeypatch):
    model = tm.ThermalModel()
    other = tm.ThermalModel()
    rows = [[0.02, 120, 1], [0.025, 120, 1], [0.03, 120, 1]]
    calls = []
    original = tm._weighted_quantile

    def track(weighted, q):
        calls.append(q)
        return original(weighted, q)

    monkeypatch.setattr(tm, "_weighted_quantile", track)

    def summary():
        return (
            model.tau_iqr_low_hours,
            model.tau_learned_hours,
            model.tau_iqr_high_hours,
            model.tau_uncertainty_pct,
            model.tau_valid,
        )

    assert summary()[1] is None
    model.restore_diagnostics(clean_sessions=rows)
    first = summary()
    assert first[0] < first[1] < first[2]
    count = len(calls)
    assert other.tau_learned_hours is None
    assert summary() == first and len(calls) == count
    model.restore_diagnostics(clean_sessions=[[0.04, 120, 1]] * 3)
    assert summary() != first
    model.restore_diagnostics(clean_sessions=[])
    assert summary()[1] is None
