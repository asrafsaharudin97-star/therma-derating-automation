from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class PowerReading:
    voltage_v: float
    current_a: float
    power_w: float
    overload: bool = False
    raw: str = ""


class YokogawaWTDriver:
    """Auto-detecting SCPI driver for Yokogawa WT210, WT310, WT310E, and WT500 over GPIB."""

    SUPPORTED_MODELS = ("WT210", "WT310", "WT310E", "WT500")

    def __init__(
        self,
        visa_address: str = "GPIB0::1",
        auto_range: bool = True,
        timeout_ms: int = 3000,
        visa_resource_manager: Optional[Any] = None,
    ) -> None:
        self.visa_address = visa_address.strip()
        self.auto_range = bool(auto_range)
        self.timeout_ms = int(timeout_ms)
        self._rm = visa_resource_manager
        self._owns_rm = False
        self._inst = None
        self.connected = False
        self.model = "Yokogawa WT"
        self.identity = "Yokogawa WT"
        self.raw_idn = ""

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
        detected_model = self._detect_model(idn)
        if detected_model is None:
            self.disconnect()
            raise RuntimeError(
                f"Mismatch: detected '{idn}' at {self.visa_address}. Expected one of {self.SUPPORTED_MODELS}."
            )

        self.model = detected_model
        self.identity = f"Yokogawa {detected_model}"
        self.connected = True

        self._configure_instrument()
        return {"connected": True, "model": self.model, "identity": self.identity, "raw_idn": idn, "address": self.visa_address}

    @classmethod
    def _detect_model(cls, idn: str) -> Optional[str]:
        upper = idn.upper()
        for m in sorted(cls.SUPPORTED_MODELS, key=len, reverse=True):
            if m in upper:
                return m
        return None

    def _configure_instrument(self) -> None:
        self._require_connected()
        try:
            self._inst.write(":HEAD OFF")
        except Exception:
            pass
        if self.auto_range:
            self.enable_auto_range()

    def enable_auto_range(self) -> None:
        self._require_connected()
        if self.model in ("WT210", "WT310", "WT310E"):
            self._inst.write(":VOLT:AUTO ON")
            self._inst.write(":CURR:AUTO ON")
        elif self.model == "WT500":
            self._inst.write(":SENS:VOLT:AUTO ON")
            self._inst.write(":SENS:CURR:AUTO ON")

    def disconnect(self) -> None:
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

    def read_power(self) -> PowerReading:
        self._require_connected()
        if self.model in ("WT210", "WT310", "WT310E"):
            raw = self._inst.query(":NUM:NORM:VAL?").strip()
            return self._parse_values(raw)
        elif self.model == "WT500":
            raw = self._inst.query(":NUM:VAL?").strip()
            return self._parse_values(raw)
        raise RuntimeError(f"Unsupported Yokogawa model: {self.model}")

    @staticmethod
    def _parse_values(raw: str) -> PowerReading:
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
        if len(tokens) < 3:
            raise ValueError(f"Unexpected Yokogawa WT response: '{raw}'")

        overload = False
        parsed = []
        for tok in tokens[:3]:
            up = tok.upper()
            if any(flag in up for flag in ("OL", "OVF", "NAN", "INF", "ERR")):
                overload = True
                parsed.append(float("nan"))
            else:
                try:
                    parsed.append(float(tok))
                except ValueError:
                    overload = True
                    parsed.append(float("nan"))

        return PowerReading(
            voltage_v=parsed[0],
            current_a=parsed[1],
            power_w=parsed[2],
            overload=overload,
            raw=raw,
        )

    def _require_connected(self) -> None:
        if not self.connected or self._inst is None:
            raise ConnectionError(f"Yokogawa WT meter is not connected ({self.visa_address}).")
