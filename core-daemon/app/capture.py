"""Screen capture (DXGI via bettercam with mss fallback), pHash computation, and active window lookup."""

from __future__ import annotations

import base64
import ctypes
import io
import logging
import time
from dataclasses import dataclass
from typing import Literal

import imagehash
import mss
from PIL import Image

logger = logging.getLogger(__name__)

_user32 = ctypes.windll.user32


def get_active_window_title() -> str:
    """Return the title of the current Windows foreground window without stealing focus."""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return ""
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


@dataclass(slots=True)
class CaptureResult:
    """Captured frame with perceptual hash, active window title, and timing."""

    image: Image.Image
    phash: str
    active_window: str
    backend: str
    capture_ms: float
    image_b64: str | None = None


class ScreenCapturer:
    """Cross-thread safe screen capturer preferring DXGI Desktop Duplication with mss fallback."""

    def __init__(
        self,
        *,
        backend: Literal["auto", "bettercam", "mss"] = "auto",
        subtitle_crop_ratio: tuple[float, float, float, float] = (0.05, 0.66, 0.95, 0.96),
    ) -> None:
        self.subtitle_crop_ratio = subtitle_crop_ratio
        self._dxgi_camera = None
        self._active_backend = "mss"
        self._init_backend(backend)

    def _init_backend(self, backend: Literal["auto", "bettercam", "mss"]) -> None:
        if backend == "mss":
            self._active_backend = "mss"
            return

        try:
            import bettercam  # type: ignore

            # Prevent AttributeError inside BetterCam.__del__ if __init__ aborts early on restricted desktops.
            if not hasattr(bettercam.BetterCam, "is_capturing"):
                bettercam.BetterCam.is_capturing = False

            camera = bettercam.create(output_color="RGB")
            if camera is not None:
                self._dxgi_camera = camera
                self._active_backend = "bettercam"
                logger.info("Initialized DXGI Desktop Duplication via bettercam.")
                return
        except Exception as exc:
            if backend == "bettercam":
                logger.warning("bettercam requested but failed (%s); falling back to mss.", exc)
            else:
                logger.info("bettercam unavailable (%s); using mss capture backend.", exc)

        self._active_backend = "mss"

    @property
    def backend_name(self) -> str:
        return self._active_backend

    def close(self) -> None:
        if self._dxgi_camera is not None:
            try:
                self._dxgi_camera.release()
            except Exception:
                pass
            self._dxgi_camera = None

    @staticmethod
    def compute_phash(image: Image.Image) -> str:
        """Compute perceptual hash hex string for frame deduplication."""
        return str(imagehash.phash(image))

    @staticmethod
    def encode_jpeg_b64(image: Image.Image, quality: int = 85) -> str:
        """Encode PIL Image to base64 JPEG string."""
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _grab_mss(self, region: tuple[int, int, int, int] | None = None) -> Image.Image:
        # mss binds GDI device contexts per-thread; create a short-lived instance for thread safety.
        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            primary = sct.monitors[1]
            if region is None:
                monitor = primary
            else:
                left, top, right, bottom = region
                monitor = {
                    "left": primary["left"] + left,
                    "top": primary["top"] + top,
                    "width": max(1, right - left),
                    "height": max(1, bottom - top),
                }
            shot = sct.grab(monitor)
            return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def _grab_region(self, crop_ratio: tuple[float, float, float, float] | None) -> tuple[Image.Image, str]:
        if self._dxgi_camera is not None:
            try:
                width = int(getattr(self._dxgi_camera, "width", 0) or 0)
                height = int(getattr(self._dxgi_camera, "height", 0) or 0)
                region = None
                if crop_ratio is not None and width > 0 and height > 0:
                    x1 = max(0, min(width - 1, int(width * crop_ratio[0])))
                    y1 = max(0, min(height - 1, int(height * crop_ratio[1])))
                    x2 = max(x1 + 1, min(width, int(width * crop_ratio[2])))
                    y2 = max(y1 + 1, min(height, int(height * crop_ratio[3])))
                    region = (x1, y1, x2, y2)

                frame = self._dxgi_camera.grab(region=region) if region else self._dxgi_camera.grab()
                if frame is not None:
                    return Image.fromarray(frame, mode="RGB"), "bettercam"
                # bettercam returns None when DWM hasn't produced a new frame; fall through to mss.
            except Exception as exc:
                logger.debug("bettercam grab failed (%s), using mss fallback for frame.", exc)

        try:
            if crop_ratio is None:
                return self._grab_mss(None), "mss"

            mss_cls = getattr(mss, "MSS", mss.mss)
            with mss_cls() as sct:
                primary = sct.monitors[1]
                width, height = primary["width"], primary["height"]
                x1 = max(0, min(width - 1, int(width * crop_ratio[0])))
                y1 = max(0, min(height - 1, int(height * crop_ratio[1])))
                x2 = max(x1 + 1, min(width, int(width * crop_ratio[2])))
                y2 = max(y1 + 1, min(height, int(height * crop_ratio[3])))
                shot = sct.grab(
                    {
                        "left": primary["left"] + x1,
                        "top": primary["top"] + y1,
                        "width": max(1, x2 - x1),
                        "height": max(1, y2 - y1),
                    }
                )
                return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX"), "mss"
        except Exception as exc:
            # Occurs on UAC prompts, lock screens, or non-interactive service desktops without WINSTA_READSCREEN.
            logger.warning("Screen capture failed (%s); returning blank fallback frame.", exc)
            return Image.new("RGB", (800, 200), (14, 16, 22)), "fallback_blank"

    def capture_subtitle_crop(self, *, include_b64: bool = False) -> CaptureResult:
        """Capture bottom subtitle region, compute pHash, and read foreground window title."""
        t0 = time.perf_counter()
        active_window = get_active_window_title()
        image, used_backend = self._grab_region(self.subtitle_crop_ratio)
        phash = self.compute_phash(image)
        b64 = self.encode_jpeg_b64(image) if include_b64 else None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return CaptureResult(
            image=image,
            phash=phash,
            active_window=active_window,
            backend=used_backend,
            capture_ms=elapsed_ms,
            image_b64=b64,
        )

    def capture_fullscreen(self, *, include_b64: bool = True) -> CaptureResult:
        """Capture full primary monitor frame for VLM navigation or archival."""
        t0 = time.perf_counter()
        active_window = get_active_window_title()
        image, used_backend = self._grab_region(None)
        phash = self.compute_phash(image)
        b64 = self.encode_jpeg_b64(image) if include_b64 else None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return CaptureResult(
            image=image,
            phash=phash,
            active_window=active_window,
            backend=used_backend,
            capture_ms=elapsed_ms,
            image_b64=b64,
        )
