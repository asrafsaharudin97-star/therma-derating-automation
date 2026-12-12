from __future__ import annotations

import argparse
import sys
from pathlib import Path

if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("IECEx.ThermalDerating.v1")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ui.main_window import build_app, load_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="IECEx Thermal Derating Automation")
    parser.add_argument("--no-gui", action="store_true", help="Run a headless simulation cycle without opening GUI")
    parser.add_argument("--max-steps", type=int, default=None, help="Optional step cap for quick verification")
    parser.add_argument("--sim", action="store_true", help="Start with Simulation Mode enabled and Simulation controls visible")
    parser.add_argument("--dev", action="store_true", help="Reveal developer Simulation Mode controls in the GUI")
    args = parser.parse_args()

    settings = load_settings()
    if args.no_gui:
        settings["simulation_mode"] = True
        app = build_app(settings=settings)
        app.connect_equipment()
        res = app.start_test(run_in_background=False, max_steps=args.max_steps)
        print("Test finished:", res.get("stop_reason") if res else "No result")
        print("Recorded rows:", len(app.step_rows))
        if app.exporter:
            print("Raw CSV    :", app.exporter.raw_csv_path)
            print("Summary CSV:", app.exporter.summary_csv_path)
        return 0

    dev_mode = bool(args.dev or args.sim)
    settings["simulation_mode"] = bool(args.sim)
    app = build_app(settings=settings)
    app.launch_gui(dev_mode=dev_mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
