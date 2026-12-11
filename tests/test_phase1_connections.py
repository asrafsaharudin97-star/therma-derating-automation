from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from drivers import (
    AgilentE3633ADriver,
    AgilentE3648ADriver,
    MockGP10LoggerDriver,
    MockPowerMeterDriver,
    MockPSUDriver,
    YokogawaGP10Driver,
    YokogawaWTDriver,
)


def scan_visa_resources() -> list[str]:
    try:
        import pyvisa

        rm = pyvisa.ResourceManager()
        try:
            resources = list(rm.list_resources())
        finally:
            rm.close()
        return resources
    except Exception as exc:
        print(f"[WARN] PyVISA scan failed: {exc}")
        return []


def run_mock_test() -> int:
    print("=== Phase 1 Connection & Readback Test (SIMULATION MODE) ===")
    for model in ("Agilent E3648A", "Agilent E3633A"):
        psu = MockPSUDriver(model=model, visa_address="GPIB0::5", channel=1, voltage_range="HIGH_20V")
        wt = MockPowerMeterDriver(psu=psu, model="WT310E", visa_address="GPIB0::1", series_resistor_ohm=10.0)
        gp10 = MockGP10LoggerDriver(ip_address="192.168.1.50", protocol="ASCII", port=34434)

        psu_info = psu.connect()
        wt_info = wt.connect()
        gp10_info = gp10.connect()

        print(f"[OK] PSU   : {psu_info['identity']} @ {psu_info['address']}")
        print(f"[OK] Meter : {wt_info['identity']} @ {wt_info['address']}")
        print(f"[OK] Logger: {gp10_info['identity']} @ {gp10_info['address']}")

        psu.set_voltage(5.0)
        psu.output_on()
        temps = gp10.read_temperatures(power_w=1.0, dt_override_s=1.0)
        reading = wt.read_power(current_temp_c=temps["lead_c"])
        print(
            f"[OK] Sample: V={reading.voltage_v:.3f} V, I={reading.current_a:.4f} A, "
            f"P={reading.power_w:.4f} W, T_lead={temps['lead_c']:.1f} C, T_amb={temps['ambient_c']:.1f} C"
        )
        psu.output_off()
        psu.disconnect()
        wt.disconnect()
        gp10.disconnect()
    print("=== Phase 1 Simulation Test Passed ===")
    return 0


def run_live_test(args: argparse.Namespace) -> int:
    print("=== Phase 1 Connection & Readback Test (LIVE HARDWARE) ===")
    resources = scan_visa_resources()
    print(f"Detected VISA resources: {resources if resources else 'None'}")

    if args.psu_model.upper() == "E3633A":
        psu = AgilentE3633ADriver(visa_address=args.psu_addr, voltage_range=args.psu_range)
    else:
        psu = AgilentE3648ADriver(visa_address=args.psu_addr, channel=args.psu_channel, voltage_range=args.psu_range)

    wt = YokogawaWTDriver(visa_address=args.wt_addr, auto_range=True)
    gp10 = YokogawaGP10Driver(
        ip_address=args.gp10_ip,
        protocol=args.gp10_proto,
        port=args.gp10_port,
        lead_channel=args.lead_ch,
        ambient_channel=args.amb_ch,
    )

    try:
        psu_info = psu.connect()
        print(f"[OK] PSU   : {psu_info['identity']} @ {psu_info['address']}")
        wt_info = wt.connect()
        print(f"[OK] Meter : {wt_info['identity']} @ {wt_info['address']}")
        gp10_info = gp10.connect()
        print(f"[OK] Logger: {gp10_info['identity']} @ {gp10_info['address']} ({gp10_info['protocol']})")

        pwr = wt.read_power()
        temps = gp10.read_temperatures()
        print(
            f"[OK] Sample: V={pwr.voltage_v:.4f} V, I={pwr.current_a:.5f} A, P={pwr.power_w:.4f} W "
            f"(OL={pwr.overload}), T_lead={temps['lead_c']:.2f} C, T_amb={temps['ambient_c']:.2f} C"
        )
        return 0
    except Exception as exc:
        print(f"[ERROR] Connection test failed: {exc}")
        return 1
    finally:
        psu.disconnect()
        wt.disconnect()
        gp10.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 1 Hardware Connection Test")
    parser.add_argument("--sim", action="store_true", help="Run using simulated drivers")
    parser.add_argument("--psu-model", default="E3648A", choices=["E3648A", "E3633A"])
    parser.add_argument("--psu-addr", default="GPIB0::5")
    parser.add_argument("--psu-channel", type=int, default=1, choices=[1, 2])
    parser.add_argument("--psu-range", default="HIGH_20V", choices=["LOW_8V", "HIGH_20V"])
    parser.add_argument("--wt-addr", default="GPIB0::1")
    parser.add_argument("--gp10-ip", default="192.168.1.50")
    parser.add_argument("--gp10-proto", default="ASCII", choices=["ASCII", "MODBUS_TCP"])
    parser.add_argument("--gp10-port", type=int, default=34434)
    parser.add_argument("--lead-ch", default="0004")
    parser.add_argument("--amb-ch", default="0005")
    args = parser.parse_args()

    if args.sim:
        return run_mock_test()
    return run_live_test(args)


if __name__ == "__main__":
    raise SystemExit(main())
