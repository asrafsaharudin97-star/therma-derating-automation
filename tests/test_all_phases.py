from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from reporting import ReportExporter
from ui.main_window import build_app, load_settings


def main() -> int:
    settings = load_settings()
    settings["simulation_mode"] = True
    settings["sim_time_scale"] = 10.0
    settings["psu"]["poll_interval_s"] = 0.5
    settings["uut"]["rated_power_w"] = 2.0
    settings["uut"]["start_multiplier"] = 0.5
    settings["uut"]["step_size_w"] = 0.5
    settings["uut"]["warning_temp_c"] = 100.0
    settings["uut"]["cutoff_temp_c"] = 130.0
    settings["stability"]["min_hold_s"] = 60.0
    settings["stability"]["window_s"] = 120.0
    settings["stability"]["max_delta_t_c"] = 0.8
    settings["stability"]["max_step_timeout_s"] = 600.0

    app = build_app(settings=settings)
    labels = app.connect_equipment()
    assert "Agilent E3648A" in labels["psu"]
    assert "Yokogawa WT310E" in labels["meter"]
    assert "Yokogawa GP10" in labels["logger"]

    result = app.start_test(run_in_background=False, max_steps=5)
    assert result is not None
    assert result["output_on"] is False, "PSU output must be OFF after test finishes"
    assert result["warning_100c_triggered"] is True, "Expected >=100C warning to trigger"
    assert len(app.step_records) >= 3, f"Expected >=3 records, got {len(app.step_records)}"
    assert app.step_records[0].target_power_w == 1.0, "First step must start at 0.5x rated power (1.0W)"
    assert abs(app.step_records[0].power_w - 1.0) <= 0.05, f"Step 1 power did not converge: {app.step_records[0].power_w}"
    assert any(r.record_type == "CUTOFF_130C_VERIFY" for r in app.step_records), "Expected 130C verification row"

    dur_fmt = result["duration_formatted"]
    assert len(dur_fmt.split(":")) == 3, f"Expected HH:MM:SS duration, got {dur_fmt}"
    xlsx_path = app.exporter.export_excel(app.step_records, duration_formatted=dur_fmt)
    html_path = app.exporter.export_html_report(
        app.step_records,
        stop_reason=result["stop_reason"],
        duration_formatted=dur_fmt,
    )

    assert xlsx_path.exists()
    assert html_path.exists()
    assert app.exporter.raw_csv_path.exists()
    assert app.exporter.summary_csv_path.exists()
    html_text = html_path.read_text(encoding="utf-8")
    assert "Test Duration" in html_text
    assert "Max Rth (Stable)" in html_text
    assert "data:image/png;base64," in html_text, "Expected embedded base64 PNG chart in HTML report"

    rth_stats = ReportExporter.compute_rth_stats(app.step_records)
    assert rth_stats["max_rth"] is not None and rth_stats["max_rth_step"] is not None
    assert rth_stats["avg_rth"] is not None

    from openpyxl import load_workbook

    wb = load_workbook(xlsx_path)
    ws = wb["Summary"]
    meta_keys = [ws.cell(row=r, column=1).value for r in range(1, 8)]
    assert "Test Duration" in meta_keys, "Expected Test Duration in Excel metadata header"
    assert "Max Rth (°C/W)" in meta_keys, "Expected Max Rth (°C/W) in Excel metadata header"

    reloaded, meta = ReportExporter.load_summary_csv_with_metadata(app.exporter.summary_csv_path)
    assert len(reloaded) == len(app.step_records)
    assert "UUT Type" in meta and "PSU" in meta and "Stop Reason" in meta and "Test Duration" in meta
    assert "Max Rth (C/W)" in meta, "Expected Max Rth (C/W) in Summary CSV metadata"

    # Verify raw 1 Hz CSV raises clear ValueError
    raw_rejected = False
    try:
        ReportExporter.load_summary_csv_with_metadata(app.exporter.raw_csv_path)
    except ValueError as exc:
        raw_rejected = "Summary CSV" in str(exc)
    assert raw_rejected, "Expected ValueError when loading raw 1 Hz CSV with load_summary_csv_with_metadata()"

    # Verify TestEngine pause -> resume -> stop sequence
    import time

    app_pause = build_app(settings=settings)
    app_pause.connect_equipment()
    app_pause.start_test(run_in_background=True, max_steps=5, sim_sleep_s=0.02)
    time.sleep(0.1)
    assert app_pause.engine is not None
    app_pause.engine.pause()
    assert app_pause.engine.is_paused() is True
    time.sleep(0.1)
    app_pause.engine.resume()
    assert app_pause.engine.is_paused() is False
    time.sleep(0.08)
    app_pause.stop_test()
    assert app_pause._worker_thread is not None
    app_pause._worker_thread.join(timeout=5.0)
    assert app_pause.psu.is_output_on() is False, "PSU output must be OFF after pause -> resume -> stop"
    assert any(r.record_type == "STOPPED_VERIFY" for r in app_pause.step_records), "Expected STOPPED_VERIFY row"

    # Verify TC open-circuit fault & sudden-drop detachment + Proceed grace period
    from core.safety_monitor import SafetyMonitor

    sm = SafetyMonitor(tc_drop_min_lead_c=45.0, tc_drop_threshold_c=6.0, tc_drop_window_s=5.0, tc_drop_debounce_count=2, tc_grace_period_s=20.0)
    v_open = sm.evaluate(raw_lead_c="OPEN", filtered_lead_c=float("nan"), ambient_c=24.5, power_w=1.0, output_on=True, elapsed_s=1.0, step_elapsed_s=1.0)
    assert v_open.tc_open_fault is True, "Expected TC_OPEN_FAULT on 'OPEN'"

    sm.reset()
    sm.evaluate(raw_lead_c=60.0, filtered_lead_c=60.0, ambient_c=24.5, power_w=1.0, output_on=True, elapsed_s=10.0, step_elapsed_s=10.0)
    v1 = sm.evaluate(raw_lead_c=52.0, filtered_lead_c=52.0, ambient_c=24.5, power_w=1.0, output_on=True, elapsed_s=11.0, step_elapsed_s=11.0)
    assert v1.tc_detached_suspected is False, "1st drop sample should be debounced"
    v2 = sm.evaluate(raw_lead_c=51.0, filtered_lead_c=51.0, ambient_c=24.5, power_w=1.0, output_on=True, elapsed_s=12.0, step_elapsed_s=12.0)
    assert v2.tc_detached_suspected is True, "2nd sudden drop sample should trigger TC_DETACHED_SUSPECTED"

    # Operator clicks Proceed -> grace period prevents immediate re-trigger
    sm.acknowledge_tc_warning(current_elapsed_s=12.0)
    v_grace = sm.evaluate(raw_lead_c=42.0, filtered_lead_c=42.0, ambient_c=24.5, power_w=1.0, output_on=True, elapsed_s=15.0, step_elapsed_s=15.0)
    assert v_grace.tc_detached_suspected is False, "Grace period must suppress TC warning immediately after Proceed"

    # Verify mid-test communication failure triggers COMM_FAULT_VERIFY and PSU OUTPUT OFF
    from core.test_engine import TestEngine
    from drivers import MockGP10LoggerDriver, MockPowerMeterDriver, MockPSUDriver

    class _FailingLogger(MockGP10LoggerDriver):
        def read_temperatures(self, power_w: float = 0.0, dt_override_s=None):
            raise ConnectionError("Simulated GP10 LAN disconnect")

    psu_comm = MockPSUDriver()
    psu_comm.connect()
    wt_comm = MockPowerMeterDriver(psu=psu_comm)
    wt_comm.connect()
    log_comm = _FailingLogger()
    log_comm.connect()
    eng_comm = TestEngine(psu=psu_comm, power_meter=wt_comm, logger=log_comm, settings=settings)
    comm_res = eng_comm.run(max_steps=2, sim_sleep_s=0.0)
    assert comm_res["output_on"] is False, "PSU output must be OFF after COMM_FAULT"
    assert "COMM_FAULT" in comm_res["stop_reason"], f"Expected COMM_FAULT in stop_reason, got {comm_res['stop_reason']}"
    assert any(r.record_type == "COMM_FAULT_VERIFY" for r in comm_res["records"]), "Expected COMM_FAULT_VERIFY row"

    # Verify failed connection on start does NOT leave _test_running=True or create orphan CSV files
    app_fail = build_app(settings=settings)
    raw_before = set(app_fail.raw_dir.glob("*.csv"))
    def _fail_connect():
        raise ConnectionError("Simulated VI_ERROR_INTF_NUM_NCONFIG")
    app_fail.connect_equipment = _fail_connect  # type: ignore[method-assign]
    conn_failed = False
    try:
        app_fail.start_test(run_in_background=False, max_steps=1)
    except ConnectionError:
        conn_failed = True
    assert conn_failed, "Expected ConnectionError when hardware connection fails on start"
    assert app_fail._test_running is False, "_test_running must remain False after failed start connection"
    assert set(app_fail.raw_dir.glob("*.csv")) == raw_before, "No orphan Raw CSV should be created on failed connection"

    print("ALL PHASE TESTS PASSED")
    print("Stop Reason :", result["stop_reason"])
    for r in app.step_records:
        rth_s = f"{r.rth_c_per_w:.2f}" if r.rth_c_per_w is not None else "-"
        print(
            f"  Step {r.step} [{r.record_type}]: Target={r.target_power_w:.2f}W, "
            f"V={r.voltage_v:.3f}V, I={r.current_a:.4f}A, P={r.power_w:.3f}W, "
            f"MaxLead={r.max_lead_c:.1f}C, Amb={r.ambient_c:.1f}C, dT={r.delta_t_c:.1f}C, Rth={rth_s}"
        )
    print("Summary CSV :", app.exporter.summary_csv_path)
    print("Excel Report:", xlsx_path)
    print("HTML Report :", html_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
