from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any, Deque, Tuple


@dataclass
class SafetyVerdict:
    warning_100c: bool
    cutoff_130c: bool
    reason: str = ""
    tc_open_fault: bool = False
    tc_detached_suspected: bool = False
    tc_reason: str = ""


class SafetyMonitor:
    """Two-tier thermal safety monitor (>=100C warning, >=130C cutoff) + TC open/detachment detection."""

    def __init__(
        self,
        warning_temp_c: float = 100.0,
        cutoff_temp_c: float = 130.0,
        debounce_count: int = 2,
        tc_min_valid_c: float = -100.0,
        tc_max_valid_c: float = 900.0,
        tc_drop_min_lead_c: float = 45.0,
        tc_drop_threshold_c: float = 6.0,
        tc_drop_window_s: float = 5.0,
        tc_drop_debounce_count: int = 2,
        tc_no_response_time_s: float = 60.0,
        tc_no_response_min_power_w: float = 0.5,
        tc_no_response_min_delta_t_c: float = 2.0,
        tc_grace_period_s: float = 20.0,
    ) -> None:
        self.warning_temp_c = float(warning_temp_c)
        self.cutoff_temp_c = float(cutoff_temp_c)
        self.debounce_count = max(1, int(debounce_count))

        self.tc_min_valid_c = float(tc_min_valid_c)
        self.tc_max_valid_c = float(tc_max_valid_c)
        self.tc_drop_min_lead_c = float(tc_drop_min_lead_c)
        self.tc_drop_threshold_c = float(tc_drop_threshold_c)
        self.tc_drop_window_s = max(1.0, float(tc_drop_window_s))
        self.tc_drop_debounce_count = max(1, int(tc_drop_debounce_count))
        self.tc_no_response_time_s = max(1.0, float(tc_no_response_time_s))
        self.tc_no_response_min_power_w = float(tc_no_response_min_power_w)
        self.tc_no_response_min_delta_t_c = float(tc_no_response_min_delta_t_c)
        self.tc_grace_period_s = max(0.0, float(tc_grace_period_s))

        self._above_cutoff_streak = 0
        self._drop_streak = 0
        self._recent_temps: Deque[Tuple[float, float]] = deque()
        self._grace_until_s: float = -1.0

    def reset(self) -> None:
        self._above_cutoff_streak = 0
        self._drop_streak = 0
        self._recent_temps.clear()
        self._grace_until_s = -1.0

    def acknowledge_tc_warning(self, current_elapsed_s: float) -> None:
        """Reset detachment baseline and apply a grace period after operator clicks Proceed."""
        self._drop_streak = 0
        self._recent_temps.clear()
        self._grace_until_s = float(current_elapsed_s) + self.tc_grace_period_s

    def check_thermocouple(
        self,
        raw_lead: Any,
        filtered_lead_c: float,
        ambient_c: float,
        power_w: float,
        output_on: bool,
        elapsed_s: float,
        step_elapsed_s: float,
    ) -> Tuple[bool, bool, str]:
        """Return (tc_open_fault, tc_detached_suspected, tc_reason)."""
        # Level A: Hard Sensor Fault (TC_OPEN_FAULT)
        if isinstance(raw_lead, str):
            upper = raw_lead.strip().upper()
            if any(tok in upper for tok in ("OPEN", "BURN", "ERR")):
                return True, False, f"TC_OPEN_FAULT: Logger returned '{raw_lead.strip()}'"
        try:
            raw_val = float(raw_lead)
        except (TypeError, ValueError):
            return True, False, f"TC_OPEN_FAULT: Invalid thermocouple reading '{raw_lead}'"

        if math.isnan(raw_val) or math.isinf(raw_val):
            return True, False, "TC_OPEN_FAULT: Thermocouple reading is NaN/Inf (open circuit or burnout)"
        if raw_val < self.tc_min_valid_c or raw_val > self.tc_max_valid_c:
            return (
                True,
                False,
                f"TC_OPEN_FAULT: Out-of-range temperature {raw_val:.1f} C (valid {self.tc_min_valid_c:.0f}..{self.tc_max_valid_c:.0f} C)",
            )

        # Level B: Suspected Detachment (TC_DETACHED_SUSPECTED)
        if not output_on:
            self._drop_streak = 0
            return False, False, ""

        temp_c = raw_val if math.isnan(filtered_lead_c) or math.isinf(filtered_lead_c) else float(filtered_lead_c)

        if elapsed_s < self._grace_until_s:
            self._recent_temps.append((elapsed_s, temp_c))
            while self._recent_temps and (elapsed_s - self._recent_temps[0][0]) > self.tc_drop_window_s:
                self._recent_temps.popleft()
            self._drop_streak = 0
            return False, False, ""

        # Maintain sliding window for sudden drop check
        while self._recent_temps and (elapsed_s - self._recent_temps[0][0]) > self.tc_drop_window_s:
            self._recent_temps.popleft()

        recent_max = max((t for _, t in self._recent_temps), default=temp_c)
        self._recent_temps.append((elapsed_s, temp_c))

        if recent_max >= self.tc_drop_min_lead_c and (recent_max - temp_c) >= self.tc_drop_threshold_c:
            self._drop_streak += 1
            if self._drop_streak >= self.tc_drop_debounce_count:
                return (
                    False,
                    True,
                    f"Sudden Lead Temp drop of {recent_max - temp_c:.1f} C within {self.tc_drop_window_s:.0f} s "
                    f"(from {recent_max:.1f} C to {temp_c:.1f} C)",
                )
        else:
            self._drop_streak = 0

        # No thermal response check
        if power_w >= self.tc_no_response_min_power_w and step_elapsed_s >= self.tc_no_response_time_s:
            delta_t = temp_c - float(ambient_c)
            if delta_t < self.tc_no_response_min_delta_t_c:
                return (
                    False,
                    True,
                    f"No thermal response after {step_elapsed_s:.0f} s at {power_w:.2f} W "
                    f"(Delta T = {delta_t:.1f} C < {self.tc_no_response_min_delta_t_c:.1f} C)",
                )

        return False, False, ""

    def evaluate(
        self,
        raw_lead_c: Any,
        filtered_lead_c: float,
        ambient_c: float = 24.5,
        power_w: float = 0.0,
        output_on: bool = False,
        elapsed_s: float = 0.0,
        step_elapsed_s: float = 0.0,
    ) -> SafetyVerdict:
        tc_open, tc_detached, tc_reason = self.check_thermocouple(
            raw_lead=raw_lead_c,
            filtered_lead_c=filtered_lead_c,
            ambient_c=ambient_c,
            power_w=power_w,
            output_on=output_on,
            elapsed_s=elapsed_s,
            step_elapsed_s=step_elapsed_s,
        )
        if tc_open:
            return SafetyVerdict(
                warning_100c=False,
                cutoff_130c=False,
                reason=tc_reason,
                tc_open_fault=True,
                tc_detached_suspected=False,
                tc_reason=tc_reason,
            )

        raw_float = float(raw_lead_c)
        temp_check = raw_float if not (math.isnan(raw_float) or math.isinf(raw_float)) else filtered_lead_c
        if math.isnan(temp_check) or math.isinf(temp_check):
            return SafetyVerdict(
                warning_100c=False,
                cutoff_130c=False,
                reason="",
                tc_open_fault=False,
                tc_detached_suspected=tc_detached,
                tc_reason=tc_reason,
            )

        warn = bool(temp_check >= self.warning_temp_c)
        if temp_check >= self.cutoff_temp_c:
            self._above_cutoff_streak += 1
        else:
            self._above_cutoff_streak = 0

        if self._above_cutoff_streak >= self.debounce_count:
            return SafetyVerdict(
                warning_100c=warn,
                cutoff_130c=True,
                reason=f"Mandatory cutoff reached: Lead Temp {temp_check:.1f} C >= {self.cutoff_temp_c:.1f} C",
                tc_open_fault=False,
                tc_detached_suspected=tc_detached,
                tc_reason=tc_reason,
            )

        return SafetyVerdict(
            warning_100c=warn,
            cutoff_130c=False,
            reason="",
            tc_open_fault=False,
            tc_detached_suspected=tc_detached,
            tc_reason=tc_reason,
        )
