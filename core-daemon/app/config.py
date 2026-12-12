"""Configuration loader and Pydantic validation for config.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


class ServerConfig(BaseModel):
    """HTTP/WebSocket server settings."""

    host: str = "127.0.0.1"
    port: int = 8765


class StorageConfig(BaseModel):
    """SQLite storage settings."""

    db_path: str = "data/loremaster.db"
    seed_demo_data: bool = True

    def resolve_db_path(self, root_dir: Path = PROJECT_ROOT) -> Path:
        path = Path(self.db_path)
        return path if path.is_absolute() else (root_dir / path)


class CaptureConfig(BaseModel):
    """Screen capture and deduplication settings."""

    backend: Literal["auto", "bettercam", "mss"] = "auto"
    subtitle_crop_ratio: tuple[float, float, float, float] = (0.05, 0.66, 0.95, 0.96)
    phash_threshold: int = 6


class OcrConfig(BaseModel):
    """Native WinRT OCR settings."""

    language: str = "auto"
    max_latency_ms: int = 100


class ModelRouterConfig(BaseModel):
    """OpenAI-compatible LLM/VLM routing settings."""

    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: str = "ollama"
    api_key_env: str | None = None
    fast_text_model: str = "qwen2.5:14b"
    vlm_model: str = "qwen2.5:14b"
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = None
    timeout_seconds: float = 2.5
    temperature: float = 0.2
    max_tokens: int = 280


class CropProfile(BaseModel):
    """Normalized [left, top, right, bottom] screen ROI ratios for scene artifact collages."""

    window_match: list[str] = Field(default_factory=list)
    character: tuple[float, float, float, float] = (0.25, 0.12, 0.75, 0.72)
    dialogue: tuple[float, float, float, float] = (0.05, 0.64, 0.95, 0.96)
    environment: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 0.85)


def _default_crop_profiles() -> dict[str, CropProfile]:
    return {
        "default": CropProfile(),
        "morrowind": CropProfile(
            window_match=["morrowind", "openmw"],
            character=(0.22, 0.10, 0.72, 0.75),
            dialogue=(0.12, 0.50, 0.88, 0.96),
            environment=(0.0, 0.0, 1.0, 0.90),
        ),
        "kcd2": CropProfile(
            window_match=["kingdom come", "kcd2"],
            character=(0.28, 0.08, 0.72, 0.76),
            dialogue=(0.08, 0.68, 0.92, 0.97),
            environment=(0.0, 0.0, 1.0, 0.85),
        ),
        "banquet_for_fools": CropProfile(
            window_match=["banquet for fools"],
            character=(0.05, 0.15, 0.68, 0.82),
            dialogue=(0.10, 0.62, 0.90, 0.96),
            environment=(0.0, 0.0, 1.0, 0.88),
        ),
    }


class ArtifactsConfig(BaseModel):
    """Scene artifact collage, persistence, and clipboard settings."""

    output_dir: str = "artifacts"
    save_individual_crops: bool = True
    collage_max_width: int = 1280
    jpeg_quality: int = 88
    dedup_phash_threshold: int = 6
    copy_to_clipboard: bool = True
    profiles: dict[str, CropProfile] = Field(default_factory=_default_crop_profiles)

    def resolve_output_dir(self, root_dir: Path = PROJECT_ROOT) -> Path:
        path = Path(self.output_dir)
        return path if path.is_absolute() else (root_dir / path)


class HotkeysConfig(BaseModel):
    """Global hotkey bindings."""

    who_is_this: list[str] = Field(default_factory=lambda: ["mouse4", "f13", "f9"])
    capture_artifact: list[str] = Field(default_factory=lambda: ["f8", "f14"])
    calibrate_profile: list[str] = Field(default_factory=lambda: ["ctrl+~"])
    recap: str = "alt+j"
    spotlight: str = "alt+space"
    quicksave: str = "f5"
    poll_hz: int = 60


class AppConfig(BaseModel):
    """Root application configuration."""

    server: ServerConfig = Field(default_factory=ServerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    ocr: OcrConfig = Field(default_factory=OcrConfig)
    model_router: ModelRouterConfig = Field(default_factory=ModelRouterConfig)
    artifacts: ArtifactsConfig = Field(default_factory=ArtifactsConfig)
    hotkeys: HotkeysConfig = Field(default_factory=HotkeysConfig)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load and validate configuration from YAML, falling back to defaults if missing."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        return AppConfig()
    raw_data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(raw_data)


def save_crop_profile(
    profile_name: str,
    profile: CropProfile,
    *,
    config_path: str | Path | None = None,
    sync_subtitle_crop: bool = False,
) -> Path:
    """Persist a CropProfile into config.yaml, optionally syncing capture.subtitle_crop_ratio."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    else:
        raw = {}

    artifacts_section = raw.setdefault("artifacts", {})
    profiles_section = artifacts_section.setdefault("profiles", {})
    profiles_section[profile_name] = {
        "window_match": list(profile.window_match),
        "character": [round(float(v), 3) for v in profile.character],
        "dialogue": [round(float(v), 3) for v in profile.dialogue],
        "environment": [round(float(v), 3) for v in profile.environment],
    }

    if sync_subtitle_crop:
        capture_section = raw.setdefault("capture", {})
        capture_section["subtitle_crop_ratio"] = [round(float(v), 3) for v in profile.dialogue]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path
