from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Tuple


@dataclass
class StabilityResult:
    is_stable: bool
    timed_out: bool
    elapsed_in_step_s: float
    window_delta_t_c: float
    max_filtered_lead_c: float


class StabilityDetector:
    """Detects temperature stabilization or fixed-duration completion and tracks peak filtered lead temp."""

    def __init__(
        self,
        mode: str = "AUTO_STABILIZE",
        min_hold_s: float = 60.0,
        window_s: float = 300.0,
        max_delta_t_c: float = 0.5,
        max_step_timeout_s: float = 1800.0,
        fixed_step_duration_s: float = 600.0,
    ) -> None:
        self.mode = mode.strip().upper()
        self.min_hold_s = max(0.0, float(min_hold_s))
        self.window_s = max(5.0, float(window_s))
        self.max_delta_t_c = max(0.01, float(max_delta_t_c))
        self.max_step_timeout_s = max(10.0, float(max_step_timeout_s))
        self.fixed_step_duration_s = max(5.0, float(fixed_step_duration_s))
        self._samples: Deque[Tuple[float, float]] = deque()
        self._peak_lead_c: float = float("-inf")
        self._step_start_sim_s: float = 0.0

    def start_step(self, step_start_sim_s: float) -> None:
        self._samples.clear()
        self._peak_lead_c = float("-inf")
        self._step_start_sim_s = float(step_start_sim_s)

    def update(self, sim_elapsed_s: float, filtered_lead_c: float) -> StabilityResult:
        elapsed_in_step = max(0.0, float(sim_elapsed_s) - self._step_start_sim_s)

        if filtered_lead_c == filtered_lead_c:
            self._samples.append((float(sim_elapsed_s), float(filtered_lead_c)))
            if float(filtered_lead_c) > self._peak_lead_c:
                self._peak_lead_c = float(filtered_lead_c)

        cutoff_t = float(sim_elapsed_s) - self.window_s
        while self._samples and self._samples[0][0] < cutoff_t:
            self._samples.popleft()

        peak_out = self._peak_lead_c if self._peak_lead_c != float("-inf") else float("nan")

        if self.mode == "FIXED_TIME":
            done = elapsed_in_step >= self.fixed_step_duration_s
            return StabilityResult(
                is_stable=done,
                timed_out=False,
                elapsed_in_step_s=elapsed_in_step,
                window_delta_t_c=0.0,
                max_filtered_lead_c=peak_out,
            )

        if len(self._samples) >= 2:
            vals = [v for _, v in self._samples]
            win_span_s = self._samples[-1][0] - self._samples[0][0]
            delta_t = max(vals) - min(vals)
        else:
            win_span_s = 0.0
            delta_t = float("inf")

        stable_now = (
            elapsed_in_step >= self.min_hold_s
            and win_span_s >= min(self.window_s, max(5.0, self.min_hold_s))
            and delta_t <= self.max_delta_t_c
        )
        timed_out = elapsed_in_step >= self.max_step_timeout_s

        return StabilityResult(
            is_stable=stable_now,
            timed_out=timed_out,
            elapsed_in_step_s=elapsed_in_step,
            window_delta_t_c=delta_t if delta_t != float("inf") else float("nan"),
            max_filtered_lead_c=peak_out,
        )
