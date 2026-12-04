"""OpenAI-compatible ModelRouter (Ollama / external VLM) with anti-spoiler prompt & deterministic fallback."""

from __future__ import annotations

import json
import logging
import os
import re

import httpx

from .config import ModelRouterConfig
from .schemas import ContextSearchResult, NpcCardData

logger = logging.getLogger(__name__)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

ANTI_SPOILER_WHO_IS_PROMPT = """You are a local RPG chronicler. Your task is to briefly remind the player who is in front of them based STRICTLY on the provided frame OCR text and the player's local memory database (SQLite FTS5).

CRITICAL RULES:
1. NO SPOILERS: Never use external lore knowledge about future quests, plot twists, betrayals, or endings. Rely ONLY on the player's provided context.
2. If there are no records about the character in local memory, honestly state "No records in player memory yet" in the status and summarize only what appears in the current dialogue.
3. Reply strictly as JSON with no extra commentary:
{
  "name": "Character Name",
  "status": "Brief role/status (up to 60 chars)",
  "bullets": ["Point 1 from player history", "Point 2 from player history"]
}
Maximum 3 short bullets (up to 120 chars each) in English."""


def build_deterministic_fallback_card(
    *,
    speaker_name: str | None,
    raw_ocr_text: str,
    active_window: str,
    context: ContextSearchResult,
    ocr_ms: float = 0.0,
    total_ms: float = 0.0,
) -> NpcCardData:
    """Build an instant card purely from SQLite FTS5 matches and OCR without waiting for LLM."""
    excerpt = " ".join(raw_ocr_text.split())[:180]
    if context.dossiers:
        top = context.dossiers[0]
        bullets = list(top.summary_points[:3])
        if context.recent_events:
            latest_ev = " ".join(context.recent_events[0].raw_text.split())
            if latest_ev and len(bullets) < 3:
                bullets.append(f"Latest log: {latest_ev[:110]}")
        return NpcCardData(
            name=top.entity_name,
            status=top.status or "Chronicle entry",
            bullets=bullets,
            game_title=top.game_title or context.inferred_game,
            speaker_detected=speaker_name,
            ocr_excerpt=excerpt,
            source_mode="fts5_fallback",
            ocr_ms=round(ocr_ms, 1),
            total_ms=round(total_ms, 1),
        )

    if context.recent_events:
        bullets = [
            f"Log: {' '.join(ev.raw_text.split())[:115]}"
            for ev in context.recent_events[:3]
        ]
        title = speaker_name or context.recent_events[0].speaker_name or "Log match"
        return NpcCardData(
            name=title,
            status="Mentioned in previous logs",
            bullets=bullets,
            game_title=context.inferred_game or active_window,
            speaker_detected=speaker_name,
            ocr_excerpt=excerpt,
            source_mode="fts5_fallback",
            ocr_ms=round(ocr_ms, 1),
            total_ms=round(total_ms, 1),
        )

    display_name = speaker_name or "Unknown Speaker"
    bullets = (
        [f"Current line: {excerpt[:130]}"]
        if excerpt
        else ["No subtitles recognized in the lower screen region."]
    )
    bullets.append("No records for this character in local memory yet.")
    return NpcCardData(
        name=display_name,
        status="New encounter (OCR only)" if excerpt else "No subtitle text",
        bullets=bullets[:3],
        game_title=context.inferred_game or active_window,
        speaker_detected=speaker_name,
        ocr_excerpt=excerpt,
        source_mode="ocr_only",
        ocr_ms=round(ocr_ms, 1),
        total_ms=round(total_ms, 1),
    )


def _extract_json_object(content: str) -> dict | None:
    """Strip <think> blocks / markdown fences and parse JSON object."""
    cleaned = _THINK_TAG_RE.sub("", content).strip()
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


class ModelRouter:
    """Unified async OpenAI-compatible client for Ollama and external VLM/LLM endpoints."""

    def __init__(self, config: ModelRouterConfig) -> None:
        self.config = config
        resolved_key = (
            os.environ.get(config.api_key_env) if config.api_key_env else None
        ) or config.api_key
        self._client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/"),
            timeout=httpx.Timeout(config.timeout_seconds),
            headers={"Authorization": f"Bearer {resolved_key}"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _build_context_prompt(
        self,
        *,
        speaker_name: str | None,
        raw_ocr_text: str,
        active_window: str,
        context: ContextSearchResult,
    ) -> str:
        dossiers_block = []
        for d in context.dossiers[:3]:
            points = "; ".join(d.summary_points[:3])
            dossiers_block.append(f"- {d.entity_name} ({d.game_title}) [{d.status}]: {points}")

        events_block = [
            f"- [{ev.speaker_name or 'log'}] {ev.raw_text}"
            for ev in context.recent_events[:4]
        ]

        return (
            f"Active window/game: {context.inferred_game or active_window or 'unknown'}\n"
            f"Detected OCR speaker: {speaker_name or 'not isolated'}\n"
            f"On-screen subtitle text:\n{raw_ocr_text or '(empty)'}\n\n"
            f"Dossiers from local player DB (SQLite FTS5):\n"
            f"{chr(10).join(dossiers_block) if dossiers_block else '(no matches)'}\n\n"
            f"Chronological player logs:\n"
            f"{chr(10).join(events_block) if events_block else '(no logs)'}"
        )

    async def synthesize_who_is_card(
        self,
        *,
        speaker_name: str | None,
        raw_ocr_text: str,
        active_window: str,
        context: ContextSearchResult,
        ocr_ms: float = 0.0,
    ) -> NpcCardData | None:
        """Query local Ollama / OpenAI API; return None immediately if disabled, timed out, or failed."""
        if not self.config.enabled:
            return None
        if not raw_ocr_text.strip() and not context.dossiers and not context.recent_events:
            return None

        user_prompt = self._build_context_prompt(
            speaker_name=speaker_name,
            raw_ocr_text=raw_ocr_text,
            active_window=active_window,
            context=context,
        )

        payload: dict = {
            "model": self.config.fast_text_model,
            "messages": [
                {"role": "system", "content": ANTI_SPOILER_WHO_IS_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "stream": False,
        }
        if self.config.reasoning_effort is not None:
            payload["reasoning_effort"] = self.config.reasoning_effort

        try:
            resp = await self._client.post("/chat/completions", json=payload)
            resp.raise_for_status()
            data = resp.json()
            raw_content = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            parsed = _extract_json_object(raw_content)
            if not parsed:
                return None

            bullets = [
                str(b).strip()
                for b in (parsed.get("bullets") or [])
                if str(b).strip()
            ][:3]
            if not bullets:
                return None

            return NpcCardData(
                name=str(parsed.get("name") or speaker_name or "Character").strip(),
                status=str(parsed.get("status") or "From player memory").strip(),
                bullets=bullets,
                game_title=context.inferred_game or active_window,
                speaker_detected=speaker_name,
                ocr_excerpt=" ".join(raw_ocr_text.split())[:180],
                source_mode="llm",
                ocr_ms=round(ocr_ms, 1),
            )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.debug("ModelRouter unavailable or timed out (%s); keeping FTS5 fallback.", exc)
            return None
