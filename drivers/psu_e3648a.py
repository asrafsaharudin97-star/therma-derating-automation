from __future__ import annotations

import time
from typing import Any, Dict, Optional


class AgilentE3648ADriver:
    """SCPI driver for Agilent E3648A Dual Output DC Power Supply over GPIB."""

    RANGE_SPECS = {
        "LOW_8V": {"scpi": "P8V", "max_v": 8.0, "max_i": 5.0, "label": "Low 8V / 5A"},
        "HIGH_20V": {"scpi": "P20V", "max_v": 20.0, "max_i": 2.5, "label": "High 20V / 2.5A"},
    }

    def __init__(
        self,
        visa_address: str = "GPIB0::5",
        channel: int = 1,
        voltage_range: str = "HIGH_20V",
        timeout_ms: int = 3000,
        visa_resource_manager: Optional[Any] = None,
    ) -> None:
        self.visa_address = visa_address.strip()
        self.channel = 2 if int(channel) == 2 else 1
        self.voltage_range = voltage_range if voltage_range in self.RANGE_SPECS else "HIGH_20V"
        self.timeout_ms = int(timeout_ms)
        self._rm = visa_resource_manager
        self._owns_rm = False
        self._inst = None
        self.connected = False
        self.identity = "Agilent E3648A"
        self.raw_idn = ""
        self._set_voltage = 0.0
        self._output_on = False

    def connect(self) -> Dict[str, Any]:
        import pyvisa

        if self._rm is None:
            self._rm = pyvisa.ResourceManager()
            self._owns_rm = True

        inst = self._rm.open_resource(self.visa_address)
        inst.timeout = self.timeout_ms
        inst.write_termination = "\n"
        inst.read_termination = "\n"
        self._inst = inst

        idn = self._inst.query("*IDN?").strip()
        self.raw_idn = idn
        self.identity = self._parse_identity(idn)
        if "E3648A" not in idn.upper():
            self.disconnect()
            raise RuntimeError(f"Mismatch: detected '{idn}' at {self.visa_address}, expected Agilent E3648A.")

        self.connected = True
        self.configure_channel_and_range(self.channel, self.voltage_range)
        self.safe_reset()
        return {"connected": True, "identity": self.identity, "raw_idn": idn, "address": self.visa_address}

    @staticmethod
    def _parse_identity(idn: str) -> str:
        parts = [p.strip() for p in idn.split(",")]
        if len(parts) >= 2:
            mfg = "Agilent" if any(k in idn.upper() for k in ("AGILENT", "KEYSIGHT", "HEWLETT")) else parts[0].title()
            return f"{mfg} {parts[1]}"
        return idn or "Agilent E3648A"

    def disconnect(self) -> None:
        try:
            if self._inst is not None and self.connected:
                try:
                    self.output_off()
                except Exception:
                    pass
        finally:
            self.connected = False
            if self._inst is not None:
                try:
                    self._inst.close()
                except Exception:
                    pass
                self._inst = None
            if self._owns_rm and self._rm is not None:
                try:
                    self._rm.close()
                except Exception:
                    pass
                self._rm = None

    def configure_channel_and_range(self, channel: int, voltage_range: str) -> None:
        self._require_connected()
        self.channel = 2 if int(channel) == 2 else 1
        self.voltage_range = voltage_range if voltage_range in self.RANGE_SPECS else "HIGH_20V"
        spec = self.RANGE_SPECS[self.voltage_range]

        self._inst.write(f"INST:NSEL {self.channel}")
        time.sleep(0.05)
        self._inst.write("OUTP OFF")
        self._output_on = False
        time.sleep(0.05)
        self._inst.write(f"VOLT:RANG {spec['scpi']}")
        time.sleep(0.1)
        self._inst.write(f"CURR {spec['max_i']:.4f}")
        self._inst.write("VOLT 0.000")
        self._set_voltage = 0.0

    def safe_reset(self) -> None:
        self._require_connected()
        spec = self.RANGE_SPECS[self.voltage_range]
        self._inst.write(f"INST:NSEL {self.channel}")
        self._inst.write("OUTP OFF")
        self._output_on = False
        self._inst.write("VOLT 0.000")
        self._inst.write(f"CURR {spec['max_i']:.4f}")
        self._set_voltage = 0.0

    def set_voltage(self, volts: float) -> float:
        self._require_connected()
        spec = self.RANGE_SPECS[self.voltage_range]
        clamped = max(0.0, min(float(volts), spec["max_v"]))
        self._inst.write(f"INST:NSEL {self.channel}")
        self._inst.write(f"VOLT {clamped:.4f}")
        self._set_voltage = clamped
        return clamped

    def get_set_voltage(self) -> float:
        return self._set_voltage

    def get_hardware_limits(self) -> Dict[str, float]:
        spec = self.RANGE_SPECS[self.voltage_range]
        return {"max_v": spec["max_v"], "max_i": spec["max_i"]}

    def output_on(self) -> bool:
        self._require_connected()
        self._inst.write(f"INST:NSEL {self.channel}")
        self._inst.write("OUTP ON")
        time.sleep(0.05)
        state = self.is_output_on()
        self._output_on = state
        return state

    def output_off(self) -> bool:
        if self._inst is None:
            self._output_on = False
            return True
        self._inst.write(f"INST:NSEL {self.channel}")
        self._inst.write("OUTP OFF")
        self._inst.write("VOLT 0.000")
        self._set_voltage = 0.0
        time.sleep(0.05)
        state = self.is_output_on()
        self._output_on = state
        return not state

    def is_output_on(self) -> bool:
        if self._inst is None:
            return False
        resp = self._inst.query("OUTP?").strip().upper()
        return resp in ("1", "ON")

    def _require_connected(self) -> None:
        if not self.connected or self._inst is None:
            raise ConnectionError(f"Agilent E3648A is not connected ({self.visa_address}).")
