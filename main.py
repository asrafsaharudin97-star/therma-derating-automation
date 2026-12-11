from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ui.main_window import build_app, load_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="IECEx Thermal Derating Automation")
    parser.add_argument("--no-gui", action="store_true", help="Run a headless simulation cycle without opening GUI")
    parser.add_argument("--max-steps", type=int, default=None, help="Optional step cap for quick verification")
    args = parser.parse_args()

    settings = load_settings()
    app = build_app(settings=settings)

    if args.no_gui:
        app.connect_equipment()
        res = app.start_test(run_in_background=False, max_steps=args.max_steps)
        print("Test finished:", res.get("stop_reason") if res else "No result")
        print("Recorded rows:", len(app.step_rows))
        if app.exporter:
            print("Raw CSV    :", app.exporter.raw_csv_path)
            print("Summary CSV:", app.exporter.summary_csv_path)
        return 0

    app.launch_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
