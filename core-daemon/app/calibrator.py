"""Interactive freeze-frame ROI calibrator for RPG Loremaster Scene Artifact profiles."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from typing import Literal

from PIL import Image, ImageTk

from .capture import ScreenCapturer, get_active_window_title
from .config import CropProfile, DEFAULT_CONFIG_PATH, load_config, save_crop_profile

logger = logging.getLogger(__name__)

ZoneName = Literal["character", "dialogue", "environment"]

ZONE_ORDER: tuple[ZoneName, ...] = ("character", "dialogue", "environment")
ZONE_STYLES: dict[ZoneName, dict[str, str]] = {
    "character": {"label": "[1] CHARACTER / NPC", "color": "#E0B973"},
    "dialogue": {"label": "[2] DIALOGUE / UI", "color": "#5CC8FF"},
    "environment": {"label": "[3] ENVIRONMENT / SCENE", "color": "#6BE08E"},
}

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def suggest_profile_from_window(window_title: str) -> tuple[str, list[str]]:
    """Derive a clean profile slug and default window_match needle from a window title."""
    cleaned = (window_title or "").strip()
    if not cleaned:
        return "custom_game", []

    # Drop common trailing separators like " - OpenMW" or " | Steam"
    primary = re.split(r"\s[-|—]\s", cleaned, maxsplit=1)[0].strip() or cleaned
    slug = _SLUG_RE.sub("_", primary.lower()).strip("_")[:36] or "custom_game"
    needle = primary.lower()
    return slug, [needle]


def normalize_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    width: int,
    height: int,
    *,
    min_span: float = 0.01,
) -> tuple[float, float, float, float]:
    """Convert pixel coordinates into clamped, ordered, 3-decimal normalized [l, t, r, b]."""
    w = max(1, int(width))
    h = max(1, int(height))

    left = max(0.0, min(1.0, min(x1, x2) / w))
    top = max(0.0, min(1.0, min(y1, y2) / h))
    right = max(0.0, min(1.0, max(x1, x2) / w))
    bottom = max(0.0, min(1.0, max(y1, y2) / h))

    if right - left < min_span:
        right = min(1.0, left + min_span)
        if right - left < min_span:
            left = max(0.0, right - min_span)
    if bottom - top < min_span:
        bottom = min(1.0, top + min_span)
        if bottom - top < min_span:
            top = max(0.0, bottom - min_span)

    return (round(left, 3), round(top, 3), round(right, 3), round(bottom, 3))


def submit_profile(
    *,
    profile_name: str,
    profile: CropProfile,
    sync_subtitle_crop: bool = False,
    api_url: str | None = None,
    config_path: str | Path | None = None,
) -> tuple[bool, str]:
    """Send profile to running daemon API (hot-reload), falling back to direct YAML write."""
    if api_url:
        endpoint = f"{api_url.rstrip('/')}/api/profiles"
        payload = json.dumps(
            {
                "profile_name": profile_name,
                "window_match": list(profile.window_match),
                "character": list(profile.character),
                "dialogue": list(profile.dialogue),
                "environment": list(profile.environment),
                "sync_subtitle_crop": sync_subtitle_crop,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                if 200 <= resp.status < 300:
                    return True, f"Saved via daemon ({endpoint})"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.info("Daemon API unreachable (%s); writing config.yaml directly.", exc)

    saved_path = save_crop_profile(
        profile_name,
        profile,
        config_path=config_path,
        sync_subtitle_crop=sync_subtitle_crop,
    )
    return True, f"Saved directly to {saved_path}"


class RoiCalibratorApp:
    """Fullscreen freeze-frame Tkinter overlay for outlining 3 RPG Scene Artifact zones."""

    def __init__(
        self,
        *,
        image: Image.Image,
        active_window: str = "",
        api_url: str | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self.image = image.convert("RGB")
        self.active_window = active_window
        self.api_url = api_url
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH

        cfg = load_config(self.config_path)
        suggested_name, suggested_matches = suggest_profile_from_window(active_window)

        # If an existing profile matches the window, load its current coordinates as starting boxes.
        existing_name = None
        lowered = (active_window or "").lower()
        if lowered:
            for name, prof in cfg.artifacts.profiles.items():
                if any(needle.lower() in lowered for needle in prof.window_match):
                    existing_name = name
                    break

        if existing_name is not None:
            base_profile = cfg.artifacts.profiles[existing_name]
            self.initial_profile_name = existing_name
            self.initial_matches = ", ".join(base_profile.window_match)
        else:
            base_profile = cfg.artifacts.profiles.get("default", CropProfile())
            self.initial_profile_name = suggested_name
            self.initial_matches = ", ".join(suggested_matches)

        self.zones: dict[ZoneName, tuple[float, float, float, float]] = {
            "character": base_profile.character,
            "dialogue": base_profile.dialogue,
            "environment": base_profile.environment,
        }
        self.active_zone: ZoneName = "character"
        self._drawn_once: set[ZoneName] = set()
        self._drag_start: tuple[int, int] | None = None
        self._drag_current: tuple[int, int] | None = None
        self.saved = False

        self.root = tk.Tk()
        self.root.title("RPG Loremaster — ROI Profile Calibrator")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#0E1016")

        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        self.root.geometry(f"{self.screen_w}x{self.screen_h}+0+0")

        # Scale frozen screenshot to fit screen while keeping exact aspect ratio
        display_img = self.image.resize((self.screen_w, self.screen_h), Image.Resampling.LANCZOS)
        self._bg_photo = ImageTk.PhotoImage(display_img)

        self.canvas = tk.Canvas(
            self.root,
            width=self.screen_w,
            height=self.screen_h,
            highlightthickness=0,
            cursor="crosshair",
            bg="#0E1016",
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)

        self._build_toolbar()
        self._bind_events()
        self._redraw_boxes()

    def _build_toolbar(self) -> None:
        bar = tk.Frame(self.root, bg="#141824", bd=1, relief=tk.SOLID, padx=10, pady=6)
        bar.place(relx=0.5, y=14, anchor="n")

        tk.Label(bar, text="Profile:", bg="#141824", fg="#C8D0E0", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, padx=(0, 4)
        )
        self.name_var = tk.StringVar(value=self.initial_profile_name)
        self.name_entry = tk.Entry(
            bar, textvariable=self.name_var, width=18, bg="#0E1016", fg="#F5F7FA", insertbackground="#F5F7FA"
        )
        self.name_entry.grid(row=0, column=1, padx=(0, 10))

        tk.Label(bar, text="Window match:", bg="#141824", fg="#C8D0E0", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=2, padx=(0, 4)
        )
        self.match_var = tk.StringVar(value=self.initial_matches)
        self.match_entry = tk.Entry(
            bar, textvariable=self.match_var, width=22, bg="#0E1016", fg="#F5F7FA", insertbackground="#F5F7FA"
        )
        self.match_entry.grid(row=0, column=3, padx=(0, 10))

        self.sync_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            bar,
            text="Sync dialogue -> subtitle_crop",
            variable=self.sync_var,
            bg="#141824",
            fg="#E0E6F0",
            selectcolor="#0E1016",
            activebackground="#141824",
            activeforeground="#FFFFFF",
            font=("Segoe UI", 9),
        ).grid(row=0, column=4, padx=(0, 10))

        tk.Button(
            bar,
            text="Save (Enter)",
            command=self._on_save,
            bg="#2E7D32",
            fg="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            font=("Segoe UI", 9, "bold"),
        ).grid(row=0, column=5, padx=(0, 6))

        tk.Button(
            bar,
            text="Cancel (Esc)",
            command=self._on_cancel,
            bg="#4A2328",
            fg="#FFFFFF",
            relief=tk.FLAT,
            padx=8,
            font=("Segoe UI", 9),
        ).grid(row=0, column=6)

        zone_frame = tk.Frame(bar, bg="#141824")
        zone_frame.grid(row=1, column=0, columnspan=7, pady=(6, 0), sticky="w")

        self._zone_buttons: dict[ZoneName, tk.Button] = {}
        for idx, zone in enumerate(ZONE_ORDER):
            style = ZONE_STYLES[zone]
            btn = tk.Button(
                zone_frame,
                text=style["label"],
                command=lambda z=zone: self._set_active_zone(z),
                bg="#1E2436",
                fg=style["color"],
                relief=tk.FLAT,
                padx=8,
                pady=2,
                font=("Segoe UI", 9, "bold"),
            )
            btn.grid(row=0, column=idx, padx=(0, 6))
            self._zone_buttons[zone] = btn

        self.hint_label = tk.Label(
            zone_frame,
            text="Drag to outline active zone · Keys: 1/2/3 switch · Space=full env · Enter=save · Esc=cancel",
            bg="#141824",
            fg="#9AA4B8",
            font=("Segoe UI", 8),
        )
        self.hint_label.grid(row=0, column=3, padx=(8, 0))
        self._update_zone_buttons()

    def _bind_events(self) -> None:
        self.canvas.bind("<ButtonPress-1>", self._on_mouse_down)
        self.canvas.bind("<B1-Motion>", self._on_mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_mouse_up)

        self.root.bind("<Escape>", lambda _e: self._on_cancel())
        self.root.bind("<Return>", lambda _e: self._on_save())
        self.root.bind("<Key-1>", self._on_key_zone("character"))
        self.root.bind("<Key-2>", self._on_key_zone("dialogue"))
        self.root.bind("<Key-3>", self._on_key_zone("environment"))
        self.root.bind("<space>", self._on_space_full_env)

    def _is_typing(self) -> bool:
        return self.root.focus_get() in (self.name_entry, self.match_entry)

    def _on_key_zone(self, zone: ZoneName):
        def handler(_event):
            if not self._is_typing():
                self._set_active_zone(zone)

        return handler

    def _on_space_full_env(self, _event) -> None:
        if self._is_typing():
            return
        self.zones["environment"] = (0.0, 0.0, 1.0, 0.85)
        self._drawn_once.add("environment")
        self._redraw_boxes()

    def _set_active_zone(self, zone: ZoneName) -> None:
        self.active_zone = zone
        self._update_zone_buttons()
        self._redraw_boxes()

    def _update_zone_buttons(self) -> None:
        for zone, btn in self._zone_buttons.items():
            if zone == self.active_zone:
                btn.configure(bg="#323C58", relief=tk.SOLID, bd=1)
            else:
                btn.configure(bg="#1E2436", relief=tk.FLAT, bd=0)

    def _on_mouse_down(self, event) -> None:
        self.canvas.focus_set()
        self._drag_start = (event.x, event.y)
        self._drag_current = (event.x, event.y)

    def _on_mouse_drag(self, event) -> None:
        if self._drag_start is None:
            return
        self._drag_current = (event.x, event.y)
        self._redraw_boxes()

    def _on_mouse_up(self, event) -> None:
        if self._drag_start is None:
            return
        x1, y1 = self._drag_start
        x2, y2 = event.x, event.y
        self._drag_start = None
        self._drag_current = None

        if abs(x2 - x1) < 8 or abs(y2 - y1) < 8:
            self._redraw_boxes()
            return

        self.zones[self.active_zone] = normalize_rect(x1, y1, x2, y2, self.screen_w, self.screen_h)
        self._drawn_once.add(self.active_zone)

        # Auto-advance through zones 1 -> 2 -> 3 on first pass
        idx = ZONE_ORDER.index(self.active_zone)
        if idx + 1 < len(ZONE_ORDER) and ZONE_ORDER[idx + 1] not in self._drawn_once:
            self.active_zone = ZONE_ORDER[idx + 1]
            self._update_zone_buttons()

        self._redraw_boxes()

    def _redraw_boxes(self) -> None:
        self.canvas.delete("roi_box")

        for zone in ZONE_ORDER:
            ratio = self.zones[zone]
            color = ZONE_STYLES[zone]["color"]
            is_active = zone == self.active_zone

            x1 = int(ratio[0] * self.screen_w)
            y1 = int(ratio[1] * self.screen_h)
            x2 = int(ratio[2] * self.screen_w)
            y2 = int(ratio[3] * self.screen_h)

            width = 3 if is_active else 2
            dash = () if is_active else (6, 4)
            self.canvas.create_rectangle(
                x1, y1, x2, y2, outline=color, width=width, dash=dash, tags="roi_box"
            )
            label_text = f"{ZONE_STYLES[zone]['label']}  {list(ratio)}"
            self.canvas.create_rectangle(
                x1, max(0, y1 - 22), x1 + len(label_text) * 7 + 12, y1, fill="#141824", outline=color, tags="roi_box"
            )
            self.canvas.create_text(
                x1 + 6,
                max(2, y1 - 19),
                anchor="nw",
                text=label_text,
                fill=color,
                font=("Segoe UI", 9, "bold"),
                tags="roi_box",
            )

        if self._drag_start and self._drag_current:
            color = ZONE_STYLES[self.active_zone]["color"]
            self.canvas.create_rectangle(
                self._drag_start[0],
                self._drag_start[1],
                self._drag_current[0],
                self._drag_current[1],
                outline=color,
                width=3,
                tags="roi_box",
            )

    def _on_save(self) -> None:
        raw_name = self.name_var.get().strip().lower().replace(" ", "_")
        profile_name = _SLUG_RE.sub("_", raw_name).strip("_") or "custom_game"
        matches = [m.strip() for m in self.match_var.get().split(",") if m.strip()]
        profile = CropProfile(
            window_match=matches,
            character=self.zones["character"],
            dialogue=self.zones["dialogue"],
            environment=self.zones["environment"],
        )
        ok, msg = submit_profile(
            profile_name=profile_name,
            profile=profile,
            sync_subtitle_crop=bool(self.sync_var.get()),
            api_url=self.api_url,
            config_path=self.config_path,
        )
        logger.info("Profile '%s': %s", profile_name, msg)
        self.saved = ok
        self.root.destroy()

    def _on_cancel(self) -> None:
        self.saved = False
        self.root.destroy()

    def run(self) -> bool:
        self.root.mainloop()
        return self.saved


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Interactive ROI Profile Calibrator for RPG Loremaster.")
    parser.add_argument("--image", type=str, default=None, help="Path to an existing screenshot to calibrate on.")
    parser.add_argument("--window", type=str, default="", help="Active game window title for profile suggestion.")
    parser.add_argument("--api-url", type=str, default=None, help="Daemon base URL (e.g. http://127.0.0.1:8765).")
    parser.add_argument("--config", type=str, default=None, help="Path to config.yaml.")
    parser.add_argument("--cleanup-image", action="store_true", help="Delete --image file after closing.")
    args = parser.parse_args(argv)

    active_window = args.window
    img_path = Path(args.image) if args.image else None

    if img_path and img_path.exists():
        image = Image.open(img_path).convert("RGB")
    else:
        capturer = ScreenCapturer(backend="auto")
        try:
            cap = capturer.capture_fullscreen(include_b64=False)
            image = cap.image
            if not active_window:
                active_window = cap.active_window or get_active_window_title()
        finally:
            capturer.close()

    try:
        app = RoiCalibratorApp(
            image=image,
            active_window=active_window,
            api_url=args.api_url,
            config_path=args.config or os.environ.get("LOREMASTER_CONFIG"),
        )
        app.run()
    finally:
        if args.cleanup_image and img_path and img_path.exists():
            try:
                img_path.unlink()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
