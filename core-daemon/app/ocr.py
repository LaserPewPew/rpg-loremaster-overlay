"""Native Windows WinRT OCR engine (<30 ms CPU) and RPG subtitle speaker extractor."""

from __future__ import annotations

import asyncio
import ctypes
import io
import logging
import re
import threading
import time
from dataclasses import dataclass

from PIL import Image

logger = logging.getLogger(__name__)

_COINIT_MULTITHREADED = 0x0
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")

# Patterns for RPG subtitles:
# 1) "[Speaker] Text..."
# 2) "Speaker: Text..." or "Speaker — Text..." or "Speaker - Text..."
_BRACKET_SPEAKER_RE = re.compile(r"^\s*\[([^\[\]\n]{2,42})\]\s*[:\-—–]?\s*(.+)$", re.DOTALL)
_COLON_OR_DASH_SPEAKER_RE = re.compile(
    r"^\s*([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё0-9'’\-\.\s]{1,36}?)\s*(?:[:—–]|\s-\s)\s*(.+)$",
    re.DOTALL,
)


@dataclass(slots=True)
class OcrResult:
    """OCR recognition output with extracted speaker and elapsed latency."""

    raw_text: str
    speaker_name: str | None
    dialogue_text: str
    ocr_ms: float
    language_tag: str


def extract_speaker_and_dialogue(raw_text: str) -> tuple[str | None, str]:
    """Extract speaker name and dialogue text from typical RPG subtitle formatting."""
    cleaned = "\n".join(line.strip() for line in raw_text.splitlines() if line.strip())
    if not cleaned:
        return None, ""

    bracket_match = _BRACKET_SPEAKER_RE.match(cleaned)
    if bracket_match:
        speaker = bracket_match.group(1).strip()
        dialogue = bracket_match.group(2).strip()
        return speaker, dialogue

    first_line, *rest_lines = cleaned.splitlines()
    colon_match = _COLON_OR_DASH_SPEAKER_RE.match(first_line)
    if colon_match:
        speaker = colon_match.group(1).strip()
        rest_first = colon_match.group(2).strip()
        # Reject long prose fragments before ':' that are unlikely to be a character name.
        if len(speaker.split()) <= 4:
            dialogue = "\n".join([rest_first, *rest_lines]).strip()
            return speaker, dialogue

    # Pattern: short standalone speaker name on line 1 followed by dialogue lines below.
    if (
        rest_lines
        and 2 <= len(first_line) <= 32
        and len(first_line.split()) <= 3
        and not first_line.endswith((".", "!", "?", ","))
        and len(" ".join(rest_lines)) > len(first_line)
    ):
        return first_line, "\n".join(rest_lines).strip()

    return None, cleaned


class WinRTOcrEngine:
    """Fast local OCR powered by Windows.Media.Ocr WinRT APIs running in a COM MTA thread."""

    def __init__(self, language: str = "auto", timeout_seconds: float = 3.0) -> None:
        self.requested_language = language
        self.timeout_seconds = timeout_seconds
        self._primary_engine = None
        self._secondary_en_engine = None
        self._language_tag = ""
        self._mta_lock = threading.Lock()
        self._mta_loop: asyncio.AbstractEventLoop | None = None
        self._mta_thread: threading.Thread | None = None

    def _ensure_mta_loop(self) -> asyncio.AbstractEventLoop:
        with self._mta_lock:
            if self._mta_loop is not None and self._mta_loop.is_running():
                return self._mta_loop

            ready = threading.Event()
            loop_holder: list[asyncio.AbstractEventLoop] = []

            def _thread_main() -> None:
                # WinRT IAsyncOperation callbacks deadlock in COM STA threads without a message pump
                # (e.g., threads touched by bettercam/comtypes or tkinter). Run OCR in a dedicated MTA thread.
                ctypes.windll.ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_holder.append(loop)
                loop.call_soon(ready.set)
                try:
                    loop.run_forever()
                finally:
                    loop.close()
                    ctypes.windll.ole32.CoUninitialize()

            self._mta_thread = threading.Thread(
                target=_thread_main,
                name="winrt-ocr-mta",
                daemon=True,
            )
            self._mta_thread.start()
            ready.wait(timeout=2.0)
            self._mta_loop = loop_holder[0]
            return self._mta_loop

    def close(self) -> None:
        with self._mta_lock:
            if self._mta_loop is not None and self._mta_loop.is_running():
                self._mta_loop.call_soon_threadsafe(self._mta_loop.stop)
            if self._mta_thread is not None:
                self._mta_thread.join(timeout=1.0)
            self._mta_loop = None
            self._mta_thread = None

    def _ensure_engines(self):
        if self._primary_engine is not None:
            return self._primary_engine, self._secondary_en_engine

        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        available = list(OcrEngine.available_recognizer_languages)
        primary = None
        if self.requested_language and self.requested_language.lower() != "auto":
            lang = Language(self.requested_language)
            if OcrEngine.is_language_supported(lang):
                primary = OcrEngine.try_create_from_language(lang)

        if primary is None:
            primary = OcrEngine.try_create_from_user_profile_languages()

        if primary is None:
            if not available:
                raise RuntimeError("No Windows WinRT OCR language packs are installed.")
            preferred = next(
                (lang for lang in available if lang.language_tag.lower().startswith(("ru", "en"))),
                available[0],
            )
            primary = OcrEngine.try_create_from_language(preferred)

        if primary is None:
            raise RuntimeError("Failed to initialize Windows.Media.Ocr.OcrEngine.")

        self._primary_engine = primary
        self._language_tag = primary.recognizer_language.language_tag

        # In auto mode, keep a fallback English recognizer so Latin-only subtitles aren't garbled by ru OCR.
        if self.requested_language.lower() == "auto" and not self._language_tag.lower().startswith("en"):
            en_lang = next(
                (lang for lang in available if lang.language_tag.lower().startswith("en")),
                None,
            )
            if en_lang is not None:
                self._secondary_en_engine = OcrEngine.try_create_from_language(en_lang)

        logger.info("WinRT OcrEngine initialized with language '%s'.", self._language_tag)
        return self._primary_engine, self._secondary_en_engine

    async def _run_engine(self, engine, software_bitmap) -> str:
        ocr_output = await engine.recognize_async(software_bitmap)
        lines = [line.text.strip() for line in ocr_output.lines if line.text and line.text.strip()]
        return "\n".join(lines) if lines else (ocr_output.text or "").strip()

    async def _recognize_in_mta(self, bmp_bytes: bytes) -> tuple[str, str]:
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

        primary_engine, secondary_en_engine = self._ensure_engines()

        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(bmp_bytes)
        await writer.store_async()
        writer.detach_stream()
        stream.seek(0)

        decoder = await BitmapDecoder.create_async(stream)
        software_bitmap = await decoder.get_software_bitmap_async()

        raw_text = await self._run_engine(primary_engine, software_bitmap)
        used_tag = self._language_tag

        if secondary_en_engine is not None and not _CYRILLIC_RE.search(raw_text):
            en_text = await self._run_engine(secondary_en_engine, software_bitmap)
            if en_text.strip():
                raw_text = en_text
                used_tag = secondary_en_engine.recognizer_language.language_tag

        return raw_text, used_tag

    async def recognize_image(self, image: Image.Image) -> OcrResult:
        """Recognize text from a PIL image using native Windows WinRT OCR."""
        t0 = time.perf_counter()

        # Encode as uncompressed BMP into an in-memory WinRT stream for minimal latency.
        prepared = image.convert("RGB")
        if prepared.height < 120:
            scale = 2
            prepared = prepared.resize(
                (prepared.width * scale, prepared.height * scale),
                Image.Resampling.BILINEAR,
            )

        buf = io.BytesIO()
        prepared.save(buf, format="BMP")
        bmp_bytes = buf.getvalue()

        mta_loop = self._ensure_mta_loop()
        future = asyncio.run_coroutine_threadsafe(self._recognize_in_mta(bmp_bytes), mta_loop)
        raw_text, used_tag = await asyncio.wait_for(
            asyncio.wrap_future(future),
            timeout=self.timeout_seconds,
        )

        speaker_name, dialogue_text = extract_speaker_and_dialogue(raw_text)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        return OcrResult(
            raw_text=raw_text,
            speaker_name=speaker_name,
            dialogue_text=dialogue_text,
            ocr_ms=elapsed_ms,
            language_tag=used_tag,
        )
