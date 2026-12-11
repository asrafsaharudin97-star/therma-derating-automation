# CODEMAP — IECEx Thermal Derating Automation

Desktop automation application (Python + CustomTkinter) for **IEC 60079-11:2023 Clause 5.4.2** thermal derating tests using thermocouples and a datalogger (no thermal camera). Supports live GPIB/LAN instruments, offline Simulation Mode, Excel-free reporting, and standalone `.exe` packaging.

> **Identity Rule:** Never reference `WI-0143` or `WI0143` in UI labels, filenames, or exported reports. App title is `IECEx Thermal Derating`.

---

## 1. Repository Layout

```text
thermal_derating_auto/
├── main.py                             # Entry point (GUI or --no-gui headless mode)
├── requirements.txt                    # pyvisa, customtkinter, openpyxl, matplotlib
├── config/
│   └── settings.json                   # Persistent app, UUT, instrument, filter & output config
├── drivers/                            # Phase 1: Hardware & Simulation Drivers
│   ├── __init__.py                     # Driver exports
│   ├── psu_e3648a.py                   # Agilent E3648A GPIB driver (Output 1/2, 8V/20V)
│   ├── psu_e3633a.py                   # Agilent E3633A GPIB driver (Single output, 8V/20V)
│   ├── power_yokogawa_wt.py            # Auto-detect Yokogawa WT210/310/310E/500 GPIB driver
│   ├── logger_gp10.py                  # Yokogawa GP10 LAN driver (ASCII 34434 / Modbus 502)
│   └── mock_hardware.py                # Offline simulation drivers (PSU, WT, thermal GP10)
├── core/                               # Phase 2: Control, Filtering, Stability & Safety
│   ├── __init__.py                     # Core exports
│   ├── calculator.py                   # SignalFilter (Median + MA), Delta T & Rth math
│   ├── power_controller.py             # Pure Constant Power closed-loop (voltage-only)
│   ├── stability_detector.py           # AUTO_STABILIZE / FIXED_TIME + peak filtered lead temp
│   ├── safety_monitor.py               # 2-tier safety (>=100°C warning, >=130°C cutoff) + TC open/detachment detection with grace period
│   └── test_engine.py                  # Orchestrates 0.5x start -> steps -> pause/resume/cutoff/stop + wall-clock timer + TC Proceed override
├── reporting/                          # Phase 3a: Logging & Exporters
│   ├── __init__.py
│   └── exporter.py                     # 1 Hz raw CSV, per-step summary CSV, XLSX, HTML (with Test Duration), metadata CSV loader
├── ui/                                 # Phase 3b: Minimalist CustomTkinter GUI
│   ├── __init__.py
│   ├── main_window.py                  # Maximized window, live Elapsed timer, 4 cards, 3 tabs (Graph + System Log split, Data, Report Preview + charts), TC warning Proceed/Stop modal, Pause->Stop flow
│   ├── settings_dialog.py              # Settings validation, smart resistor defaults, GPIB/GP10 test
│   └── tooltip.py                      # Lightweight hover ToolTip helper (400 ms delay, smart screen positioning)
├── tests/                              # Phase 4a: Verification Scripts
│   ├── test_phase1_connections.py      # Handshake & sample readback (--sim or live GPIB/LAN)
│   └── test_all_phases.py              # End-to-end simulation test (0.5x -> 100°C -> 130°C -> exports)
└── build/                              # Phase 4b: Packaging
    └── build_exe.bat                   # VISA check + PyInstaller --onefile --windowed build