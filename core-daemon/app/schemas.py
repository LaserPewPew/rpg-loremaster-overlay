"""Standardized data schemas for EventDispatcher, MemoryStore, and WebSocket UI messages."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class IntentType(str, Enum):
    """Supported dispatcher intents across Stage 1-3 & Scene Artifact workflows."""

    WHO_IS_HOLD_START = "who_is_hold_start"
    WHO_IS_HOLD_END = "who_is_hold_end"
    CAPTURE_ARTIFACT = "capture_artifact"
    CALIBRATE_PROFILE = "calibrate_profile"
    RECAP_HOLD_START = "recap_hold_start"
    RECAP_HOLD_END = "recap_hold_end"
    SPOTLIGHT_QUERY = "spotlight_query"
    PASSIVE_CAPTURE = "passive_capture"


class QueryPayload(BaseModel):
    """Unified event bus payload accepted by EventDispatcher."""

    source: Literal["hotkey", "voice", "ui", "api", "timer"] = "hotkey"
    intent: IntentType
    text: str | None = None
    image_b64: str | None = None
    active_window: str | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class NpcCardData(BaseModel):
    """Structured NPC dossier payload rendered in the top-right overlay card."""

    name: str
    status: str = "Unknown character"
    bullets: list[str] = Field(default_factory=list)
    game_title: str = ""
    speaker_detected: str | None = None
    ocr_excerpt: str = ""
    source_mode: Literal["llm", "fts5_fallback", "ocr_only"] = "fts5_fallback"
    ocr_ms: float = 0.0
    total_ms: float = 0.0


class OverlayMessage(BaseModel):
    """WebSocket message envelope sent from Python Core Daemon to Overlay UI."""

    type: Literal[
        "card_loading",
        "card_show",
        "card_hide",
        "toast",
        "recap_show",
        "recap_hide",
        "spotlight_answer",
        "status",
    ]
    payload: dict[str, Any] = Field(default_factory=dict)


class EventRecord(BaseModel):
    """Chronological raw event record stored in SQLite."""

    id: int | None = None
    timestamp: str
    active_window_title: str
    phash: str
    speaker_name: str | None = None
    raw_text: str
    is_summarized: bool = False


class EntityDossier(BaseModel):
    """Entity dossier record from SQLite."""

    id: int
    game_title: str
    entity_name: str
    aliases: str
    status: str
    summary_points: list[str]
    updated_at: str


class ContextSearchResult(BaseModel):
    """Combined FTS5 retrieval result for an NPC / subtitle frame."""

    dossiers: list[EntityDossier] = Field(default_factory=list)
    recent_events: list[EventRecord] = Field(default_factory=list)
    inferred_game: str = ""


class SceneArtifactRecord(BaseModel):
    """Persisted Scene Artifact record queued for Antigravity chat or batch worker."""

    id: int | None = None
    artifact_uid: str
    timestamp: str
    game_title: str
    active_window_title: str
    profile_name: str
    trigger_source: str
    phash: str
    speaker_name: str | None = None
    ocr_text: str = ""
    artifact_dir: str
    collage_path: str
    markdown_path: str
    processing_status: Literal["pending", "processed", "skipped"] = "pending"
    processed_at: str | None = None
    analysis_notes: str = ""


class DossierUpsertItem(BaseModel):
    """Single NPC/entity dossier payload imported back into SQLite FTS5."""

    game_title: str
    entity_name: str
    status: str
    summary_points: list[str] = Field(default_factory=list)
    aliases: str = ""


class DossierImportRequest(BaseModel):
    """Batch import payload from Antigravity or a deferred background worker."""

    dossiers: list[DossierUpsertItem] = Field(default_factory=list)
    mark_artifacts_processed: list[str] = Field(default_factory=list)
    analysis_notes: str = ""


class ProfileUpsertRequest(BaseModel):
    """Payload for creating/updating a game ROI CropProfile via API or calibrator."""

    profile_name: str
    window_match: list[str] = Field(default_factory=list)
    character: tuple[float, float, float, float] = (0.25, 0.12, 0.75, 0.72)
    dialogue: tuple[float, float, float, float] = (0.05, 0.64, 0.95, 0.96)
    environment: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 0.85)
    sync_subtitle_crop: bool = False
