"""Tests for ROI Profile Calibrator helpers, combo hotkeys, config persistence, and /api/profiles."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.calibrator import normalize_rect, suggest_profile_from_window
from app.config import AppConfig, CropProfile, load_config, save_crop_profile
from app.hotkeys import resolve_vk_codes
from app.main import create_app


def test_resolve_vk_codes_supports_ctrl_tilde_combo():
    bindings = resolve_vk_codes(["ctrl+~", "ctrl+grave", "f8", "mouse4"])
    assert bindings == [
        ("ctrl+~", (0x11, 0xC0)),
        ("ctrl+grave", (0x11, 0xC0)),
        ("f8", (0x77,)),
        ("mouse4", (0x05,)),
    ]


def test_normalize_rect_and_suggest_profile():
    rect = normalize_rect(960, 540, 192, 108, width=1920, height=1080)
    assert rect == (0.1, 0.1, 0.5, 0.5)

    # Clamping & minimum span
    tiny = normalize_rect(-10, -10, -5, -5, width=1000, height=1000)
    assert tiny == (0.0, 0.0, 0.01, 0.01)

    slug, matches = suggest_profile_from_window("Kingdom Come: Deliverance II - DX12")
    assert slug == "kingdom_come_deliverance_ii"
    assert matches == ["kingdom come: deliverance ii"]


def test_save_crop_profile_persists_and_optionally_syncs_subtitle_crop(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    prof = CropProfile(
        window_match=["baldurs gate 3", "bg3"],
        character=(0.2, 0.1, 0.7, 0.75),
        dialogue=(0.15, 0.7, 0.85, 0.95),
        environment=(0.0, 0.0, 1.0, 0.85),
    )

    save_crop_profile("bg3", prof, config_path=cfg_path, sync_subtitle_crop=False)
    loaded = load_config(cfg_path)
    assert "bg3" in loaded.artifacts.profiles
    assert loaded.artifacts.profiles["bg3"].dialogue == (0.15, 0.7, 0.85, 0.95)
    # Default subtitle_crop_ratio unchanged when sync_subtitle_crop=False
    assert loaded.capture.subtitle_crop_ratio == (0.05, 0.66, 0.95, 0.96)

    save_crop_profile("bg3", prof, config_path=cfg_path, sync_subtitle_crop=True)
    loaded_synced = load_config(cfg_path)
    assert loaded_synced.capture.subtitle_crop_ratio == (0.15, 0.7, 0.85, 0.95)


def test_profiles_api_upsert_hot_reloads_and_syncs(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.storage.db_path = str(tmp_path / "test.db")
    cfg.storage.seed_demo_data = False
    cfg.artifacts.output_dir = str(tmp_path / "artifacts")

    app = create_app(cfg, enable_hotkeys=False, config_path=cfg_path)
    with TestClient(app) as client:
        resp = client.post(
            "/api/profiles",
            json={
                "profile_name": "cyberpunk",
                "window_match": ["cyberpunk 2077"],
                "character": [0.3, 0.1, 0.7, 0.7],
                "dialogue": [0.12, 0.72, 0.88, 0.94],
                "environment": [0.0, 0.0, 1.0, 0.85],
                "sync_subtitle_crop": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["profile_name"] == "cyberpunk"
        assert body["sync_subtitle_crop"] is True

        # Verify in-memory hot-reload on running daemon
        assert "cyberpunk" in app.state.config.artifacts.profiles
        assert app.state.capturer.subtitle_crop_ratio == (0.12, 0.72, 0.88, 0.94)

        get_resp = client.get("/api/profiles")
        assert get_resp.status_code == 200
        data = get_resp.json()
        assert "cyberpunk" in data["profiles"]
        assert data["subtitle_crop_ratio"] == [0.12, 0.72, 0.88, 0.94]

        # Verify YAML persistence
        persisted = load_config(cfg_path)
        assert persisted.artifacts.profiles["cyberpunk"].window_match == ["cyberpunk 2077"]
        assert persisted.capture.subtitle_crop_ratio == (0.12, 0.72, 0.88, 0.94)
