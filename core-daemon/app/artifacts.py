"""Scene Artifact builder: multi-ROI labeled collage, Markdown/JSON packet, clipboard & queue."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import uuid
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import imagehash
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .config import ArtifactsConfig, CropProfile
from .db import MemoryStore, infer_game_title
from .schemas import ContextSearchResult, SceneArtifactRecord

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def _slugify_game(game_title: str) -> str:
    slug = _SLUG_RE.sub("_", (game_title or "unknown_game").lower()).strip("_")
    return slug[:48] or "unknown_game"


def resolve_crop_profile(active_window: str, config: ArtifactsConfig) -> tuple[str, CropProfile]:
    """Select the matching ROI CropProfile by active window title substrings."""
    lowered = (active_window or "").lower()
    if lowered:
        for name, profile in config.profiles.items():
            if any(needle.lower() in lowered for needle in profile.window_match):
                return name, profile
    if "default" in config.profiles:
        return "default", config.profiles["default"]
    first_name, first_profile = next(iter(config.profiles.items()))
    return first_name, first_profile


def crop_by_ratio(image: Image.Image, ratio: tuple[float, float, float, float]) -> Image.Image:
    """Safely crop a PIL Image using normalized [left, top, right, bottom] ratios."""
    width, height = image.size
    x1 = max(0, min(width - 1, int(width * ratio[0])))
    y1 = max(0, min(height - 1, int(height * ratio[1])))
    x2 = max(x1 + 1, min(width, int(width * ratio[2])))
    y2 = max(y1 + 1, min(height, int(height * ratio[3])))
    return image.crop((x1, y1, x2, y2))


def is_phash_duplicate(new_phash: str, prev_phash: str | None, threshold: int) -> bool:
    """Return True if two perceptual hashes are within the Hamming distance threshold."""
    if not new_phash or not prev_phash:
        return False
    try:
        dist = imagehash.hex_to_hash(new_phash) - imagehash.hex_to_hash(prev_phash)
        return int(dist) <= threshold
    except Exception:
        return False


def _load_ui_font(size: int = 16) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\arialbd.ttf"):
        if os.path.exists(candidate):
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _paste_panel(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    panel_img: Image.Image,
    *,
    box: tuple[int, int, int, int],
    label: str,
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont,
) -> None:
    """Draw a bordered, labeled zone and fit panel_img inside it preserving aspect ratio."""
    x1, y1, x2, y2 = box
    header_h = 28
    pad = 6

    draw.rectangle([x1, y1, x2, y2], fill=(18, 21, 29), outline=(66, 72, 88), width=1)
    draw.rectangle([x1, y1, x2, y1 + header_h], fill=(28, 32, 44))
    draw.text((x1 + 10, y1 + 5), label, fill=(224, 185, 115), font=font)

    inner_w = max(16, (x2 - x1) - pad * 2)
    inner_h = max(16, (y2 - y1) - header_h - pad * 2)
    fitted = ImageOps.contain(panel_img.convert("RGB"), (inner_w, inner_h), Image.Resampling.LANCZOS)

    paste_x = x1 + pad + (inner_w - fitted.width) // 2
    paste_y = y1 + header_h + pad + (inner_h - fitted.height) // 2
    canvas.paste(fitted, (paste_x, paste_y))


def build_labeled_collage(
    character_img: Image.Image,
    dialogue_img: Image.Image,
    env_img: Image.Image,
    *,
    max_width: int = 1280,
) -> Image.Image:
    """Compose a compact, token-efficient 3-zone RPG Scene Artifact collage."""
    margin = 12
    gap = 10
    canvas_w = max(640, max_width)
    top_h = int(canvas_w * 0.34)
    bot_h = int(canvas_w * 0.25)
    canvas_h = margin * 2 + top_h + gap + bot_h

    left_w = int((canvas_w - margin * 2 - gap) * 0.40)
    right_x = margin + left_w + gap
    bot_y = margin + top_h + gap

    canvas = Image.new("RGB", (canvas_w, canvas_h), (14, 16, 22))
    draw = ImageDraw.Draw(canvas)
    font = _load_ui_font(15)

    _paste_panel(
        canvas,
        draw,
        character_img,
        box=(margin, margin, margin + left_w, margin + top_h),
        label="[CHARACTER / NPC]",
        font=font,
    )
    _paste_panel(
        canvas,
        draw,
        env_img,
        box=(right_x, margin, canvas_w - margin, margin + top_h),
        label="[ENVIRONMENT / SCENE]",
        font=font,
    )
    _paste_panel(
        canvas,
        draw,
        dialogue_img,
        box=(margin, bot_y, canvas_w - margin, bot_y + bot_h),
        label="[DIALOGUE / UI]",
        font=font,
    )
    return canvas


def copy_text_to_clipboard(text: str) -> bool:
    """Safely copy UTF-16 text to the Windows clipboard without blocking or raising."""
    if not text:
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL

    raw = (text + "\x00").encode("utf-16-le")
    opened = False
    h_mem = None
    try:
        if not user32.OpenClipboard(None):
            return False
        opened = True
        user32.EmptyClipboard()
        h_mem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(raw))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, raw, len(raw))
        finally:
            kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(_CF_UNICODETEXT, h_mem):
            return False
        # Clipboard owns h_mem after a successful SetClipboardData call.
        h_mem = None
        return True
    except Exception as exc:
        logger.debug("Clipboard copy skipped (%s).", exc)
        return False
    finally:
        if h_mem:
            kernel32.GlobalFree(h_mem)
        if opened:
            user32.CloseClipboard()


@dataclass(slots=True)
class ArtifactBuildOutput:
    """Result of building and persisting a Scene Artifact."""

    record: SceneArtifactRecord
    skipped_duplicate: bool = False
    clipboard_copied: bool = False
    build_ms: float = 0.0


class SceneArtifactBuilder:
    """Builds 3-zone RPG collages, Markdown/JSON artifacts, and updates SQLite + LATEST.md."""

    def __init__(
        self,
        *,
        output_dir: Path,
        config: ArtifactsConfig,
        store: MemoryStore,
        server_host: str = "127.0.0.1",
        server_port: int = 8765,
    ) -> None:
        self.output_dir = output_dir
        self.config = config
        self.store = store
        self.server_host = server_host
        self.server_port = server_port
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _render_markdown(
        self,
        *,
        artifact_uid: str,
        timestamp: str,
        game_title: str,
        active_window: str,
        profile_name: str,
        trigger_source: str,
        phash: str,
        speaker_name: str | None,
        raw_ocr_text: str,
        context: ContextSearchResult,
        saved_crops: dict[str, str],
        collage_path: Path,
    ) -> str:
        dossiers_md = []
        for d in context.dossiers[:5]:
            pts = "\n".join(f"  - {p}" for p in d.summary_points)
            dossiers_md.append(f"- **{d.entity_name}** (`{d.status}`)\n{pts}")
        events_md = [
            f"- `[{ev.timestamp}]` **{ev.speaker_name or 'log'}**: {ev.raw_text}"
            for ev in context.recent_events[:5]
        ]

        crop_lines = [f"- Collage: `{collage_path}`"]
        for label, path_str in saved_crops.items():
            crop_lines.append(f"- Crop `{label}`: `{path_str}`")

        import_template = json.dumps(
            {
                "dossiers": [
                    {
                        "game_title": game_title or "Unknown Game",
                        "entity_name": speaker_name or "NPC Name",
                        "aliases": "",
                        "status": "Brief role and visual traits",
                        "summary_points": [
                            "Fact 1 from current scene and visual appearance",
                            "Fact 2 about quest/agreement (no spoilers)",
                        ],
                    }
                ],
                "mark_artifacts_processed": [artifact_uid],
                "analysis_notes": "Processed via Scene Artifact analysis",
            },
            ensure_ascii=False,
            indent=2,
        )

        return (
            f"# RPG Scene Artifact `{artifact_uid}`\n\n"
            f"- **Game:** `{game_title or 'Unknown'}` (window: `{active_window or '-'}`)\n"
            f"- **Profile:** `{profile_name}` | **Trigger:** `{trigger_source}`\n"
            f"- **Timestamp (UTC):** `{timestamp}` | **pHash:** `{phash}`\n"
            f"- **Detected Speaker (WinRT OCR):** `{speaker_name or 'not detected'}`\n\n"
            f"## Visual Files\n"
            f"![Scene Collage]({collage_path.name})\n"
            + "\n".join(crop_lines)
            + "\n\n## Dialogue / UI OCR Text\n"
            f"```text\n{raw_ocr_text or '(no OCR text recognized)'}\n```\n\n"
            f"## Existing Local Player Memory (SQLite FTS5)\n"
            f"{chr(10).join(dossiers_md) if dossiers_md else '- (no matching NPC dossiers yet)'}\n\n"
            f"### Recent Matching Events\n"
            f"{chr(10).join(events_md) if events_md else '- (no matching event logs)'}\n\n"
            f"## Instructions for VLM / Antigravity Analysis (No Spoilers)\n"
            f"1. Inspect `[CHARACTER / NPC]`, `[ENVIRONMENT / SCENE]`, and `[DIALOGUE / UI]` in `collage.jpg`.\n"
            f"2. Use ONLY this artifact and the player's local FTS5 records above — never spoil unreached plot twists.\n"
            f"3. Summarize who the character is (including visual traits), where the scene happens, and what to do next.\n"
            f"4. Import the updated dossier back into `POST http://{self.server_host}:{self.server_port}/api/dossiers/import`:\n\n"
            f"```json\n{import_template}\n```\n"
        )

    def _update_latest_index(self, latest: SceneArtifactRecord) -> None:
        pending = self.store.list_artifacts(status="pending", limit=10)
        rows = [
            f"| `{item.artifact_uid}` | `{item.game_title}` | `{item.speaker_name or '-'}` | `{item.markdown_path}` |"
            for item in pending
        ]
        content = (
            "# Latest RPG Scene Artifact\n\n"
            f"- **Latest UID:** `{latest.artifact_uid}`\n"
            f"- **Game:** `{latest.game_title}` (`{latest.profile_name}`)\n"
            f"- **Speaker:** `{latest.speaker_name or '-'}`\n"
            f"- **Markdown:** `{latest.markdown_path}`\n"
            f"- **Collage:** `{latest.collage_path}`\n\n"
            "## Quick Prompt for Antigravity\n"
            "```text\n"
            f"Inspect scene artifact {latest.markdown_path} and collage {latest.collage_path}. "
            "Without spoilers, summarize who this character is (including visual appearance), what is happening, "
            "and import the updated dossier into SQLite via POST /api/dossiers/import.\n"
            "```\n\n"
            "## Pending Artifacts Queue\n"
            "| Artifact UID | Game | Speaker | Path |\n"
            "|---|---|---|---|\n"
            + ("\n".join(rows) if rows else "| - | - | - | (empty) |")
            + "\n"
        )
        (self.output_dir / "LATEST.md").write_text(content, encoding="utf-8")

    def create_artifact(
        self,
        *,
        fullscreen_image: Image.Image,
        fullscreen_phash: str,
        active_window: str,
        trigger_source: str,
        speaker_name: str | None,
        raw_ocr_text: str,
        context: ContextSearchResult,
        deduplicate: bool = False,
        copy_clipboard: bool = False,
    ) -> ArtifactBuildOutput:
        """Crop 3 ROIs, build collage, save artifact.md + manifest.json, and enqueue in SQLite."""
        game_title = context.inferred_game or infer_game_title(active_window) or "Unknown Game"

        if deduplicate:
            prev_phash = self.store.get_last_artifact_phash(game_title)
            if is_phash_duplicate(
                fullscreen_phash,
                prev_phash,
                self.config.dedup_phash_threshold,
            ):
                dummy = SceneArtifactRecord(
                    artifact_uid="duplicate_skipped",
                    timestamp=datetime.now(timezone.utc).isoformat(),
                    game_title=game_title,
                    active_window_title=active_window,
                    profile_name="default",
                    trigger_source=trigger_source,
                    phash=fullscreen_phash,
                    speaker_name=speaker_name,
                    ocr_text=raw_ocr_text,
                    artifact_dir="",
                    collage_path="",
                    markdown_path="",
                    processing_status="skipped",
                )
                return ArtifactBuildOutput(record=dummy, skipped_duplicate=True)

        now = datetime.now(timezone.utc)
        timestamp_iso = now.isoformat()
        artifact_uid = f"{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        profile_name, profile = resolve_crop_profile(active_window, self.config)

        char_img = crop_by_ratio(fullscreen_image, profile.character)
        dial_img = crop_by_ratio(fullscreen_image, profile.dialogue)
        env_img = crop_by_ratio(fullscreen_image, profile.environment)

        collage = build_labeled_collage(
            char_img,
            dial_img,
            env_img,
            max_width=self.config.collage_max_width,
        )

        game_dir = self.output_dir / _slugify_game(game_title) / artifact_uid
        game_dir.mkdir(parents=True, exist_ok=True)

        collage_path = game_dir / "collage.jpg"
        collage.save(collage_path, format="JPEG", quality=self.config.jpeg_quality)

        saved_crops: dict[str, str] = {}
        if self.config.save_individual_crops:
            for crop_name, crop_img in (
                ("character", char_img),
                ("dialogue", dial_img),
                ("environment", env_img),
            ):
                crop_file = game_dir / f"{crop_name}.jpg"
                crop_img.convert("RGB").save(crop_file, format="JPEG", quality=self.config.jpeg_quality)
                saved_crops[crop_name] = str(crop_file)

        md_path = game_dir / "artifact.md"
        manifest_path = game_dir / "manifest.json"

        md_text = self._render_markdown(
            artifact_uid=artifact_uid,
            timestamp=timestamp_iso,
            game_title=game_title,
            active_window=active_window,
            profile_name=profile_name,
            trigger_source=trigger_source,
            phash=fullscreen_phash,
            speaker_name=speaker_name,
            raw_ocr_text=raw_ocr_text,
            context=context,
            saved_crops=saved_crops,
            collage_path=collage_path,
        )
        md_path.write_text(md_text, encoding="utf-8")

        manifest_data = {
            "artifact_uid": artifact_uid,
            "timestamp": timestamp_iso,
            "game_title": game_title,
            "active_window_title": active_window,
            "profile_name": profile_name,
            "trigger_source": trigger_source,
            "phash": fullscreen_phash,
            "speaker_name": speaker_name,
            "ocr_text": raw_ocr_text,
            "collage_path": str(collage_path),
            "markdown_path": str(md_path),
            "crops": saved_crops,
            "matched_dossier_ids": [d.id for d in context.dossiers],
            "processing_status": "pending",
        }
        manifest_path.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8")

        record = self.store.save_artifact_record(
            SceneArtifactRecord(
                artifact_uid=artifact_uid,
                timestamp=timestamp_iso,
                game_title=game_title,
                active_window_title=active_window,
                profile_name=profile_name,
                trigger_source=trigger_source,
                phash=fullscreen_phash,
                speaker_name=speaker_name,
                ocr_text=raw_ocr_text,
                artifact_dir=str(game_dir),
                collage_path=str(collage_path),
                markdown_path=str(md_path),
                processing_status="pending",
            )
        )

        if raw_ocr_text.strip():
            self.store.log_event(
                raw_text=raw_ocr_text,
                active_window_title=active_window or game_title,
                phash=fullscreen_phash,
                speaker_name=speaker_name,
                timestamp=timestamp_iso,
            )

        self._update_latest_index(record)

        clipboard_copied = False
        if copy_clipboard and self.config.copy_to_clipboard:
            prompt_snippet = (
                f"Analyze RPG scene artifact {md_path} (collage: {collage_path}) without spoilers "
                f"and import updated dossiers to http://{self.server_host}:{self.server_port}/api/dossiers/import"
            )
            clipboard_copied = copy_text_to_clipboard(prompt_snippet)

        return ArtifactBuildOutput(
            record=record,
            skipped_duplicate=False,
            clipboard_copied=clipboard_copied,
        )
