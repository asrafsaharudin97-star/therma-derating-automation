from __future__ import annotations

import socket
import struct
from typing import Dict, Optional


class YokogawaGP10Driver:
    """LAN driver for Yokogawa GP10 Data Logger supporting ASCII (port 34434) and Modbus TCP (port 502)."""

    def __init__(
        self,
        ip_address: str = "192.168.1.50",
        protocol: str = "ASCII",
        port: int = 34434,
        lead_channel: str = "0004",
        ambient_channel: str = "0005",
        timeout_s: float = 2.0,
    ) -> None:
        self.ip_address = ip_address.strip()
        proto_up = protocol.strip().upper()
        self.protocol = "MODBUS_TCP" if "MODBUS" in proto_up else "ASCII"
        self.port = int(port) if port else (502 if self.protocol == "MODBUS_TCP" else 34434)
        self.lead_channel = lead_channel.strip()
        self.ambient_channel = ambient_channel.strip()
        self.timeout_s = float(timeout_s)
        self._sock: Optional[socket.socket] = None
        self.connected = False
        self.identity = "Yokogawa GP10"
        self._tx_id = 1

    def connect(self) -> Dict[str, object]:
        self.disconnect()
        sock = socket.create_connection((self.ip_address, self.port), timeout=self.timeout_s)
        sock.settimeout(self.timeout_s)
        self._sock = sock
        self.connected = True

        if self.protocol == "ASCII":
            try:
                idn = self._send_ascii("*IDN?")
                if idn:
                    parts = [p.strip() for p in idn.split(",")]
                    if len(parts) >= 2:
                        self.identity = f"{parts[0].title()} {parts[1]}"
            except Exception:
                self.identity = "Yokogawa GP10"
        else:
            self.identity = "Yokogawa GP10"

        return {
            "connected": True,
            "identity": self.identity,
            "address": f"{self.ip_address}:{self.port}",
            "protocol": self.protocol,
        }

    def disconnect(self) -> None:
        self.connected = False
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def read_temperatures(
        self,
        lead_channel: Optional[str] = None,
        ambient_channel: Optional[str] = None,
    ) -> Dict[str, float]:
        if not self.connected or self._sock is None:
            raise ConnectionError(f"Yokogawa GP10 is not connected ({self.ip_address}:{self.port}).")

        ch_lead = (lead_channel or self.lead_channel).strip()
        ch_amb = (ambient_channel or self.ambient_channel).strip()

        if self.protocol == "ASCII":
            t_lead = self._read_ascii_channel(ch_lead)
            t_amb = self._read_ascii_channel(ch_amb)
        else:
            t_lead = self._read_modbus_channel(ch_lead)
            t_amb = self._read_modbus_channel(ch_amb)

        return {"lead_c": t_lead, "ambient_c": t_amb}

    def _send_ascii(self, cmd: str) -> str:
        assert self._sock is not None
        payload = (cmd.strip() + "\r\n").encode("ascii")
        self._sock.sendall(payload)
        chunks = []
        while True:
            data = self._sock.recv(1024)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        return b"".join(chunks).decode("ascii", errors="replace").strip()

    def _read_ascii_channel(self, channel: str) -> float:
        resp = self._send_ascii(f"MEAS:VAL? {channel}")
        cleaned = resp.split(",")[-1].strip()
        if any(tag in cleaned.upper() for tag in ("OPEN", "BURN", "ERR", "NAN", "+9.9", "-9.9")):
            raise ValueError(f"Thermocouple fault or open circuit on GP10 channel {channel}: '{resp}'")
        return float(cleaned)

    def _read_modbus_channel(self, channel: str) -> float:
        assert self._sock is not None
        ch_idx = max(1, int(channel))
        start_reg = (ch_idx - 1) * 2
        self._tx_id = (self._tx_id + 1) & 0xFFFF
        mbap = struct.pack(">HHHBH", self._tx_id, 0, 6, 1, 4)
        pdu = struct.pack(">HH", start_reg, 2)
        self._sock.sendall(mbap + pdu)

        header = self._recv_exact(7)
        _, _, length, _ = struct.unpack(">HHHB", header)
        body = self._recv_exact(length - 1)
        fc = body[0]
        if fc & 0x80:
            raise IOError(f"Modbus exception on GP10 channel {channel}: code {body[1] if len(body) > 1 else -1}")
        byte_count = body[1]
        reg_bytes = body[2 : 2 + byte_count]
        if len(reg_bytes) < 4:
            raise ValueError(f"Incomplete Modbus temperature registers for GP10 channel {channel}")
        val = struct.unpack(">f", reg_bytes[:4])[0]
        if val != val or abs(val) > 900.0:
            raise ValueError(f"Invalid or open-circuit thermocouple reading on GP10 channel {channel}: {val}")
        return float(val)

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("GP10 socket closed unexpectedly.")
            buf.extend(chunk)
        return bytes(buf)
