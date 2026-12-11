from __future__ import annotations

from typing import Any, Dict


class PureConstantPowerController:
    """Closed-loop voltage-only controller maintaining measured power at target power."""

    def __init__(
        self,
        psu: Any,
        tolerance_pct: float = 1.0,
        max_step_v: float = 0.50,
        fine_step_v: float = 0.03,
    ) -> None:
        self.psu = psu
        self.tolerance_pct = max(0.1, float(tolerance_pct))
        self.max_step_v = max(0.005, float(max_step_v))
        self.fine_step_v = max(0.001, float(fine_step_v))

    def adjust_for_target_power(
        self,
        target_power_w: float,
        measured_power_w: float,
        measured_voltage_v: float,
    ) -> Dict[str, Any]:
        limits = self.psu.get_hardware_limits()
        max_v = float(limits["max_v"])
        current_set_v = float(self.psu.get_set_voltage())

        if target_power_w <= 0.0:
            new_v = self.psu.set_voltage(0.0)
            return {"set_voltage_v": new_v, "at_target": True, "ceiling_reached": False}

        err_w = target_power_w - measured_power_w
        tol_w = target_power_w * (self.tolerance_pct / 100.0)

        if abs(err_w) <= tol_w and current_set_v > 0.0:
            return {"set_voltage_v": current_set_v, "at_target": True, "ceiling_reached": False}

        if measured_voltage_v > 0.05 and measured_power_w > 1e-4:
            # Estimate required voltage scaling: P ~ V^2 => V_new = V_set * sqrt(P_target / P_meas)
            ratio = max(0.1, target_power_w / measured_power_w)
            est_target_v = current_set_v * (ratio ** 0.5)
            raw_dv = (est_target_v - current_set_v) * 0.85
        else:
            raw_dv = 0.35 if err_w > 0 else -0.05

        step_cap = self.fine_step_v if abs(err_w) < (target_power_w * 0.06) else self.max_step_v
        clamped_dv = max(-step_cap, min(step_cap, raw_dv))

        desired_v = current_set_v + clamped_dv
        ceiling_reached = False
        if desired_v >= max_v:
            desired_v = max_v
            ceiling_reached = True
        elif desired_v < 0.0:
            desired_v = 0.0

        applied_v = self.psu.set_voltage(desired_v)
        return {
            "set_voltage_v": applied_v,
            "at_target": abs(target_power_w - measured_power_w) <= tol_w,
            "ceiling_reached": ceiling_reached,
        }
