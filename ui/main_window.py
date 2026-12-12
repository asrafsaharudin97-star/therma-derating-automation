from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import queue
import sys
import threading
from typing import Any, Dict, List, Optional

from config.app_info import (
    APP_DEVELOPER,
    APP_NAME,
    APP_STANDARD,
    APP_VERSION,
    APP_VERSION_DATE,
)
from core.test_engine import StepSummaryRecord, TestEngine, format_duration_hms
from drivers import (
    AgilentE3633ADriver,
    AgilentE3648ADriver,
    MockGP10LoggerDriver,
    MockPowerMeterDriver,
    MockPSUDriver,
    YokogawaGP10Driver,
    YokogawaWTDriver,
)
from reporting import ReportExporter
from reporting.exporter import get_app_base_dir, get_local_appdata_dir, resolve_writable_dir
from .settings_dialog import SettingsDialogController
from .tooltip import ToolTip


def get_resource_path(rel_path: str) -> Path:
    """Resolve bundled read-only assets via sys._MEIPASS when frozen, else project root."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")) / rel_path
    return Path(__file__).resolve().parents[1] / rel_path


def _apply_window_icon(win: Any, icon_path: Path, is_root: bool = False, delayed: bool = True) -> None:
    """Safely apply .ico icon to a Tk/CTk window or CTkToplevel dialog (defeating CTk's 200ms reset)."""
    if not icon_path.exists():
        return
    icon_str = str(icon_path.resolve())

    def _set() -> None:
        try:
            if is_root:
                win.wm_iconbitmap(default=icon_str)
            win.wm_iconbitmap(icon_str)
        except Exception:
            try:
                win.iconbitmap(icon_str)
            except Exception:
                pass

    _set()
    if delayed:
        try:
            win.after(250, _set)
        except Exception:
            pass


def _default_config_path() -> Path:
    return get_app_base_dir() / "config" / "settings.json"


def _fallback_config_path() -> Path:
    return get_local_appdata_dir() / "config" / "settings.json"


def load_settings(config_path: Optional[Path] = None) -> Dict[str, Any]:
    if config_path is not None:
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    fb = _fallback_config_path()
    if fb.exists():
        with open(fb, "r", encoding="utf-8") as f:
            return json.load(f)
    with open(_default_config_path(), "r", encoding="utf-8") as f:
        return json.load(f)


def save_settings(settings: Dict[str, Any], config_path: Optional[Path] = None) -> Path:
    path = config_path or _default_config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        return path
    except (PermissionError, OSError):
        if config_path is not None:
            raise
        fb = _fallback_config_path()
        fb.parent.mkdir(parents=True, exist_ok=True)
        with open(fb, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        return fb


class ThermalDeratingApp:
    """Minimalist CustomTkinter desktop GUI for IECEx Thermal Derating (Phases 1–4)."""

    def __init__(self, settings: Optional[Dict[str, Any]] = None) -> None:
        self.settings = settings or load_settings()
        self.psu: Any = None
        self.power_meter: Any = None
        self.logger: Any = None
        self.exporter: Optional[ReportExporter] = None
        self.engine: Optional[TestEngine] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()
        self._log_queue: "queue.Queue[str]" = queue.Queue()
        self._test_running: bool = False
        self._pending_completion_notice: Optional[tuple[str, str, str]] = None
        self._pending_tc_warning: Optional[str] = None
        self._tc_warning_active: bool = False
        self._tc_modal_open: bool = False
        self._alert_stop_event: threading.Event = threading.Event()
        self._alert_thread: Optional[threading.Thread] = None
        self._last_chime_step: Optional[int] = None
        self._force_table_refresh: bool = False
        self.last_pre_fault_info: Optional[Dict[str, Any]] = None
        self.loaded_past_csv_name: Optional[str] = None
        self.loaded_past_metadata: Dict[str, str] = {}

        out_cfg = self.settings.get("output", {})
        self.raw_dir, raw_fb = resolve_writable_dir(out_cfg.get("raw_dir", "logs"), "logs")
        self.reports_dir, rep_fb = resolve_writable_dir(out_cfg.get("reports_dir", "reports"), "reports")
        self.used_fallback_dir: bool = raw_fb or rep_fb

        self.equipment_labels = {
            "psu": "PSU • Not Connected",
            "meter": "Power Meter • Not Connected",
            "logger": "Data Logger • Not Connected",
        }
        self.connection_errors: Dict[str, str] = {}
        self.step_rows: List[Dict[str, Any]] = []
        self.step_records: List[StepSummaryRecord] = []
        self.time_history_min: List[float] = []
        self.temp_history_c: List[float] = []
        self.latest_sample: Dict[str, Any] = {}
        self.last_stop_reason: str = ""
        self.last_duration_formatted: str = "00:00:00"

    def log_event(self, level: str, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self._log_queue.put(f"[{stamp}] [{level.upper()}] {message}")

    def open_raw_folder(self) -> Path:
        if self.exporter is not None:
            raw_dir = self.exporter.raw_dir
        else:
            raw_dir, _ = resolve_writable_dir(self.settings.get("output", {}).get("raw_dir", "logs"), "logs")
            self.raw_dir = raw_dir
        raw_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt" and hasattr(os, "startfile"):
            try:
                os.startfile(str(raw_dir.resolve()))
            except Exception:
                pass
        return raw_dir.resolve()

    def connect_equipment(self) -> Dict[str, str]:
        self.connection_errors.clear()
        sim_mode = bool(self.settings.get("simulation_mode", True))
        uut_cfg = self.settings.get("uut", {})
        psu_cfg = self.settings.get("psu", {})
        wt_cfg = self.settings.get("power_meter", {})
        gp10_cfg = self.settings.get("logger_gp10", {})

        res_raw = str(uut_cfg.get("series_resistor", "")).strip()
        series_ohm = None if not res_raw or res_raw.lower() in ("none", "none (direct)", "0", "n/a") else float(res_raw)

        if sim_mode:
            psu_model = psu_cfg.get("model_preference", "Agilent E3648A")
            if str(psu_model).upper() == "AUTO":
                psu_model = "Agilent E3648A"
            self.psu = MockPSUDriver(
                model=psu_model,
                visa_address=psu_cfg.get("visa_address", "GPIB0::5"),
                channel=int(psu_cfg.get("e3648a_channel", 1)),
                voltage_range=psu_cfg.get("voltage_range", "HIGH_20V"),
            )
            self.power_meter = MockPowerMeterDriver(
                psu=self.psu,
                model="WT310E",
                visa_address=wt_cfg.get("visa_address", "GPIB0::1"),
                series_resistor_ohm=series_ohm,
                auto_range=bool(wt_cfg.get("auto_range", True)),
            )
            self.logger = MockGP10LoggerDriver(
                ip_address=gp10_cfg.get("ip_address", "192.168.1.50"),
                protocol=gp10_cfg.get("protocol", "ASCII"),
                port=int(gp10_cfg.get("port", 34434)),
                lead_channel=gp10_cfg.get("lead_channel", "0004"),
                ambient_channel=gp10_cfg.get("ambient_channel", "0005"),
                time_scale=float(self.settings.get("sim_time_scale", 10.0)),
            )
        else:
            pref = str(psu_cfg.get("model_preference", "E3648A")).upper()
            if "3633" in pref:
                self.psu = AgilentE3633ADriver(
                    visa_address=psu_cfg.get("visa_address", "GPIB0::5"),
                    voltage_range=psu_cfg.get("voltage_range", "HIGH_20V"),
                )
            else:
                self.psu = AgilentE3648ADriver(
                    visa_address=psu_cfg.get("visa_address", "GPIB0::5"),
                    channel=int(psu_cfg.get("e3648a_channel", 1)),
                    voltage_range=psu_cfg.get("voltage_range", "HIGH_20V"),
                )
            self.power_meter = YokogawaWTDriver(
                visa_address=wt_cfg.get("visa_address", "GPIB0::1"),
                auto_range=bool(wt_cfg.get("auto_range", True)),
            )
            self.logger = YokogawaGP10Driver(
                ip_address=gp10_cfg.get("ip_address", "192.168.1.50"),
                protocol=gp10_cfg.get("protocol", "ASCII"),
                port=int(gp10_cfg.get("port", 34434)),
                lead_channel=gp10_cfg.get("lead_channel", "0004"),
                ambient_channel=gp10_cfg.get("ambient_channel", "0005"),
            )

        psu_res = self.psu.connect()
        wt_res = self.power_meter.connect()
        gp10_res = self.logger.connect()

        self.equipment_labels = {
            "psu": f"{psu_res['identity']} • {self.psu.visa_address}",
            "meter": f"{wt_res['identity']} • {self.power_meter.visa_address}",
            "logger": f"{gp10_res['identity']} • {self.logger.ip_address}:{self.logger.port}",
        }
        mode_tag = "SIMULATION" if sim_mode else "LIVE"
        self.log_event("INFO", f"Connected ({mode_tag}) PSU: {self.equipment_labels['psu']}")
        self.log_event("INFO", f"Connected ({mode_tag}) Meter: {self.equipment_labels['meter']}")
        self.log_event("INFO", f"Connected ({mode_tag}) Logger: {self.equipment_labels['logger']}")
        return dict(self.equipment_labels)

    def is_equipment_connected(self) -> bool:
        return (
            self.psu is not None
            and self.power_meter is not None
            and self.logger is not None
            and bool(getattr(self.psu, "connected", False))
            and bool(getattr(self.power_meter, "connected", False))
            and bool(getattr(self.logger, "connected", False))
        )

    def start_test(
        self,
        run_in_background: bool = False,
        max_steps: Optional[int] = None,
        sim_sleep_s: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        if not self.is_equipment_connected():
            self.connect_equipment()
        if not self.is_equipment_connected():
            raise ConnectionError("Required instruments (PSU, Power Meter, Data Logger) are not connected.")

        with self._state_lock:
            self.step_rows.clear()
            self.step_records.clear()
            self.time_history_min.clear()
            self.temp_history_c.clear()
            self.latest_sample = {}
            self.last_stop_reason = ""
            self.last_duration_formatted = "00:00:00"
            self.last_pre_fault_info = None
            self.loaded_past_csv_name = None
            self.loaded_past_metadata = {}
            self._test_running = True
            self._pending_completion_notice = None
            self._pending_tc_warning = None
            self._tc_warning_active = False
            self._last_chime_step = None
            self._force_table_refresh = True

        self.exporter = ReportExporter(settings=self.settings, equipment_info=self.equipment_labels)
        self.raw_dir = self.exporter.raw_dir
        self.reports_dir = self.exporter.reports_dir
        self.used_fallback_dir = self.exporter.used_fallback_dir
        self.log_event("INFO", f"Raw 1 Hz CSV: {self.exporter.raw_csv_path}")
        if self.used_fallback_dir:
            self.log_event("WARN", f"Using LocalAppData fallback directory: {self.reports_dir}")

        def _on_sample(sample: Dict[str, Any]) -> None:
            with self._state_lock:
                self.latest_sample = dict(sample)
                self.time_history_min.append(float(sample["elapsed_s"]) / 60.0)
                self.temp_history_c.append(float(sample["lead_filtered_c"]))
            if self.exporter is not None:
                self.exporter.append_raw_sample(sample)

        def _on_step(rec: StepSummaryRecord) -> None:
            dur_fmt = format_duration_hms(self.engine.get_elapsed_duration_s()) if self.engine is not None else "00:00:00"
            with self._state_lock:
                self.step_records.append(rec)
                self.step_rows.append(rec.to_dict())
                self.last_duration_formatted = dur_fmt
                records_snapshot = list(self.step_records)
                self._force_table_refresh = True
            if self.exporter is not None and self.settings.get("output", {}).get("auto_save_per_step", True):
                saved = self.exporter.write_summary_csv(records_snapshot, duration_formatted=dur_fmt)
                self.log_event("INFO", f"Auto-saved Summary CSV: {saved}")

        def _on_finished(res: Dict[str, Any]) -> None:
            stop_reason = res.get("stop_reason", "") or "Completed"
            dur_fmt = str(res.get("duration_formatted", "00:00:00"))
            pre_fault = res.get("pre_fault_info")
            with self._state_lock:
                self.last_stop_reason = stop_reason
                self.last_duration_formatted = dur_fmt
                self.last_pre_fault_info = pre_fault
                self._test_running = False
                self._tc_warning_active = False
                records_snapshot = list(self.step_records)
                self._force_table_refresh = True

            saved_name = "-"
            if self.exporter is not None:
                saved = self.exporter.write_summary_csv(
                    records_snapshot,
                    stop_reason=stop_reason,
                    duration_formatted=dur_fmt,
                    pre_fault_info=pre_fault,
                )
                saved_name = saved.name
                self.log_event("INFO", f"Final Summary CSV saved (Duration {dur_fmt}): {saved}")

            stable_count = sum(1 for r in records_snapshot if r.record_type == "STABLE")
            rth_stats = ReportExporter.compute_rth_stats(records_snapshot)
            peak_lead_txt = f"{max((r.max_lead_c for r in records_snapshot), default=0.0):.1f} °C" if records_snapshot else "-"
            psu_state = "OUTPUT OFF (Confirmed)" if not res.get("output_on", False) else "OUTPUT ON (Check PSU!)"

            reason_upper = stop_reason.upper()
            if "TC_OPEN_FAULT" in reason_upper:
                kind = "error"
                title = "Thermocouple Open / Burnout Fault"
            elif "UUT_OPEN_BURN" in reason_upper:
                kind = "error"
                title = "UUT Open-Circuit / Component Burn"
            elif "COMM_FAULT" in reason_upper:
                kind = "error"
                title = "Instrument Communication Fault"
            elif "CUTOFF" in reason_upper or "OVERLOAD" in reason_upper or "(OL)" in reason_upper or "TC FAULT" in reason_upper:
                kind = "warning"
                title = "Test Stopped — Safety Cutoff / Fault"
            elif "STOPPED BY OPERATOR" in reason_upper:
                kind = "info"
                title = "Test Stopped Safely"
            else:
                kind = "info"
                title = "Test Completed"

            body = (
                f"Status: {stop_reason}\n"
                f"PSU State: {psu_state}\n"
                f"Test Duration: {dur_fmt}\n"
                f"Stable Steps Recorded: {stable_count} (Peak Lead: {peak_lead_txt})\n"
                f"Max Rth: {rth_stats['max_rth_text']}\n"
                + (
                    f"Pre-Fault (Last Valid): {ReportExporter.format_pre_fault_text(pre_fault)}\n"
                    if pre_fault
                    else ""
                )
                + f"Saved Summary File: {saved_name}"
            )
            with self._state_lock:
                self._pending_completion_notice = (kind, title, body)

        def _on_tc_warning(reason: str) -> None:
            with self._state_lock:
                self._pending_tc_warning = reason
                self._tc_warning_active = True

        self.engine = TestEngine(
            psu=self.psu,
            power_meter=self.power_meter,
            logger=self.logger,
            settings=self.settings,
            on_sample=_on_sample,
            on_step_recorded=_on_step,
            on_finished=_on_finished,
            on_log=self.log_event,
            on_tc_warning=_on_tc_warning,
        )

        if run_in_background:
            self._worker_thread = threading.Thread(
                target=self.engine.run,
                kwargs={"max_steps": max_steps, "sim_sleep_s": sim_sleep_s},
                daemon=True,
            )
            self._worker_thread.start()
            return None

        return self.engine.run(max_steps=max_steps, sim_sleep_s=sim_sleep_s)

    def stop_test(self) -> None:
        if self.engine is not None:
            self.engine.request_stop()

    def _start_alert_sound(self) -> None:
        """Start a non-blocking repeating double-beep alarm (Windows only, daemon thread)."""
        if sys.platform != "win32":
            return
        if self._alert_thread is not None and self._alert_thread.is_alive():
            return
        try:
            import winsound
        except Exception:
            return
        self._alert_stop_event.clear()
        stop_evt = self._alert_stop_event

        def _loop() -> None:
            while not stop_evt.is_set():
                try:
                    winsound.Beep(1200, 220)
                    if stop_evt.wait(0.12):
                        break
                    winsound.Beep(1200, 220)
                except Exception:
                    try:
                        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    except Exception:
                        pass
                if stop_evt.wait(2.5):
                    break

        self._alert_thread = threading.Thread(target=_loop, name="AlertSound", daemon=True)
        self._alert_thread.start()

    def _stop_alert_sound(self) -> None:
        """Signal the alarm thread to stop immediately (safe to call any time)."""
        try:
            self._alert_stop_event.set()
        except Exception:
            pass

    def _play_step_chime(self) -> None:
        """Play a brief non-blocking ascending chime when advancing to a new power step."""
        if sys.platform != "win32":
            return
        if self._alert_thread is not None and self._alert_thread.is_alive():
            return
        try:
            import winsound
        except Exception:
            return

        def _chime() -> None:
            try:
                winsound.Beep(880, 90)
                winsound.Beep(1175, 130)
            except Exception:
                try:
                    winsound.MessageBeep(winsound.MB_OK)
                except Exception:
                    pass

        threading.Thread(target=_chime, name="StepChime", daemon=True).start()

    def launch_gui(self, dev_mode: bool = False) -> None:
        import customtkinter as ctk
        from tkinter import filedialog, messagebox, ttk
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure

        if not dev_mode:
            self.settings["simulation_mode"] = False

        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("IECEx.ThermalDerating.v1")
            except Exception:
                pass

        icon_path = get_resource_path("assets/thermal.ico")

        ctk.set_appearance_mode("light")
        root = ctk.CTk()
        root.title(self.settings.get("app_name", "IECEx Thermal Derating"))
        _apply_window_icon(root, icon_path, is_root=True, delayed=True)
        root.geometry("1340x800")
        if os.name == "nt":
            root.after(0, lambda: root.state("zoomed"))

        # --- Top Bar ---
        top = ctk.CTkFrame(root, fg_color="#FFFFFF", corner_radius=8)
        top.pack(fill="x", padx=12, pady=8)

        sim_var = ctk.BooleanVar(value=bool(self.settings.get("simulation_mode", False)))
        sim_fault_panel_ref: Dict[str, Any] = {"frame": None}
        dev_sim_visible = {"visible": bool(dev_mode)}

        def _sync_sim_fault_panel() -> None:
            panel = sim_fault_panel_ref.get("frame")
            if panel is None:
                return
            if bool(sim_var.get()) and dev_sim_visible["visible"]:
                if not panel.winfo_ismapped():
                    panel.pack(fill="x", padx=14, pady=(14, 6))
            else:
                if panel.winfo_ismapped():
                    panel.pack_forget()

        def _toggle_sim() -> None:
            self.settings["simulation_mode"] = bool(sim_var.get())
            _sync_sim_fault_panel()

        def _open_about_modal() -> None:
            dlg = ctk.CTkToplevel(root)
            dlg.title(f"About — {APP_NAME}")
            _apply_window_icon(dlg, icon_path, delayed=True)
            dlg.resizable(False, False)
            dlg.transient(root)
            dlg.grab_set()

            card = ctk.CTkFrame(dlg, fg_color="#FFFFFF", corner_radius=10, border_width=1, border_color="#CBD5E1")
            card.pack(fill="both", expand=True, padx=16, pady=16)

            ctk.CTkLabel(card, text=APP_NAME, font=("Segoe UI", 16, "bold"), text_color="#0F172A").pack(anchor="w", padx=16, pady=(14, 8))
            ctk.CTkFrame(card, height=1, fg_color="#E2E8F0").pack(fill="x", padx=16, pady=(0, 8))

            grid_f = ctk.CTkFrame(card, fg_color="transparent")
            grid_f.pack(fill="x", padx=16, pady=(0, 12))
            for r_i, (k_txt, v_txt) in enumerate([
                ("Developer", APP_DEVELOPER),
                ("Version", APP_VERSION),
                ("Version Date", APP_VERSION_DATE),
            ]):
                ctk.CTkLabel(grid_f, text=f"{k_txt}:", font=("Segoe UI", 12, "bold"), text_color="#64748B", width=100, anchor="w").grid(row=r_i, column=0, sticky="w", pady=2)
                ctk.CTkLabel(grid_f, text=v_txt, font=("Segoe UI", 12), text_color="#0F172A", anchor="w").grid(row=r_i, column=1, sticky="w", padx=(8, 0), pady=2)

            ctk.CTkButton(card, text="Close", width=88, height=28, fg_color="#2563EB", command=dlg.destroy).pack(anchor="e", padx=16, pady=(0, 12))

            dlg.update_idletasks()
            root.update_idletasks()
            w = 340
            h = max(215, dlg.winfo_reqheight() + 8)
            rx = root.winfo_rootx() + max(0, (root.winfo_width() - w) // 2)
            ry = root.winfo_rooty() + max(0, (root.winfo_height() - h) // 2)
            dlg.geometry(f"{w}x{h}+{rx}+{ry}")

        btn_about = ctk.CTkButton(
            top,
            text=f"About  •  {APP_VERSION}",
            width=118,
            height=28,
            corner_radius=12,
            font=("Segoe UI", 11, "bold"),
            fg_color="#F8FAFC",
            border_width=1,
            border_color="#CBD5E1",
            text_color="#334155",
            hover_color="#E2E8F0",
            command=_open_about_modal,
        )
        btn_about.pack(side="left", padx=(12, 6), pady=8)
        ToolTip(btn_about, f"View application version ({APP_VERSION}), standard reference, and developer info.")

        sim_switch = ctk.CTkSwitch(top, text="Simulation Mode", variable=sim_var, command=_toggle_sim)
        if dev_mode:
            sim_switch.pack(side="left", padx=(6, 8), pady=8)
        ToolTip(
            sim_switch,
            "Toggle offline simulation mode (uses mock PSU, WT meter, and GP10 thermal model; adds [SIM]_ prefix to outputs).",
        )

        timer_lbl = ctk.CTkLabel(
            top,
            text="Elapsed: 00:00:00",
            font=("Consolas", 13, "bold"),
            fg_color="#EFF6FF",
            text_color="#1D4ED8",
            corner_radius=12,
            padx=12,
            pady=4,
        )
        timer_lbl.pack(side="left", padx=(8, 4), pady=8)

        def _toggle_dev_sim(_event: Any = None) -> None:
            with self._state_lock:
                if self._test_running:
                    return
            if dev_sim_visible["visible"]:
                dev_sim_visible["visible"] = False
                if sim_switch.winfo_ismapped():
                    sim_switch.pack_forget()
                sim_var.set(False)
                self.settings["simulation_mode"] = False
                _sync_sim_fault_panel()
                self.log_event("INFO", "Developer Simulation controls hidden")
            else:
                dev_sim_visible["visible"] = True
                if not sim_switch.winfo_ismapped():
                    sim_switch.pack(side="left", padx=12, pady=8, before=timer_lbl)
                self.log_event("INFO", "Developer Simulation controls revealed")

        root.bind("<Control-Shift-D>", _toggle_dev_sim)
        root.bind("<Control-Shift-d>", _toggle_dev_sim)

        pill_frame = ctk.CTkFrame(top, fg_color="transparent")
        pill_frame.pack(side="right", padx=8, pady=6)

        psu_pill = ctk.CTkLabel(pill_frame, text=f"● {self.equipment_labels['psu']}", fg_color="#F3F4F6", corner_radius=12, padx=10, pady=4)
        wt_pill = ctk.CTkLabel(pill_frame, text=f"● {self.equipment_labels['meter']}", fg_color="#F3F4F6", corner_radius=12, padx=10, pady=4)
        gp_pill = ctk.CTkLabel(pill_frame, text=f"● {self.equipment_labels['logger']}", fg_color="#F3F4F6", corner_radius=12, padx=10, pady=4)
        psu_pill.pack(side="left", padx=4)
        wt_pill.pack(side="left", padx=4)
        gp_pill.pack(side="left", padx=4)

        def _on_connect() -> bool:
            try:
                labels = self.connect_equipment()
                psu_pill.configure(text=f"● {labels['psu']}", text_color="#15803D")
                wt_pill.configure(text=f"● {labels['meter']}", text_color="#15803D")
                gp_pill.configure(text=f"● {labels['logger']}", text_color="#15803D")
                return True
            except Exception as exc:
                self.log_event("ERROR", f"Connection error: {exc}")
                messagebox.showerror("Connection Error", str(exc))
                return False

        def _open_settings() -> None:
            dlg = ctk.CTkToplevel(root)
            dlg.title("Settings & Test Configuration")
            _apply_window_icon(dlg, icon_path, delayed=True)
            dlg.geometry("760x600")
            dlg.grab_set()

            ctrl = SettingsDialogController(self.settings, on_save=lambda s: save_settings(s))
            uut = self.settings["uut"]
            psu_c = self.settings["psu"]
            wt_c = self.settings["power_meter"]
            gp_c = self.settings["logger_gp10"]
            stab_c = self.settings.get("stability", {})

            grid = ctk.CTkFrame(dlg, fg_color="transparent")
            grid.pack(fill="both", expand=True, padx=14, pady=12)

            entries: Dict[str, ctk.StringVar] = {}
            gpib_combos: Dict[str, Any] = {}
            widgets_by_key: Dict[str, Any] = {}
            std_gpib = [f"GPIB0::{n}" for n in range(1, 31)]
            resistor_presets = ["None (Direct)", "1", "2.2", "4.7", "10", "22", "47", "100"]

            def _with_current(options: List[str], current: str) -> List[str]:
                cur = str(current).strip()
                if cur and cur not in options:
                    return [cur] + list(options)
                return list(options)

            def _block_wheel(w: Any) -> None:
                for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    w.bind(seq, lambda _e: "break")

            def _sync_fixed_dur_state(selected_mode: str) -> None:
                dur_w = widgets_by_key.get("fixed_dur_s")
                if dur_w is None:
                    return
                if selected_mode.strip().upper() == "FIXED_TIME":
                    dur_w.configure(state="normal")
                else:
                    dur_w.configure(state="disabled")

            # (label, key, value, widget_kind, options)
            fields = [
                ("UUT Part / Model", "part_model", uut.get("part_model", ""), "entry", None),
                ("Sample ID", "sample_id", uut.get("sample_id", ""), "entry", None),
                ("Operator", "operator", uut.get("operator", ""), "entry", None),
                ("Series Resistor (Ω)", "series_resistor", uut.get("series_resistor", "None (Direct)"), "combo", resistor_presets),
                ("PSU Model", "psu_model", psu_c.get("model_preference", "AUTO"), "option", ["AUTO", "E3648A", "E3633A"]),
                ("PSU GPIB Address", "psu_addr", psu_c.get("visa_address", "GPIB0::5"), "combo", std_gpib),
                ("PSU Voltage Range", "psu_range", psu_c.get("voltage_range", "HIGH_20V"), "option", ["LOW_8V", "HIGH_20V"]),
                ("WT Meter GPIB Address", "wt_addr", wt_c.get("visa_address", "GPIB0::1"), "combo", std_gpib),
                ("GP10 IP Address", "gp_ip", gp_c.get("ip_address", "192.168.1.50"), "entry", None),
                ("GP10 Port (34434 ASCII / 502 Modbus)", "gp_port", str(gp_c.get("port", 34434)), "combo", ["34434", "502"]),
                ("GP10 Lead TC Channel", "gp_lead", gp_c.get("lead_channel", "0004"), "entry", None),
                ("GP10 Ambient TC Channel", "gp_amb", gp_c.get("ambient_channel", "0005"), "entry", None),
                ("Step Mode", "stab_mode", stab_c.get("mode", "AUTO_STABILIZE"), "option", ["AUTO_STABILIZE", "FIXED_TIME"]),
                ("Fixed Step Duration (s)", "fixed_dur_s", str(int(float(stab_c.get("fixed_step_duration_s", 600.0)))), "combo", ["60", "300", "600", "900", "1200"]),
                ("Simulation Speed Scale (1x / 10x / 30x)", "sim_scale", str(self.settings.get("sim_time_scale", 10.0)), "entry", None),
            ]

            for i, (label_txt, key, val, kind, opts) in enumerate(fields):
                r, c = divmod(i, 2)
                val_str = str(val)
                var = ctk.StringVar(value=val_str)
                entries[key] = var
                cell = ctk.CTkFrame(grid, fg_color="transparent")
                cell.grid(row=r, column=c, sticky="ew", padx=8, pady=4)
                ctk.CTkLabel(cell, text=label_txt, anchor="w").pack(fill="x")
                if kind == "option" and opts is not None:
                    cmd = _sync_fixed_dur_state if key == "stab_mode" else None
                    w = ctk.CTkOptionMenu(cell, values=_with_current(opts, val_str), variable=var, command=cmd)
                    w.pack(fill="x")
                    _block_wheel(w)
                    widgets_by_key[key] = w
                elif kind == "combo" and opts is not None:
                    w = ctk.CTkComboBox(cell, values=_with_current(opts, val_str), variable=var)
                    w.pack(fill="x")
                    _block_wheel(w)
                    widgets_by_key[key] = w
                    if key in ("psu_addr", "wt_addr"):
                        gpib_combos[key] = w
                else:
                    w = ctk.CTkEntry(cell, textvariable=var)
                    w.pack(fill="x")
                    widgets_by_key[key] = w
            _sync_fixed_dur_state(entries["stab_mode"].get())
            grid.grid_columnconfigure(0, weight=1)
            grid.grid_columnconfigure(1, weight=1)

            def _save_and_close() -> None:
                try:
                    sim_scale = float(entries["sim_scale"].get() or 10.0)
                    gp_port = int(entries["gp_port"].get() or 34434)
                    fixed_dur_s = float(entries["fixed_dur_s"].get() or 600.0)
                except ValueError as exc:
                    messagebox.showerror("Invalid Input", f"Please enter valid numeric values.\n{exc}")
                    return
                if fixed_dur_s < 10.0:
                    messagebox.showerror("Invalid Input", "Fixed Step Duration (s) must be at least 10.0 seconds.")
                    return
                ctrl.apply_updates({
                    "sim_time_scale": sim_scale,
                    "uut": {
                        "part_model": entries["part_model"].get().strip(),
                        "sample_id": entries["sample_id"].get().strip(),
                        "operator": entries["operator"].get().strip(),
                        "series_resistor": entries["series_resistor"].get().strip() or "None (Direct)",
                    },
                    "psu": {
                        "model_preference": entries["psu_model"].get().strip() or "AUTO",
                        "visa_address": entries["psu_addr"].get().strip(),
                        "voltage_range": entries["psu_range"].get().strip() or "HIGH_20V",
                    },
                    "power_meter": {"visa_address": entries["wt_addr"].get().strip()},
                    "logger_gp10": {
                        "ip_address": entries["gp_ip"].get().strip(),
                        "port": gp_port,
                        "lead_channel": entries["gp_lead"].get().strip(),
                        "ambient_channel": entries["gp_amb"].get().strip(),
                    },
                    "stability": {
                        "mode": entries["stab_mode"].get().strip() or "AUTO_STABILIZE",
                        "fixed_step_duration_s": fixed_dur_s,
                    },
                })
                dlg.destroy()

            def _on_scan_gpib() -> None:
                detected = ctrl.scan_gpib_resources()
                if detected:
                    for key, combo in gpib_combos.items():
                        cur_val = entries[key].get().strip()
                        merged: List[str] = []
                        for item in ([cur_val] if cur_val else []) + list(detected) + std_gpib:
                            if item and item not in merged:
                                merged.append(item)
                        combo.configure(values=merged)
                messagebox.showinfo(
                    "VISA Resources",
                    ("Detected resources (added to GPIB dropdowns):\n" + "\n".join(detected))
                    if detected
                    else "No VISA resources found",
                )

            btn_bar = ctk.CTkFrame(dlg, fg_color="transparent")
            btn_bar.pack(fill="x", padx=14, pady=(0, 12))
            btn_scan_gpib = ctk.CTkButton(
                btn_bar,
                text="Scan GPIB",
                width=100,
                command=_on_scan_gpib,
            )
            btn_scan_gpib.pack(side="left", padx=4)
            ToolTip(btn_scan_gpib, "Scan connected PyVISA / GPIB instruments and populate the GPIB address dropdowns.")

            btn_test_gp10 = ctk.CTkButton(
                btn_bar,
                text="Test GP10",
                width=100,
                command=lambda: messagebox.showinfo(
                    "GP10 TCP Test",
                    "Connected OK" if ctrl.test_gp10_tcp(entries["gp_ip"].get(), int(entries["gp_port"].get() or 34434)) else "Connection Refused / Timeout",
                ),
            )
            btn_test_gp10.pack(side="left", padx=4)
            ToolTip(btn_test_gp10, "Test TCP LAN connectivity to the configured Yokogawa GP10 IP address and port.")

            btn_save_close = ctk.CTkButton(btn_bar, text="Save & Close", fg_color="#2563EB", command=_save_and_close)
            btn_save_close.pack(side="right", padx=4)
            ToolTip(btn_save_close, "Save all configuration changes to config/settings.json and close this dialog.")

        btn_connect = ctk.CTkButton(pill_frame, text="Connect", width=85, command=_on_connect)
        btn_connect.pack(side="left", padx=4)
        ToolTip(btn_connect, "Connect to PSU, Yokogawa WT power meter, and GP10 datalogger, and verify hardware identities.")

        btn_settings = ctk.CTkButton(pill_frame, text="Settings", width=85, fg_color="#64748B", command=_open_settings)
        btn_settings.pack(side="left", padx=4)
        ToolTip(btn_settings, "Open UUT metadata, GPIB/LAN addresses, stability criteria, noise filter, and simulation speed settings.")

        # --- Main Body ---
        body = ctk.CTkFrame(root, fg_color="#F8FAFC")
        body.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        left = ctk.CTkFrame(body, width=250, fg_color="#FFFFFF", corner_radius=8)
        left.pack(side="left", fill="y", padx=(0, 10), pady=4)
        left.pack_propagate(False)

        uut_cfg = self.settings.get("uut", {})
        uut_type_var = ctk.StringVar(value=str(uut_cfg.get("uut_type", "Zener Diode")))
        rated_p_var = ctk.StringVar(value=str(uut_cfg.get("rated_power_w", 2.0)))
        step_size_var = ctk.StringVar(value=str(uut_cfg.get("step_size_w", 0.25)))
        stop_temp_var = ctk.StringVar(value=str(uut_cfg.get("cutoff_temp_c", 130.0)))

        def _on_uut_type_change(selected_type: str) -> None:
            new_res = SettingsDialogController.smart_default_resistor(selected_type)
            self.settings["uut"]["uut_type"] = selected_type
            self.settings["uut"]["series_resistor"] = new_res
            res_display = new_res if new_res == "None (Direct)" else f"{new_res} Ohm"
            self.log_event("INFO", f"Series Resistor updated to {res_display} for {selected_type}")
            try:
                save_settings(self.settings)
            except Exception:
                pass

        def _block_mousewheel(widget: Any) -> None:
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(seq, lambda _e: "break")

        ctk.CTkLabel(left, text="UUT & TEST CONFIGURATION", font=("Segoe UI", 12, "bold"), text_color="#64748B").pack(anchor="w", padx=14, pady=(14, 6))
        ctk.CTkLabel(left, text="UUT Type").pack(anchor="w", padx=14, pady=(6, 2))
        uut_type_combo = ctk.CTkComboBox(
            left,
            values=["Zener Diode", "Resistor", "LED", "IC / Semiconductor"],
            variable=uut_type_var,
            command=_on_uut_type_change,
        )
        uut_type_combo.pack(fill="x", padx=14)
        _block_mousewheel(uut_type_combo)

        config_entries: List[Any] = []
        for lbl_txt, var in [
            ("Rated Power (W)", rated_p_var),
            ("Step Size (W)", step_size_var),
            ("Stop Temp (°C)", stop_temp_var),
        ]:
            ctk.CTkLabel(left, text=lbl_txt).pack(anchor="w", padx=14, pady=(10, 2))
            ent = ctk.CTkEntry(left, textvariable=var)
            ent.pack(fill="x", padx=14)
            config_entries.append(ent)

        controls_locked = {"locked": False}

        def _on_stop_temp_change(*_args: Any) -> None:
            if controls_locked["locked"]:
                return
            try:
                val = float(stop_temp_var.get().strip())
                if val > 0:
                    self.settings["uut"]["cutoff_temp_c"] = val
            except (TypeError, ValueError):
                pass

        stop_temp_var.trace_add("write", _on_stop_temp_change)

        def _set_controls_locked(locked: bool) -> None:
            state = "disabled" if locked else "normal"
            controls_locked["locked"] = locked
            btn_start.configure(state=state)
            uut_type_combo.configure(state=state)
            for ent in config_entries:
                ent.configure(state=state)
            sim_switch.configure(state=state)
            btn_connect.configure(state=state)
            btn_settings.configure(state=state)

        def _on_start() -> None:
            with self._state_lock:
                if self._test_running:
                    messagebox.showinfo("Test Running", "A thermal derating test is already in progress.")
                    return
                last_s = dict(self.latest_sample) if self.latest_sample else None
            try:
                rated_p = float(rated_p_var.get())
                step_sz = float(step_size_var.get())
                stop_t = float(stop_temp_var.get())
            except ValueError:
                messagebox.showwarning("Invalid Test Parameters", "Rated Power, Step Size, and Stop Temp must be valid numbers.")
                return

            if rated_p <= 0.0:
                messagebox.showwarning("Invalid Test Parameters", "Rated Power (W) must be greater than 0.")
                return
            if step_sz <= 0.0 or step_sz > rated_p:
                messagebox.showwarning("Invalid Test Parameters", "Step Size (W) must be greater than 0 and less than or equal to Rated Power (W).")
                return
            if stop_t <= 40.0:
                messagebox.showwarning("Invalid Test Parameters", "Stop Temp (°C) must be greater than 40.0 °C.")
                return
            if last_s and "ambient_c" in last_s:
                try:
                    amb_val_c = float(last_s["ambient_c"])
                    if stop_t <= amb_val_c + 10.0:
                        messagebox.showwarning(
                            "Invalid Test Parameters",
                            f"Stop Temp ({stop_t:.1f} °C) must be at least 10.0 °C above Ambient ({amb_val_c:.1f} °C).",
                        )
                        return
                except (TypeError, ValueError):
                    pass

            try:
                self.settings["uut"]["uut_type"] = uut_type_var.get().strip()
                self.settings["uut"]["rated_power_w"] = rated_p
                self.settings["uut"]["step_size_w"] = step_sz
                self.settings["uut"]["cutoff_temp_c"] = stop_t
                save_settings(self.settings)
                if not _on_connect() or not self.is_equipment_connected():
                    return
                self._last_chime_step = None
                _set_controls_locked(True)
                self.start_test(run_in_background=True, sim_sleep_s=0.15)
            except Exception as exc:
                with self._state_lock:
                    self._test_running = False
                _set_controls_locked(False)
                self.log_event("ERROR", f"Start error: {exc}")
                messagebox.showerror("Start Error", str(exc))

        def _on_stop() -> None:
            with self._state_lock:
                running = self._test_running
            if not running or self.engine is None:
                messagebox.showinfo("Stop Test", "No test is currently running.")
                return
            self.engine.pause()
            vi_sub.configure(text="PAUSED (Awaiting Stop Confirmation)")
            confirmed = messagebox.askyesno(
                "Confirm Stop",
                "Test is currently PAUSED.\n\n"
                "Stop the test permanently and turn PSU OUTPUT OFF?\n\n"
                "• Click YES to stop and record STOPPED_VERIFY.\n"
                "• Click NO to resume the test.",
            )
            if confirmed:
                self.stop_test()
                if self.engine is None or self._worker_thread is None or not self._worker_thread.is_alive():
                    with self._state_lock:
                        self._test_running = False
                        self._tc_warning_active = False
                    _set_controls_locked(False)
                    timer_lbl.configure(text=f"Elapsed: {self.last_duration_formatted}", fg_color="#F1F5F9", text_color="#334155")
                    vi_sub.configure(text="Stopped")
            else:
                self.engine.resume()

        btn_start = ctk.CTkButton(left, text="▶ START", fg_color="#16A34A", hover_color="#15803D", height=38, command=_on_start)
        btn_start.pack(fill="x", padx=14, pady=(20, 8))
        ToolTip(btn_start, "Start automated thermal derating test from 0.5x Rated Power using Pure Constant Power control.")

        btn_stop = ctk.CTkButton(left, text="■ STOP", fg_color="#DC2626", hover_color="#B91C1C", height=38, command=_on_stop)
        btn_stop.pack(fill="x", padx=14, pady=4)
        ToolTip(btn_stop, "Pause the running test and prompt to either safely stop (PSU OUTPUT OFF + STOPPED_VERIFY) or resume.")

        # --- Simulation-Only Fault Injection Mini-Panel ---
        sim_fault_panel = ctk.CTkFrame(
            left,
            fg_color="#FEF2F2",
            corner_radius=8,
            border_width=1,
            border_color="#FECACA",
        )
        sim_fault_panel_ref["frame"] = sim_fault_panel

        ctk.CTkLabel(
            sim_fault_panel,
            text="SIMULATION FAULT TEST",
            font=("Segoe UI", 10, "bold"),
            text_color="#991B1B",
        ).pack(anchor="w", padx=10, pady=(8, 4))

        def _on_sim_drop_tc() -> None:
            if not self.settings.get("simulation_mode", False):
                return
            if self.logger is not None and hasattr(self.logger, "inject_sudden_drop"):
                self.logger.inject_sudden_drop(12.0)
                self.log_event("INFO", "Simulation fault injected: Sudden Lead TC drop (-12.0 C)")

        def _on_sim_open_tc() -> None:
            if not self.settings.get("simulation_mode", False):
                return
            if self.logger is not None and hasattr(self.logger, "inject_open_tc"):
                self.logger.inject_open_tc()
                self.log_event("INFO", "Simulation fault injected: Open/Burnout Lead TC")

        btn_sim_drop = ctk.CTkButton(
            sim_fault_panel,
            text="Sim: Drop TC (-12°C)",
            height=28,
            font=("Segoe UI", 11),
            fg_color="#F59E0B",
            hover_color="#D97706",
            text_color="#FFFFFF",
            command=_on_sim_drop_tc,
        )
        btn_sim_drop.pack(fill="x", padx=10, pady=(2, 4))
        ToolTip(
            btn_sim_drop,
            "Inject a sudden -12 °C Lead Temp drop in Simulation Mode to test TC_DETACHED_SUSPECTED and the Proceed/Stop modal.",
        )

        btn_sim_open = ctk.CTkButton(
            sim_fault_panel,
            text="Sim: Open TC",
            height=28,
            font=("Segoe UI", 11),
            fg_color="#B91C1C",
            hover_color="#991B1B",
            text_color="#FFFFFF",
            command=_on_sim_open_tc,
        )
        btn_sim_open.pack(fill="x", padx=10, pady=(0, 4))
        ToolTip(
            btn_sim_open,
            "Inject an open-circuit/burnout thermocouple reading ('OPEN') in Simulation Mode to test immediate TC_OPEN_FAULT cutoff.",
        )

        def _on_sim_uut_burn() -> None:
            if not self.settings.get("simulation_mode", False):
                return
            if self.power_meter is not None and hasattr(self.power_meter, "inject_uut_open_burn"):
                self.power_meter.inject_uut_open_burn()
                self.log_event("INFO", "Simulation fault injected: UUT Open-Circuit Burn")

        def _on_sim_uut_short() -> None:
            if not self.settings.get("simulation_mode", False):
                return
            if self.power_meter is not None and hasattr(self.power_meter, "inject_uut_short_overload"):
                self.power_meter.inject_uut_short_overload()
                self.log_event("INFO", "Simulation fault injected: UUT Short-Circuit / Overload (OL)")

        btn_sim_uut_burn = ctk.CTkButton(
            sim_fault_panel,
            text="Sim: UUT Burn (Open)",
            height=28,
            font=("Segoe UI", 11),
            fg_color="#EA580C",
            hover_color="#C2410C",
            text_color="#FFFFFF",
            command=_on_sim_uut_burn,
        )
        btn_sim_uut_burn.pack(fill="x", padx=10, pady=(0, 4))
        ToolTip(
            btn_sim_uut_burn,
            "Simulate a blown/open-circuit UUT (I ~ 0 A, P ~ 0 W) in Simulation Mode to test UUT_OPEN_BURN_VERIFY cutoff.",
        )

        btn_sim_uut_short = ctk.CTkButton(
            sim_fault_panel,
            text="Sim: UUT Short (OL)",
            height=28,
            font=("Segoe UI", 11),
            fg_color="#991B1B",
            hover_color="#7F1D1D",
            text_color="#FFFFFF",
            command=_on_sim_uut_short,
        )
        btn_sim_uut_short.pack(fill="x", padx=10, pady=(0, 8))
        ToolTip(
            btn_sim_uut_short,
            "Simulate a shorted UUT triggering Power Meter Overload (OL) in Simulation Mode to test OL_STOP_VERIFY cutoff.",
        )

        _sync_sim_fault_panel()

        # --- Right Panel: 4 Readout Cards + 3 Tabs ---
        right = ctk.CTkFrame(body, fg_color="#F8FAFC")
        right.pack(side="left", fill="both", expand=True)

        cards = ctk.CTkFrame(right, fg_color="transparent")
        cards.pack(fill="x", pady=4)
        for col_i in range(4):
            cards.grid_columnconfigure(col_i, weight=1, uniform="kpi_cards")

        kpi_title_font = ctk.CTkFont(family="Segoe UI", size=12, weight="normal")
        kpi_value_font = ctk.CTkFont(family="Consolas", size=18, weight="bold")
        kpi_sub_font = ctk.CTkFont(family="Segoe UI", size=11, weight="normal")

        def _make_card(
            col_idx: int,
            title: str,
            init_val: str,
            sub: str = "",
        ) -> tuple[ctk.CTkFrame, ctk.CTkLabel, ctk.CTkLabel]:
            f = ctk.CTkFrame(cards, fg_color="#FFFFFF", corner_radius=10, border_width=1, border_color="#E2E8F0", height=96)
            f.grid(row=0, column=col_idx, sticky="nsew", padx=5, pady=2)
            f.pack_propagate(False)
            ctk.CTkLabel(f, text=title, text_color="#64748B", font=kpi_title_font, anchor="w").pack(fill="x", padx=14, pady=(10, 2))
            v_lbl = ctk.CTkLabel(f, text=init_val, font=kpi_value_font, text_color="#0F172A", anchor="w")
            v_lbl.pack(fill="x", padx=14)
            s_lbl = ctk.CTkLabel(f, text=sub, text_color="#16A34A", font=kpi_sub_font, anchor="w")
            s_lbl.pack(fill="x", padx=14, pady=(2, 8))
            return f, v_lbl, s_lbl

        lead_box, lead_val, lead_sub = _make_card(0, "Lead Temp", "-- °C", "Normal")
        _, amb_val, _ = _make_card(1, "Ambient", "-- °C", "Target 24 ± 5 °C")
        _, pwr_val, pwr_sub = _make_card(2, "Power", "-- W", "Pure Constant Power")
        _, vi_val, vi_sub = _make_card(3, "Voltage & Current", "-- V | -- A", "Waiting")

        tabs = ctk.CTkTabview(right, fg_color="#FFFFFF")
        tabs.pack(fill="both", expand=True, pady=(6, 4))
        tab_graph = tabs.add("Graph")
        tab_data = tabs.add("Data / CSV")
        tab_report = tabs.add("Report Preview")
        tab_log = tabs.add("System Log")

        # Tab 1: Graph (full height)
        tab_graph.grid_columnconfigure(0, weight=1)
        tab_graph.grid_rowconfigure(0, weight=1)

        graph_frame = ctk.CTkFrame(tab_graph, fg_color="transparent")
        graph_frame.grid(row=0, column=0, sticky="nsew", padx=6, pady=(4, 6))

        fig = Figure(figsize=(8.5, 4.5), dpi=96)
        ax = fig.add_subplot(111)
        ax.set_title("Lead Temperature (°C) over Time (Filtered)")
        ax.set_xlabel("Time (min)")
        ax.set_ylabel("Temperature (°C)")
        ax.grid(True, linestyle=":", alpha=0.6)
        canvas = FigureCanvasTkAgg(fig, master=graph_frame)
        canvas.get_tk_widget().pack(fill="both", expand=True)

        # Tab 4: System Log (adjacent to Report Preview)
        log_panel = ctk.CTkFrame(tab_log, fg_color="#F8FAFC", corner_radius=8, border_width=1, border_color="#E2E8F0")
        log_panel.pack(fill="both", expand=True, padx=6, pady=6)

        log_bar = ctk.CTkFrame(log_panel, fg_color="transparent")
        log_bar.pack(fill="x", padx=8, pady=(4, 2))
        ctk.CTkLabel(log_bar, text="System Log", font=("Segoe UI", 12, "bold"), text_color="#334155").pack(side="left")

        log_box = ctk.CTkTextbox(log_panel, font=("Consolas", 10.5), height=110)
        log_box.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        log_box.configure(state="disabled")

        def _clear_log() -> None:
            log_box.configure(state="normal")
            log_box.delete("1.0", "end")
            log_box.configure(state="disabled")

        def _copy_log() -> None:
            content = log_box.get("1.0", "end").strip()
            root.clipboard_clear()
            root.clipboard_append(content)
            messagebox.showinfo("System Log", "System log copied to clipboard.")

        btn_copy_log = ctk.CTkButton(log_bar, text="Copy Log", width=85, height=24, fg_color="#2563EB", command=_copy_log)
        btn_copy_log.pack(side="right", padx=3)
        ToolTip(btn_copy_log, "Copy the entire System Log to the clipboard for troubleshooting.")

        btn_clear_log = ctk.CTkButton(log_bar, text="Clear Log", width=85, height=24, fg_color="#64748B", command=_clear_log)
        btn_clear_log.pack(side="right", padx=3)
        ToolTip(btn_clear_log, "Clear all entries from the on-screen System Log.")

        # Tab 2: Data / CSV
        data_bar = ctk.CTkFrame(tab_data, fg_color="transparent")
        data_bar.pack(fill="x", padx=8, pady=6)
        ctk.CTkLabel(data_bar, text="Stabilized Steps Summary (1 Max Reading / Step + Final Verification)", font=("Segoe UI", 13, "bold")).pack(side="left")

        def _get_export_helper(meta_snap: Dict[str, str]) -> ReportExporter:
            if self.exporter is not None and not self.loaded_past_csv_name:
                return self.exporter
            exp_settings = json.loads(json.dumps(self.settings))
            if meta_snap:
                if "UUT Type" in meta_snap:
                    exp_settings["uut"]["uut_type"] = meta_snap["UUT Type"]
                if "UUT Part / Model" in meta_snap:
                    exp_settings["uut"]["part_model"] = meta_snap["UUT Part / Model"]
                if "Sample ID" in meta_snap:
                    exp_settings["uut"]["sample_id"] = meta_snap["Sample ID"]
                if "Operator" in meta_snap:
                    exp_settings["uut"]["operator"] = meta_snap["Operator"]
                if "Series Resistor" in meta_snap:
                    exp_settings["uut"]["series_resistor"] = meta_snap["Series Resistor"].replace(" Ohm", "")
                if "Mode" in meta_snap:
                    exp_settings["simulation_mode"] = meta_snap["Mode"].upper() == "SIMULATION"
            eq_info = {
                "psu": meta_snap.get("PSU", self.equipment_labels["psu"]),
                "meter": meta_snap.get("Power Meter", self.equipment_labels["meter"]),
                "logger": meta_snap.get("Data Logger", self.equipment_labels["logger"]),
            }
            return ReportExporter(settings=exp_settings, equipment_info=eq_info)

        def _export_csv_dialog() -> None:
            with self._state_lock:
                records_snap = list(self.step_records)
                stop_reason_snap = self.last_stop_reason
                meta_snap = dict(self.loaded_past_metadata)
                dur_snap = meta_snap.get("Test Duration", self.last_duration_formatted)
            if not records_snap:
                messagebox.showinfo("Export CSV", "No step records available to export.")
                return
            p = filedialog.asksaveasfilename(
                initialdir=str(self.reports_dir),
                defaultextension=".csv",
                filetypes=[("CSV", "*.csv")],
            )
            if p:
                exp = _get_export_helper(meta_snap)
                with self._state_lock:
                    pf_snap = dict(self.last_pre_fault_info) if self.last_pre_fault_info and not self.loaded_past_csv_name else None
                exp.write_summary_csv(
                    records_snap,
                    stop_reason=stop_reason_snap,
                    target_path=Path(p),
                    duration_formatted=dur_snap,
                    pre_fault_info=pf_snap,
                )
                self.log_event("INFO", f"Exported Summary CSV: {p}")
                messagebox.showinfo("Export CSV", f"Saved to {p}")

        def _export_xlsx_dialog() -> None:
            with self._state_lock:
                records_snap = list(self.step_records)
                meta_snap = dict(self.loaded_past_metadata)
                dur_snap = meta_snap.get("Test Duration", self.last_duration_formatted)
            if not records_snap:
                messagebox.showinfo("Export Excel", "No step records available to export.")
                return
            p = filedialog.asksaveasfilename(
                initialdir=str(self.reports_dir),
                defaultextension=".xlsx",
                filetypes=[("Excel", "*.xlsx")],
            )
            if p:
                exp = _get_export_helper(meta_snap)
                with self._state_lock:
                    pf_snap = dict(self.last_pre_fault_info) if self.last_pre_fault_info and not self.loaded_past_csv_name else None
                exp.export_excel(records_snap, target_path=Path(p), duration_formatted=dur_snap, pre_fault_info=pf_snap)
                self.log_event("INFO", f"Exported Excel Report: {p}")
                messagebox.showinfo("Export Excel", f"Saved to {p}")

        btn_export_xlsx = ctk.CTkButton(data_bar, text="Export Excel", width=110, command=_export_xlsx_dialog)
        btn_export_xlsx.pack(side="right", padx=4)
        ToolTip(btn_export_xlsx, "Export the test summary table and metadata to a formatted Excel (.xlsx) workbook.")

        btn_export_csv = ctk.CTkButton(data_bar, text="Export CSV", width=110, command=_export_csv_dialog)
        btn_export_csv.pack(side="right", padx=4)
        ToolTip(btn_export_csv, "Save the current stabilized steps summary and verification row to a chosen CSV file.")

        cols = ("Step", "Target P (W)", "V (V)", "I (A)", "P (W)", "Max Lead (°C)", "Amb (°C)", "ΔT (°C)", "Rth (°C/W)", "Type")
        tree = ttk.Treeview(tab_data, columns=cols, show="headings", height=12)
        for col in cols:
            tree.heading(col, text=col)
            tree.column(col, width=92, anchor="center")
        tree.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        # Tab 3: Report Preview (Past Test Viewer & Report Re-Exporter)
        rep_bar = ctk.CTkFrame(tab_report, fg_color="transparent")
        rep_bar.pack(fill="x", padx=8, pady=6)
        rep_info = ctk.CTkLabel(rep_bar, text="Built-in Report Dashboard (No Excel Required)", font=("Segoe UI", 13, "bold"))
        rep_info.pack(side="left")

        past_banner = ctk.CTkLabel(
            tab_report,
            text="",
            fg_color="#EFF6FF",
            text_color="#1D4ED8",
            corner_radius=6,
            padx=10,
            pady=4,
            anchor="w",
        )

        rep_content = ctk.CTkFrame(tab_report, fg_color="transparent")
        rep_content.pack(fill="both", expand=True, padx=8, pady=(4, 8))

        rep_kpi_row = ctk.CTkFrame(rep_content, fg_color="transparent")
        rep_kpi_row.pack(fill="x", pady=(0, 6))

        rep_avg_card = ctk.CTkFrame(rep_kpi_row, fg_color="#FFFFFF", corner_radius=8, border_width=1, border_color="#E2E8F0")
        rep_avg_card.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ctk.CTkLabel(rep_avg_card, text="Avg Rth (Stable)", text_color="#64748B", font=("Segoe UI", 11)).pack(anchor="w", padx=12, pady=(6, 0))
        rep_avg_rth_val = ctk.CTkLabel(rep_avg_card, text="-", font=("Segoe UI", 16, "bold"), text_color="#0F172A")
        rep_avg_rth_val.pack(anchor="w", padx=12, pady=(0, 6))

        rep_max_card = ctk.CTkFrame(rep_kpi_row, fg_color="#FFFBEB", corner_radius=8, border_width=1.5, border_color="#F59E0B")
        rep_max_card.pack(side="left", fill="x", expand=True, padx=(6, 0))
        rep_max_rth_title = ctk.CTkLabel(rep_max_card, text="Max Rth (Stable)", text_color="#B45309", font=("Segoe UI", 11, "bold"))
        rep_max_rth_title.pack(anchor="w", padx=12, pady=(6, 0))
        rep_max_rth_val = ctk.CTkLabel(rep_max_card, text="-", font=("Segoe UI", 16, "bold"), text_color="#B45309")
        rep_max_rth_val.pack(anchor="w", padx=12, pady=(0, 6))

        rep_meta_strip = ctk.CTkFrame(
            rep_content,
            fg_color="#FFFFFF",
            corner_radius=8,
            border_width=1,
            border_color="#E2E8F0",
        )
        rep_meta_strip.pack(fill="x", pady=(0, 8))
        rep_meta_line1 = ctk.CTkLabel(
            rep_meta_strip,
            text="Mode: -  |  Duration: -  |  Status: Ready",
            font=("Segoe UI", 11, "bold"),
            text_color="#1E293B",
            anchor="w",
            justify="left",
            wraplength=880,
        )
        rep_meta_line1.pack(fill="x", padx=12, pady=(6, 1))
        rep_meta_line2 = ctk.CTkLabel(
            rep_meta_strip,
            text="PSU: - V / - A  |  Power: - W  |  Lead Temp: - °C  |  Ambient: - °C",
            font=("Segoe UI", 11),
            text_color="#475569",
            anchor="w",
            justify="left",
            wraplength=880,
        )
        rep_meta_line2.pack(fill="x", padx=12, pady=(0, 6))

        def _update_rep_wrap(event: Any) -> None:
            w = max(320, int(event.width) - 28)
            rep_meta_line1.configure(wraplength=w)
            rep_meta_line2.configure(wraplength=w)

        rep_meta_strip.bind("<Configure>", _update_rep_wrap)

        rep_fig = Figure(figsize=(9.0, 4.2), dpi=96)
        rep_ax_dt = rep_fig.add_subplot(121)
        rep_ax_rth = rep_fig.add_subplot(122)
        rep_fig.subplots_adjust(wspace=0.25, bottom=0.14, top=0.88)
        rep_canvas = FigureCanvasTkAgg(rep_fig, master=rep_content)
        rep_canvas.get_tk_widget().pack(fill="both", expand=True)

        def _open_past_csv() -> None:
            p = filedialog.askopenfilename(
                title="Open Past Summary CSV (*summary*.csv)",
                initialdir=str(self.reports_dir),
                filetypes=[("Summary CSV", "*.csv")],
            )
            if not p:
                return
            csv_path = Path(p)
            try:
                loaded, meta = ReportExporter.load_summary_csv_with_metadata(csv_path)
            except ValueError as exc:
                self.log_event("WARN", f"Invalid CSV selected ({csv_path.name}): {exc}")
                messagebox.showwarning("Invalid Summary CSV", str(exc))
                return
            except Exception as exc:
                self.log_event("ERROR", f"Failed to open CSV ({csv_path.name}): {exc}")
                messagebox.showerror("Open Past CSV Error", str(exc))
                return

            stop_reason_loaded = meta.get("Stop Reason", "Loaded from Past CSV")
            dur_loaded = meta.get("Test Duration", "00:00:00")
            with self._state_lock:
                self.step_records = loaded
                self.step_rows = [r.to_dict() for r in loaded]
                self.last_stop_reason = stop_reason_loaded
                self.last_duration_formatted = dur_loaded
                self.loaded_past_csv_name = csv_path.name
                self.loaded_past_metadata = meta
                self._force_table_refresh = False

            _refresh_tables_and_report(loaded, stop_reason_loaded, meta, csv_path.name)
            self.log_event("INFO", f"Loaded Past Summary CSV: {csv_path} ({len(loaded)} rows)")
            messagebox.showinfo(
                "Past Report Loaded",
                f"Loaded {len(loaded)} step records from:\n{csv_path.name}\n\n"
                "Data / CSV and Report Preview tabs have been updated.",
            )

        def _save_html_report() -> None:
            with self._state_lock:
                records_snap = list(self.step_records)
                stop_reason_snap = self.last_stop_reason
                meta_snap = dict(self.loaded_past_metadata)
                dur_snap = meta_snap.get("Test Duration", self.last_duration_formatted)
            if not records_snap:
                messagebox.showinfo("Save HTML Report", "No step records available to export.")
                return
            exp = _get_export_helper(meta_snap)
            p = filedialog.asksaveasfilename(
                initialdir=str(self.reports_dir),
                defaultextension=".html",
                filetypes=[("HTML Report", "*.html")],
            )
            if p:
                with self._state_lock:
                    times_for_html = list(self.plot_times) if not self.loaded_past_csv_name else None
                    temps_for_html = list(self.plot_temps) if not self.loaded_past_csv_name else None
                    pf_snap = dict(self.last_pre_fault_info) if self.last_pre_fault_info and not self.loaded_past_csv_name else None
                exp.export_html_report(
                    records_snap,
                    stop_reason=stop_reason_snap,
                    target_path=Path(p),
                    duration_formatted=dur_snap,
                    time_history_min=times_for_html,
                    temp_history_c=temps_for_html,
                    pre_fault_info=pf_snap,
                )
                self.log_event("INFO", f"Saved HTML Report: {p}")
                messagebox.showinfo("Report Saved", f"HTML report saved to {p}")

        btn_save_html = ctk.CTkButton(rep_bar, text="Save HTML Report", width=155, fg_color="#2563EB", command=_save_html_report)
        btn_save_html.pack(side="right", padx=6)
        ToolTip(btn_save_html, "Generate a standalone HTML report with KPI cards and summary table (no Excel required).")

        btn_open_past = ctk.CTkButton(rep_bar, text="Open Past CSV", width=130, fg_color="#64748B", command=_open_past_csv)
        btn_open_past.pack(side="right", padx=4)
        ToolTip(btn_open_past, "Load a previously saved Summary CSV (*summary*.csv) to inspect KPIs, charts, and re-export reports.")

        # --- Minimal Footer: Open Raw Folder Shortcut ---
        footer = ctk.CTkFrame(root, fg_color="#FFFFFF", corner_radius=8)
        footer.pack(fill="x", padx=12, pady=(0, 8))
        btn_open_raw = ctk.CTkButton(footer, text="Open Raw Folder", width=135, fg_color="#475569", command=self.open_raw_folder)
        btn_open_raw.pack(side="right", padx=10, pady=6)
        ToolTip(btn_open_raw, "Open the logs/ folder in Windows File Explorer to access 1 Hz raw CSV backup files.")

        def _refresh_tables_and_report(
            records_snap: List[StepSummaryRecord],
            stop_reason_snap: str,
            meta_snap: Optional[Dict[str, str]] = None,
            past_filename: Optional[str] = None,
        ) -> None:
            meta = meta_snap or {}
            if past_filename:
                past_banner.configure(text=f"Loaded Past Report: {past_filename}")
                past_banner.pack(fill="x", padx=8, pady=(0, 4), before=rep_content)
            else:
                past_banner.pack_forget()

            for item in tree.get_children():
                tree.delete(item)
            for rec in records_snap:
                d = rec.to_dict()
                tree.insert("", "end", values=(
                    d["step"], f"{d['target_power_w']:.2f}", f"{d['voltage_v']:.3f}", f"{d['current_a']:.4f}",
                    f"{d['power_w']:.3f}", f"{d['max_lead_c']:.1f}", f"{d['ambient_c']:.1f}",
                    f"{d['delta_t_c']:.1f}", d["rth_c_per_w"], d["record_type"]
                ))
            stable = [r for r in records_snap if r.record_type == "STABLE"]
            rth_stats = ReportExporter.compute_rth_stats(records_snap)
            avg_rth = rth_stats["avg_rth_text"]
            max_rth = rth_stats["max_rth_text"]
            rep_avg_rth_val.configure(text=avg_rth)
            rep_max_rth_title.configure(text=rth_stats["max_rth_label"])
            rep_max_rth_val.configure(text=max_rth)
            peak_lead = f"{max((r.max_lead_c for r in records_snap), default=0.0):.1f} °C" if records_snap else "-"
            max_pwr = f"{max((r.power_w for r in records_snap), default=0.0):.3f} W" if records_snap else "-"

            mode_txt = meta.get("Mode", "SIMULATION" if self.settings.get("simulation_mode", True) else "LIVE")
            dur_txt = meta.get("Test Duration", self.last_duration_formatted or "-")

            def _short_status(reason: str) -> str:
                r = (reason or "").upper()
                if not r:
                    return "RUNNING"
                if "UUT_OPEN_BURN" in r:
                    return "UUT_OPEN_BURN"
                if "OVERLOAD" in r or "(OL)" in r or "OL_STOP" in r:
                    return "OL_STOP"
                if "CUTOFF" in r:
                    return "CUTOFF_130C"
                if "TC_OPEN" in r:
                    return "TC_OPEN_FAULT"
                if "TC FAULT" in r or "TC_FAULT" in r:
                    return "TC_FAULT"
                if "COMM_FAULT" in r:
                    return "COMM_FAULT"
                if "STOPPED" in r:
                    return "STOPPED"
                if "COMPLETED" in r or "MAX_STEPS" in r:
                    return "COMPLETED"
                return reason[:24]

            with self._state_lock:
                pf_snap = dict(self.last_pre_fault_info) if self.last_pre_fault_info and not past_filename else None
                latest_snap = dict(self.latest_sample) if self.latest_sample and not past_filename else None

            if pf_snap:
                v_disp = float(pf_snap.get("pre_fault_voltage_v", 0.0))
                i_disp = float(pf_snap.get("pre_fault_current_a", 0.0))
                p_disp = float(pf_snap.get("pre_fault_power_w", 0.0))
                lead_disp = float(pf_snap.get("pre_fault_lead_temp_c", 0.0))
                amb_disp = float(pf_snap.get("pre_fault_ambient_c", 0.0))
            elif past_filename and "Pre-Fault Voltage (V)" in meta:
                v_disp = float(meta.get("Pre-Fault Voltage (V)", 0.0))
                i_disp = float(meta.get("Pre-Fault Current (A)", 0.0))
                p_disp = float(meta.get("Pre-Fault Power (W)", 0.0))
                last_r = records_snap[-1] if records_snap else None
                lead_disp = last_r.max_lead_c if last_r else 0.0
                amb_disp = last_r.ambient_c if last_r else 0.0
            elif records_snap:
                last_r = records_snap[-1]
                v_disp = last_r.voltage_v
                i_disp = last_r.current_a
                p_disp = last_r.power_w
                lead_disp = last_r.max_lead_c
                amb_disp = last_r.ambient_c
            elif latest_snap:
                v_disp = float(latest_snap.get("voltage_v", 0.0))
                i_disp = float(latest_snap.get("current_a", 0.0))
                p_disp = float(latest_snap.get("power_w", 0.0))
                lead_disp = float(latest_snap.get("lead_filtered_c", 0.0))
                amb_disp = float(latest_snap.get("ambient_c", 0.0))
            else:
                v_disp = i_disp = p_disp = lead_disp = amb_disp = 0.0

            rep_meta_line1.configure(
                text=f"Mode: {mode_txt}  |  Duration: {dur_txt}  |  Status: {_short_status(stop_reason_snap)}"
            )
            rep_meta_line2.configure(
                text=(
                    f"PSU: {v_disp:.4f} V / {i_disp:.4f} A  |  Power: {p_disp:.4f} W  |  "
                    f"Lead Temp: {lead_disp:.2f} °C  |  Ambient: {amb_disp:.2f} °C"
                )
            )

            # Update Report Preview visual charts: ΔT vs P and Rth per Step
            rep_ax_dt.clear()
            rep_ax_rth.clear()
            if records_snap:
                p_vals = [r.power_w for r in records_snap]
                dt_vals = [r.delta_t_c for r in records_snap]
                rep_ax_dt.plot(p_vals, dt_vals, "o-", color="#2563EB", linewidth=1.8)
                rep_ax_dt.set_title("ΔT vs Measured Power")
                rep_ax_dt.set_xlabel("Measured Power (W)")
                rep_ax_dt.set_ylabel("ΔT (°C)")
                rep_ax_dt.grid(True, linestyle=":", alpha=0.6)

                rth_steps = [f"S{r.step}" for r in records_snap if r.rth_c_per_w is not None]
                rth_nums = [r.rth_c_per_w for r in records_snap if r.rth_c_per_w is not None]
                if rth_steps:
                    x_pos = list(range(len(rth_steps)))
                    max_bar_val = max(rth_nums)
                    bar_colors = ["#F59E0B" if v == max_bar_val else "#0EA5E9" for v in rth_nums]
                    rep_ax_rth.bar(x_pos, rth_nums, width=0.45, color=bar_colors)
                    rep_ax_rth.axhline(
                        max_bar_val,
                        color="#F59E0B",
                        linestyle="--",
                        linewidth=1.2,
                        label=f"Max Rth: {max_bar_val:.2f} °C/W",
                    )
                    y_pad = max(0.5, max_bar_val * 0.03)
                    for xp, val in zip(x_pos, rth_nums):
                        rep_ax_rth.text(
                            xp,
                            val + y_pad,
                            f"{val:.2f}",
                            ha="center",
                            va="bottom",
                            fontsize=8,
                            fontweight="bold" if val == max_bar_val else "normal",
                            color="#B45309" if val == max_bar_val else "#0F172A",
                        )
                    rep_ax_rth.set_ylim(0, max_bar_val * 1.18)
                    rep_ax_rth.legend(loc="lower right", fontsize=7.5)
                    rep_ax_rth.set_xticks(x_pos)
                    rep_ax_rth.set_xticklabels(rth_steps)
                    if len(rth_steps) <= 2:
                        rep_ax_rth.set_xlim(-0.8, max(1.8, len(rth_steps) - 0.2))
                rep_ax_rth.set_title("Rth per Step")
                rep_ax_rth.set_xlabel("Step")
                rep_ax_rth.set_ylabel("Rth (°C/W)")
                rep_ax_rth.grid(True, axis="y", linestyle=":", alpha=0.6)
            rep_canvas.draw_idle()

        def _poll_ui() -> None:
            # Drain real-time system log queue
            new_logs: List[str] = []
            while True:
                try:
                    new_logs.append(self._log_queue.get_nowait())
                except queue.Empty:
                    break
            if new_logs:
                log_box.configure(state="normal")
                log_box.insert("end", "\n".join(new_logs) + "\n")
                log_box.see("end")
                log_box.configure(state="disabled")

            with self._state_lock:
                s = dict(self.latest_sample) if self.latest_sample else {}
                times_snap = list(self.time_history_min)
                temps_snap = list(self.temp_history_c)
                records_snap = list(self.step_records)
                stop_reason_snap = self.last_stop_reason
                dur_locked = self.last_duration_formatted
                is_running = self._test_running
                meta_snap = dict(self.loaded_past_metadata)
                past_name_snap = self.loaded_past_csv_name
                need_refresh = self._force_table_refresh
                self._force_table_refresh = False
                completion_notice = self._pending_completion_notice
                self._pending_completion_notice = None
                tc_warning_msg = self._pending_tc_warning
                self._pending_tc_warning = None
                tc_warning_active = self._tc_warning_active

            if is_running and self.engine is not None:
                live_dur = format_duration_hms(self.engine.get_elapsed_duration_s())
                if self.engine.is_paused():
                    timer_lbl.configure(text=f"Elapsed: {live_dur} (PAUSED)", fg_color="#FEF3C7", text_color="#B45309")
                else:
                    timer_lbl.configure(text=f"Elapsed: {live_dur}", fg_color="#EFF6FF", text_color="#1D4ED8")
            else:
                timer_lbl.configure(text=f"Elapsed: {dur_locked}", fg_color="#F1F5F9", text_color="#334155")
                if controls_locked["locked"]:
                    _set_controls_locked(False)
                else:
                    btn_start.configure(state="normal")

            if s:
                cur_step = s.get("step")
                if isinstance(cur_step, int):
                    if self._last_chime_step is None:
                        self._last_chime_step = cur_step
                    elif cur_step > self._last_chime_step:
                        self._last_chime_step = cur_step
                        self._play_step_chime()

                lead_num = s.get("lead_filtered_c")
                amb_num = s.get("ambient_c")
                pwr_num = s.get("power_w")
                tgt_num = s.get("target_power_w")
                v_num = s.get("voltage_v")
                i_num = s.get("current_a")

                lead_val.configure(text=f"{float(lead_num):.2f} °C" if isinstance(lead_num, (int, float)) else "-- °C")
                if tc_warning_active:
                    lead_box.configure(border_color="#DC2626", fg_color="#FEF2F2")
                    lead_sub.configure(text="TC DETACHED? (Paused)", text_color="#DC2626")
                elif s.get("warning_100c"):
                    lead_box.configure(border_color="#F59E0B", fg_color="#FFFBEB")
                    lead_sub.configure(text="WARNING ≥ 100°C", text_color="#D97706")
                else:
                    lead_box.configure(border_color="#E2E8F0", fg_color="#FFFFFF")
                    lead_sub.configure(text="Normal", text_color="#16A34A")
                amb_val.configure(text=f"{float(amb_num):.2f} °C" if isinstance(amb_num, (int, float)) else "-- °C")
                pwr_val.configure(text=f"{float(pwr_num):.4f} W" if isinstance(pwr_num, (int, float)) else "-- W")
                tgt_txt = f"{float(tgt_num):.2f}" if isinstance(tgt_num, (int, float)) else "--"
                pwr_sub.configure(text=f"Pure Constant Power • Target {tgt_txt} W")
                if isinstance(v_num, (int, float)) and isinstance(i_num, (int, float)):
                    vi_val.configure(text=f"{float(v_num):.4f} V | {float(i_num):.4f} A")
                else:
                    vi_val.configure(text="-- V | -- A")
                if is_running and self.engine is not None and self.engine.is_paused():
                    vi_sub.configure(text="PAUSED (Awaiting Stop Confirmation)", text_color="#D97706")
                elif not is_running and stop_reason_snap:
                    ru = stop_reason_snap.upper()
                    if "TC_OPEN" in ru:
                        short_lbl, st_col = "OPEN TC", "#DC2626"
                    elif "TC FAULT" in ru or "TC_FAULT" in ru:
                        short_lbl, st_col = "TC FAULT", "#DC2626"
                    elif "UUT_OPEN_BURN" in ru:
                        short_lbl, st_col = "UUT BURN", "#DC2626"
                    elif "OVERLOAD" in ru or "(OL)" in ru or "OL_STOP" in ru:
                        short_lbl, st_col = "UUT SHORT", "#DC2626"
                    elif "CUTOFF" in ru:
                        short_lbl, st_col = f"CUTOFF {float(self.settings['uut'].get('cutoff_temp_c', 130.0)):g}°C", "#EA580C"
                    elif "COMM_FAULT" in ru:
                        short_lbl, st_col = "COMM FAULT", "#DC2626"
                    elif "STOPPED" in ru:
                        short_lbl, st_col = "STOPPED", "#D97706"
                    elif "COMPLETED" in ru or "MAX_STEPS" in ru:
                        short_lbl, st_col = "COMPLETED", "#16A34A"
                    else:
                        short_lbl, st_col = "STOPPED", "#DC2626"
                    vi_sub.configure(text=f"Step {s.get('step', '-')} • {short_lbl}", text_color=st_col)
                else:
                    vi_sub.configure(text=f"Step {s.get('step', '-')} • {s.get('status', '')}", text_color="#16A34A")
            elif not is_running and stop_reason_snap:
                ru = stop_reason_snap.upper()
                if "TC_OPEN" in ru:
                    short_lbl, st_col = "OPEN TC", "#DC2626"
                elif "TC FAULT" in ru or "TC_FAULT" in ru:
                    short_lbl, st_col = "TC FAULT", "#DC2626"
                elif "UUT_OPEN_BURN" in ru:
                    short_lbl, st_col = "UUT BURN", "#DC2626"
                elif "OVERLOAD" in ru or "(OL)" in ru or "OL_STOP" in ru:
                    short_lbl, st_col = "UUT SHORT", "#DC2626"
                elif "CUTOFF" in ru:
                    short_lbl, st_col = "CUTOFF 130°C", "#EA580C"
                elif "COMM_FAULT" in ru:
                    short_lbl, st_col = "COMM FAULT", "#DC2626"
                elif "STOPPED" in ru:
                    short_lbl, st_col = "STOPPED", "#D97706"
                elif "COMPLETED" in ru or "MAX_STEPS" in ru:
                    short_lbl, st_col = "COMPLETED", "#16A34A"
                else:
                    short_lbl, st_col = "STOPPED", "#DC2626"
                vi_sub.configure(text=f"Step 1 • {short_lbl}", text_color=st_col)

            if times_snap:
                ax.clear()
                ax.plot(times_snap, temps_snap, color="#2563EB", linewidth=2)
                warning_c = float(self.settings["uut"].get("warning_temp_c", 100.0))
                cutoff_c = float(self.settings["uut"].get("cutoff_temp_c", 130.0))
                ax.axhline(warning_c, color="#F59E0B", linestyle="--", label=f"{warning_c:g} °C Warning")
                ax.axhline(cutoff_c, color="#EF4444", linestyle="--", label=f"{cutoff_c:g} °C Cutoff")

                x_span = max(times_snap[-1] - times_snap[0], 1e-3)
                placed_pts: List[tuple[float, float]] = []
                for idx, rec in enumerate(records_snap):
                    x_min = rec.elapsed_s / 60.0
                    y_val = rec.max_lead_c
                    ax.plot(x_min, y_val, "o", color="#2563EB")

                    # Stagger annotation vertical offset if close to previous step markers
                    close_count = sum(
                        1 for px, py in placed_pts
                        if abs(x_min - px) < 0.18 * x_span and abs(y_val - py) < 18.0
                    )
                    if close_count == 0:
                        y_off = 12 if idx % 2 == 0 else -18
                    else:
                        y_off = (12 + 16 * close_count) if idx % 2 == 0 else -(18 + 16 * close_count)
                    placed_pts.append((x_min, y_val))

                    ax.annotate(
                        f"S{rec.step}: {rec.power_w:.2f}W ({rec.voltage_v:.2f}V, {rec.current_a:.2f}A) • {rec.max_lead_c:.1f}°C",
                        (x_min, y_val),
                        textcoords="offset points",
                        xytext=(0, y_off),
                        ha="center",
                        fontsize=7.5,
                        bbox={"boxstyle": "round,pad=0.2", "fc": "#FFFFFF", "ec": "#CBD5E1", "alpha": 0.9},
                        arrowprops={"arrowstyle": "-", "color": "#94A3B8", "lw": 0.8},
                    )
                ax.set_title("Lead Temperature (°C) over Time (Filtered)")
                ax.set_xlabel("Time (min)")
                ax.set_ylabel("Temperature (°C)")
                ax.grid(True, linestyle=":", alpha=0.6)
                ax.legend(loc="upper left", fontsize=8)
                canvas.draw_idle()

            if need_refresh:
                _refresh_tables_and_report(records_snap, stop_reason_snap, meta_snap, past_name_snap)

            if tc_warning_msg and not self._tc_modal_open:
                def _show_tc_modal(reason_text: str) -> None:
                    self._tc_modal_open = True
                    modal = ctk.CTkToplevel(root)
                    modal.title("Thermocouple Detachment Suspected")
                    _apply_window_icon(modal, icon_path, delayed=True)
                    modal.geometry("500x240")
                    modal.grab_set()
                    self._start_alert_sound()
                    modal.protocol("WM_DELETE_WINDOW", lambda: modal.bell())
                    modal.bind("<Destroy>", lambda e: self._stop_alert_sound() if e.widget is modal else None)

                    ctk.CTkLabel(
                        modal,
                        text="Thermocouple Anomaly Detected — Test PAUSED",
                        font=("Segoe UI", 14, "bold"),
                        text_color="#DC2626",
                    ).pack(anchor="w", padx=18, pady=(16, 6))

                    ctk.CTkLabel(
                        modal,
                        text=(
                            f"Reason: {reason_text}\n\n"
                            "Inspect the lead thermocouple attachment on the UUT.\n"
                            "Choose Proceed if this was a false/transient signal, or Stop Test to turn PSU OUTPUT OFF."
                        ),
                        justify="left",
                        wraplength=460,
                        text_color="#334155",
                    ).pack(fill="x", padx=18, pady=(0, 16))

                    btn_row = ctk.CTkFrame(modal, fg_color="transparent")
                    btn_row.pack(fill="x", padx=18, pady=(0, 14))

                    def _on_proceed() -> None:
                        self._stop_alert_sound()
                        with self._state_lock:
                            self._tc_warning_active = False
                        self._tc_modal_open = False
                        lead_box.configure(border_color="#E2E8F0", fg_color="#FFFFFF")
                        lead_sub.configure(text="Normal", text_color="#16A34A")
                        if self.engine is not None:
                            self.engine.acknowledge_tc_warning()
                        modal.destroy()

                    def _on_stop_tc() -> None:
                        self._stop_alert_sound()
                        with self._state_lock:
                            self._tc_warning_active = False
                        self._tc_modal_open = False
                        if self.engine is not None:
                            self.engine.request_stop(record_type="TC_FAULT_VERIFY")
                        modal.destroy()

                    btn_proceed = ctk.CTkButton(
                        btn_row,
                        text="Proceed (Resume Test)",
                        fg_color="#16A34A",
                        hover_color="#15803D",
                        command=_on_proceed,
                    )
                    btn_proceed.pack(side="left", expand=True, fill="x", padx=(0, 6))
                    ToolTip(
                        btn_proceed,
                        "Ignore this TC warning, apply a 20 s grace period, and resume the test from the paused state.",
                    )

                    btn_stop_tc = ctk.CTkButton(
                        btn_row,
                        text="Stop Test (OUTPUT OFF)",
                        fg_color="#DC2626",
                        hover_color="#B91C1C",
                        command=_on_stop_tc,
                    )
                    btn_stop_tc.pack(side="right", expand=True, fill="x", padx=(6, 0))
                    ToolTip(
                        btn_stop_tc,
                        "Immediately turn PSU OUTPUT OFF, record TC_FAULT_VERIFY, and save the final summary CSV.",
                    )

                _show_tc_modal(tc_warning_msg)

            if completion_notice:
                kind, title, body = completion_notice
                is_fault = kind == "error" or any(
                    tok in body.upper()
                    for tok in ("TC_OPEN", "COMM_FAULT", "TC FAULT", "UUT_OPEN_BURN", "OVERLOAD", "(OL)")
                )
                if is_fault:
                    self._start_alert_sound()
                try:
                    if kind == "error":
                        messagebox.showerror(title, body)
                    elif kind == "warning":
                        messagebox.showwarning(title, body)
                    else:
                        messagebox.showinfo(title, body)
                finally:
                    self._stop_alert_sound()

            root.after(500, _poll_ui)

        def _on_close() -> None:
            self._stop_alert_sound()
            with self._state_lock:
                running = self._test_running
            if running:
                confirm = messagebox.askyesno(
                    "Confirm Exit",
                    "A test is currently running with PSU OUTPUT ON.\n\n"
                    "Stop the test safely (OUTPUT OFF) and exit?",
                )
                if not confirm:
                    return
                self.stop_test()
                if self._worker_thread is not None and self._worker_thread.is_alive():
                    self._worker_thread.join(timeout=3.0)
            try:
                self.disconnect_equipment()
            except Exception:
                pass
            self._stop_alert_sound()
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", _on_close)
        _poll_ui()
        root.mainloop()


def build_app(settings: Optional[Dict[str, Any]] = None) -> ThermalDeratingApp:
    return ThermalDeratingApp(settings=settings)
