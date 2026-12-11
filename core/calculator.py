from __future__ import annotations

from collections import deque
import math
from statistics import median
from typing import Deque, Optional


class SignalFilter:
    """Noise filter combining sliding median filter and moving average."""

    def __init__(self, median_window: int = 3, moving_avg_window: int = 5) -> None:
        self.median_window = max(1, int(median_window))
        self.moving_avg_window = max(1, int(moving_avg_window))
        self._med_buf: Deque[float] = deque(maxlen=self.median_window)
        self._avg_buf: Deque[float] = deque(maxlen=self.moving_avg_window)

    def reset(self) -> None:
        self._med_buf.clear()
        self._avg_buf.clear()

    def update(self, value: float) -> float:
        if math.isnan(value) or math.isinf(value):
            return float("nan")
        self._med_buf.append(float(value))
        med_val = float(median(self._med_buf))
        self._avg_buf.append(med_val)
        return sum(self._avg_buf) / len(self._avg_buf)


def compute_delta_t(max_lead_c: float, ambient_c: float) -> float:
    if any(math.isnan(x) or math.isinf(x) for x in (max_lead_c, ambient_c)):
        return float("nan")
    return float(max_lead_c) - float(ambient_c)


def compute_rth(delta_t_c: float, measured_power_w: float, min_power_w: float = 1e-4) -> Optional[float]:
    if math.isnan(delta_t_c) or math.isinf(delta_t_c):
        return None
    if math.isnan(measured_power_w) or math.isinf(measured_power_w) or abs(measured_power_w) <= min_power_w:
        return None
    return float(delta_t_c) / float(measured_power_w)
