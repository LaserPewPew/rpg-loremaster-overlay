"""Integration tests for Scene Artifact generation, crop profiles, pHash dedup, and dossier import."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

CORE_DIR = Path(__file__).resolve().parents[1]
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from app.artifacts import SceneArtifactBuilder, is_phash_duplicate, resolve_crop_profile
from app.config import AppConfig, ArtifactsConfig, ModelRouterConfig, StorageConfig
from app.db import MemoryStore
from app.main import create_app


def _render_rpg_scene(subtitle_text: str, accent: tuple[int, int, int] = (180, 120, 60)) -> Image.Image:
    """Create a synthetic 1280x720 RPG frame with distinct environment, character, and dialogue zones."""
    img = Image.new("RGB", (1280, 720), (24, 34, 48))
    draw = ImageDraw.Draw(img)

    # Environment horizon & castle silhouette
    draw.rectangle([0, 0, 1280, 260], fill=(38, 56, 82))
    draw.rectangle([900, 120, 1180, 380], fill=(55, 62, 74))

    # Character figure in center ROI
    draw.ellipse([540, 130, 680, 270], fill=(210, 175, 140))
    draw.rectangle([500, 270, 720, 500], fill=accent)

    # Dialogue box in bottom third ROI
    draw.rectangle([80, 500, 1200, 690], fill=(12, 14, 20), outline=(212, 175, 108), width=2)
    font = None
    for candidate in (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf"):
        if os.path.exists(candidate):
            font = ImageFont.truetype(candidate, 30)
            break
    if font is None:
        font = ImageFont.load_default()
    draw.text((110, 555), subtitle_text, fill=(245, 240, 225), font=font)
    return img


def test_resolve_crop_profile_variants():
    cfg = ArtifactsConfig()
    assert resolve_crop_profile("The Elder Scrolls III: Morrowind", cfg)[0] == "morrowind"
    assert resolve_crop_profile("OpenMW 0.49", cfg)[0] == "morrowind"
    assert resolve_crop_profile("Kingdom Come: Deliverance II", cfg)[0] == "kcd2"
    assert resolve_crop_profile("Banquet for Fools", cfg)[0] == "banquet_for_fools"
    assert resolve_crop_profile("Notepad", cfg)[0] == "default"


def test_scene_artifact_generation_and_latest_index(tmp_path: Path):
    store = MemoryStore(tmp_path / "artifacts_test.db")
    cfg = ArtifactsConfig(
        output_dir=str(tmp_path / "artifacts"),
        save_individual_crops=True,
        copy_to_clipboard=False,
    )
    builder = SceneArtifactBuilder(
        output_dir=tmp_path / "artifacts",
        config=cfg,
        store=store,
    )

    try:
        scene = _render_rpg_scene("Caius Cosades: Gather reports from agents in Balmora.")
        ctx = store.search_entity_context("Caius Cosades", "Balmora", "Morrowind")
        out = builder.create_artifact(
            fullscreen_image=scene,
            fullscreen_phash="a1b2c3d4e5f60718",
            active_window="The Elder Scrolls III: Morrowind",
            trigger_source="hotkey:manual",
            speaker_name="Caius Cosades",
            raw_ocr_text="Caius Cosades: Gather reports from agents in Balmora.",
            context=ctx,
            deduplicate=False,
            copy_clipboard=False,
        )

        rec = out.record
        assert rec.profile_name == "morrowind"
        assert rec.game_title == "Morrowind"
        assert rec.processing_status == "pending"

        art_dir = Path(rec.artifact_dir)
        assert (art_dir / "collage.jpg").exists()
        assert (art_dir / "character.jpg").exists()
        assert (art_dir / "dialogue.jpg").exists()
        assert (art_dir / "environment.jpg").exists()
        assert Path(rec.markdown_path).exists()
        assert (art_dir / "manifest.json").exists()

        collage = Image.open(rec.collage_path)
        assert collage.width == 1280
        assert collage.height > 400

        manifest = json.loads((art_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["artifact_uid"] == rec.artifact_uid
        assert manifest["processing_status"] == "pending"

        latest_md = (tmp_path / "artifacts" / "LATEST.md").read_text(encoding="utf-8")
        assert rec.artifact_uid in latest_md
        assert "Morrowind" in latest_md
    finally:
        store.close()


def test_passive_capture_phash_deduplication_vs_manual_capture(tmp_path: Path):
    cfg = AppConfig(
        storage=StorageConfig(db_path=str(tmp_path / "dedup.db"), seed_demo_data=False),
        artifacts=ArtifactsConfig(
            output_dir=str(tmp_path / "artifacts"),
            copy_to_clipboard=False,
            dedup_phash_threshold=6,
        ),
        model_router=ModelRouterConfig(enabled=False),
    )
    app = create_app(config=cfg, enable_hotkeys=False)

    scene = _render_rpg_scene("Blacksmith Radovan: Stop by the smithy in Tachov.")
    buf = io.BytesIO()
    scene.save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    with TestClient(app) as client:
        # 1) First passive F5 capture succeeds
        r1 = client.post(
            "/api/query",
            json={
                "source": "hotkey",
                "intent": "passive_capture",
                "image_b64": img_b64,
                "active_window": "Kingdom Come: Deliverance II",
            },
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "captured"

        # 2) Identical second passive F5 capture is deduplicated
        r2 = client.post(
            "/api/query",
            json={
                "source": "hotkey",
                "intent": "passive_capture",
                "image_b64": img_b64,
                "active_window": "Kingdom Come: Deliverance II",
            },
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate_skipped"
        assert is_phash_duplicate(r2.json()["phash"], r1.json()["artifact"]["phash"], 6)

        # 3) Explicit manual capture (F8) forces save even on identical frame
        r3 = client.post(
            "/api/query",
            json={
                "source": "hotkey",
                "intent": "capture_artifact",
                "image_b64": img_b64,
                "active_window": "Kingdom Come: Deliverance II",
            },
        )
        assert r3.status_code == 200
        assert r3.json()["status"] == "captured"


def test_end_to_end_artifact_capture_import_and_who_is_lookup(tmp_path: Path):
    cfg = AppConfig(
        storage=StorageConfig(db_path=str(tmp_path / "e2e.db"), seed_demo_data=True),
        artifacts=ArtifactsConfig(
            output_dir=str(tmp_path / "artifacts"),
            copy_to_clipboard=False,
        ),
        model_router=ModelRouterConfig(enabled=False),
    )
    app = create_app(config=cfg, enable_hotkeys=False)

    scene = _render_rpg_scene(
        "Lord Otto von Bergow: Find the missing supply cart near the old mill.",
        accent=(140, 40, 40),
    )
    buf = io.BytesIO()
    scene.save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            status_msg = ws.receive_json()
            assert status_msg["type"] == "status"

            # 1) Trigger manual artifact capture
            cap_resp = client.post(
                "/api/artifacts/capture",
                json={
                    "source": "hotkey",
                    "intent": "capture_artifact",
                    "image_b64": img_b64,
                    "active_window": "Kingdom Come: Deliverance II",
                },
            )
            assert cap_resp.status_code == 200
            cap_data = cap_resp.json()
            assert cap_data["status"] == "captured"
            uid = cap_data["artifact"]["artifact_uid"]
            assert cap_data["artifact"]["profile_name"] == "kcd2"

            toast_msg = ws.receive_json()
            assert toast_msg["type"] == "toast"
            assert toast_msg["payload"]["artifact_uid"] == uid

            # 2) Verify artifact is in pending queue
            pending_resp = client.get("/api/artifacts", params={"status": "pending"})
            assert pending_resp.status_code == 200
            pending_uids = [item["artifact_uid"] for item in pending_resp.json()["items"]]
            assert uid in pending_uids

            # 3) Simulate Antigravity / batch worker importing synthesized dossier back into SQLite
            import_resp = client.post(
                "/api/dossiers/import",
                json={
                    "dossiers": [
                        {
                            "game_title": "Kingdom Come: Deliverance II",
                            "entity_name": "Lord Otto von Bergow",
                            "aliases": "Von Bergow, Otto von Bergow",
                            "status": "Lord of Trosky Castle (in crimson doublet)",
                            "summary_points": [
                                "Asked you to locate the missing supply cart near the old mill.",
                                "Recognizable by his dark crimson garments inside Trosky hall.",
                            ],
                        }
                    ],
                    "mark_artifacts_processed": [uid],
                    "analysis_notes": "Imported from scene artifact collage",
                },
            )
            assert import_resp.status_code == 200
            assert import_resp.json() == {
                "status": "ok",
                "upserted_dossiers": 1,
                "marked_artifacts": 1,
            }

            # Verify artifact moved from pending to processed
            pending_after = client.get("/api/artifacts", params={"status": "pending"}).json()["items"]
            assert all(item["artifact_uid"] != uid for item in pending_after)
            processed_after = client.get("/api/artifacts", params={"status": "processed"}).json()["items"]
            assert any(item["artifact_uid"] == uid for item in processed_after)

            # 4) Hold-to-View ("Who is this?") instantly retrieves the imported dossier from FTS5
            who_resp = client.post(
                "/api/query",
                json={
                    "source": "hotkey",
                    "intent": "who_is_hold_start",
                    "text": "Lord Otto von Bergow: Any word on the mill cart?",
                    "active_window": "Kingdom Come: Deliverance II",
                },
            )
            assert who_resp.status_code == 200
            card_msg = ws.receive_json()
            assert card_msg["type"] == "card_show"
            assert card_msg["payload"]["name"] == "Lord Otto von Bergow"
            assert card_msg["payload"]["source_mode"] == "fts5_fallback"
            assert "crimson doublet" in card_msg["payload"]["status"]
