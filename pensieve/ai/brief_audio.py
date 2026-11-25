"""Revision-bound chapter audio through the installation's self-hosted model gateway."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from pensieve.ai import narration
from pensieve.ai.client import LLMError
from pensieve.ai.world_brief import SECTIONS
from pensieve.archive.storage import get_storage
from pensieve.config import get_settings
from pensieve.models import Insight, User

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


def preferred_voice(user: User) -> str:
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
    chapters = [
        script for story in stories
        if (script := narration.factual_script(story.get("summary") or "", story["title"], include_headline=True))
    ]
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


def chapter_texts(edition: Insight) -> list[str]:
    if edition.kind == PAPER_NARRATION:
        return [
            script
            for text in edition.body.get("chapters", [])
            if (script := narration.factual_script(text))
        ]
    if edition.body.get("fact_checked") is not True:
        return []
    return [
        script
        for section in SECTIONS
        for story in edition.body.get("stories", [])
        if story["section"] == section and narration.checked(script := story.get("narration") or "")
    ]


def audio_revision(edition: Insight) -> str:
    script = json.dumps(chapter_texts(edition), ensure_ascii=False)
    return hashlib.sha256(f"{edition.generated_at.isoformat()}\n{script}".encode()).hexdigest()[:24]


def audio_variant(model: str, voice: str) -> str:
    return hashlib.sha256(f"{model}\n{voice}".encode()).hexdigest()[:24]


def _key_prefix(edition: Insight, voice: str, model: str) -> str:
    return f"brief-audio/{edition.user_id}/{edition.id}/{audio_revision(edition)}/{audio_variant(model, voice)}"


def _valid_mp3(audio: bytes | None) -> bool:
    return bool(
        audio
        and 16 <= len(audio) <= MAX_AUDIO_BYTES
        and (audio[:3] == b"ID3" or (audio[0] == 255 and audio[1] & 224 == 224))
    )


async def is_ready(edition: Insight, voice: str) -> bool:
    model = get_settings().world_brief_speech_model
    storage = get_storage()
    if not model or not storage or not chapter_texts(edition):
        return False
    try:
        async with asyncio.timeout(2):
            return await storage.exists(f"{_key_prefix(edition, voice, model)}/ready")
    except Exception:
        log.warning("Could not check edition audio readiness", exc_info=True)
        return False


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
    if not _valid_mp3(audio):
        raise LLMError("Speech gateway returned invalid MP3 audio")
    return bytes(audio)


async def prepare(edition: Insight, voice: str) -> int:
    """Publish readiness only after every chapter of this voice and script has been written."""
    model = get_settings().world_brief_speech_model
    chapters = chapter_texts(edition)
    if not model or not chapters:
        return 0
    storage = get_storage()
    if not storage:
        raise LLMError("Narration storage is unavailable")
    prefix = _key_prefix(edition, voice, model)
    try:
        async with _slots:
            if await storage.exists(f"{prefix}/ready"):
                return len(chapters)
            for number, text in enumerate(chapters):
                key = f"{prefix}/{number}.mp3"
                if _valid_mp3(await storage.get(key)):
                    continue
                data = await _request_speech(text, voice, model)
                await storage.put(key, data, "audio/mpeg")
            await storage.put(f"{prefix}/ready", b"ready", "text/plain")
    except LLMError:
        raise
    except Exception as exc:
        raise LLMError("Narration storage is unavailable") from exc
    return len(chapters)


async def read_prepared(edition: Insight, chapter: int, voice: str) -> bytes | None:
    """A playback request reads storage exclusively. A missing chapter can never start synthesis."""
    model = get_settings().world_brief_speech_model
    storage = get_storage()
    if not model or not storage:
        return None
    prefix = _key_prefix(edition, voice, model)
    marker = f"{prefix}/ready"
    try:
        async with asyncio.timeout(5):
            if not await storage.exists(marker):
                return None
            audio = await storage.get(f"{prefix}/{chapter}.mp3")
            if _valid_mp3(audio):
                return audio
            await storage.delete([marker])
    except Exception:
        log.warning("Could not read prepared edition audio", exc_info=True)
    return None
