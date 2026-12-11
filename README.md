# IECEx Thermal Derating Automation (Phases 1–4)

Desktop automation suite for IEC 60079-11:2023 Clause 5.4.2 thermal derating tests using thermocouples and a datalogger (without thermal camera).

## Phases Included
- **Phase 1 (`drivers/`)**: GPIB drivers for `Agilent E3648A` and `Agilent E3633A`, auto-detecting multi-model GPIB driver for `Yokogawa WT210 / WT310 / WT310E / WT500` (auto-range + `OL` guard), LAN driver for `Yokogawa GP10` (ASCII port `34434` and Modbus TCP port `502`), and `mock_hardware.py` simulation drivers.
- **Phase 2 (`core/`)**: Pure constant-power voltage-only controller (`power_controller.py`), sliding median + moving average noise filter & thermal Ohm's law calculator (`calculator.py`), stability detector (`stability_detector.py`), 2-tier safety monitor (`>= 100 C` warning, `>= 130 C` mandatory `OUTPUT OFF` in `safety_monitor.py`), and `0.5x` start test engine (`test_engine.py`).
- **Phase 3 (`reporting/`, `ui/`)**: Per-step auto-save summary CSV (9 data columns + verification row + metadata), 1 Hz raw CSV backup, styled `.xlsx` and standalone `.html` reports, plus CustomTkinter GUI (`Graph` with Matplotlib step annotations, `Data / CSV` table & exports, `Report Preview` dashboard, `Settings & Test Configuration` modal, `Simulation Mode` toggle, save path display, and `Open Raw Folder` shortcut).
- **Phase 4 (`main.py`, `build/build_exe.bat`, `tests/`)**: Entry point, PyInstaller `.exe` build script with VISA check, and automated verification tests.

## Quick Start
```bash
pip install -r requirements.txt
python tests/test_phase1_connections.py --sim
python tests/test_all_phases.py
python main.py
```
