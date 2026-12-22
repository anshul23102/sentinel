"""Pure-math tests for seasonal.py — each assertion is checked against known
ground truth, not just 'did it run without crashing'. These are the same
checks run manually during development; formalized here so a future change
can't silently regress them."""
import numpy as np
from seasonal import holt_linear_forecast


def test_holt_forecast_beats_ols_on_a_real_slope_change():
    segment1 = [10 + i * 1.0 for i in range(20)]
    segment2 = [segment1[-1] + i * 8.0 for i in range(1, 16)]
    series = segment1 + segment2
    true_next5 = series[-1] + 5 * 8.0

    holt_pred = holt_linear_forecast(series, steps_ahead=5)
    ols_coeffs = np.polyfit(np.arange(20), series[-20:], 1)
    ols_pred = ols_coeffs[0] * 25 + ols_coeffs[1]

    assert abs(holt_pred - true_next5) < abs(ols_pred - true_next5)
    assert abs(holt_pred - true_next5) < 1.0


def test_holt_forecast_degrades_gracefully_on_short_or_flat_input():
    assert holt_linear_forecast([]) == 0.0
    assert holt_linear_forecast([5.0]) == 5.0
    assert holt_linear_forecast([5.0] * 20, steps_ahead=5) == 5.0
