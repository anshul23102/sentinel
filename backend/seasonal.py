"""Short-horizon forecasting.

Holt's linear (double) exponential smoothing: level plus trend. Unlike a
straight-line regression, which weighs every point equally, it discounts older
points, so it reacts faster when the slope changes. It drives the "forecast in
5 seconds" figure on latency alerts and takes no part in detection. Seasonality
is handled by metric_detector.py.
"""
import numpy as np
from statsmodels.tsa.holtwinters import Holt


def holt_linear_forecast(window: list[float], steps_ahead: int = 5) -> float:
    """Holt's linear (double) exponential smoothing: level + trend, no
    seasonal component — the right tool for a short (few-second) horizon
    forecast, where a full seasonal model wouldn't even apply."""
    if len(window) < 5:
        return window[-1] if window else 0.0
    arr = np.array(window, dtype=float)
    # Guard against a fully flat series - statsmodels can warn/misbehave on zero variance
    if arr.std() == 0:
        return float(arr[-1])
    try:
        model = Holt(arr, initialization_method="estimated").fit(optimized=True)
        forecast = model.forecast(steps_ahead)
        return float(forecast[-1])
    except Exception:
        # Fall back to the last observed value rather than crash the detector
        return float(arr[-1])
