"""The World Brief and its reader-owned edition history."""

from datetime import date, datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from pensieve import queue
from pensieve.ai.common import ai_on
from pensieve.ai.jobs import user_digest_time, world_brief_job_id
from pensieve.ai.world_brief import KIND, SECTIONS, local_day
from pensieve.config import get_settings
from pensieve.models import FEED_KIND_RSS, Feed, Insight, Item
from pensieve.web.templating import DB, CsrfUser, CurrentUser, render

router = APIRouter()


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
    stories = body.get("stories", [])
    lead = stories[0] if stories else None
    sections = [
        {"key": key, "label": title, "stories": grouped}
        for key, title in SECTIONS.items()
        if (grouped := [story for story in stories if story["section"] == key])
    ]
    markets = []
    for quote in body.get("markets", []):
        observed = quote.get("observed_at")
        timestamp = datetime.fromisoformat(observed).strftime("%d %b, %H:%M %z") if observed else ""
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
            .where(Feed.user_id == user.id, Feed.kind == FEED_KIND_RSS)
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
    response = render(
        request,
        "world_brief.html",
        {
            "edition": selected,
            "edition_date": date.fromisoformat(selected.period) if selected else None,
            "history": history,
            "brief": body,
            "lead": lead,
            "quick_read": stories[:3],
            "sections": sections,
            "markets": markets,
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
