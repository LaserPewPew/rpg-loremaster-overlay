"""Non-blocking Win32 GetAsyncKeyState hotkey monitor for Hold-to-View triggers."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import threading
import time

from .dispatcher import EventDispatcher
from .schemas import IntentType, QueryPayload

logger = logging.getLogger(__name__)

_user32 = ctypes.windll.user32

# Win32 Virtual-Key codes for supported Hold-to-View and combo bindings
VK_MAP: dict[str, int] = {
    "mouse4": 0x05,   # VK_XBUTTON1
    "xbutton1": 0x05,
    "mouse5": 0x06,   # VK_XBUTTON2
    "xbutton2": 0x06,
    "shift": 0x10,    # VK_SHIFT
    "ctrl": 0x11,     # VK_CONTROL
    "control": 0x11,
    "alt": 0x12,      # VK_MENU
    "space": 0x20,    # VK_SPACE
    "~": 0xC0,        # VK_OEM_3 (tilde / grave / ё)
    "`": 0xC0,
    "tilde": 0xC0,
    "grave": 0xC0,
    "oem_3": 0xC0,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},  # F1 (0x70) .. F24 (0x87)
}


def resolve_vk_codes(key_names: list[str]) -> list[tuple[str, tuple[int, ...]]]:
    """Map configured key names or '+' combos (e.g. 'ctrl+~') to Win32 Virtual-Key tuples."""
    resolved: list[tuple[str, tuple[int, ...]]] = []
    for name in key_names:
        norm = name.strip().lower()
        if not norm:
            continue
        parts = [p.strip() for p in norm.split("+") if p.strip()]
        vks: list[int] = []
        valid = True
        for part in parts:
            if part in VK_MAP:
                vks.append(VK_MAP[part])
            elif len(part) == 1 and part.isalnum():
                vks.append(ord(part.upper()))
            else:
                logger.warning("Unknown hotkey token '%s' in '%s' ignored.", part, name)
                valid = False
                break
        if valid and vks:
            resolved.append((norm, tuple(vks)))
    return resolved


class Win32HotkeyMonitor:
    """Background 60Hz Win32 key state poller that never steals focus from games."""

    def __init__(
        self,
        *,
        dispatcher: EventDispatcher,
        loop: asyncio.AbstractEventLoop,
        who_is_keys: list[str],
        capture_artifact_keys: list[str] | None = None,
        quicksave_keys: list[str] | None = None,
        calibrate_profile_keys: list[str] | None = None,
        poll_hz: int = 60,
    ) -> None:
        self.dispatcher = dispatcher
        self.loop = loop
        self.bindings = resolve_vk_codes(who_is_keys)
        self.capture_bindings = resolve_vk_codes(capture_artifact_keys or [])
        self.quicksave_bindings = resolve_vk_codes(quicksave_keys or [])
        self.calibrate_bindings = resolve_vk_codes(calibrate_profile_keys or [])
        self.poll_interval = 1.0 / max(10, poll_hz)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._is_held = False
        self._capture_held = False
        self._quicksave_held = False
        self._calibrate_held = False

    def start(self) -> None:
        if self._thread is not None or (
            not self.bindings
            and not self.capture_bindings
            and not self.quicksave_bindings
            and not self.calibrate_bindings
        ):
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="win32-hotkey-monitor",
            daemon=True,
        )
        self._thread.start()
        names = ", ".join(name for name, _ in self.bindings)
        cap_names = ", ".join(name for name, _ in self.capture_bindings)
        qs_names = ", ".join(name for name, _ in self.quicksave_bindings)
        cal_names = ", ".join(name for name, _ in self.calibrate_bindings)
        logger.info(
            "Win32HotkeyMonitor started | hold=[%s] artifact=[%s] passive=[%s] calibrate=[%s]",
            names,
            cap_names,
            qs_names,
            cal_names,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    @staticmethod
    def _any_pressed(bindings: list[tuple[str, tuple[int, ...]]]) -> bool:
        for _, vks in bindings:
            if all(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks):
                return True
        return False

    def _emit(self, intent: IntentType) -> None:
        payload = QueryPayload(source="hotkey", intent=intent)
        try:
            asyncio.run_coroutine_threadsafe(self.dispatcher.dispatch(payload), self.loop)
        except RuntimeError:
            pass

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            who_pressed = self._any_pressed(self.bindings)
            if who_pressed and not self._is_held:
                self._is_held = True
                self._emit(IntentType.WHO_IS_HOLD_START)
            elif not who_pressed and self._is_held:
                self._is_held = False
                self._emit(IntentType.WHO_IS_HOLD_END)

            cap_pressed = self._any_pressed(self.capture_bindings)
            if cap_pressed and not self._capture_held:
                self._capture_held = True
                self._emit(IntentType.CAPTURE_ARTIFACT)
            elif not cap_pressed and self._capture_held:
                self._capture_held = False

            qs_pressed = self._any_pressed(self.quicksave_bindings)
            if qs_pressed and not self._quicksave_held:
                self._quicksave_held = True
                self._emit(IntentType.PASSIVE_CAPTURE)
            elif not qs_pressed and self._quicksave_held:
                self._quicksave_held = False

            cal_pressed = self._any_pressed(self.calibrate_bindings)
            if cal_pressed and not self._calibrate_held:
                self._calibrate_held = True
                self._emit(IntentType.CALIBRATE_PROFILE)
            elif not cal_pressed and self._calibrate_held:
                self._calibrate_held = False

            time.sleep(self.poll_interval)
