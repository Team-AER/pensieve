"""Today (the daily paper), the analytics digest, the weekly review and stored insights."""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pensieve import queue
from pensieve.ai import brief_audio, paper
from pensieve.ai import insights as ai_insights
from pensieve.ai.common import ai_on
from pensieve.config import get_settings
from pensieve.models import Feed, Folder, Insight, Item, Tag, User
from pensieve.web.queries import parse_uuid, set_read, unread_state_ids, user_owns_items, with_copies
from pensieve.web.reader import View, list_options, nav_data
from pensieve.web.templating import DB, CsrfUser, CurrentUser, hx_trigger, in_panel, is_htmx, render
from pensieve.web.undo import save_undo

log = logging.getLogger(__name__)
router = APIRouter()

PAPER_STALE = timedelta(minutes=10)
"""An edition older than this is recompiled when opened; compiling is a few queries, never a model call."""
MISSING_CHUNK = 40
VOLUME_DAYS = 7  # the Customize panel's "~20 a day" next to each source


async def latest(session: AsyncSession, user: User, kind: str) -> Insight | None:
    return await session.scalar(
        select(Insight)
        .where(Insight.user_id == user.id, Insight.kind == kind)
        .order_by(Insight.period.desc(), Insight.generated_at.desc())
        .limit(1)
    )


async def _history(session: AsyncSession, user: User, kinds: list[str], limit: int = 14) -> list[Insight]:
    return list(
        await session.scalars(
            select(Insight)
            .where(Insight.user_id == user.id, Insight.kind.in_(kinds))
            .order_by(Insight.period.desc(), Insight.kind)
            .limit(limit)
        )
    )


# ---------------------------------------------------------------------------
# Analytics digest and weekly review (unchanged shape; the model writes these at digest time)
# ---------------------------------------------------------------------------


async def _render_insight(
    request: Request, session: AsyncSession, user: User, insight: Insight | None, kind: str
):
    if insight is not None and insight.opened_at is None:
        insight.opened_at = datetime.now(UTC)
        await session.commit()
    body = dict(insight.body or {}) if insight else {}
    if body.get("feed_review_prompt"):
        from pensieve.review.controls import config, date_value

        cfg = config(user)
        now = datetime.now(UTC)
        body["feed_review_prompt"] = bool(
            cfg["enabled"]
            and (date_value(cfg["snooze_until"]) or now) <= now
            and insight.generated_at >= now - timedelta(days=7)
        )

    ctx = {
        "insight": insight,
        "kind": kind,
        "body": body,
        "top_stories": body.get("top_stories") or [],
        "safe_to_skip": body.get("safe_to_skip") or {},
        "starred_unread": body.get("starred_unread") or [],
        "trends": body.get("trends") or [],
        "summary": body.get("summary") or "",
        "history": await _history(session, user, ["daily", "weekly"]),
        "queued": request.query_params.get("queued") == "1",
        "view": View("briefings", title="Briefings"),
        "nav": await nav_data(session, user, View("briefings")),
    }
    return render(request, "insights.html", ctx, partial="partials/insight_body.html", user=user)


@router.get("/insights/digest")
async def daily(request: Request, user: CurrentUser, session: DB):
    return await _render_insight(request, session, user, await latest(session, user, "daily"), "daily")


@router.get("/insights/weekly")
async def weekly(request: Request, user: CurrentUser, session: DB):
    return await _render_insight(request, session, user, await latest(session, user, "weekly"), "weekly")


# ---------------------------------------------------------------------------
# The paper
# ---------------------------------------------------------------------------


def _section_rows(
    config: dict[str, Any], vocab: list[str], folders: list[str], present: list[str]
) -> list[dict]:
    """Rows for the layout editor: configured sections in their order, then every other candidate (auto)."""
    keys = folders if config["group_by"] == "folder" else vocab
    rows: list[dict] = []
    seen: set[str] = set()
    for entry in config["sections"]:
        rows.append({**entry, "title": paper.section_title(entry["key"]), "auto": False})
        seen.add(entry["key"])
    for key in [*present, *sorted(k.lower() for k in keys)]:
        key = key.lower()
        if key in seen or key in (paper.OTHER_KEY, paper.FRONT_KEY):
            continue
        seen.add(key)
        rows.append({"key": key, "on": True, "limit": None, "title": paper.section_title(key), "auto": True})
    return rows


def _body(edition: Insight) -> dict[str, Any]:
    """A deep copy of the edition body: nested story dicts get edited in place, and SQLAlchemy only notices
    the change when the value it holds is left untouched."""
    return copy.deepcopy(edition.body or {})


def _missing_summaries(body: dict[str, Any]) -> int:
    return sum(1 for story in paper.edition_stories(body) if not story.get("summary"))


def _tuned_rows(config: dict[str, Any], feeds: list[Feed]) -> dict[str, list[dict]]:
    """Current tuning for the Customize panel: every tuned tag and feed with its weight."""
    titles = {str(f.id): (f.title or f.url) for f in feeds}
    tags = [
        {"key": k, "title": paper.section_title(k), "weight": w}
        for k, w in sorted(config["tuning"]["tags"].items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    feed_rows = [
        {"key": k, "title": titles.get(k, "(removed feed)"), "weight": w}
        for k, w in sorted(config["tuning"]["feeds"].items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {"tags": tags, "feeds": feed_rows}


def _volume_label(per_week: int) -> str:
    """How much a feed publishes, for choosing its daily limit: "~20 a day", "3 a week", "quiet"."""
    if per_week >= 2 * VOLUME_DAYS:
        return f"~{round(per_week / VOLUME_DAYS)} a day"
    if per_week:
        return f"{per_week} a week"
    return "quiet"


async def _source_rows(session: AsyncSession, user: User, feeds: list[Feed]) -> list[dict[str, Any]]:
    """Every feed for the Customize panel's Sources list, busiest first (where a daily limit matters)."""
    since = datetime.now(UTC) - timedelta(days=VOLUME_DAYS)
    counts = dict(
        (
            await session.execute(
                select(Item.feed_id, func.count())
                .where(Item.feed_id.in_([f.id for f in feeds]), Item.published_at >= since)
                .group_by(Item.feed_id)
            )
        ).all()
    ) if feeds else {}  # fmt: skip
    rows = [
        {"feed": f, "per_week": int(counts.get(f.id, 0)), "volume": _volume_label(int(counts.get(f.id, 0)))}
        for f in feeds
        if f.kind != "saved"
    ]
    rows.sort(key=lambda r: (-r["per_week"], (r["feed"].title or r["feed"].url).lower()))
    return rows


async def layout_ctx(session: AsyncSession, user: User) -> dict[str, Any]:
    """What Settings → Today edits: the layout, the sources with their limits, tuning and summary preferences."""
    edition = await paper.get_edition(session, user, paper.today())
    body = (edition.body or {}) if edition else {}
    config = paper.paper_config(user)
    feeds = list(await session.scalars(select(Feed).where(Feed.user_id == user.id).order_by(Feed.title)))
    vocab = list(
        await session.scalars(
            select(Tag.name).where(Tag.user_id == user.id, Tag.kind == "ai").order_by(Tag.name)
        )
    )
    folders = list(
        await session.scalars(select(Folder.name).where(Folder.user_id == user.id).order_by(Folder.name))
    )
    present = [s["key"] for s in body.get("sections") or []]
    return {
        "edition": edition,
        "config": config,
        "section_rows": _section_rows(config, vocab, folders, present),
        "sources": await _source_rows(session, user, feeds),
        "muted": set(config["muted_feeds"]),
        "held_back": body.get("held_back") or [],
        "paper_on": ai_on(user, "paper"),
        "summaries_on": ai_on(user, "summarize_items"),
        "summary_prefs": ai_insights.summary_prefs(user),
        "tuned": _tuned_rows(config, feeds),
        "missing_summaries": _missing_summaries(body),
    }


async def _listen_ctx(session: AsyncSession, user: User, edition: Insight | None) -> dict[str, Any]:
    script = None
    if edition is not None and get_settings().world_brief_speech_model:
        script = await session.scalar(
            select(Insight).where(
                Insight.user_id == user.id,
                Insight.period == edition.period,
                Insight.kind == brief_audio.PAPER_NARRATION,
            )
        )
    voice = brief_audio.preferred_voice(user)
    if script is not None and not await brief_audio.is_ready(script, voice):
        script = None
    return {
        "audio_edition": script,
        "audio_chapters": len(brief_audio.chapter_texts(script)) if script else 0,
        "audio_voice": voice,
        "speech_revision": brief_audio.audio_revision(script) if script else "",
    }


async def _today_ctx(
    request: Request, session: AsyncSession, user: User, edition: Insight | None
) -> dict[str, Any]:
    body = await paper.with_read_state(session, user.id, (edition.body or {}) if edition else {})
    sections = body["sections"]
    is_today = bool(edition and edition.period == paper.today().isoformat())
    return {
        "edition": edition,
        "sections": sections,
        "total": sum(s["count"] for s in sections),
        "unread": sum(s["unread"] for s in sections),
        "config": paper.paper_config(user),
        "held_back": body.get("held_back") or [],
        "history": await _history(session, user, ["paper"]),
        "is_today": is_today,
        "paper_on": ai_on(user, "paper"),
        "saved": request.query_params.get("saved") == "1",
        **await _listen_ctx(session, user, edition),
    }


async def _fresh_edition(session: AsyncSession, user: User, *, force: bool = False) -> Insight | None:
    """Today's edition, recompiled when missing, stale or ``force``."""
    if not ai_on(user, "paper"):
        return await paper.get_edition(session, user, paper.today())
    edition = await paper.get_edition(session, user, paper.today())
    stale = edition is None or force or (datetime.now(UTC) - edition.generated_at) > PAPER_STALE
    if stale:
        edition = await paper.daily_paper(session, user, paper.today())
    if edition.opened_at is None:
        edition.opened_at = datetime.now(UTC)
    await session.commit()
    return edition


async def render_today(
    request: Request,
    session: AsyncSession,
    user: User,
    edition: Insight | None,
    *,
    article_html: str | None = None,
):
    """An edition in the reader page: the whole width while no story is open, a list beside the story after."""
    view = View("today", title="Today")
    ctx = await _today_ctx(request, session, user, edition)
    ctx.update(
        view=view,
        opts=list_options(request),
        list_url=("/insights?refresh=1" if ctx["is_today"] or edition is None else f"/insights/{edition.id}"),
        article_html=article_html,
        pane="article" if article_html else "list",
        chat_on=ai_on(user, "chat"),
    )
    if not is_htmx(request):
        ctx["nav"] = await nav_data(session, user, view)
    return render(request, "reader.html", ctx, partial="partials/today.html", user=user)


@router.get("/insights")
async def paper_today(
    request: Request, user: CurrentUser, session: DB, *, article_html: Annotated[str | None, Depends(lambda: None)] = None
):
    edition = await _fresh_edition(session, user, force=request.query_params.get("refresh") == "1")
    return await render_today(request, session, user, edition, article_html=article_html)


@router.get("/insights/{insight_id}")
async def by_id(request: Request, insight_id: uuid.UUID, user: CurrentUser, session: DB):
    insight = await session.get(Insight, insight_id)
    if insight is None or insight.user_id != user.id:
        raise HTTPException(status_code=404, detail="Insight not found")
    if insight.kind == paper.KIND:
        if insight.opened_at is None:
            insight.opened_at = datetime.now(UTC)
            await session.commit()
        return await render_today(request, session, user, insight)
    return await _render_insight(request, session, user, insight, insight.kind)


async def _edition_or_404(session: AsyncSession, user: User, insight_id: uuid.UUID) -> Insight:
    row = await session.get(Insight, insight_id)
    if row is None or row.user_id != user.id or row.kind != paper.KIND:
        raise HTTPException(status_code=404, detail="Edition not found")
    return row


def _settings_done(request: Request, msg: str = "today_saved", panel_page: str = "/manage/today") -> Response:
    """Where a change to Today's layout lands: back in the settings panel it came from, else on Today."""
    return RedirectResponse(f"{panel_page}?msg={msg}" if in_panel(request) else "/?saved=1", status_code=303)


async def _save_paper_config(session: AsyncSession, user: User, config: dict[str, Any]) -> None:
    db_user = await session.get(User, user.id)
    settings = dict(db_user.settings or {})
    settings["paper"] = config
    db_user.settings = settings
    user.settings = settings
    await session.flush()


async def _save_summary_prefs(session: AsyncSession, user: User, prefs: dict[str, Any]) -> None:
    db_user = await session.get(User, user.id)
    settings = dict(db_user.settings or {})
    settings["summaries"] = prefs
    db_user.settings = settings
    user.settings = settings
    await session.flush()


@router.post("/insights/paper/settings")
async def save_paper_settings(request: Request, user: CsrfUser, session: DB):
    form = await request.form()
    config = paper.config_from_form(form, paper.paper_config(user))
    await _save_paper_config(session, user, config)
    prefs = ai_insights.summary_prefs_from_form(form, ai_insights.summary_prefs(user))
    await _save_summary_prefs(session, user, prefs)
    if ai_on(user, "paper"):
        await paper.daily_paper(session, user, paper.today(), config=config)
    await session.commit()
    return _settings_done(request)


@router.post("/insights/paper/{insight_id}/summaries")
async def write_missing_summaries(request: Request, insight_id: uuid.UUID, user: CsrfUser, session: DB):
    """Queue eager summaries for every story of this edition that has none (the manual retry)."""
    edition = await _edition_or_404(session, user, insight_id)
    stories = paper.edition_stories(edition.body or {})
    ids = [u for u in (parse_uuid(s["item_id"]) for s in stories if not s.get("summary")) if u]
    owned = await user_owns_items(session, user.id, ids)
    queued = 0
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    for n, start in enumerate(range(0, len(owned), MISSING_CHUNK)):
        chunk = [str(i) for i in owned[start : start + MISSING_CHUNK]]
        try:
            job_id = queue.job_id_for(queue.AI_SUMMARIZE_ITEMS, f"missing:{edition.id}:{stamp}:{n}")
            await queue.enqueue(queue.AI_SUMMARIZE_ITEMS, str(user.id), chunk, _job_id=job_id)
            queued += len(chunk)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not enqueue missing summaries: %s", exc)
            if not queued:
                return RedirectResponse("/manage/today?msg=summaries_failed", status_code=303)
            break
    msg = "summaries_queued" if queued else "summaries_none"
    return RedirectResponse(f"/manage/today?msg={msg}", status_code=303)


@router.post("/insights/paper/{insight_id}/hide")
async def hide_story(
    request: Request, insight_id: uuid.UUID, user: CsrfUser, session: DB, key: Annotated[str, Form()]
):
    """Take one story off this edition without reading it (kept off on recompiles; its items stay unread)."""
    edition = await _edition_or_404(session, user, insight_id)
    body = _body(edition)
    hidden = list(body.get("hidden") or [])
    if key not in hidden:
        hidden.append(key)
    sections = []
    for section in body.get("sections") or []:
        section = dict(section)
        section["stories"] = [s for s in section["stories"] if s["key"] != key]
        section["brief"] = [s for s in section.get("brief", []) if s["key"] != key]
        section["count"] = len(section["stories"]) + len(section["brief"])
        section["unread"] = sum(1 for s in [*section["stories"], *section["brief"]] if not s["read"])
        if section["count"]:
            sections.append(section)
    body.update(hidden=hidden, sections=sections, story_count=max(0, int(body.get("story_count") or 1) - 1))
    edition.body = body
    await session.commit()
    if is_htmx(request):  # reader.js takes the row off the page
        return Response(status_code=204, headers=hx_trigger("story-removed"))
    return RedirectResponse(f"/insights/{edition.id}", status_code=303)


@router.post("/insights/paper/{insight_id}/read")
async def read_stories(
    request: Request,
    insight_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
    key: Annotated[list[str] | None, Form()] = None,
    section: Annotated[str, Form()] = "",
):
    """Mark stories read by ``key``, a whole ``section``, or the edition when neither is given.

    The page names the stories it shows: the edition may have been recompiled since, moving them between sections.
    reader.js gets back the ids that changed and an undo token.
    """
    edition = await _edition_or_404(session, user, insight_id)
    body = edition.body or {}
    if key:
        targets = [s for s in paper.edition_stories(body) if s["key"] in set(key)]
    elif section:
        targets = paper.edition_stories(
            {"sections": [s for s in body.get("sections") or [] if s["key"] == section]}
        )
    else:
        targets = paper.edition_stories(body)
    if not targets and (key or section):
        raise HTTPException(status_code=404, detail="Story not found")
    ids = [u for u in (parse_uuid(m["item_id"]) for s in targets for m in s["members"]) if u]
    owned = await user_owns_items(session, user.id, ids)
    # The story's copies outside the edition (an older one in the cluster, the same link in another feed) too:
    # reading a story here reads the article everywhere.
    changed = await unread_state_ids(session, user.id, await with_copies(session, user.id, owned))
    await set_read(session, user.id, changed, True)
    await session.commit()
    headers = hx_trigger("counts-changed")
    if not is_htmx(request):
        return RedirectResponse(f"/insights/{edition.id}", status_code=303, headers=headers)
    token = await save_undo(user.id, changed)
    return JSONResponse({"read": [str(i) for i in changed], "undo": token}, headers=headers)


@router.post("/insights/paper/hide-section")
async def hide_section(request: Request, user: CsrfUser, session: DB, key: Annotated[str, Form()]):
    """Turn a section off in the layout (undo from the customize panel)."""
    config = paper.paper_config(user)
    key = key.strip().lower()
    found = False
    for entry in config["sections"]:
        if entry["key"] == key:
            entry["on"] = False
            found = True
    if not found and key:
        config["sections"].append({"key": key, "on": False, "limit": None})
    await _save_paper_config(session, user, config)
    if ai_on(user, "paper"):
        await paper.daily_paper(session, user, paper.today(), config=config)
    await session.commit()
    return _settings_done(request)


@router.post("/insights/paper/mute-feed")
async def mute_feed(
    request: Request,
    user: CsrfUser,
    session: DB,
    feed_id: Annotated[str, Form()],
    limit: Annotated[int | None, Form()] = None,
):
    """Keep a busy source in check from Settings → Feeds: mute it in Today, or (``limit``) cap its stories a day."""
    config = paper.paper_config(user)
    fid = parse_uuid(feed_id)
    if fid and limit is not None:
        config["feed_limits"][str(fid)] = max(0, min(50, limit))
    elif fid and str(fid) not in config["muted_feeds"]:
        config["muted_feeds"].append(str(fid))
    await _save_paper_config(session, user, config)
    if ai_on(user, "paper"):
        await paper.daily_paper(session, user, paper.today(), config=config)
    await session.commit()
    return _settings_done(request, "feed_limited", "/manage/feeds")


# ---------------------------------------------------------------------------
# Generate / prune actions shared by the digest
# ---------------------------------------------------------------------------


@router.post("/insights/generate")
async def generate(request: Request, user: CsrfUser, session: DB, kind: Annotated[str, Form()] = "daily"):
    if kind == "paper":
        if ai_on(user, "paper"):
            await paper.daily_paper(session, user, paper.today())
            await session.commit()
        return RedirectResponse("/", status_code=303)
    job = queue.AI_WEEKLY_REVIEW if kind == "weekly" else queue.AI_DAILY_DIGEST
    try:
        # same day-/week-qualified id as the cron dispatcher, so a manual run never double-queues today's job
        from pensieve.ai.jobs import digest_job_id, weekly_job_id  # type: ignore[import-not-found]

        job_id = weekly_job_id(user.id) if kind == "weekly" else digest_job_id(user.id)
        await queue.enqueue(job, str(user.id), _job_id=job_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not enqueue %s: %s", job, exc)
    target = "/insights/weekly" if kind == "weekly" else "/insights/digest"
    return RedirectResponse(f"{target}?queued=1", status_code=303)


@router.post("/insights/{insight_id}/skip-read")
async def skip_read(request: Request, insight_id: uuid.UUID, user: CsrfUser, session: DB):
    insight = await session.get(Insight, insight_id)
    if insight is None or insight.user_id != user.id:
        raise HTTPException(status_code=404, detail="Insight not found")
    skip = (insight.body or {}).get("safe_to_skip") or {}
    ids = [u for u in (parse_uuid(x) for x in skip.get("item_ids") or []) if u]
    owned = await user_owns_items(session, user.id, ids)
    await set_read(session, user.id, await with_copies(session, user.id, owned), True)
    body = dict(insight.body or {})
    body["safe_to_skip"] = dict(skip, done=True, marked=len(owned))
    insight.body = body
    await session.commit()
    ctx = {"insight": insight, "safe_to_skip": body["safe_to_skip"], "marked": len(owned)}
    return render(request, "partials/safe_to_skip.html", ctx, user=user, headers=hx_trigger("counts-changed"))
