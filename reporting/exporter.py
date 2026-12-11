from __future__ import annotations

import csv
from datetime import datetime
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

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
        stamp = run_tag or datetime.now().strftime("%Y%m%d_%H%M%S")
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

    def write_summary_csv(
        self,
        records: List[StepSummaryRecord],
        stop_reason: str = "",
        target_path: Optional[Path] = None,
        duration_formatted: str = "",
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
            f.write(f"# Generated,{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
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
            if duration_formatted:
                f.write(f"# Test Duration,{duration_formatted}\n")
            if stop_reason:
                f.write(f"# Stop Reason,{stop_reason}\n")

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

        meta_rows = [
            ("IECEx Thermal Derating Report", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            ("UUT Type / Part / Sample", f"{uut.get('uut_type', '')} | {uut.get('part_model', '')} | {uut.get('sample_id', '')}"),
            ("Operator / Series Resistor", f"{uut.get('operator', '')} | {res_label}"),
            ("Equipment", f"{self.equipment_info.get('psu', '')} | {self.equipment_info.get('meter', '')} | {self.equipment_info.get('logger', '')}"),
            ("Test Duration", duration_formatted or "-"),
        ]
        for r_idx, (k, v) in enumerate(meta_rows, start=1):
            ws.cell(row=r_idx, column=1, value=k).font = Font(bold=True, color="1F3A52")
            ws.cell(row=r_idx, column=2, value=v)

        header_row = 7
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

    def export_html_report(
        self,
        records: List[StepSummaryRecord],
        stop_reason: str = "",
        target_path: Optional[Path] = None,
        duration_formatted: str = "",
    ) -> Path:
        out_path = target_path or self.summary_csv_path.with_suffix(".html")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        uut = self.settings.get("uut", {})
        res_raw = str(uut.get("series_resistor", "")).strip()
        res_label = "None (Direct)" if not res_raw or res_raw.lower() in ("none", "none (direct)", "0", "n/a") else f"{res_raw} Ohm"

        stable_recs = [r for r in records if r.record_type == "STABLE"]
        rth_vals = [r.rth_c_per_w for r in stable_recs if r.rth_c_per_w is not None]
        avg_rth = f"{(sum(rth_vals) / len(rth_vals)):.2f} °C/W" if rth_vals else "-"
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
  .kpi-title {{ font-size: 12px; color: #6b7280; }}
  .kpi-val {{ font-size: 20px; font-weight: 700; color: #111827; margin-top: 4px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ border: 1px solid #d1d5db; padding: 8px 10px; text-align: left; }}
  th {{ background: #1f3a52; color: #ffffff; font-weight: 600; }}
  tr.verify {{ background: #fef3c7; font-style: italic; }}
</style>
</head>
<body>
  <h1>IECEx Thermal Derating Report</h1>
  <div class="meta">
    <b>UUT:</b> {uut.get('uut_type', '')} ({uut.get('part_model', '')}) | <b>Sample ID:</b> {uut.get('sample_id', '')} | <b>Operator:</b> {uut.get('operator', '')} | <b>Series Resistor:</b> {res_label}<br>
    <b>PSU:</b> {self.equipment_info.get('psu', '')} | <b>Meter:</b> {self.equipment_info.get('meter', '')} | <b>Logger:</b> {self.equipment_info.get('logger', '')}<br>
    <b>Mode:</b> {'SIMULATION' if self.settings.get('simulation_mode', True) else 'LIVE'} | <b>Test Duration:</b> {duration_formatted or '-'} | <b>Status:</b> {stop_reason or 'Completed'}
  </div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-title">Stable Steps</div><div class="kpi-val">{len(stable_recs)}</div></div>
    <div class="kpi"><div class="kpi-title">Avg Rth (Stable)</div><div class="kpi-val">{avg_rth}</div></div>
    <div class="kpi"><div class="kpi-title">Peak Lead Temp</div><div class="kpi-val">{max_lead}</div></div>
    <div class="kpi"><div class="kpi-title">Max Measured Power</div><div class="kpi-val">{max_pwr}</div></div>
    <div class="kpi"><div class="kpi-title">Test Duration</div><div class="kpi-val">{duration_formatted or '-'}</div></div>
  </div>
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
