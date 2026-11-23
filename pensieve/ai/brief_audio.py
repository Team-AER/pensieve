"""Revision-bound chapter audio through the installation's self-hosted model gateway."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from textwrap import shorten

import httpx

from pensieve.ai.client import LLMError
from pensieve.ai.world_brief import SECTIONS, remove_citation_markers
from pensieve.archive.storage import get_storage
from pensieve.config import get_settings
from pensieve.models import Insight

log = logging.getLogger(__name__)
VOICES = {
    "af_heart": "Heart · US English",
    "am_michael": "Michael · US English",
    "bf_emma": "Emma · UK English",
}
MAX_AUDIO_BYTES = 4 * 1024 * 1024
_slots = asyncio.Semaphore(1)


def chapter_narration(story: dict) -> str:
    takeaway = shorten(remove_citation_markers(story.get("takeaway") or story["summary"]), 180, placeholder="…")
    context = shorten(remove_citation_markers(story["why"]), 180, placeholder="…")
    return f"{takeaway.rstrip('.!?')}. Why it matters. {context}"


def chapter_texts(edition: Insight) -> list[str]:
    return [
        chapter_narration(story)
        for section in SECTIONS
        for story in edition.body.get("stories", [])
        if story["section"] == section
    ]


def audio_revision(edition: Insight) -> str:
    return hashlib.sha256(edition.generated_at.isoformat().encode()).hexdigest()[:24]


async def _request_speech(text: str, voice: str, model: str) -> bytes:
    settings = get_settings()
    try:
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(85, connect=5)) as client,
            client.stream(
                "POST",
                f"{settings.llm_base_url.rstrip('/')}/audio/speech",
                json={"model": model, "input": text, "voice": voice, "response_format": "mp3"},
                headers={
                    "Authorization": f"Bearer {settings.llm_api_key}",
                    "X-Workflow": "world_brief_audio",
                },
            ) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";", 1)[0] not in {
                "audio/mpeg",
                "audio/mp3",
                "application/octet-stream",
            }:
                raise LLMError("Speech gateway returned an unexpected content type")
            audio = bytearray()
            async for chunk in response.aiter_bytes():
                audio.extend(chunk)
                if len(audio) > MAX_AUDIO_BYTES:
                    raise LLMError("Speech gateway exceeded the chapter size limit")
    except httpx.HTTPError as exc:
        raise LLMError("The self-hosted speech gateway did not respond") from exc
    if len(audio) < 16 or (audio[:3] != b"ID3" and not (audio[0] == 255 and audio[1] & 224 == 224)):
        raise LLMError("Speech gateway returned invalid MP3 audio")
    return bytes(audio)


async def speech(edition: Insight, chapter: int, voice: str) -> bytes:
    settings = get_settings()
    model = settings.world_brief_speech_model
    text = chapter_texts(edition)[chapter]
    fingerprint = hashlib.sha256(f"{model}\n{voice}\n{text}".encode()).hexdigest()
    key = f"brief-audio/{edition.user_id}/{edition.id}/{audio_revision(edition)}/{fingerprint}.mp3"
    storage = get_storage()
    async with _slots:
        if storage:
            try:
                cached = await storage.get(key)
                if cached:
                    return cached
            except Exception:
                log.warning("World Brief audio cache read failed", exc_info=True)
                storage = None
        data = await _request_speech(text, voice, model)
        if storage:
            try:
                await storage.put(key, data, "audio/mpeg")
            except Exception:
                log.warning("World Brief audio cache write failed", exc_info=True)
        return data
