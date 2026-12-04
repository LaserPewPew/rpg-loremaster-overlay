"""Native Win32 click-through overlay client for instant Stage 1 testing without Node/Rust."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import queue
import threading
import tkinter as tk
from ctypes import wintypes

import websockets

from .config import load_config

logger = logging.getLogger(__name__)

# Win32 window style constants
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

CLICK_THROUGH_EXSTYLE = (
    WS_EX_LAYERED
    | WS_EX_TRANSPARENT
    | WS_EX_TOPMOST
    | WS_EX_TOOLWINDOW
    | WS_EX_NOACTIVATE
)

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

_user32 = ctypes.windll.user32
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
]
_user32.SetWindowPos.restype = wintypes.BOOL


def get_top_level_hwnd(tk_widget_id: int) -> int:
    """Resolve the top-level Win32 HWND for a Tkinter root window."""
    parent = _user32.GetParent(tk_widget_id)
    return int(parent) if parent else int(tk_widget_id)


def apply_click_through_styles(hwnd: int) -> int:
    """Apply WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE."""
    current = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    updated = current | CLICK_THROUGH_EXSTYLE
    _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, updated)
    return int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))


class NativeClickThroughOverlay:
    """Top-right click-through RPG card overlay driven by Core Daemon WebSocket events."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._msg_queue: queue.Queue[dict] = queue.Queue()
        self._stop_event = threading.Event()
        self._card_active = False
        self._toast_after_id: str | None = None

        self.root = tk.Tk()
        self.root.title("RPG Loremaster Overlay")
        self.root.overrideredirect(True)
        self.root.configure(bg="#0E1016")
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.92)

        self._card_width = 410
        screen_w = self.root.winfo_screenwidth()
        x_pos = max(16, screen_w - self._card_width - 28)
        self.root.geometry(f"{self._card_width}x220+{x_pos}+28")

        self._build_widgets()
        self.root.update_idletasks()
        self.hwnd = get_top_level_hwnd(self.root.winfo_id())
        apply_click_through_styles(self.hwnd)
        self.hide_card()

    def _build_widgets(self) -> None:
        outer = tk.Frame(
            self.root,
            bg="#0E1016",
            highlightbackground="#D4AF6C",
            highlightthickness=1,
            padx=16,
            pady=14,
        )
        outer.pack(fill=tk.BOTH, expand=True)

        header = tk.Frame(outer, bg="#0E1016")
        header.pack(fill=tk.X)

        self.game_lbl = tk.Label(
            header,
            text="RPG CHRONICLE",
            font=("Segoe UI", 8, "bold"),
            fg="#E0B973",
            bg="#0E1016",
            anchor="w",
        )
        self.game_lbl.pack(side=tk.LEFT)

        self.badge_lbl = tk.Label(
            header,
            text="FTS5",
            font=("Segoe UI", 8, "bold"),
            fg="#E0B973",
            bg="#262015",
            padx=8,
            pady=2,
        )
        self.badge_lbl.pack(side=tk.RIGHT)

        self.name_lbl = tk.Label(
            outer,
            text="—",
            font=("Segoe UI", 14, "bold"),
            fg="#F4F1EA",
            bg="#0E1016",
            anchor="w",
            justify=tk.LEFT,
            wraplength=370,
        )
        self.name_lbl.pack(fill=tk.X, pady=(4, 2))

        self.status_lbl = tk.Label(
            outer,
            text="—",
            font=("Segoe UI", 10, "bold"),
            fg="#E0B973",
            bg="#0E1016",
            anchor="w",
            justify=tk.LEFT,
            wraplength=370,
        )
        self.status_lbl.pack(fill=tk.X, pady=(0, 8))

        tk.Frame(outer, bg="#2A2D36", height=1).pack(fill=tk.X, pady=(0, 8))

        self.bullets_lbl = tk.Label(
            outer,
            text="",
            font=("Segoe UI", 10),
            fg="#D6D1C4",
            bg="#0E1016",
            anchor="nw",
            justify=tk.LEFT,
            wraplength=370,
        )
        self.bullets_lbl.pack(fill=tk.BOTH, expand=True)

        self.footer_lbl = tk.Label(
            outer,
            text="",
            font=("Segoe UI", 8),
            fg="#8F96A3",
            bg="#0E1016",
            anchor="w",
            justify=tk.LEFT,
            wraplength=370,
        )
        self.footer_lbl.pack(fill=tk.X, pady=(8, 0))

    def _cancel_toast_timer(self) -> None:
        if self._toast_after_id is not None:
            try:
                self.root.after_cancel(self._toast_after_id)
            except Exception:
                pass
            self._toast_after_id = None

    def _present_window(self, min_h: int = 120, max_h: int = 460) -> None:
        self.root.update_idletasks()
        req_h = max(min_h, min(max_h, self.root.winfo_reqheight()))
        screen_w = self.root.winfo_screenwidth()
        x_pos = max(16, screen_w - self._card_width - 28)
        self.root.geometry(f"{self._card_width}x{req_h}+{x_pos}+28")

        apply_click_through_styles(self.hwnd)
        _user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        _user32.SetWindowPos(
            self.hwnd,
            HWND_TOPMOST,
            x_pos,
            28,
            self._card_width,
            req_h,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )

    def show_card(self, payload: dict) -> None:
        self._cancel_toast_timer()
        self._card_active = True
        source_labels = {
            "llm": "LLM + FTS5",
            "fts5_fallback": "FTS5 Fallback",
            "ocr_only": "WinRT OCR",
        }
        mode = payload.get("source_mode", "fts5_fallback")
        self.game_lbl.config(text=(payload.get("game_title") or "RPG CHRONICLE").upper())
        self.badge_lbl.config(text=source_labels.get(mode, mode))
        self.name_lbl.config(text=payload.get("name") or "Character")
        self.status_lbl.config(text=payload.get("status") or "")

        bullets = payload.get("bullets") or []
        bullet_text = "\n".join(f"◆ {b}" for b in bullets)
        self.bullets_lbl.config(text=bullet_text)

        ocr_ms = payload.get("ocr_ms")
        total_ms = payload.get("total_ms")
        excerpt = payload.get("ocr_excerpt") or ""
        timing = []
        if ocr_ms:
            timing.append(f"OCR {float(ocr_ms):.0f}ms")
        if total_ms:
            timing.append(f"Total {float(total_ms):.0f}ms")
        footer = " · ".join(timing)
        if excerpt:
            footer = f"«{excerpt[:48]}»  {footer}".strip()
        self.footer_lbl.config(text=footer)

        self._present_window(min_h=160, max_h=460)

    def show_toast(self, payload: dict) -> None:
        if self._card_active:
            return
        self._cancel_toast_timer()
        self.game_lbl.config(text=(payload.get("game_title") or "SCENE ARTIFACT").upper())
        self.badge_lbl.config(text="SAVED")
        self.name_lbl.config(text=payload.get("title") or "Scene Artifact")
        self.status_lbl.config(text=payload.get("subtitle") or "Collage and note saved")

        uid = payload.get("artifact_uid") or ""
        total_ms = payload.get("total_ms")
        self.bullets_lbl.config(text=f"◆ UID: {uid}" if uid else "")
        self.footer_lbl.config(
            text=f"Total {float(total_ms):.0f}ms" if total_ms else ""
        )

        self._present_window(min_h=130, max_h=240)
        self._toast_after_id = self.root.after(1800, self._hide_toast_if_idle)

    def _hide_toast_if_idle(self) -> None:
        self._toast_after_id = None
        if not self._card_active:
            _user32.ShowWindow(self.hwnd, SW_HIDE)

    def hide_card(self) -> None:
        self._cancel_toast_timer()
        self._card_active = False
        _user32.ShowWindow(self.hwnd, SW_HIDE)

    def _ws_worker(self) -> None:
        async def _listen() -> None:
            while not self._stop_event.is_set():
                try:
                    async with websockets.connect(self.ws_url) as ws:
                        logger.info("Native overlay connected to %s", self.ws_url)
                        async for raw in ws:
                            if self._stop_event.is_set():
                                break
                            self._msg_queue.put(json.loads(raw))
                except Exception:
                    await asyncio.sleep(1.0)

        asyncio.run(_listen())

    def _poll_queue(self) -> None:
        while not self._msg_queue.empty():
            msg = self._msg_queue.get_nowait()
            msg_type = msg.get("type")
            if msg_type == "card_show":
                self.show_card(msg.get("payload") or {})
            elif msg_type == "card_hide":
                self.hide_card()
            elif msg_type == "toast":
                self.show_toast(msg.get("payload") or {})
        if not self._stop_event.is_set():
            self.root.after(16, self._poll_queue)

    def run(self) -> None:
        ws_thread = threading.Thread(target=self._ws_worker, daemon=True)
        ws_thread.start()
        self.root.after(16, self._poll_queue)
        try:
            self.root.mainloop()
        finally:
            self._stop_event.set()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cfg = load_config()
    ws_url = f"ws://{cfg.server.host}:{cfg.server.port}/ws"
    overlay = NativeClickThroughOverlay(ws_url=ws_url)
    overlay.run()


if __name__ == "__main__":
    main()
