from __future__ import annotations

import tkinter as tk
from typing import Any, Optional


class ToolTip:
    """Lightweight hover tooltip compatible with CustomTkinter and Tkinter widgets."""

    def __init__(
        self,
        widget: Any,
        text: str,
        delay_ms: int = 400,
        wraplength: int = 260,
    ) -> None:
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self.wraplength = wraplength
        self._after_id: Optional[str] = None
        self._tip_window: Optional[tk.Toplevel] = None
        self._last_x: int = 0
        self._last_y: int = 0

        self.widget.bind("<Enter>", self._on_enter, add="+")
        self.widget.bind("<Motion>", self._on_motion, add="+")
        self.widget.bind("<Leave>", self._on_leave, add="+")
        self.widget.bind("<ButtonPress>", self._on_leave, add="+")
        self.widget.bind("<Destroy>", self._on_leave, add="+")

    def _on_enter(self, event: Any) -> None:
        self._last_x = getattr(event, "x_root", 0)
        self._last_y = getattr(event, "y_root", 0)
        self._schedule()

    def _on_motion(self, event: Any) -> None:
        self._last_x = getattr(event, "x_root", self._last_x)
        self._last_y = getattr(event, "y_root", self._last_y)

    def _on_leave(self, _event: Any = None) -> None:
        self._cancel()
        self._hide()

    def _schedule(self) -> None:
        self._cancel()
        try:
            self._after_id = self.widget.after(self.delay_ms, self._show)
        except Exception:
            self._after_id = None

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        if self._tip_window is not None or not self.text:
            return
        try:
            if not self.widget.winfo_exists():
                return
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_attributes("-topmost", True)

            frame = tk.Frame(tip, background="#1E293B", bd=0, highlightthickness=1, highlightbackground="#334155")
            frame.pack()
            lbl = tk.Label(
                frame,
                text=self.text,
                justify="left",
                background="#1E293B",
                foreground="#F8FAFC",
                font=("Segoe UI", 9),
                wraplength=self.wraplength,
                padx=9,
                pady=6,
            )
            lbl.pack()

            tip.update_idletasks()
            tip_w = tip.winfo_reqwidth()
            tip_h = tip.winfo_reqheight()
            scr_w = tip.winfo_screenwidth()
            scr_h = tip.winfo_screenheight()

            x = self._last_x + 14
            y = self._last_y + 18
            if x + tip_w > scr_w - 8:
                x = max(8, self._last_x - tip_w - 10)
            if y + tip_h > scr_h - 8:
                y = max(8, self._last_y - tip_h - 10)

            tip.wm_geometry(f"+{x}+{y}")
            self._tip_window = tip
        except Exception:
            self._hide()

    def _hide(self) -> None:
        if self._tip_window is not None:
            try:
                self._tip_window.destroy()
            except Exception:
                pass
            self._tip_window = None
