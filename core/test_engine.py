from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import math
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

try:
    import pyvisa
    _COMM_EXCEPTIONS: Tuple[Type[BaseException], ...] = (
        pyvisa.VisaIOError,
        socket.timeout,
        TimeoutError,
        OSError,
        ConnectionError,
    )
except Exception:
    _COMM_EXCEPTIONS = (socket.timeout, TimeoutError, OSError, ConnectionError)


class InstrumentCommError(RuntimeError):
    """Raised when an instrument fails to respond after configured retries."""

from config.app_info import DATETIME_FMT
from .calculator import SignalFilter, compute_delta_t, compute_rth
from .power_controller import PureConstantPowerController
from .safety_monitor import SafetyMonitor
from .stability_detector import StabilityDetector


def format_duration_hms(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


@dataclass
class StepSummaryRecord:
    step: int
    target_power_w: float
    voltage_v: float
    current_a: float
    power_w: float
    max_lead_c: float
    ambient_c: float
    delta_t_c: float
    rth_c_per_w: Optional[float]
    record_type: str
    timestamp: str
    elapsed_s: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["rth_c_per_w"] = "" if self.rth_c_per_w is None else round(self.rth_c_per_w, 2)
        d["target_power_w"] = round(self.target_power_w, 3)
        d["voltage_v"] = round(self.voltage_v, 4)
        d["current_a"] = round(self.current_a, 5)
        d["power_w"] = round(self.power_w, 4)
        d["max_lead_c"] = round(self.max_lead_c, 1)
        d["ambient_c"] = round(self.ambient_c, 1)
        d["delta_t_c"] = round(self.delta_t_c, 1)
        d["elapsed_s"] = round(self.elapsed_s, 1)
        return d


class TestEngine:
    """IECEx Thermal Derating execution engine (0.5x start, pure constant power, 100C warning, 130C cutoff)."""

    def __init__(
        self,
        psu: Any,
        power_meter: Any,
        logger: Any,
        settings: Dict[str, Any],
        on_sample: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_step_recorded: Optional[Callable[[StepSummaryRecord], None]] = None,
        on_finished: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_log: Optional[Callable[[str, str], None]] = None,
        on_tc_warning: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.psu = psu
        self.power_meter = power_meter
        self.logger = logger
        self.settings = settings
        self.on_sample = on_sample
        self.on_step_recorded = on_step_recorded
        self.on_finished = on_finished
        self.on_log = on_log
        self.on_tc_warning = on_tc_warning

        uut_cfg = settings.get("uut", {})
        psu_cfg = settings.get("psu", {})
        stab_cfg = settings.get("stability", {})
        filt_cfg = settings.get("filtering", {})

        self.rated_power_w = float(uut_cfg.get("rated_power_w", 2.0))
        self.start_multiplier = float(uut_cfg.get("start_multiplier", 0.5))
        self.step_size_w = max(0.01, float(uut_cfg.get("step_size_w", 0.25)))
        self.warning_temp_c = float(uut_cfg.get("warning_temp_c", 100.0))
        self.cutoff_temp_c = float(uut_cfg.get("cutoff_temp_c", 130.0))

        self.poll_interval_s = max(0.05, float(psu_cfg.get("poll_interval_s", 1.0)))
        self.step_settling_s = max(0.0, float(psu_cfg.get("step_settling_s", 0.8)))
        self.sim_time_scale = max(0.1, float(settings.get("sim_time_scale", 10.0)))
        self.simulation_mode = bool(settings.get("simulation_mode", True))

        self.power_ctrl = PureConstantPowerController(
            psu=self.psu,
            tolerance_pct=float(psu_cfg.get("power_tolerance_pct", 1.0)),
        )
        self.lead_filter = SignalFilter(
            median_window=int(filt_cfg.get("median_window", 3)),
            moving_avg_window=int(filt_cfg.get("moving_avg_window", 5)),
        )
        self.amb_filter = SignalFilter(
            median_window=int(filt_cfg.get("median_window", 3)),
            moving_avg_window=int(filt_cfg.get("moving_avg_window", 5)),
        )
        self.stability = StabilityDetector(
            mode=str(stab_cfg.get("mode", "AUTO_STABILIZE")),
            min_hold_s=float(stab_cfg.get("min_hold_s", 60.0)),
            window_s=float(stab_cfg.get("window_s", 300.0)),
            max_delta_t_c=float(stab_cfg.get("max_delta_t_c", 0.5)),
            max_step_timeout_s=float(stab_cfg.get("max_step_timeout_s", 1800.0)),
            fixed_step_duration_s=float(stab_cfg.get("fixed_step_duration_s", 600.0)),
        )
        safety_cfg = settings.get("safety", {})
        self.safety = SafetyMonitor(
            warning_temp_c=self.warning_temp_c,
            cutoff_temp_c=self.cutoff_temp_c,
            debounce_count=int(filt_cfg.get("cutoff_debounce_count", 2)),
            tc_min_valid_c=float(safety_cfg.get("tc_min_valid_c", -100.0)),
            tc_max_valid_c=float(safety_cfg.get("tc_max_valid_c", 900.0)),
            tc_drop_min_lead_c=float(safety_cfg.get("tc_drop_min_lead_c", 45.0)),
            tc_drop_threshold_c=float(safety_cfg.get("tc_drop_threshold_c", 6.0)),
            tc_drop_window_s=float(safety_cfg.get("tc_drop_window_s", 5.0)),
            tc_drop_debounce_count=int(safety_cfg.get("tc_drop_debounce_count", 2)),
            tc_no_response_time_s=float(safety_cfg.get("tc_no_response_time_s", 60.0)),
            tc_no_response_min_power_w=float(safety_cfg.get("tc_no_response_min_power_w", 0.5)),
            tc_no_response_min_delta_t_c=float(safety_cfg.get("tc_no_response_min_delta_t_c", 2.0)),
            tc_grace_period_s=float(safety_cfg.get("tc_grace_period_s", 20.0)),
        )

        self._stop_event = threading.Event()
        self._unpaused_event = threading.Event()
        self._unpaused_event.set()
        self._stop_record_type: str = "STOPPED_VERIFY"
        self._stop_reason_override: Optional[str] = None
        self._last_sim_elapsed_s: float = 0.0
        self._timer_lock = threading.Lock()
        self._start_mono: Optional[float] = None
        self._pause_started_mono: Optional[float] = None
        self._paused_accum_s: float = 0.0
        self._final_duration_s: Optional[float] = None
        self._start_timestamp: str = ""
        self._end_timestamp: str = ""
        self.records: List[StepSummaryRecord] = []
        self.last_sample: Optional[Dict[str, Any]] = None

    def _log(self, level: str, message: str) -> None:
        if self.on_log:
            try:
                self.on_log(level, message)
            except Exception:
                pass

    def _call_with_retry(
        self,
        label: str,
        fn: Callable[[], Any],
        max_retries: int = 2,
        backoff_s: float = 0.5,
    ) -> Any:
        last_exc: Optional[BaseException] = None
        for attempt in range(max_retries + 1):
            try:
                return fn()
            except _COMM_EXCEPTIONS as exc:
                last_exc = exc
                if attempt < max_retries:
                    self._log(
                        "WARN",
                        f"{label} communication error ({exc}); retry {attempt + 1}/{max_retries} in {backoff_s:.1f} s...",
                    )
                    time.sleep(backoff_s)
        raise InstrumentCommError(f"COMM_FAULT: {label} failed after {max_retries + 1} attempts ({last_exc})")

    def get_elapsed_duration_s(self) -> float:
        with self._timer_lock:
            if self._final_duration_s is not None:
                return self._final_duration_s
            if self._start_mono is None:
                return 0.0
            now = self._pause_started_mono if self._pause_started_mono is not None else time.monotonic()
            return max(0.0, now - self._start_mono - self._paused_accum_s)

    def pause(self, log_message: Optional[str] = None) -> None:
        if self._unpaused_event.is_set():
            with self._timer_lock:
                if self._pause_started_mono is None:
                    self._pause_started_mono = time.monotonic()
            self._unpaused_event.clear()
            self._log("WARN", log_message or "Test PAUSED (Awaiting Stop Confirmation)")

    def resume(self) -> None:
        if not self._unpaused_event.is_set():
            with self._timer_lock:
                if self._pause_started_mono is not None:
                    self._paused_accum_s += max(0.0, time.monotonic() - self._pause_started_mono)
                    self._pause_started_mono = None
            self._unpaused_event.set()
            self._log("INFO", "Test resumed by operator")

    def acknowledge_tc_warning(self) -> None:
        """Reset TC detachment baseline with grace period and resume test."""
        self.safety.acknowledge_tc_warning(self._last_sim_elapsed_s)
        self._log("INFO", "Operator clicked Proceed — ignoring TC warning and resuming test")
        self.resume()

    def is_paused(self) -> bool:
        return not self._unpaused_event.is_set()

    def request_stop(self, record_type: str = "STOPPED_VERIFY", stop_reason: Optional[str] = None) -> None:
        with self._timer_lock:
            if self._pause_started_mono is not None:
                self._paused_accum_s += max(0.0, time.monotonic() - self._pause_started_mono)
                self._pause_started_mono = None
        self._stop_record_type = record_type
        self._stop_reason_override = stop_reason
        self._stop_event.set()
        self._unpaused_event.set()

    def _wait_if_paused(self) -> bool:
        """Block while paused without advancing elapsed time. Returns True if cutoff triggered while paused."""
        while not self._unpaused_event.is_set() and not self._stop_event.is_set():
            if not self.simulation_mode:
                try:
                    temps = self.logger.read_temperatures()
                    raw_lead_c = float(temps["lead_c"])
                    verdict = self.safety.evaluate(raw_lead_c=raw_lead_c, filtered_lead_c=raw_lead_c)
                    if verdict.cutoff_130c:
                        return True
                except Exception:
                    pass
            self._unpaused_event.wait(timeout=0.1)
        return False

    def run(self, max_steps: Optional[int] = None, sim_sleep_s: float = 0.0) -> Dict[str, Any]:
        self._stop_event.clear()
        self._unpaused_event.set()
        self._stop_record_type = "STOPPED_VERIFY"
        self._stop_reason_override = None
        self._last_sim_elapsed_s = 0.0
        with self._timer_lock:
            self._start_mono = time.monotonic()
            self._pause_started_mono = None
            self._paused_accum_s = 0.0
            self._final_duration_s = None
            self._start_timestamp = datetime.now().strftime(DATETIME_FMT)
            self._end_timestamp = ""
        self.records.clear()
        self.lead_filter.reset()
        self.amb_filter.reset()
        self.safety.reset()
        if self.simulation_mode and hasattr(self.logger, "reset_thermal_state"):
            self.logger.reset_thermal_state()

        start_power_w = self.rated_power_w * self.start_multiplier
        step_num = 1
        target_power_w = start_power_w
        sim_elapsed_s = 0.0
        stop_reason = "Completed"
        warning_triggered = False
        warning_logged = False
        last_measured_p = 0.0
        last_lead_c = 25.0
        last_valid_reading: Optional[Dict[str, Any]] = None
        pre_fault_info: Optional[Dict[str, Any]] = None
        finalized = False

        def _finish_once(reason: str) -> Dict[str, Any]:
            nonlocal finalized
            finalized = True
            return self._finalize(reason, warning_triggered, pre_fault_info=pre_fault_info)

        def _capture_pre_fault(fault_type: str, amb_c: float, lead_c: float) -> Dict[str, Any]:
            if last_valid_reading is not None:
                info = {
                    "fault_type": fault_type,
                    "pre_fault_voltage_v": last_valid_reading["voltage_v"],
                    "pre_fault_current_a": last_valid_reading["current_a"],
                    "pre_fault_power_w": last_valid_reading["power_w"],
                    "pre_fault_lead_temp_c": last_valid_reading["lead_temp_c"],
                    "pre_fault_ambient_c": last_valid_reading["ambient_c"],
                    "pre_fault_timestamp": last_valid_reading["timestamp"],
                }
            else:
                info = {
                    "fault_type": fault_type,
                    "pre_fault_voltage_v": 0.0,
                    "pre_fault_current_a": 0.0,
                    "pre_fault_power_w": 0.0,
                    "pre_fault_lead_temp_c": round(lead_c, 2),
                    "pre_fault_ambient_c": round(amb_c, 2),
                    "pre_fault_timestamp": datetime.now().strftime(DATETIME_FMT),
                }
            self._log(
                "INFO",
                f"Pre-Fault Last Valid: V={info['pre_fault_voltage_v']:.4f} V, "
                f"I={info['pre_fault_current_a']:.4f} A, P={info['pre_fault_power_w']:.4f} W, "
                f"Lead={info['pre_fault_lead_temp_c']:.2f} C (before {fault_type})",
            )
            return info

        try:
            self.psu.safe_reset()
            self.psu.output_on()
            mode_info = (
                f"FIXED_TIME ({self.stability.fixed_step_duration_s:.0f} s)"
                if self.stability.mode == "FIXED_TIME"
                else "AUTO_STABILIZE"
            )
            self._log(
                "INFO",
                f"Test started: Start P = {start_power_w:.2f} W, Step = {self.step_size_w:.2f} W, "
                f"Warning = {self.warning_temp_c:.1f} C, Cutoff = {self.cutoff_temp_c:.1f} C, Mode = {mode_info}",
            )
            while not self._stop_event.is_set():
                if max_steps is not None and step_num > max_steps:
                    stop_reason = f"Reached max_steps ({max_steps})"
                    self._log("INFO", stop_reason)
                    break

                self.stability.start_step(sim_elapsed_s)
                step_start_sim_s = sim_elapsed_s
                self._log("INFO", f"Step {step_num}: Target P = {target_power_w:.2f} W")
                step_peak_lead_c = float("-inf")
                step_amb_c = 24.6
                step_v = 0.0
                step_i = 0.0
                step_p = 0.0
                ceiling_logged = False
                uut_open_streak = 0

                while not self._stop_event.is_set():
                    if self._wait_if_paused():
                        self.psu.output_off()
                        stop_reason = f"Cutoff {self.cutoff_temp_c:.1f} C Reached While Paused (Safe OUTPUT OFF)"
                        self._log("ERROR", stop_reason)
                        self._record_final_verification(
                            step_num=step_num,
                            target_power_w=target_power_w,
                            v_val=step_v,
                            i_val=step_i,
                            p_val=step_p,
                            lead_c=max(step_peak_lead_c, last_lead_c),
                            amb_c=step_amb_c,
                            record_type="CUTOFF_130C_VERIFY",
                            elapsed_s=sim_elapsed_s,
                        )
                        return _finish_once(stop_reason)
                    if self._stop_event.is_set():
                        break

                    dt_real = self.poll_interval_s
                    dt_sim = dt_real * self.sim_time_scale if self.simulation_mode else dt_real
                    sim_elapsed_s += dt_sim

                    # Read power meter & adjust voltage to hold pure constant power
                    try:
                        if self.simulation_mode:
                            pwr = self._call_with_retry(
                                "Power Meter",
                                lambda: self.power_meter.read_power(current_temp_c=last_lead_c),
                            )
                        else:
                            pwr = self._call_with_retry("Power Meter", self.power_meter.read_power)

                        if pwr.overload:
                            self.psu.output_off()
                            pre_fault_info = _capture_pre_fault("OL_STOP_VERIFY", step_amb_c, last_lead_c)
                            stop_reason = "Power Meter Overload (OL) - Safe OUTPUT OFF"
                            self._log("ERROR", stop_reason)
                            self._record_final_verification(
                                step_num=step_num,
                                target_power_w=target_power_w,
                                v_val=0.0,
                                i_val=0.0,
                                p_val=0.0,
                                lead_c=last_lead_c,
                                amb_c=step_amb_c,
                                record_type="OL_STOP_VERIFY",
                                elapsed_s=sim_elapsed_s,
                            )
                            return _finish_once(stop_reason)

                        ctrl = self._call_with_retry(
                            "PSU Control",
                            lambda: self.power_ctrl.adjust_for_target_power(
                                target_power_w=target_power_w,
                                measured_power_w=pwr.power_w,
                                measured_voltage_v=pwr.voltage_v,
                            ),
                        )
                        if ctrl.get("ceiling_reached") and not ceiling_logged:
                            ceiling_logged = True
                            self._log("WARN", f"Step {step_num}: PSU voltage ceiling reached at {self.psu.get_set_voltage():.2f} V")
                        if self.step_settling_s > 0.0 and not self.simulation_mode:
                            time.sleep(min(0.2, self.step_settling_s))

                        if self.simulation_mode:
                            pwr = self._call_with_retry(
                                "Power Meter",
                                lambda: self.power_meter.read_power(current_temp_c=last_lead_c),
                            )
                            last_measured_p = pwr.power_w
                            temps = self._call_with_retry(
                                "Data Logger GP10",
                                lambda: self.logger.read_temperatures(power_w=last_measured_p, dt_override_s=dt_real),
                            )
                        else:
                            temps = self._call_with_retry("Data Logger GP10", self.logger.read_temperatures)
                    except InstrumentCommError as comm_exc:
                        try:
                            self.psu.output_off()
                        except Exception:
                            pass
                        stop_reason = f"{comm_exc} (Safe OUTPUT OFF)"
                        self._log("ERROR", stop_reason)
                        self._record_final_verification(
                            step_num=step_num,
                            target_power_w=target_power_w,
                            v_val=step_v,
                            i_val=step_i,
                            p_val=step_p,
                            lead_c=last_lead_c,
                            amb_c=step_amb_c,
                            record_type="COMM_FAULT_VERIFY",
                            elapsed_s=sim_elapsed_s,
                        )
                        return _finish_once(stop_reason)

                    raw_lead_raw = temps["lead_c"]
                    raw_amb_c = float(temps["ambient_c"])
                    self._last_sim_elapsed_s = sim_elapsed_s

                    # Pre-check Level A open-circuit/invalid string before float conversion
                    try:
                        raw_lead_c = float(raw_lead_raw)
                        filt_lead_c = self.lead_filter.update(raw_lead_c)
                    except (TypeError, ValueError):
                        raw_lead_c = float("nan")
                        filt_lead_c = float("nan")
                    filt_amb_c = self.amb_filter.update(raw_amb_c)

                    if not math.isnan(filt_lead_c):
                        last_lead_c = filt_lead_c
                        step_peak_lead_c = max(step_peak_lead_c, filt_lead_c)
                    if not math.isnan(filt_amb_c):
                        step_amb_c = filt_amb_c
                    step_v = pwr.voltage_v
                    step_i = pwr.current_a
                    step_p = pwr.power_w

                    # Detect UUT Open-Circuit Burn (commanded V > 1.0 V or PSU ceiling, yet I ~ 0 A or P < 5% target for 3 consecutive samples)
                    cmd_v = self.psu.get_set_voltage()
                    if (ctrl.get("ceiling_reached") or cmd_v > 1.0) and (
                        step_i < 0.005 or step_p < 0.05 * target_power_w
                    ):
                        uut_open_streak += 1
                    else:
                        uut_open_streak = 0

                    if uut_open_streak >= 3:
                        self.psu.output_off()
                        pre_fault_info = _capture_pre_fault("UUT_OPEN_BURN_VERIFY", step_amb_c, last_lead_c)
                        stop_reason = (
                            f"UUT_OPEN_BURN: Open-circuit / component burn detected "
                            f"(PSU={cmd_v:.2f} V, I={step_i:.4f} A, P={step_p:.4f} W) - Safe OUTPUT OFF"
                        )
                        self._log("ERROR", stop_reason)
                        self._record_final_verification(
                            step_num=step_num,
                            target_power_w=target_power_w,
                            v_val=step_v,
                            i_val=step_i,
                            p_val=step_p,
                            lead_c=last_lead_c,
                            amb_c=step_amb_c,
                            record_type="UUT_OPEN_BURN_VERIFY",
                            elapsed_s=sim_elapsed_s,
                        )
                        return _finish_once(stop_reason)

                    if not pwr.overload and step_i >= 0.005 and uut_open_streak == 0 and not math.isnan(last_lead_c):
                        last_valid_reading = {
                            "voltage_v": round(step_v, 4),
                            "current_a": round(step_i, 5),
                            "power_w": round(step_p, 4),
                            "lead_temp_c": round(last_lead_c, 2),
                            "ambient_c": round(step_amb_c, 2),
                            "timestamp": datetime.now().strftime(DATETIME_FMT),
                        }

                    verdict = self.safety.evaluate(
                        raw_lead_c=raw_lead_raw,
                        filtered_lead_c=filt_lead_c,
                        ambient_c=step_amb_c,
                        power_w=step_p,
                        output_on=self.psu.is_output_on(),
                        elapsed_s=sim_elapsed_s,
                        step_elapsed_s=sim_elapsed_s - step_start_sim_s,
                    )
                    if verdict.tc_open_fault:
                        self.psu.output_off()
                        stop_reason = f"{verdict.tc_reason} (Safe OUTPUT OFF)"
                        self._log("ERROR", stop_reason)
                        self._record_final_verification(
                            step_num=step_num,
                            target_power_w=target_power_w,
                            v_val=step_v,
                            i_val=step_i,
                            p_val=step_p,
                            lead_c=last_lead_c,
                            amb_c=step_amb_c,
                            record_type="TC_OPEN_VERIFY",
                            elapsed_s=sim_elapsed_s,
                        )
                        return _finish_once(stop_reason)

                    if verdict.tc_detached_suspected:
                        self.pause(log_message=f"TC_DETACHED_SUSPECTED: {verdict.tc_reason}")
                        if self.on_tc_warning:
                            try:
                                self.on_tc_warning(verdict.tc_reason)
                            except Exception:
                                pass
                        continue
                    if verdict.warning_100c:
                        warning_triggered = True
                        if not warning_logged:
                            warning_logged = True
                            self._log("WARN", f"Lead temperature reached >= {self.warning_temp_c:.1f} C ({filt_lead_c:.1f} C) - test continues")

                    if verdict.cutoff_130c:
                        status_label = "CUTOFF_130C"
                    elif ctrl.get("ceiling_reached"):
                        status_label = "PSU_CEILING"
                    elif verdict.warning_100c:
                        status_label = "WARNING_100C"
                    else:
                        status_label = "RUNNING"

                    dur_s = self.get_elapsed_duration_s()
                    sample_payload = {
                        "timestamp": datetime.now().strftime(DATETIME_FMT),
                        "elapsed_s": round(sim_elapsed_s, 1),
                        "total_duration_s": round(dur_s, 1),
                        "duration_formatted": format_duration_hms(dur_s),
                        "step": step_num,
                        "target_power_w": round(target_power_w, 3),
                        "psu_set_v": round(self.psu.get_set_voltage(), 4),
                        "voltage_v": round(step_v, 4),
                        "current_a": round(step_i, 5),
                        "power_w": round(step_p, 4),
                        "lead_raw_c": round(raw_lead_c, 2),
                        "lead_filtered_c": round(filt_lead_c, 2),
                        "ambient_c": round(filt_amb_c, 2),
                        "warning_100c": verdict.warning_100c,
                        "status": status_label,
                    }
                    self.last_sample = sample_payload
                    if self.on_sample:
                        self.on_sample(sample_payload)

                    if verdict.cutoff_130c:
                        self.psu.output_off()
                        stop_reason = f"Cutoff {self.cutoff_temp_c:.1f} C Reached (Safe OUTPUT OFF)"
                        self._log("ERROR", f"Cutoff {self.cutoff_temp_c:.1f} C reached ({filt_lead_c:.1f} C) - Mandatory PSU OUTPUT OFF executed")
                        ver_lead = step_peak_lead_c if step_peak_lead_c != float("-inf") else filt_lead_c
                        self._record_final_verification(
                            step_num=step_num,
                            target_power_w=target_power_w,
                            v_val=step_v,
                            i_val=step_i,
                            p_val=step_p,
                            lead_c=ver_lead,
                            amb_c=step_amb_c,
                            record_type="CUTOFF_130C_VERIFY",
                            elapsed_s=sim_elapsed_s,
                        )
                        return _finish_once(stop_reason)

                    stab = self.stability.update(sim_elapsed_s=sim_elapsed_s, filtered_lead_c=filt_lead_c)
                    if stab.is_stable or stab.timed_out:
                        max_lead_rec = stab.max_filtered_lead_c if not math.isnan(stab.max_filtered_lead_c) else filt_lead_c
                        dt_val = compute_delta_t(max_lead_rec, step_amb_c)
                        rth_val = compute_rth(dt_val, step_p)
                        rec_type = "STABLE" if stab.is_stable else "TIMEOUT_RECORDED"
                        rec = StepSummaryRecord(
                            step=step_num,
                            target_power_w=target_power_w,
                            voltage_v=step_v,
                            current_a=step_i,
                            power_w=step_p,
                            max_lead_c=max_lead_rec,
                            ambient_c=step_amb_c,
                            delta_t_c=dt_val,
                            rth_c_per_w=rth_val,
                            record_type=rec_type,
                            timestamp=datetime.now().strftime(DATETIME_FMT),
                            elapsed_s=sim_elapsed_s,
                        )
                        self.records.append(rec)
                        rth_txt = f"{rth_val:.2f} C/W" if rth_val is not None else "-"
                        self._log(
                            "INFO",
                            f"Step {step_num} [{rec_type}]: P={step_p:.3f} W, MaxLead={max_lead_rec:.1f} C, dT={dt_val:.1f} C, Rth={rth_txt}",
                        )
                        if self.on_step_recorded:
                            self.on_step_recorded(rec)
                        break

                    if not self.simulation_mode:
                        time.sleep(self.poll_interval_s)
                    elif sim_sleep_s > 0.0:
                        time.sleep(sim_sleep_s)

                if self._stop_event.is_set():
                    break

                step_num += 1
                target_power_w = round(start_power_w + (step_num - 1) * self.step_size_w, 4)

            if self._stop_event.is_set():
                self.psu.output_off()
                rec_type = self._stop_record_type or "STOPPED_VERIFY"
                if self._stop_reason_override:
                    stop_reason = self._stop_reason_override
                elif rec_type == "TC_FAULT_VERIFY":
                    stop_reason = "Stopped by Operator due to TC Fault (Safe OUTPUT OFF)"
                    self._log("ERROR", "Test stopped by operator due to TC fault")
                else:
                    stop_reason = "Stopped by Operator (Safe OUTPUT OFF)"
                    self._log("WARN", "Test stopped by operator - PSU OUTPUT OFF confirmed; recording STOPPED_VERIFY")
                if self.last_sample:
                    self._record_final_verification(
                        step_num=step_num,
                        target_power_w=target_power_w,
                        v_val=float(self.last_sample["voltage_v"]),
                        i_val=float(self.last_sample["current_a"]),
                        p_val=float(self.last_sample["power_w"]),
                        lead_c=float(self.last_sample["lead_filtered_c"]),
                        amb_c=float(self.last_sample["ambient_c"]),
                        record_type=rec_type,
                        elapsed_s=sim_elapsed_s,
                    )
        except Exception as exc:
            stop_reason = f"Unexpected Test Error: {exc} (Safe OUTPUT OFF)"
            self._log("ERROR", stop_reason)
        finally:
            self._unpaused_event.set()
            try:
                self.psu.output_off()
            except Exception:
                pass
            if not finalized:
                return _finish_once(stop_reason)

        return _finish_once(stop_reason)

    def _record_final_verification(
        self,
        step_num: int,
        target_power_w: float,
        v_val: float,
        i_val: float,
        p_val: float,
        lead_c: float,
        amb_c: float,
        record_type: str,
        elapsed_s: float,
    ) -> None:
        dt_val = compute_delta_t(lead_c, amb_c)
        rth_val = compute_rth(dt_val, p_val)
        ver_rec = StepSummaryRecord(
            step=step_num,
            target_power_w=target_power_w,
            voltage_v=v_val,
            current_a=i_val,
            power_w=p_val,
            max_lead_c=lead_c,
            ambient_c=amb_c,
            delta_t_c=dt_val,
            rth_c_per_w=rth_val,
            record_type=record_type,
            timestamp=datetime.now().strftime(DATETIME_FMT),
            elapsed_s=elapsed_s,
        )
        self.records.append(ver_rec)
        if self.on_step_recorded:
            self.on_step_recorded(ver_rec)

    def _finalize(
        self,
        stop_reason: str,
        warning_triggered: bool,
        pre_fault_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        final_dur_s = self.get_elapsed_duration_s()
        with self._timer_lock:
            self._final_duration_s = final_dur_s
            self._end_timestamp = datetime.now().strftime(DATETIME_FMT)
            start_ts = self._start_timestamp
            end_ts = self._end_timestamp
        dur_fmt = format_duration_hms(final_dur_s)
        result: Dict[str, Any] = {
            "stop_reason": stop_reason,
            "warning_100c_triggered": warning_triggered,
            "records": list(self.records),
            "output_on": self.psu.is_output_on(),
            "total_duration_s": round(final_dur_s, 2),
            "duration_formatted": dur_fmt,
            "start_timestamp": start_ts,
            "end_timestamp": end_ts,
            "pre_fault_info": pre_fault_info,
        }
        if pre_fault_info:
            result.update({
                "fault_type": pre_fault_info["fault_type"],
                "pre_fault_voltage_v": pre_fault_info["pre_fault_voltage_v"],
                "pre_fault_current_a": pre_fault_info["pre_fault_current_a"],
                "pre_fault_power_w": pre_fault_info["pre_fault_power_w"],
                "pre_fault_lead_temp_c": pre_fault_info["pre_fault_lead_temp_c"],
                "pre_fault_ambient_c": pre_fault_info["pre_fault_ambient_c"],
            })
        if self.on_finished:
            self.on_finished(result)
        return result
