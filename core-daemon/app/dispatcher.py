"""Unified EventDispatcher bus handling QueryPayload events and WebSocket broadcasts."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import WebSocket
from PIL import Image

from .artifacts import SceneArtifactBuilder, crop_by_ratio, resolve_crop_profile
from .capture import ScreenCapturer, get_active_window_title
from .config import ArtifactsConfig
from .db import MemoryStore
from .ocr import WinRTOcrEngine, extract_speaker_and_dialogue
from .router import ModelRouter, build_deterministic_fallback_card
from .schemas import IntentType, OverlayMessage, QueryPayload

logger = logging.getLogger(__name__)


class EventDispatcher:
    """Central asynchronous event bus decoupling triggers (hotkeys/voice/API) from UI and LLM."""

    def __init__(
        self,
        *,
        store: MemoryStore,
        capturer: ScreenCapturer,
        ocr: WinRTOcrEngine,
        router: ModelRouter,
        artifact_builder: SceneArtifactBuilder | None = None,
        artifacts_config: ArtifactsConfig | None = None,
    ) -> None:
        self.store = store
        self.capturer = capturer
        self.ocr = ocr
        self.router = router
        self.artifact_builder = artifact_builder
        self.artifacts_config = artifacts_config or ArtifactsConfig()
        self._clients: set[WebSocket] = set()
        self._clients_lock = asyncio.Lock()
        self._hold_active = False
        self._active_task: asyncio.Task[Any] | None = None
        self._last_message: OverlayMessage | None = None
        self._calibrator_proc: subprocess.Popen[bytes] | None = None

    async def register_client(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._clients_lock:
            self._clients.add(ws)
        await ws.send_text(
            OverlayMessage(
                type="status",
                payload={"connected": True, "capture_backend": self.capturer.backend_name},
            ).model_dump_json()
        )
        if self._hold_active and self._last_message is not None:
            await ws.send_text(self._last_message.model_dump_json())

    async def unregister_client(self, ws: WebSocket) -> None:
        async with self._clients_lock:
            self._clients.discard(ws)

    async def broadcast(self, message: OverlayMessage) -> None:
        self._last_message = message if message.type != "card_hide" else None
        raw = message.model_dump_json()
        async with self._clients_lock:
            clients = list(self._clients)
        stale: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_text(raw)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._clients_lock:
                for ws in stale:
                    self._clients.discard(ws)

    def _cancel_active_task(self) -> None:
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
        self._active_task = None

    async def dispatch(self, payload: QueryPayload) -> dict[str, Any]:
        """Process a standardized QueryPayload event."""
        if payload.intent == IntentType.WHO_IS_HOLD_START:
            return await self._handle_who_is_start(payload)

        if payload.intent == IntentType.WHO_IS_HOLD_END:
            self._hold_active = False
            self._cancel_active_task()
            await self.broadcast(OverlayMessage(type="card_hide", payload={}))
            return {"status": "hidden"}

        if payload.intent in (IntentType.CAPTURE_ARTIFACT, IntentType.PASSIVE_CAPTURE):
            return await self._handle_artifact_capture(payload)

        if payload.intent == IntentType.CALIBRATE_PROFILE:
            return await self._handle_calibrate_profile(payload)

        return {"status": "ignored", "reason": f"Intent {payload.intent.value} scheduled for next stage."}

    async def _handle_calibrate_profile(self, payload: QueryPayload) -> dict[str, Any]:
        if self._calibrator_proc is not None and self._calibrator_proc.poll() is None:
            return {"status": "already_running"}

        active_window = payload.active_window or get_active_window_title()
        capture = await asyncio.to_thread(self.capturer.capture_fullscreen, include_b64=False)
        active_window = payload.active_window or capture.active_window or active_window

        tmp = tempfile.NamedTemporaryFile(prefix="loremaster_cal_", suffix=".png", delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        await asyncio.to_thread(capture.image.convert("RGB").save, tmp_path, format="PNG")

        host = self.artifact_builder.server_host if self.artifact_builder else "127.0.0.1"
        port = self.artifact_builder.server_port if self.artifact_builder else 8765
        api_url = f"http://{host}:{port}"

        cmd = [
            sys.executable,
            "-m",
            "app.calibrator",
            "--image",
            str(tmp_path),
            "--window",
            active_window,
            "--api-url",
            api_url,
            "--cleanup-image",
        ]
        self._calibrator_proc = subprocess.Popen(cmd, cwd=str(Path(__file__).resolve().parents[1]))
        return {
            "status": "calibrator_launched",
            "active_window": active_window,
            "pid": self._calibrator_proc.pid,
        }

    async def _handle_artifact_capture(self, payload: QueryPayload) -> dict[str, Any]:
        if self.artifact_builder is None:
            return {"status": "error", "reason": "SceneArtifactBuilder is not configured."}

        t0 = time.perf_counter()
        is_manual = payload.intent == IntentType.CAPTURE_ARTIFACT
        active_window = payload.active_window or get_active_window_title()

        if payload.image_b64:
            raw_bytes = base64.b64decode(payload.image_b64)
            fullscreen_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            fullscreen_phash = self.capturer.compute_phash(fullscreen_img)
        else:
            capture = await asyncio.to_thread(self.capturer.capture_fullscreen, include_b64=False)
            fullscreen_img = capture.image
            fullscreen_phash = capture.phash
            active_window = payload.active_window or capture.active_window

        if payload.text is not None:
            speaker_name, _ = extract_speaker_and_dialogue(payload.text)
            raw_ocr_text = payload.text
        else:
            _, profile = resolve_crop_profile(active_window, self.artifacts_config)
            dial_crop = crop_by_ratio(fullscreen_img, profile.dialogue)
            ocr_res = await self.ocr.recognize_image(dial_crop)
            speaker_name = ocr_res.speaker_name
            raw_ocr_text = ocr_res.raw_text

        context = await asyncio.to_thread(
            self.store.search_entity_context,
            speaker_name,
            raw_ocr_text,
            active_window,
        )

        trigger_source = f"{payload.source}:{'manual' if is_manual else 'passive'}"
        build_out = await asyncio.to_thread(
            self.artifact_builder.create_artifact,
            fullscreen_image=fullscreen_img,
            fullscreen_phash=fullscreen_phash,
            active_window=active_window,
            trigger_source=trigger_source,
            speaker_name=speaker_name,
            raw_ocr_text=raw_ocr_text,
            context=context,
            deduplicate=not is_manual,
            copy_clipboard=is_manual,
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        if build_out.skipped_duplicate:
            return {"status": "duplicate_skipped", "phash": fullscreen_phash, "total_ms": total_ms}

        rec = build_out.record
        if is_manual:
            toast_subtitle = (
                f"NPC: {rec.speaker_name}" if rec.speaker_name else "Scene collage (3 ROIs) saved"
            )
            if build_out.clipboard_copied:
                toast_subtitle += " · prompt copied"
            await self.broadcast(
                OverlayMessage(
                    type="toast",
                    payload={
                        "title": f"Artifact [{rec.profile_name}]",
                        "subtitle": toast_subtitle,
                        "game_title": rec.game_title,
                        "artifact_uid": rec.artifact_uid,
                        "markdown_path": rec.markdown_path,
                        "collage_path": rec.collage_path,
                        "clipboard_copied": build_out.clipboard_copied,
                        "total_ms": total_ms,
                    },
                )
            )

        return {
            "status": "captured",
            "artifact": rec.model_dump(),
            "clipboard_copied": build_out.clipboard_copied,
            "total_ms": total_ms,
        }

    async def _handle_who_is_start(self, payload: QueryPayload) -> dict[str, Any]:
        self._cancel_active_task()
        self._hold_active = True

        task = asyncio.create_task(self._run_who_is_pipeline(payload))
        self._active_task = task
        try:
            return await task
        except asyncio.CancelledError:
            return {"status": "cancelled"}

    async def _extract_text_and_window(
        self, payload: QueryPayload
    ) -> tuple[str | None, str, str, float]:
        """Resolve speaker, raw text, active window, and OCR duration from payload or screen."""
        active_window = payload.active_window or get_active_window_title()

        if payload.text is not None:
            speaker, _ = extract_speaker_and_dialogue(payload.text)
            return speaker, payload.text, active_window, 0.0

        if payload.image_b64:
            raw_bytes = base64.b64decode(payload.image_b64)
            image = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        else:
            capture = await asyncio.to_thread(self.capturer.capture_subtitle_crop)
            image = capture.image
            active_window = payload.active_window or capture.active_window

        ocr_res = await self.ocr.recognize_image(image)
        return ocr_res.speaker_name, ocr_res.raw_text, active_window, ocr_res.ocr_ms

    async def _run_who_is_pipeline(self, payload: QueryPayload) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self._hold_active:
            return {"status": "cancelled"}

        speaker_name, raw_text, active_window, ocr_ms = await self._extract_text_and_window(payload)
        if not self._hold_active:
            return {"status": "cancelled"}

        context = await asyncio.to_thread(
            self.store.search_entity_context,
            speaker_name,
            raw_text,
            active_window,
        )
        instant_ms = (time.perf_counter() - t0) * 1000.0
        fallback_card = build_deterministic_fallback_card(
            speaker_name=speaker_name,
            raw_ocr_text=raw_text,
            active_window=active_window,
            context=context,
            ocr_ms=ocr_ms,
            total_ms=instant_ms,
        )

        if not self._hold_active:
            return {"status": "cancelled"}

        # Immediately push deterministic SQLite FTS5 / OCR card (<50 ms) so UI never hangs.
        await self.broadcast(OverlayMessage(type="card_show", payload=fallback_card.model_dump()))

        # Attempt non-blocking LLM synthesis only when live model_router is explicitly enabled.
        if self.router.config.enabled and (raw_text.strip() or context.dossiers) and self._hold_active:
            llm_card = await self.router.synthesize_who_is_card(
                speaker_name=speaker_name,
                raw_ocr_text=raw_text,
                active_window=active_window,
                context=context,
                ocr_ms=ocr_ms,
            )
            if llm_card is not None and self._hold_active:
                llm_card.total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                await self.broadcast(OverlayMessage(type="card_show", payload=llm_card.model_dump()))
                return {"status": "shown", "card": llm_card.model_dump()}

        return {"status": "shown", "card": fallback_card.model_dump()}
