"""The World Brief and its reader-owned edition history."""

from datetime import date, datetime
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from pensieve import queue
from pensieve.ai import brief_audio, narration
from pensieve.ai.common import ai_on
from pensieve.ai.jobs import user_digest_time, world_brief_job_id
from pensieve.ai.world_brief import (
    CITATION_FIELDS,
    KIND,
    SECTIONS,
    local_day,
    public_link,
    remove_citation_markers,
)
from pensieve.config import get_settings
from pensieve.models import FEED_KIND_RSS, Feed, Insight, Item
from pensieve.web.reader import View
from pensieve.web.templating import DB, CsrfUser, CurrentUser, render

router = APIRouter()
QUOTE_SOURCES = {
    "QQQ": "https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html",
    "SPY": "https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-sp-500-etf-trust-spy",
    "DIA": "https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-dow-jones-industrial-average-etf-trust-dia",
    "KOSPI": "https://data.krx.co.kr/",
    "BRENT": "https://fred.stlouisfed.org/series/DCOILBRENTEU",
    "FED_ODDS": "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html",
    "NIFTY": "https://www.niftyindices.com/reports/daily-reports",
}


def _inline_citations(stories: list[dict]) -> None:
    """Number each cited URL once per edition, including repeat appearances of a paragraph."""
    numbers: dict[str, int] = {}
    for story in stories:
        sources = story.get("sources", [])
        positions = story.get("citations")
        if positions is None:
            # Earlier editions were reviewed against their source lists as a whole.
            positions = {
                field: list(range(1, len(sources) + 1)) for field in ("takeaway", "summary", "narration")
            }
        used = {
            position for field in CITATION_FIELDS if story.get(field) for position in positions.get(field, [])
        }
        cited = {}
        for position, source in enumerate(sources, 1):
            url = source.get("url")
            if position in used and public_link(url):
                cited[position] = {**source, "number": numbers.setdefault(url, len(numbers) + 1)}
        story["citations"] = {
            field: [cited[position] for position in positions.get(field, []) if position in cited]
            for field in CITATION_FIELDS
        }


@router.get("/insights/world-brief")
async def world_brief(request: Request, user: CurrentUser, session: DB, edition: date | None = None):
    query = select(Insight).where(Insight.user_id == user.id, Insight.kind == KIND)
    history = list(await session.scalars(query.order_by(Insight.period.desc()).limit(30)))
    selected = history[0] if history else None
    if edition is not None:
        selected = await session.scalar(query.where(Insight.period == edition.isoformat()))
        if selected is None:
            raise HTTPException(status_code=404, detail="Edition not found")
    body = selected.body if selected else {}
    copy_fields = {"headline", "takeaway", "summary", "why"}
    stories = [
        {key: remove_citation_markers(value) if key in copy_fields else value for key, value in story.items()}
        for story in body.get("stories", [])
    ]
    for story in stories:
        script = story.get("narration") or ""
        story["narration"] = script if body.get("fact_checked") is True and narration.checked(script) else ""
    _inline_citations(stories)
    lead = stories[0] if stories else None
    sections = [
        {"key": key, "label": title, "stories": grouped}
        for key, title in SECTIONS.items()
        if (grouped := [story for story in stories if story["section"] == key])
    ]
    transcript = [story for section in sections for story in section["stories"] if story["narration"]]
    radar_days: dict[date, list[dict]] = {}
    for event in body.get("radar", []):
        event_date = date.fromisoformat(event.get("date") or event["starts_at"][:10])
        radar_days.setdefault(event_date, []).append(event)
    markets = []
    unavailable_quotes = []
    for quote in body.get("markets", []):
        if quote["status"] == "unavailable" or not quote.get("display_value"):
            unavailable_quotes.append(
                {**quote, "url": quote.get("url") or QUOTE_SOURCES.get(quote["instrument"])}
            )
            continue
        observed = quote.get("observed_at")
        time_format = "%d %b %Y" if quote.get("observed_precision") == "date" else "%d %b, %H:%M %z"
        timestamp = datetime.fromisoformat(observed).strftime(time_format) if observed else ""
        markets.append({**quote, "time_label": timestamp})
    latest_item = (
        select(Item.published_at)
        .where(Item.feed_id == Feed.id)
        .order_by(Item.published_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    sources = (
        await session.execute(
            select(Feed, latest_item)
            .where(Feed.user_id == user.id, Feed.kind == FEED_KIND_RSS, Feed.unfollowed_at.is_(None))
            .order_by(Feed.title, Feed.id)
        )
    ).all()
    source_health = [
        {
            "title": feed.title or feed.url,
            "success": feed.last_success_at,
            "latest": published,
            "error": feed.last_error,
            "paused": feed.paused,
            "preview_url": "/discover?" + urlencode({"url": feed.url}),
        }
        for feed, published in sources
    ]
    hour, minute = user_digest_time(user)
    voice = brief_audio.preferred_voice(user)
    server_audio = selected is not None and await brief_audio.is_ready(selected, voice)
    response = render(
        request,
        "world_brief.html",
        {
            "view": View("briefings", title="World Brief"),
            "edition": selected,
            "edition_date": date.fromisoformat(selected.period) if selected else None,
            "latest_is_stale": edition is None
            and selected is not None
            and selected.period < local_day().isoformat(),
            "history": history,
            "brief": body,
            "lead": lead,
            "quick_read": stories[:3],
            "sections": sections,
            "radar_days": sorted(radar_days.items()),
            "quotes": markets,
            "unavailable_quotes": unavailable_quotes,
            "audio_edition": selected if server_audio else None,
            "audio_chapters": len(brief_audio.chapter_texts(selected)) if server_audio else 0,
            "audio_voice": voice,
            "speech_revision": brief_audio.audio_revision(selected) if server_audio else "",
            "transcript": transcript,
            "source_health": source_health,
            "can_generate": ai_on(user),
            "scheduled": bool((user.settings or {}).get("world_brief_schedule")),
            "schedule_time": f"{hour:02}:{minute:02} {get_settings().timezone}",
            "queued": request.query_params.get("queued") == "1",
        },
        user=user,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/insights/world-brief/schedule")
async def update_schedule(user: CsrfUser, enabled: Annotated[bool, Form()] = False):
    if enabled and not ai_on(user):
        raise HTTPException(status_code=403, detail="AI is disabled")
    user.settings = {**(user.settings or {}), "world_brief_schedule": enabled}
    return RedirectResponse("/insights/world-brief", status_code=303)


@router.post("/insights/world-brief/generate")
async def generate_world_brief(user: CsrfUser):
    if not ai_on(user):
        raise HTTPException(status_code=403, detail="AI is disabled")
    day = local_day()
    await queue.enqueue(
        queue.AI_WORLD_BRIEF, str(user.id), day.isoformat(), _job_id=world_brief_job_id(user.id, day)
    )
    return RedirectResponse("/insights/world-brief?queued=1", status_code=303)


@router.post("/insights/world-brief/audio/{edition_id}")
@router.post("/insights/audio/{edition_id}")
async def world_brief_audio(
    user: CsrfUser,
    session: DB,
    edition_id: UUID,
    chapter: Annotated[int, Form(ge=0, le=11)],
    revision: Annotated[str, Form(min_length=24, max_length=24)],
    voice: Annotated[str | None, Form(max_length=24)] = None,
):
    if not get_settings().world_brief_speech_model:
        raise HTTPException(503, "The self-hosted speech model is not configured.")
    edition = await session.scalar(
        select(Insight).where(
            Insight.id == edition_id,
            Insight.user_id == user.id,
            Insight.kind.in_((KIND, brief_audio.PAPER_NARRATION)),
        )
    )
    if voice is None:
        voice = brief_audio.preferred_voice(user)
    if not edition or chapter >= len(brief_audio.chapter_texts(edition)) or voice not in brief_audio.voices():
        raise HTTPException(404, "Chapter not found.")
    if revision != brief_audio.audio_revision(edition):
        raise HTTPException(409, "This edition changed. Reload the page first.")
    await session.commit()
    audio = await brief_audio.read_prepared(edition, chapter, voice)
    if audio is None:
        raise HTTPException(503, "Prepared audio is unavailable")
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, no-store"})
