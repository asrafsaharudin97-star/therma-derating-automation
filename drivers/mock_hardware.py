from __future__ import annotations

import math
import random
import time
from typing import Dict, Optional

from .power_yokogawa_wt import PowerReading


class MockPSUDriver:
    """Simulated PSU supporting Agilent E3648A and Agilent E3633A in Simulation Mode."""

    def __init__(
        self,
        model: str = "Agilent E3648A",
        visa_address: str = "GPIB0::5",
        channel: int = 1,
        voltage_range: str = "HIGH_20V",
    ) -> None:
        self.model = "Agilent E3633A" if "3633" in model.upper() else "Agilent E3648A"
        self.identity = self.model
        self.visa_address = visa_address
        self.channel = 2 if int(channel) == 2 else 1
        self.voltage_range = voltage_range if voltage_range in ("LOW_8V", "HIGH_20V") else "HIGH_20V"
        self.connected = False
        self._output_on = False
        self._set_voltage = 0.0

    def connect(self) -> Dict[str, object]:
        self.connected = True
        self._output_on = False
        self._set_voltage = 0.0
        return {"connected": True, "identity": self.identity, "address": self.visa_address, "simulated": True}

    def disconnect(self) -> None:
        self._output_on = False
        self._set_voltage = 0.0
        self.connected = False

    def safe_reset(self) -> None:
        self._output_on = False
        self._set_voltage = 0.0

    def set_voltage(self, volts: float) -> float:
        max_v = 8.0 if self.voltage_range == "LOW_8V" else 20.0
        self._set_voltage = max(0.0, min(float(volts), max_v))
        return self._set_voltage

    def get_set_voltage(self) -> float:
        return self._set_voltage

    def get_hardware_limits(self) -> Dict[str, float]:
        if self.model == "Agilent E3633A":
            return {"max_v": 8.0, "max_i": 20.0} if self.voltage_range == "LOW_8V" else {"max_v": 20.0, "max_i": 10.0}
        return {"max_v": 8.0, "max_i": 5.0} if self.voltage_range == "LOW_8V" else {"max_v": 20.0, "max_i": 2.5}

    def output_on(self) -> bool:
        self._output_on = True
        return True

    def output_off(self) -> bool:
        self._output_on = False
        self._set_voltage = 0.0
        return True

    def is_output_on(self) -> bool:
        return self._output_on


class MockPowerMeterDriver:
    """Simulated Yokogawa WT power meter (WT210/WT310/WT310E/WT500) coupled to MockPSUDriver."""

    def __init__(
        self,
        psu: MockPSUDriver,
        model: str = "WT310E",
        visa_address: str = "GPIB0::1",
        series_resistor_ohm: Optional[float] = 10.0,
        load_resistance_ohm: float = 22.0,
        auto_range: bool = True,
    ) -> None:
        self._psu = psu
        self.model = model
        self.identity = f"Yokogawa {model}"
        self.visa_address = visa_address
        self.series_resistor_ohm = series_resistor_ohm
        self.load_resistance_ohm = float(load_resistance_ohm)
        self.auto_range = auto_range
        self.connected = False
        self._uut_open_burn: bool = False
        self._uut_short_overload: bool = False

    def connect(self) -> Dict[str, object]:
        self.connected = True
        self._uut_open_burn = False
        self._uut_short_overload = False
        return {"connected": True, "model": self.model, "identity": self.identity, "address": self.visa_address, "simulated": True}

    def inject_uut_open_burn(self) -> None:
        """Simulate a blown/open-circuit UUT (I ~ 0 A, P ~ 0 W regardless of PSU voltage)."""
        self._uut_open_burn = True

    def inject_uut_short_overload(self) -> None:
        """Simulate a shorted UUT triggering Power Meter Overload (OL)."""
        self._uut_short_overload = True

    def disconnect(self) -> None:
        self.connected = False

    def read_power(self, current_temp_c: float = 25.0) -> PowerReading:
        if not self._psu.is_output_on() or self._psu.get_set_voltage() <= 0.0:
            return PowerReading(voltage_v=0.0, current_a=0.0, power_w=0.0, overload=False, raw="0.0,0.0,0.0")

        if self._uut_short_overload:
            return PowerReading(voltage_v=0.0, current_a=0.0, power_w=0.0, overload=True, raw="OL")

        v_psu = self._psu.get_set_voltage()
        if self._uut_open_burn:
            v_open = round(v_psu, 4)
            return PowerReading(voltage_v=v_open, current_a=0.0, power_w=0.0, overload=False, raw=f"{v_open},0.0,0.0")
        r_series = self.series_resistor_ohm if self.series_resistor_ohm is not None else 0.0
        r_eff = self.load_resistance_ohm * (1.0 + 0.0012 * max(0.0, current_temp_c - 25.0))
        r_total = max(0.1, r_series + r_eff)

        i_meas = v_psu / r_total
        v_meas = i_meas * r_eff

        jitter = random.uniform(-0.0015, 0.0015)
        v_out = max(0.0, round(v_meas + jitter, 4))
        i_out = max(0.0, round(i_meas + jitter * 0.04, 5))
        p_out = max(0.0, round(v_out * i_out, 4))
        return PowerReading(voltage_v=v_out, current_a=i_out, power_w=p_out, overload=False, raw=f"{v_out},{i_out},{p_out}")


class MockGP10LoggerDriver:
    """Simulated Yokogawa GP10 datalogger with first-order thermal response and subtle measurement noise."""

    def __init__(
        self,
        ip_address: str = "192.168.1.50",
        protocol: str = "ASCII",
        port: int = 34434,
        lead_channel: str = "0004",
        ambient_channel: str = "0005",
        ambient_c: float = 24.6,
        rth_c_per_w: float = 55.0,
        tau_s: float = 35.0,
        time_scale: float = 10.0,
    ) -> None:
        self.ip_address = ip_address
        self.protocol = protocol
        self.port = int(port)
        self.lead_channel = lead_channel
        self.ambient_channel = ambient_channel
        self.identity = "Yokogawa GP10"
        self.connected = False
        self._ambient_base = float(ambient_c)
        self._rth = float(rth_c_per_w)
        self._tau_s = max(1.0, float(tau_s))
        self._time_scale = max(0.1, float(time_scale))
        self._lead_temp = float(ambient_c)
        self._last_wall = time.monotonic()
        self._inject_open_flag: bool = False
        self._drop_hold_samples: int = 0

    def set_time_scale(self, scale: float) -> None:
        self._time_scale = max(0.1, float(scale))

    def reset_thermal_state(self) -> None:
        self._lead_temp = self._ambient_base
        self._last_wall = time.monotonic()
        self._inject_open_flag = False
        self._drop_hold_samples = 0

    def inject_sudden_drop(self, drop_c: float = 12.0) -> None:
        """Immediately drop simulated lead temperature and hold for 5 samples to trigger TC_DETACHED_SUSPECTED."""
        self._lead_temp = max(self._ambient_base, self._lead_temp - abs(float(drop_c)))
        self._drop_hold_samples = 5

    def inject_open_tc(self) -> None:
        """Force the next temperature read to return an open-circuit fault ('OPEN') to trigger TC_OPEN_FAULT."""
        self._inject_open_flag = True

    def connect(self) -> Dict[str, object]:
        self.connected = True
        self.reset_thermal_state()
        return {"connected": True, "identity": self.identity, "address": f"{self.ip_address}:{self.port}", "simulated": True}

    def disconnect(self) -> None:
        self.connected = False

    def step_thermal_model(self, power_w: float, dt_override_s: Optional[float] = None) -> Dict[str, object]:
        now = time.monotonic()
        dt_real = dt_override_s if dt_override_s is not None else max(0.05, now - self._last_wall)
        self._last_wall = now
        dt_sim = dt_real * self._time_scale

        amb_c = self._ambient_base + 0.10 * math.sin(now * 0.05)

        if self._inject_open_flag:
            self._inject_open_flag = False
            return {
                "lead_c": "OPEN",
                "ambient_c": round(amb_c + random.gauss(0.0, 0.02), 2),
            }

        if self._drop_hold_samples > 0:
            self._drop_hold_samples -= 1
        else:
            steady_lead = amb_c + self._rth * max(0.0, float(power_w))
            alpha = 1.0 - math.exp(-dt_sim / self._tau_s)
            self._lead_temp += (steady_lead - self._lead_temp) * alpha

        noise = random.gauss(0.0, 0.05)
        if random.random() < 0.02:
            noise += random.choice([-0.6, 0.6])

        return {
            "lead_c": round(self._lead_temp + noise, 2),
            "ambient_c": round(amb_c + random.gauss(0.0, 0.02), 2),
        }

    def read_temperatures(self, power_w: float = 0.0, dt_override_s: Optional[float] = None) -> Dict[str, object]:
        if not self.connected:
            raise ConnectionError("MockGP10LoggerDriver is not connected.")
        return self.step_thermal_model(power_w=power_w, dt_override_s=dt_override_s)
