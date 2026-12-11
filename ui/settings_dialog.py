from __future__ import annotations

import socket
from typing import Any, Callable, Dict, List, Optional


class SettingsDialogController:
    """Manages validation, smart resistor defaults, GPIB scan, GP10 ping, and settings persistence."""

    def __init__(self, settings: Dict[str, Any], on_save: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        self.settings = settings
        self.on_save = on_save

    @staticmethod
    def smart_default_resistor(uut_type: str) -> str:
        t = uut_type.strip().lower()
        if "resistor" in t:
            return "None (Direct)"
        if "zener" in t:
            return "10"
        if "led" in t:
            return "249"
        return "None (Direct)"

    @staticmethod
    def scan_gpib_resources() -> List[str]:
        try:
            import pyvisa

            rm = pyvisa.ResourceManager()
            try:
                return list(rm.list_resources())
            finally:
                rm.close()
        except Exception:
            return []

    @staticmethod
    def test_gp10_tcp(ip_address: str, port: int, timeout_s: float = 1.5) -> bool:
        try:
            with socket.create_connection((ip_address.strip(), int(port)), timeout=timeout_s):
                return True
        except Exception:
            return False

    def apply_updates(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        for section, values in patch.items():
            if isinstance(values, dict) and isinstance(self.settings.get(section), dict):
                self.settings[section].update(values)
            else:
                self.settings[section] = values
        if self.on_save:
            self.on_save(self.settings)
        return self.settings
