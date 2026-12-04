"""Stage 1 Vertical Slice integration tests (Capture, WinRT OCR, SQLite FTS5, Dispatcher, WS, Win32 Overlay)."""

from __future__ import annotations

import base64
import io
import os
import sys
import tkinter as tk
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

# Ensure core-daemon root is importable
CORE_DIR = Path(__file__).resolve().parents[1]
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from app.capture import ScreenCapturer
from app.config import AppConfig, ArtifactsConfig, ModelRouterConfig, StorageConfig, load_config
from app.db import MemoryStore
from app.main import create_app
from app.native_overlay import (
    CLICK_THROUGH_EXSTYLE,
    GWL_EXSTYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    _user32,
    apply_click_through_styles,
    get_top_level_hwnd,
)
from app.ocr import WinRTOcrEngine, extract_speaker_and_dialogue
from app.router import ModelRouter, build_deterministic_fallback_card


def _render_subtitle_banner(text: str, width: int = 1100, height: int = 160) -> Image.Image:
    """Render a crisp high-contrast RPG subtitle test banner using Windows Segoe UI font."""
    img = Image.new("RGB", (width, height), (14, 16, 22))
    draw = ImageDraw.Draw(img)
    font_candidates = [
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    font = None
    for path in font_candidates:
        if os.path.exists(path):
            font = ImageFont.truetype(path, 34)
            break
    if font is None:
        font = ImageFont.load_default()

    draw.text((36, 48), text, fill=(245, 240, 225), font=font)
    return img


def test_config_loads_from_repo_yaml():
    cfg = load_config()
    assert cfg.server.port == 8765
    assert "mouse4" in cfg.hotkeys.who_is_this
    assert cfg.model_router.fast_text_model


def test_speaker_parser_patterns():
    assert extract_speaker_and_dialogue("Jiub: Wake up, you were dreaming.") == (
        "Jiub",
        "Wake up, you were dreaming.",
    )
    assert extract_speaker_and_dialogue("[Hans Capon] Henry, keep close to the road!") == (
        "Hans Capon",
        "Henry, keep close to the road!",
    )
    assert extract_speaker_and_dialogue("Sellus Gravius — Deliver these papers to Caius.") == (
        "Sellus Gravius",
        "Deliver these papers to Caius.",
    )
    assert extract_speaker_and_dialogue("Caius Cosades\nLet us talk about the Blades.") == (
        "Caius Cosades",
        "Let us talk about the Blades.",
    )


def test_screen_capture_crop_and_phash():
    capturer = ScreenCapturer(backend="auto")
    try:
        res = capturer.capture_subtitle_crop()
        assert res.image.width > 100
        assert res.image.height > 40
        assert len(res.phash) >= 16
        assert res.backend in {"bettercam", "mss", "fallback_blank"}
        assert res.capture_ms >= 0.0
    finally:
        capturer.close()


@pytest.mark.asyncio
async def test_winrt_ocr_english_and_multilingual_subtitles():
    engine = WinRTOcrEngine(language="auto")
    try:
        en_img = _render_subtitle_banner("Sellus Gravius: Deliver these papers to Balmora.")
        en_res = await engine.recognize_image(en_img)
        assert "Sellus" in en_res.raw_text or "Balmora" in en_res.raw_text
        assert en_res.ocr_ms < 1000.0

        second_img = _render_subtitle_banner("Hans Capon: Watch your back near Trosky, Henry.")
        second_res = await engine.recognize_image(second_img)
        assert "Hans" in second_res.raw_text or "Trosky" in second_res.raw_text
    finally:
        engine.close()


def test_sqlite_fts5_search_and_fallback(tmp_path: Path):
    db_file = tmp_path / "test_memory.db"
    store = MemoryStore(db_file)
    try:
        store.seed_demo_data()
        # Verify search handles punctuation & OCR artifacts safely
        ctx = store.search_entity_context(
            query_name="Sellus Gravius",
            raw_ocr_text='Sellus Gravius: "Deliver" these papers (urgent)!',
            active_window="The Elder Scrolls III: Morrowind",
        )
        assert ctx.inferred_game == "Morrowind"
        assert ctx.dossiers
        assert ctx.dossiers[0].entity_name == "Sellus Gravius"
        assert ctx.recent_events

        card = build_deterministic_fallback_card(
            speaker_name="Sellus Gravius",
            raw_ocr_text="Deliver these papers to Balmora",
            active_window="Morrowind",
            context=ctx,
            ocr_ms=12.4,
            total_ms=18.2,
        )
        assert card.source_mode == "fts5_fallback"
        assert card.name == "Sellus Gravius"
        assert len(card.bullets) >= 2
    finally:
        store.close()


@pytest.mark.asyncio
async def test_model_router_offline_returns_none_without_hanging(tmp_path: Path):
    # Point to closed localhost port with enabled=True to verify fast deterministic timeout
    router = ModelRouter(
        ModelRouterConfig(
            enabled=True,
            base_url="http://127.0.0.1:59999/v1",
            timeout_seconds=0.4,
        )
    )
    store = MemoryStore(tmp_path / "offline.db")
    try:
        store.seed_demo_data()
        ctx = store.search_entity_context("Jiub", "Jiub: Wake up!", "Morrowind")
        res = await router.synthesize_who_is_card(
            speaker_name="Jiub",
            raw_ocr_text="Jiub: Wake up!",
            active_window="Morrowind",
            context=ctx,
        )
        assert res is None
    finally:
        await router.close()
        store.close()


def test_websocket_who_is_hold_lifecycle(tmp_path: Path):
    cfg = AppConfig(
        storage=StorageConfig(db_path=str(tmp_path / "ws_test.db"), seed_demo_data=True),
        artifacts=ArtifactsConfig(output_dir=str(tmp_path / "artifacts"), copy_to_clipboard=False),
        model_router=ModelRouterConfig(
            enabled=False,
            base_url="http://127.0.0.1:59999/v1",
            timeout_seconds=0.25,
        ),
    )
    app = create_app(config=cfg, enable_hotkeys=False)

    banner = _render_subtitle_banner("Hans Capon: Henry, stay sharp on the road to Trosky!")
    buf = io.BytesIO()
    banner.save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        with client.websocket_connect("/ws") as ws:
            status_msg = ws.receive_json()
            assert status_msg["type"] == "status"
            assert status_msg["payload"]["connected"] is True

            # Hold start with OCR image payload
            resp_start = client.post(
                "/api/query",
                json={
                    "source": "hotkey",
                    "intent": "who_is_hold_start",
                    "image_b64": img_b64,
                    "active_window": "Kingdom Come: Deliverance II",
                },
            )
            assert resp_start.status_code == 200
            show_msg = ws.receive_json()
            assert show_msg["type"] == "card_show"
            assert show_msg["payload"]["name"] == "Hans Capon"
            assert show_msg["payload"]["source_mode"] in {"fts5_fallback", "ocr_only"}

            # Hold end
            resp_end = client.post(
                "/api/query",
                json={"source": "hotkey", "intent": "who_is_hold_end"},
            )
            assert resp_end.status_code == 200
            hide_msg = ws.receive_json()
            assert hide_msg["type"] == "card_hide"


def test_win32_click_through_window_styles():
    root = tk.Tk()
    try:
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.9)
        root.geometry("200x100+10+10")
        root.update_idletasks()
        hwnd = get_top_level_hwnd(root.winfo_id())
        applied = apply_click_through_styles(hwnd)
        readback = int(_user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
        for flag in (WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_TOPMOST, WS_EX_NOACTIVATE):
            assert applied & flag == flag
            assert readback & flag == flag
        assert (readback & CLICK_THROUGH_EXSTYLE) == CLICK_THROUGH_EXSTYLE
    finally:
        root.destroy()
