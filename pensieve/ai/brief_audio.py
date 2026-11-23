"""Revision-bound chapter audio through the installation's self-hosted model gateway."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from textwrap import shorten

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from pensieve.ai.client import LLMError
from pensieve.ai.world_brief import SECTIONS, remove_citation_markers
from pensieve.archive.storage import get_storage
from pensieve.config import get_settings
from pensieve.models import Insight

log = logging.getLogger(__name__)
PAPER_NARRATION = "paper_narration"
DEFAULT_VOICE = "am_michael"
VOICES = {
    "am_michael": "Michael · US English",
    "af_heart": "Heart · US English",
    "bf_emma": "Emma · UK English",
}
MAX_AUDIO_BYTES = 4 * 1024 * 1024
_slots = asyncio.Semaphore(1)


def voices() -> dict[str, str]:
    return get_settings().world_brief_speech_voices or VOICES


def preferred_voice(user) -> str:
    available = voices()
    selected = (user.settings or {}).get("narration_voice")
    if isinstance(selected, str) and selected in available:
        return selected
    return DEFAULT_VOICE if DEFAULT_VOICE in available else next(iter(available))


async def paper_script(session: AsyncSession, edition: Insight) -> Insight | None:
    """Freeze the scheduled paper's top headlines for playback that survives reading and refreshes."""
    stories = [
        story for section in edition.body.get("sections", []) for story in section.get("stories", [])
    ][:10]
    chapters = []
    for story in stories:
        title = shorten(story["title"], 140, placeholder="").rstrip(".!?")
        summary = shorten(story.get("summary") or "", 215, placeholder="").rstrip(".!?")
        chapters.append(f"{title}. {summary}." if summary else f"{title}.")
    if not chapters:
        return None
    values = {
        "user_id": edition.user_id, "period": edition.period, "kind": PAPER_NARRATION,
        "title": f"Newspaper narration for {edition.period}", "body": {"chapters": chapters},
    }
    await session.execute(insert(Insight).values(**values).on_conflict_do_nothing(
        constraint="uq_insight_user_kind_period"
    ))
    return await session.scalar(select(Insight).where(
        Insight.user_id == edition.user_id, Insight.kind == PAPER_NARRATION, Insight.period == edition.period,
    ))


def chapter_narration(story: dict) -> str:
    narration = remove_citation_markers(story.get("narration") or "")
    if narration:
        return narration
    takeaway = shorten(remove_citation_markers(story.get("takeaway") or story["summary"]), 180, placeholder="…")
    context = shorten(remove_citation_markers(story["why"]), 180, placeholder="…")
    return f"{takeaway.rstrip('.!?')}. Why it matters. {context}"


def chapter_texts(edition: Insight) -> list[str]:
    if edition.kind == PAPER_NARRATION:
        return edition.body.get("chapters", [])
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
    base_url = settings.world_brief_speech_base_url or settings.llm_base_url
    api_key = settings.world_brief_speech_api_key if settings.world_brief_speech_base_url else settings.llm_api_key
    try:
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(85, connect=5)) as client,
            client.stream(
                "POST",
                f"{base_url.rstrip('/')}/audio/speech",
                json={"model": model, "input": text, "voice": voice, "response_format": "mp3"},
                headers={
                    "Authorization": f"Bearer {api_key}",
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


async def speech(edition: Insight, chapter: int, voice: str, *, persist: bool = False) -> bytes:
    settings = get_settings()
    model = settings.world_brief_speech_model
    text = chapter_texts(edition)[chapter]
    fingerprint = hashlib.sha256(f"{model}\n{voice}\n{text}".encode()).hexdigest()
    key = f"brief-audio/{edition.user_id}/{edition.id}/{audio_revision(edition)}/{fingerprint}.mp3"
    storage = get_storage()
    if persist and not storage:
        raise LLMError("Narration storage is unavailable")
    async with _slots:
        if storage:
            try:
                cached = await storage.get(key)
                if cached:
                    return cached
            except Exception:
                log.warning("World Brief audio cache read failed", exc_info=True)
                if persist:
                    raise LLMError("Narration storage is unavailable") from None
                storage = None
        data = await _request_speech(text, voice, model)
        if storage:
            try:
                await storage.put(key, data, "audio/mpeg")
            except Exception:
                log.warning("World Brief audio cache write failed", exc_info=True)
                if persist:
                    raise LLMError("Narration storage is unavailable") from None
        return data
