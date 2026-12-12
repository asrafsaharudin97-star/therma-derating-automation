from __future__ import annotations

import base64
import csv
from datetime import datetime
import io
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

from config.app_info import DATETIME_FMT, FILENAME_DATETIME_FMT
from core.test_engine import StepSummaryRecord


def get_app_base_dir() -> Path:
    """Return executable directory when frozen with PyInstaller, otherwise project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def get_local_appdata_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "IECEx_Thermal_Derating"
    return Path.home() / "AppData" / "Local" / "IECEx_Thermal_Derating"


def resolve_writable_dir(configured_path: str | Path, fallback_subdir: str) -> Tuple[Path, bool]:
    """Resolve relative paths against app base dir; fall back to %LOCALAPPDATA% on PermissionError."""
    raw = Path(configured_path)
    candidate = raw if raw.is_absolute() else (get_app_base_dir() / raw)
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / f".write_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return candidate.resolve(), False
    except (PermissionError, OSError):
        fallback = get_local_appdata_dir() / fallback_subdir
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback.resolve(), True


class ReportExporter:
    """Handles 1 Hz raw CSV backup, per-step auto-save summary CSV, Excel (.xlsx), and standalone HTML report."""

    SUMMARY_HEADERS = [
        "Step",
        "Target P (W)",
        "V (V)",
        "I (A)",
        "P (W)",
        "Max Lead (C)",
        "Amb (C)",
        "Delta T (C)",
        "Rth (C/W)",
        "Record Type",
        "Timestamp",
    ]

    RAW_HEADERS = [
        "Timestamp",
        "Elapsed (s)",
        "Step",
        "Target P (W)",
        "PSU Set V (V)",
        "WT V (V)",
        "WT I (A)",
        "WT P (W)",
        "Lead Raw (C)",
        "Lead Filtered (C)",
        "Amb (C)",
        "Status",
    ]

    def __init__(
        self,
        settings: Dict[str, Any],
        equipment_info: Optional[Dict[str, str]] = None,
        run_tag: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self.equipment_info = equipment_info or {
            "psu": "Agilent E3648A • GPIB0::5",
            "meter": "Yokogawa WT310E • GPIB0::1",
            "logger": "Yokogawa GP10 • 192.168.1.50:34434",
        }
        out_cfg = settings.get("output", {})
        self.raw_dir, raw_fb = resolve_writable_dir(out_cfg.get("raw_dir", "logs"), "logs")
        self.reports_dir, rep_fb = resolve_writable_dir(out_cfg.get("reports_dir", "reports"), "reports")
        self.used_fallback_dir: bool = raw_fb or rep_fb

        prefix = "[SIM]_" if settings.get("simulation_mode", True) else ""
        stamp = run_tag or datetime.now().strftime(FILENAME_DATETIME_FMT)
        self.raw_csv_path = self.raw_dir / f"{prefix}thermal_derating_raw_{stamp}.csv"
        self.summary_csv_path = self.reports_dir / f"{prefix}thermal_derating_summary_{stamp}.csv"

        self._init_raw_csv()

    def _init_raw_csv(self) -> None:
        with open(self.raw_csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(self.RAW_HEADERS)

    def append_raw_sample(self, sample: Dict[str, Any]) -> None:
        row = [
            sample.get(k, "")
            for k in [
                "timestamp",
                "elapsed_s",
                "step",
                "target_power_w",
                "psu_set_v",
                "voltage_v",
                "current_a",
                "power_w",
                "lead_raw_c",
                "lead_filtered_c",
                "ambient_c",
                "status",
            ]
        ]
        with open(self.raw_csv_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(row)
            f.flush()

    @staticmethod
    def compute_rth_stats(records: List[StepSummaryRecord]) -> Dict[str, Any]:
        """Compute Avg Rth and Max Rth (with step number) across STABLE steps, falling back to all valid rows."""
        stable_rth = [(r.step, r.rth_c_per_w) for r in records if r.record_type == "STABLE" and r.rth_c_per_w is not None]
        avg_rth: Optional[float] = (sum(v for _, v in stable_rth) / len(stable_rth)) if stable_rth else None

        if stable_rth:
            max_step, max_val = max(stable_rth, key=lambda x: x[1])
            max_is_stable = True
        else:
            all_rth = [(r.step, r.rth_c_per_w) for r in records if r.rth_c_per_w is not None]
            if all_rth:
                max_step, max_val = max(all_rth, key=lambda x: x[1])
                max_is_stable = False
            else:
                max_step, max_val = None, None
                max_is_stable = True

        avg_rth_text = f"{avg_rth:.2f} °C/W" if avg_rth is not None else "-"
        if max_val is not None and max_step is not None:
            suffix = f"Step {max_step}" if max_is_stable else f"Step {max_step}, All Steps"
            max_rth_text = f"{max_val:.2f} °C/W ({suffix})"
            max_rth_csv_text = f"{max_val:.2f} ({suffix})"
        else:
            max_rth_text = "-"
            max_rth_csv_text = "-"

        return {
            "avg_rth": avg_rth,
            "max_rth": max_val,
            "max_rth_step": max_step,
            "max_rth_is_stable": max_is_stable,
            "avg_rth_text": avg_rth_text,
            "max_rth_text": max_rth_text,
            "max_rth_csv_text": max_rth_csv_text,
            "max_rth_label": "Max Rth (Stable)" if max_is_stable else "Max Rth (All Steps)",
        }

    @staticmethod
    def format_pre_fault_text(pre_fault_info: Optional[Dict[str, Any]]) -> str:
        if not pre_fault_info:
            return ""
        v = float(pre_fault_info.get("pre_fault_voltage_v", 0.0))
        i = float(pre_fault_info.get("pre_fault_current_a", 0.0))
        p = float(pre_fault_info.get("pre_fault_power_w", 0.0))
        ft = str(pre_fault_info.get("fault_type", "FAULT"))
        return f"{v:.4f} V | {i:.4f} A | {p:.4f} W (before {ft})"

    def write_summary_csv(
        self,
        records: List[StepSummaryRecord],
        stop_reason: str = "",
        target_path: Optional[Path] = None,
        duration_formatted: str = "",
        pre_fault_info: Optional[Dict[str, Any]] = None,
    ) -> Path:
        out_path = target_path or self.summary_csv_path
        out_path.parent.mkdir(parents=True, exist_ok=True)

        uut = self.settings.get("uut", {})
        stab = self.settings.get("stability", {})
        filt = self.settings.get("filtering", {})
        res_raw = str(uut.get("series_resistor", "")).strip()
        res_label = "None (Direct)" if not res_raw or res_raw.lower() in ("none", "none (direct)", "0", "n/a") else f"{res_raw} Ohm"

        with open(out_path, "w", newline="", encoding="utf-8") as f:
            f.write("# IECEx Thermal Derating - Test Summary\n")
            f.write(f"# Generated,{datetime.now().strftime(DATETIME_FMT)}\n")
            f.write(f"# Mode,{'SIMULATION' if self.settings.get('simulation_mode', True) else 'LIVE'}\n")
            f.write(f"# UUT Type,{uut.get('uut_type', '')}\n")
            f.write(f"# UUT Part / Model,{uut.get('part_model', '')}\n")
            f.write(f"# Sample ID,{uut.get('sample_id', '')}\n")
            f.write(f"# Operator,{uut.get('operator', '')}\n")
            f.write(f"# Series Resistor,{res_label}\n")
            f.write(f"# PSU,{self.equipment_info.get('psu', '')}\n")
            f.write(f"# Power Meter,{self.equipment_info.get('meter', '')}\n")
            f.write(f"# Data Logger,{self.equipment_info.get('logger', '')}\n")
            f.write(f"# Stability Mode,{stab.get('mode', 'AUTO_STABILIZE')} (DeltaT <= {stab.get('max_delta_t_c', 0.5)} C / {stab.get('window_s', 300)} s)\n")
            f.write(f"# Noise Filter,Median {filt.get('median_window', 3)} + MA {filt.get('moving_avg_window', 5)}\n")
            rth_stats = self.compute_rth_stats(records)
            f.write(f"# Max Rth (C/W),{rth_stats['max_rth_csv_text']}\n")
            if duration_formatted:
                f.write(f"# Test Duration,{duration_formatted}\n")
            if stop_reason:
                f.write(f"# Stop Reason,{stop_reason}\n")
            if pre_fault_info:
                f.write(f"# Fault Type,{pre_fault_info.get('fault_type', '')}\n")
                f.write(f"# Pre-Fault Voltage (V),{float(pre_fault_info.get('pre_fault_voltage_v', 0.0)):.4f}\n")
                f.write(f"# Pre-Fault Current (A),{float(pre_fault_info.get('pre_fault_current_a', 0.0)):.4f}\n")
                f.write(f"# Pre-Fault Power (W),{float(pre_fault_info.get('pre_fault_power_w', 0.0)):.4f}\n")
                f.write(f"# Pre-Fault (Last Valid),{self.format_pre_fault_text(pre_fault_info)}\n")

            writer = csv.writer(f)
            writer.writerow(self.SUMMARY_HEADERS)
            for rec in records:
                d = rec.to_dict()
                writer.writerow([
                    d["step"],
                    f"{d['target_power_w']:.2f}",
                    f"{d['voltage_v']:.3f}",
                    f"{d['current_a']:.4f}",
                    f"{d['power_w']:.3f}",
                    f"{d['max_lead_c']:.1f}",
                    f"{d['ambient_c']:.1f}",
                    f"{d['delta_t_c']:.1f}",
                    d["rth_c_per_w"],
                    d["record_type"],
                    d["timestamp"],
                ])
            f.flush()
        return out_path

    def export_excel(
        self,
        records: List[StepSummaryRecord],
        target_path: Optional[Path] = None,
        duration_formatted: str = "",
        pre_fault_info: Optional[Dict[str, Any]] = None,
    ) -> Path:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        out_path = target_path or self.summary_csv_path.with_suffix(".xlsx")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        wb = Workbook()
        ws = wb.active
        ws.title = "Summary"

        uut = self.settings.get("uut", {})
        res_raw = str(uut.get("series_resistor", "")).strip()
        res_label = "None (Direct)" if not res_raw or res_raw.lower() in ("none", "none (direct)", "0", "n/a") else f"{res_raw} Ohm"

        rth_stats = self.compute_rth_stats(records)
        meta_rows = [
            ("IECEx Thermal Derating Report", datetime.now().strftime(DATETIME_FMT)),
            ("UUT Type / Part / Sample", f"{uut.get('uut_type', '')} | {uut.get('part_model', '')} | {uut.get('sample_id', '')}"),
            ("Operator / Series Resistor", f"{uut.get('operator', '')} | {res_label}"),
            ("Equipment", f"{self.equipment_info.get('psu', '')} | {self.equipment_info.get('meter', '')} | {self.equipment_info.get('logger', '')}"),
            ("Test Duration", duration_formatted or "-"),
            ("Avg Rth (°C/W)", rth_stats["avg_rth_text"]),
            ("Max Rth (°C/W)", rth_stats["max_rth_text"]),
        ]
        if pre_fault_info:
            meta_rows.append(("Pre-Fault (Last Valid)", self.format_pre_fault_text(pre_fault_info)))
        for r_idx, (k, v) in enumerate(meta_rows, start=1):
            ws.cell(row=r_idx, column=1, value=k).font = Font(bold=True, color="1F3A52")
            ws.cell(row=r_idx, column=2, value=v)

        header_row = len(meta_rows) + 2
        thin = Side(border_style="thin", color="D1D5DB")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        header_fill = PatternFill(start_color="1F3A52", end_color="1F3A52", fill_type="solid")
        verify_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")

        for col_idx, h in enumerate(self.SUMMARY_HEADERS, start=1):
            cell = ws.cell(row=header_row, column=col_idx, value=h)
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")
            cell.border = border

        for idx, rec in enumerate(records, start=header_row + 1):
            d = rec.to_dict()
            vals = [
                d["step"],
                float(f"{d['target_power_w']:.2f}"),
                float(f"{d['voltage_v']:.3f}"),
                float(f"{d['current_a']:.4f}"),
                float(f"{d['power_w']:.3f}"),
                float(f"{d['max_lead_c']:.1f}"),
                float(f"{d['ambient_c']:.1f}"),
                float(f"{d['delta_t_c']:.1f}"),
                "" if d["rth_c_per_w"] == "" else float(d["rth_c_per_w"]),
                d["record_type"],
                d["timestamp"],
            ]
            is_verify = "VERIFY" in str(d["record_type"]).upper()
            for col_idx, val in enumerate(vals, start=1):
                c = ws.cell(row=idx, column=col_idx, value=val)
                c.border = border
                if is_verify:
                    c.fill = verify_fill
                    c.font = Font(italic=True)

        for col_idx in range(1, len(self.SUMMARY_HEADERS) + 1):
            ws.column_dimensions[get_column_letter(col_idx)].width = 16

        wb.save(out_path)
        return out_path

    @staticmethod
    def _render_html_charts_b64(
        records: List[StepSummaryRecord],
        time_history_min: Optional[List[float]] = None,
        temp_history_c: Optional[List[float]] = None,
        warning_temp_c: float = 100.0,
        cutoff_temp_c: float = 130.0,
    ) -> List[Tuple[str, str]]:
        """Render non-interactive Agg Matplotlib charts as (title, base64_png_data_uri) pairs."""
        charts: List[Tuple[str, str]] = []
        if not records:
            return charts
        try:
            from matplotlib.backends.backend_agg import FigureCanvasAgg
            from matplotlib.figure import Figure
        except Exception:
            return charts

        # 1. Side-by-side: ΔT vs Measured Power & Rth per Step (Max Rth highlighted)
        fig = Figure(figsize=(9.5, 3.4), dpi=110)
        FigureCanvasAgg(fig)
        ax_dt = fig.add_subplot(121)
        ax_rth = fig.add_subplot(122)

        p_vals = [r.power_w for r in records]
        dt_vals = [r.delta_t_c for r in records]
        ax_dt.plot(p_vals, dt_vals, "o-", color="#2563EB", linewidth=1.8)
        ax_dt.set_title("ΔT vs Measured Power", fontsize=10, fontweight="bold")
        ax_dt.set_xlabel("Measured Power (W)", fontsize=9)
        ax_dt.set_ylabel("ΔT (°C)", fontsize=9)
        ax_dt.grid(True, linestyle=":", alpha=0.6)

        rth_steps = [f"S{r.step}" for r in records if r.rth_c_per_w is not None]
        rth_nums = [float(r.rth_c_per_w) for r in records if r.rth_c_per_w is not None]
        if rth_steps:
            x_pos = list(range(len(rth_steps)))
            max_bar_val = max(rth_nums)
            bar_colors = ["#F59E0B" if v == max_bar_val else "#0EA5E9" for v in rth_nums]
            ax_rth.bar(x_pos, rth_nums, width=0.45, color=bar_colors)
            ax_rth.axhline(
                max_bar_val,
                color="#F59E0B",
                linestyle="--",
                linewidth=1.2,
                label=f"Max Rth: {max_bar_val:.2f} °C/W",
            )
            y_pad = max(0.5, max_bar_val * 0.03)
            for xp, val in zip(x_pos, rth_nums):
                ax_rth.text(
                    xp,
                    val + y_pad,
                    f"{val:.2f}",
                    ha="center",
                    va="bottom",
                    fontsize=8,
                    fontweight="bold" if val == max_bar_val else "normal",
                    color="#B45309" if val == max_bar_val else "#0F172A",
                )
            ax_rth.set_ylim(0, max_bar_val * 1.18)
            ax_rth.legend(loc="lower right", fontsize=8)
            ax_rth.set_xticks(x_pos)
            ax_rth.set_xticklabels(rth_steps)
            if len(rth_steps) <= 2:
                ax_rth.set_xlim(-0.8, max(1.8, len(rth_steps) - 0.2))
        ax_rth.set_title("Rth per Step", fontsize=10, fontweight="bold")
        ax_rth.set_xlabel("Step", fontsize=9)
        ax_rth.set_ylabel("Rth (°C/W)", fontsize=9)
        ax_rth.grid(True, axis="y", linestyle=":", alpha=0.6)

        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=110)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        charts.append(("Thermal Derating Summary Charts", f"data:image/png;base64,{b64}"))

        # 2. Optional Lead Temp vs Time chart when raw history is supplied
        if time_history_min and temp_history_c and len(time_history_min) == len(temp_history_c):
            fig_t = Figure(figsize=(9.5, 3.0), dpi=110)
            FigureCanvasAgg(fig_t)
            ax_t = fig_t.add_subplot(111)
            ax_t.plot(time_history_min, temp_history_c, color="#2563EB", linewidth=1.8, label="Lead Temp (Filtered)")
            ax_t.axhline(warning_temp_c, color="#F59E0B", linestyle="--", linewidth=1.0, label=f"{warning_temp_c:.0f} °C Warning")
            ax_t.axhline(cutoff_temp_c, color="#EF4444", linestyle="--", linewidth=1.0, label=f"{cutoff_temp_c:.0f} °C Cutoff")
            ax_t.set_title("Lead Temperature (°C) over Time", fontsize=10, fontweight="bold")
            ax_t.set_xlabel("Time (min)", fontsize=9)
            ax_t.set_ylabel("Temperature (°C)", fontsize=9)
            ax_t.grid(True, linestyle=":", alpha=0.6)
            ax_t.legend(loc="upper left", fontsize=8)
            fig_t.tight_layout()
            buf_t = io.BytesIO()
            fig_t.savefig(buf_t, format="png", dpi=110)
            b64_t = base64.b64encode(buf_t.getvalue()).decode("ascii")
            charts.append(("Lead Temperature vs Time", f"data:image/png;base64,{b64_t}"))

        return charts

    def export_html_report(
        self,
        records: List[StepSummaryRecord],
        stop_reason: str = "",
        target_path: Optional[Path] = None,
        duration_formatted: str = "",
        time_history_min: Optional[List[float]] = None,
        temp_history_c: Optional[List[float]] = None,
        pre_fault_info: Optional[Dict[str, Any]] = None,
    ) -> Path:
        out_path = target_path or self.summary_csv_path.with_suffix(".html")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        uut = self.settings.get("uut", {})
        res_raw = str(uut.get("series_resistor", "")).strip()
        res_label = "None (Direct)" if not res_raw or res_raw.lower() in ("none", "none (direct)", "0", "n/a") else f"{res_raw} Ohm"

        stable_recs = [r for r in records if r.record_type == "STABLE"]
        rth_stats = self.compute_rth_stats(records)
        avg_rth = rth_stats["avg_rth_text"]
        max_rth = rth_stats["max_rth_text"]
        max_rth_label = rth_stats["max_rth_label"]
        max_lead = f"{max((r.max_lead_c for r in records), default=0.0):.1f} °C" if records else "-"
        max_pwr = f"{max((r.power_w for r in records), default=0.0):.3f} W" if records else "-"

        rows_html = []
        for rec in records:
            d = rec.to_dict()
            rth_str = "-" if d["rth_c_per_w"] == "" else f"{float(d['rth_c_per_w']):.2f}"
            row_cls = " class='verify'" if "VERIFY" in str(d["record_type"]).upper() else ""
            rows_html.append(
                f"<tr{row_cls}><td>{d['step']}</td><td>{d['target_power_w']:.2f}</td><td>{d['voltage_v']:.3f}</td>"
                f"<td>{d['current_a']:.4f}</td><td>{d['power_w']:.3f}</td><td>{d['max_lead_c']:.1f}</td>"
                f"<td>{d['ambient_c']:.1f}</td><td>{d['delta_t_c']:.1f}</td><td>{rth_str}</td>"
                f"<td>{d['record_type']}</td></tr>"
            )

        charts_b64 = self._render_html_charts_b64(
            records=records,
            time_history_min=time_history_min,
            temp_history_c=temp_history_c,
            warning_temp_c=float(uut.get("warning_temp_c", 100.0)),
            cutoff_temp_c=float(uut.get("cutoff_temp_c", 130.0)),
        )
        charts_html = ""
        if charts_b64:
            imgs = "".join(
                f"<div class='chart-card'><img src='{uri}' alt='{title}'></div>"
                for title, uri in charts_b64
            )
            charts_html = f"<div class='charts'>{imgs}</div>"

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>IECEx Thermal Derating Report</title>
<style>
  body {{ font-family: 'Segoe UI', Arial, sans-serif; margin: 28px; color: #1f2937; background: #fff; }}
  h1 {{ font-size: 22px; margin-bottom: 4px; color: #111827; }}
  .meta {{ font-size: 13px; color: #4b5563; margin-bottom: 18px; line-height: 1.5; }}
  .kpis {{ display: flex; gap: 14px; margin-bottom: 20px; }}
  .kpi {{ flex: 1; border: 1px solid #e5e7eb; border-radius: 8px; padding: 12px 14px; background: #f9fafb; }}
  .kpi.kpi-amber {{ border: 1.5px solid #f59e0b; background: #fffbeb; }}
  .kpi.kpi-amber .kpi-val {{ color: #b45309; }}
  .kpi-title {{ font-size: 12px; color: #6b7280; }}
  .kpi-val {{ font-size: 20px; font-weight: 700; color: #111827; margin-top: 4px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ border: 1px solid #d1d5db; padding: 8px 10px; text-align: left; }}
  th {{ background: #1f3a52; color: #ffffff; font-weight: 600; }}
  tr.verify {{ background: #fef3c7; font-style: italic; }}
  .charts {{ margin: 18px 0 22px 0; display: flex; flex-direction: column; gap: 14px; }}
  .chart-card {{ border: 1px solid #e5e7eb; border-radius: 8px; padding: 10px; background: #ffffff; text-align: center; }}
  .chart-card img {{ max-width: 100%; height: auto; display: block; margin: 0 auto; }}
</style>
</head>
<body>
  <h1>IECEx Thermal Derating Report</h1>
  <div class="meta">
    <b>UUT:</b> {uut.get('uut_type', '')} ({uut.get('part_model', '')}) | <b>Sample ID:</b> {uut.get('sample_id', '')} | <b>Operator:</b> {uut.get('operator', '')} | <b>Series Resistor:</b> {res_label}<br>
    <b>PSU:</b> {self.equipment_info.get('psu', '')} | <b>Meter:</b> {self.equipment_info.get('meter', '')} | <b>Logger:</b> {self.equipment_info.get('logger', '')}<br>
    <b>Mode:</b> {'SIMULATION' if self.settings.get('simulation_mode', True) else 'LIVE'} | <b>Generated:</b> {datetime.now().strftime(DATETIME_FMT)} | <b>Test Duration:</b> {duration_formatted or '-'} | <b>Status:</b> {stop_reason or 'Completed'}
    {f'<br><b>Pre-Fault (Last Valid):</b> {self.format_pre_fault_text(pre_fault_info)}' if pre_fault_info else ''}
  </div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-title">Stable Steps</div><div class="kpi-val">{len(stable_recs)}</div></div>
    <div class="kpi"><div class="kpi-title">Avg Rth (Stable)</div><div class="kpi-val">{avg_rth}</div></div>
    <div class="kpi kpi-amber"><div class="kpi-title">{max_rth_label}</div><div class="kpi-val">{max_rth}</div></div>
    <div class="kpi"><div class="kpi-title">Peak Lead Temp</div><div class="kpi-val">{max_lead}</div></div>
    <div class="kpi"><div class="kpi-title">Max Measured Power</div><div class="kpi-val">{max_pwr}</div></div>
    <div class="kpi"><div class="kpi-title">Test Duration</div><div class="kpi-val">{duration_formatted or '-'}</div></div>
  </div>
  {charts_html}
  <table>
    <thead>
      <tr>
        <th>Step</th><th>Target P (W)</th><th>V (V)</th><th>I (A)</th><th>P (W)</th>
        <th>Max Lead (°C)</th><th>Amb (°C)</th><th>ΔT (°C)</th><th>Rth (°C/W)</th><th>Record Type</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
</body>
</html>
"""
        out_path.write_text(html, encoding="utf-8")
        return out_path

    @staticmethod
    def load_summary_csv_with_metadata(csv_path: Path) -> Tuple[List[StepSummaryRecord], Dict[str, str]]:
        """Parse a Summary CSV (# metadata header + step rows). Raises ValueError on raw 1 Hz or invalid CSV."""
        metadata: Dict[str, str] = {}
        data_lines: List[str] = []
        with open(csv_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("#"):
                    content = stripped.lstrip("#").strip()
                    if "," in content:
                        k, v = content.split(",", 1)
                        metadata[k.strip()] = v.strip()
                else:
                    data_lines.append(line)

        if not data_lines:
            raise ValueError("Selected CSV file contains no data rows. Please select a Summary CSV (*summary*.csv).")

        reader = csv.DictReader(data_lines)
        fieldnames = set(reader.fieldnames or [])
        required_cols = {
            "Step",
            "Target P (W)",
            "V (V)",
            "I (A)",
            "P (W)",
            "Max Lead (C)",
            "Amb (C)",
            "Delta T (C)",
            "Rth (C/W)",
        }
        if not required_cols.issubset(fieldnames):
            if "Lead Raw (C)" in fieldnames or "Elapsed (s)" in fieldnames:
                raise ValueError(
                    "This appears to be a Raw 1 Hz CSV log.\n\n"
                    "'Open Past CSV' expects a Summary CSV (*summary*.csv) from the reports/ folder."
                )
            missing = sorted(required_cols - fieldnames)
            raise ValueError(
                f"Invalid Summary CSV format (missing columns: {', '.join(missing)}).\n"
                "Please select a valid Summary CSV (*summary*.csv)."
            )

        records: List[StepSummaryRecord] = []
        for row in reader:
            rth_raw = str(row.get("Rth (C/W)", "")).strip()
            rth_val = None if not rth_raw else float(rth_raw)
            records.append(
                StepSummaryRecord(
                    step=int(row["Step"]),
                    target_power_w=float(row["Target P (W)"]),
                    voltage_v=float(row["V (V)"]),
                    current_a=float(row["I (A)"]),
                    power_w=float(row["P (W)"]),
                    max_lead_c=float(row["Max Lead (C)"]),
                    ambient_c=float(row["Amb (C)"]),
                    delta_t_c=float(row["Delta T (C)"]),
                    rth_c_per_w=rth_val,
                    record_type=str(row.get("Record Type", "STABLE")),
                    timestamp=str(row.get("Timestamp", "")),
                )
            )
        return records, metadata

    @staticmethod
    def load_summary_csv(csv_path: Path) -> List[StepSummaryRecord]:
        records, _ = ReportExporter.load_summary_csv_with_metadata(csv_path)
        return records
