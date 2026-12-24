"""Article pane and per-item state endpoints."""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query, Request
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pensieve import queue
from pensieve.ai import paper
from pensieve.ai.common import ai_on
from pensieve.ai.insights import summary_prefs
from pensieve.ai.memory import record_correction
from pensieve.models import (
    FEED_KIND_SAVED,
    FEED_OPEN_AUTO,
    FEED_OPEN_FEED,
    FEED_OPEN_MODES,
    FEED_OPEN_READER,
    AIJob,
    Cluster,
    ClusterItem,
    Feed,
    Item,
    ItemAI,
    ItemChat,
    ItemState,
    Note,
    Snapshot,
    User,
)
from pensieve.subscriptions import followed
from pensieve.web.queries import get_state, get_user_item, set_read, set_starred, upsert_states, with_copies
from pensieve.web.templating import DB, CsrfUser, CurrentUser, hx_trigger, is_htmx, render

log = logging.getLogger(__name__)
router = APIRouter()


async def load_item(session: AsyncSession, user: User, item_id: uuid.UUID) -> tuple[Item, Feed]:
    pair = await get_user_item(session, user, item_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return pair


READER_MIN_CHARS = 120  # an extraction shorter than this is nav/boilerplate, not the article
THIN_TEXT_CHARS = (
    700  # a feed body shorter than this is a link post (HN, link blogs): open Reader view for it
)
#: Pictures and players declared smaller than this are chrome: tracking pixels, feed badges, share icons.
MEDIA_MIN_PX = 64
_MEDIA_TAG_RE = re.compile(r"<(img|picture|figure|video|audio|iframe)\b([^>]*)>", re.IGNORECASE)
_PX_RE = re.compile(r"\b(?:width|height)\s*=\s*[\"']?\s*(\d+)", re.IGNORECASE)


def strip_tags(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", html or "").strip()


def carries_media(html: str) -> bool:
    """True when the entry's body is carried by a picture or a player rather than by its text.

    A comic, a photo post or a video post is complete as it arrives, however few characters it has; counting
    only characters would call it a link post and send it to Reader view, which has nothing better to find.
    """
    for _tag, attrs in _MEDIA_TAG_RE.findall(html or ""):
        sizes = [int(n) for n in _PX_RE.findall(attrs)]
        if sizes and max(sizes) < MEDIA_MIN_PX:
            continue  # a tracking pixel or a badge, not the article
        return True
    return False


def is_thin(item) -> bool:
    """True when the feed entry carries no real article: little text, or text that is mostly link chrome."""
    text = (item.content_text or "").strip()
    if len(text) >= THIN_TEXT_CHARS:
        return False
    if carries_media(item.content_html or ""):
        return False
    return bool(item.url)


def wants_auto_reader(user) -> bool:
    return bool((user.settings or {}).get("auto_reader", True))


def feed_open_mode(feed) -> str:
    """The subscription's answer to "how do items here open?", for the times the heuristic guesses wrong."""
    mode = getattr(feed, "open_mode", None) or FEED_OPEN_AUTO
    return mode if mode in FEED_OPEN_MODES else FEED_OPEN_AUTO


async def story_copies(session: AsyncSession, user: User, item: Item, cluster: Cluster | None) -> list[dict]:
    """The sources that carry this story, one entry each, newest first; the open item stands for its own source."""
    if cluster is None:
        return []
    rows = await session.execute(
        select(Item.id, Feed.id, Feed.title, Feed.url)
        .join(ClusterItem, ClusterItem.item_id == Item.id)
        .join(Feed, Feed.id == Item.feed_id)
        .where(ClusterItem.cluster_id == cluster.id, Feed.user_id == user.id, followed())
        .order_by(Item.published_at.desc(), Item.id)
    )
    copies: dict[uuid.UUID, dict] = {}
    for iid, fid, title, url in rows:
        if fid not in copies or iid == item.id:
            copies[fid] = {"id": iid, "feed_id": fid, "source": title or url, "current": iid == item.id}
    return list(copies.values())


def as_story(item: Item, feed: Feed, ai: ItemAI | None, copies: list[dict]) -> dict:
    """What tuning needs to know about an item: its heaviest tag and every source that carries it."""
    conf = (ai.confidences or {}) if ai else {}
    tags = sorted(ai.tags or [], key=lambda t: -float(conf.get(t, 0.5))) if ai else []
    feeds = [{"id": str(c["feed_id"]), "title": c["source"]} for c in copies]
    return {
        "tag": tags[0] if tags else None,
        "tags": tags,
        "feeds": feeds or [{"id": str(feed.id), "title": feed.title or feed.url}],
    }


def summary_mark(summary: str | None) -> str:
    """A short fingerprint, so a poll can tell a rewritten summary from the one it replaces."""
    return hashlib.sha1((summary or "").encode()).hexdigest()[:12]


async def article_context(session: AsyncSession, user: User, item: Item, feed: Feed) -> dict:
    state = await get_state(session, user, item.id)
    ai = await session.get(ItemAI, (user.id, item.id))
    notes = list(
        await session.scalars(
            select(Note).where(Note.user_id == user.id, Note.item_id == item.id).order_by(Note.created_at)
        )
    )
    cluster = (
        await session.execute(
            select(Cluster)
            .join(ClusterItem, ClusterItem.cluster_id == Cluster.id)
            .where(ClusterItem.item_id == item.id, Cluster.user_id == user.id)
        )
    ).scalar_one_or_none()
    related: list = []
    try:
        from pensieve.ai.service import related_history  # type: ignore[import-not-found]

        related = list(await related_history(session, user, item, limit=5) or [])
    except Exception:  # noqa: BLE001  AI is additive; never let it break the reader
        related = []
    copies = await story_copies(session, user, item, cluster)
    story_summary = ai.summary if ai else None
    if not story_summary and len(copies) > 1:  # another source's copy may have been summarized instead
        story_summary = await session.scalar(
            select(ItemAI.summary)
            .where(
                ItemAI.user_id == user.id, ItemAI.item_id.in_([c["id"] for c in copies]), ItemAI.summary != ""
            )
            .limit(1)
        )
    config = paper.paper_config(user)
    story = as_story(item, feed, ai, copies)
    ai_tags = []
    if ai:
        for name in ai.tags or []:
            ai_tags.append((name, float((ai.confidences or {}).get(name, 0) or 0)))
    snapshot = await session.scalar(
        select(Snapshot).where(Snapshot.user_id == user.id, Snapshot.item_id == item.id)
    )
    chat_on = ai_on(user, "chat")
    has_chat = chat_on and await session.get(ItemChat, (user.id, item.id)) is not None
    is_saved = feed.kind == FEED_KIND_SAVED
    # "Stub" is what the entry looks like; the subscription's own setting has the last word over it.
    mode = feed_open_mode(feed)
    stub = is_thin(item) and not is_saved
    prefers_reader = not is_saved and (mode == FEED_OPEN_READER or (mode == FEED_OPEN_AUTO and stub))
    thin = stub and mode != FEED_OPEN_FEED
    return {
        "item": item,
        "feed": feed,
        "state": state,
        "is_read": bool(state and state.is_read),
        "is_starred": bool(state and state.is_starred),
        "user_tags": list(state.tags) if state and state.tags else [],
        "ai": ai,
        "ai_tags": ai_tags,
        "notes": notes,
        "cluster": cluster,
        "related": related,
        "thin": thin,
        "open_mode": mode,
        "use_reader": bool(item.reader_html) and prefers_reader,
        # A feed pinned to Reader view opens there whatever the reader's global preference says.
        "auto_reader": (
            prefers_reader
            and (mode == FEED_OPEN_READER or wants_auto_reader(user))
            and bool(item.url)
            and not item.reader_html
        ),
        "web_fallback": False,
        "snapshot": snapshot,
        "is_saved": is_saved,
        "archive_mode": "article",
        "chat_on": chat_on,
        "has_chat": has_chat,
        "copies": copies,
        "summary": story_summary,
        "show_why": summary_prefs(user)["why"] != "off",
        "paper_on": ai_on(user, "paper"),
        "boost": paper.story_boost(story, config["tuning"]),
        "tune_line": paper.tune_summary(config, story),
    }


def state_headers(item: Item, is_read: bool | None = None, is_starred: bool | None = None) -> dict[str, str]:
    detail: dict = {"id": str(item.id)}
    if is_read is not None:
        detail["read"] = is_read
    if is_starred is not None:
        detail["starred"] = is_starred
    return hx_trigger("counts-changed", **{"item-state": detail})


@router.get("/items/{item_id}")
async def article(
    request: Request,
    item_id: uuid.UUID,
    user: CurrentUser,
    session: DB,
    keep_unread: int = 0,
    source: Annotated[str, Query(alias="from")] = "",
):
    """Render the article. Pure: marking it read is a separate ``POST /items/{id}/open`` the partial fires
    after it renders (unless ``keep_unread=1``), so prefetches, caches and crawlers never change state.
    ``from=paper``: opened from a paper story, so opening it reads every copy, like the paper's Mark read."""
    item, feed = await load_item(session, user, item_id)
    ctx = await article_context(session, user, item, feed)
    # Opening a saved link must not archive it (read = Archive for Save link); that stays an explicit action.
    ctx["auto_open"] = not keep_unread and not ctx["is_read"] and not ctx["is_saved"]
    ctx["open_copies"] = source == "paper"
    if is_htmx(request):
        return render(request, "partials/article.html", ctx, user=user)
    # Deep link: render the whole reader with the article open, in the list it was opened from.
    from pensieve.web.reader import render_reader, resolve_view

    article_html = render(
        request, "partials/article.html", {**ctx, "embedded": True}, user=user
    ).body.decode()
    if source == "paper" and ctx["paper_on"]:
        from pensieve.web.insights import paper_today

        return await paper_today(request, user, session, article_html=article_html)
    view = await resolve_view(session, user, "all", None)
    return await render_reader(request, session, user, view, article_html=article_html)


@router.post("/items/{item_id}/open")
async def open_item(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
    copies: int = 0,
):
    """The read side effect of opening an article: marks it read once and returns the refreshed toolbar.
    ``copies=1`` (opened from the paper) reads the story's other copies too."""
    item, feed = await load_item(session, user, item_id)
    state = await get_state(session, user, item.id)
    headers = None
    if not (state and state.is_read):
        ids = await with_copies(session, user.id, [item.id]) if copies else [item.id]
        await set_read(session, user.id, ids, True)
        await session.commit()
        headers = state_headers(item, is_read=True)
    return await _toolbar_response(request, session, user, item, feed, headers)


@router.get("/items/{item_id}/toolbar")
async def toolbar(
    request: Request,
    item_id: uuid.UUID,
    user: CurrentUser,
    session: DB,
):
    item, feed = await load_item(session, user, item_id)
    ctx = await article_context(session, user, item, feed)
    return render(request, "partials/toolbar.html", ctx, user=user)


async def _toolbar_response(request, session, user, item, feed, headers):
    ctx = await article_context(session, user, item, feed)
    return render(request, "partials/toolbar.html", ctx, user=user, headers=headers)


@router.post("/items/{item_id}/read")
async def mark_read(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
):
    item, feed = await load_item(session, user, item_id)
    await set_read(session, user.id, [item.id], True)
    await session.commit()
    return await _toolbar_response(request, session, user, item, feed, state_headers(item, is_read=True))


@router.post("/items/{item_id}/unread")
async def mark_unread(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
):
    item, feed = await load_item(session, user, item_id)
    await set_read(session, user.id, [item.id], False)
    await session.commit()
    return await _toolbar_response(request, session, user, item, feed, state_headers(item, is_read=False))


@router.post("/items/{item_id}/star")
async def star(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
):
    item, feed = await load_item(session, user, item_id)
    await set_starred(session, user.id, item.id, True)
    await session.commit()
    from pensieve.archive.save import archive_after_star

    await archive_after_star(session, user.id, [item.id])
    return await _toolbar_response(request, session, user, item, feed, state_headers(item, is_starred=True))


@router.post("/items/{item_id}/unstar")
async def unstar(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
):
    item, feed = await load_item(session, user, item_id)
    await set_starred(session, user.id, item.id, False)
    await session.commit()
    return await _toolbar_response(request, session, user, item, feed, state_headers(item, is_starred=False))


@router.post("/items/{item_id}/reader-mode")
async def reader_mode(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
    off: Annotated[int, Form()] = 0,
    auto: Annotated[int, Form()] = 0,
):
    """Switch the body to Reader view. ``auto=1`` is the first-render trigger for thin items: a failed or
    empty extraction then shows the web-page fallback card instead of an error banner."""
    item, feed = await load_item(session, user, item_id)
    ctx = await article_context(session, user, item, feed)
    ctx["auto_reader"] = False  # never re-trigger from the swapped body
    error = None
    if off:
        ctx["use_reader"] = False
    else:
        if not item.reader_html:
            if not item.url:
                error = "This item has no link to extract."
            else:
                try:
                    from pensieve.fetch.reader_mode import (
                        extract_reader_html,  # type: ignore[import-not-found]
                    )

                    html = await extract_reader_html(item.url)
                except ImportError:
                    html = None
                    error = "Reader view is not available yet."
                except Exception as exc:  # noqa: BLE001
                    log.warning("reader mode failed for %s: %s", item.id, exc)
                    html = None
                    error = "Couldn't extract a reader view for this page."
                if html and len(strip_tags(html)) >= READER_MIN_CHARS:
                    item.reader_html = html
                    item.reader_fetched_at = datetime.now(UTC)
                    await session.commit()
                elif not error:
                    error = "Nothing readable was found on that page."
        ctx["use_reader"] = bool(item.reader_html) and not error
    if error and item.url and not off:
        # The page needs a browser (JS app, paywall, image post, or an aggregator's own site). Offer it.
        ctx["web_fallback"] = True
        ctx["fallback_reason"] = error
        error = None if auto else error
    ctx["error"] = error
    return render(request, "partials/body.html", ctx, user=user)


@router.post("/items/{item_id}/summarize")
async def summarize(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
):
    item, _feed = await load_item(session, user, item_id)
    ai = await session.get(ItemAI, (user.id, item.id))
    error = None
    if not (ai and ai.summary):
        try:
            await queue.enqueue(
                queue.AI_SUMMARIZE_ITEM,
                str(user.id),
                str(item.id),
                _job_id=queue.job_id_for(queue.AI_SUMMARIZE_ITEM, item.id),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("could not enqueue summary for %s: %s", item.id, exc)
            error = "The AI queue is unavailable right now."
    ctx = {
        "item": item,
        "summary": ai.summary if ai else None,
        "show_why": summary_prefs(user)["why"] != "off",
        "pending": not (ai and ai.summary) and not error,
        "error": error,
    }
    return render(request, "partials/summary.html", ctx, user=user)


@router.post("/items/{item_id}/rewrite")
async def rewrite_summary(
    request: Request, item_id: uuid.UUID, user: CsrfUser, session: DB, note: Annotated[str, Form()] = ""
):
    """The reader rejects a summary (usually its why-it-matters): keep what was wrong as a correction and queue a
    rewrite that carries their note. Returns the summary block, polling until a different summary lands."""
    item, _feed = await load_item(session, user, item_id)
    ai = await session.get(ItemAI, (user.id, item.id))
    old = ai.summary if ai else None
    note = " ".join(note.split())[:400]
    await record_correction(
        session, user, "item_summary", item.id, "why_it_matters", old, note or "off-target"
    )
    await session.commit()
    error = None
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    try:
        await queue.enqueue(
            queue.AI_SUMMARIZE_ITEM,
            str(user.id),
            str(item.id),
            note,
            _job_id=queue.job_id_for(queue.AI_SUMMARIZE_ITEM, f"{item.id}:rewrite:{stamp}"),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not enqueue rewrite for %s: %s", item.id, exc)
        error = "The AI queue is unavailable right now."
    ctx = {"item": item, "pending": error is None, "error": error, "old": summary_mark(old) if old else ""}
    return render(request, "partials/summary.html", ctx, user=user)


@router.post("/items/{item_id}/tune")
async def tune(
    request: Request, item_id: uuid.UUID, user: CsrfUser, session: DB, direction: Annotated[str, Form()]
):
    """ "More like this" / "Less" / reset: steps the item's main tag and its sources in the reader's tuning, records
    a correction for the profile, and recompiles today's edition so the next open reflects it."""
    if direction not in paper.TUNE_DIRECTIONS:
        raise HTTPException(status_code=400, detail="Unknown direction")
    item, feed = await load_item(session, user, item_id)
    ctx = await article_context(session, user, item, feed)
    story = as_story(item, feed, ctx["ai"], ctx["copies"])
    config = paper.apply_tune(paper.paper_config(user), story, direction)
    db_user = await session.get(User, user.id)
    db_user.settings = user.settings = {**(db_user.settings or {}), "paper": config}
    what = ", ".join(x for x in [story["tag"], *[f["title"] for f in story["feeds"]]] if x)
    reset = direction == "reset"
    await record_correction(
        session,
        user,
        "paper_story",
        str(item.id),
        "preference",
        None if reset else item.title,
        f"reset: {what}" if reset else f"{direction} of: {what}",
    )
    if ai_on(user, "paper"):
        await paper.daily_paper(session, user, paper.today(), config=config)
    await session.commit()
    ctx.update(boost=paper.story_boost(story, config["tuning"]), tune_line=paper.tune_summary(config, story))
    headers = hx_trigger(f"paper-tuned-{direction}")
    return render(request, "partials/story_tune.html", ctx, user=user, headers=headers)


SUMMARY_MAX_POLLS = 30  # x 2 s: give up after a minute and offer a retry instead of polling forever


@router.get("/items/{item_id}/summary")
async def summary_poll(
    request: Request,
    item_id: uuid.UUID,
    user: CurrentUser,
    session: DB,
    n: int = 0,
    old: str = "",
):
    """Polled every 2 s until a summary lands; ``old`` is the :func:`summary_mark` of one being rewritten."""
    item, _feed = await load_item(session, user, item_id)
    ai = await session.get(ItemAI, (user.id, item.id))
    error = None
    ready = bool(ai and ai.summary and summary_mark(ai.summary) != old)
    if not ready:
        job = await session.scalar(
            select(AIJob)
            .where(AIJob.kind == "summarize", AIJob.target_id == item.id, AIJob.user_id == user.id)
            .order_by(AIJob.created_at.desc())
            .limit(1)
        )
        # While a rewrite waits, the newest job may be an old failure: only one that just ended counts.
        recent = job is not None and (
            not old or (job.finished_at and datetime.now(UTC) - job.finished_at < timedelta(minutes=5))
        )
        if recent and job.status in {"failed", "partial"}:
            error = "The summary failed: " + (job.last_error or "the AI gateway did not answer.")[:160]
        elif n >= SUMMARY_MAX_POLLS:
            error = "The summary is taking longer than usual."
    ctx = {
        "item": item,
        "summary": ai.summary if ready else None,
        "show_why": summary_prefs(user)["why"] != "off",
        "pending": not ready and not error,
        "error": error,
        "old": old,
        "n": n + 1,
    }
    return render(request, "partials/summary.html", ctx, user=user)


@router.post("/items/{item_id}/note")
async def note(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
    body: Annotated[str, Form()] = "",
    quote: Annotated[str, Form()] = "",
    note_id: Annotated[str, Form()] = "",
    delete: Annotated[int, Form()] = 0,
):
    item, feed = await load_item(session, user, item_id)
    existing = None
    if note_id:
        try:
            existing = await session.get(Note, uuid.UUID(note_id))
        except ValueError:
            existing = None
        if existing and (existing.user_id != user.id or existing.item_id != item.id):
            existing = None
    if existing is None and not delete:
        existing = await session.scalar(
            select(Note)
            .where(Note.user_id == user.id, Note.item_id == item.id)
            .order_by(Note.created_at.desc())
        )
    if delete:
        if existing:
            await session.delete(existing)
    elif existing:
        existing.body = body.strip()
        existing.quote = quote.strip()
    elif body.strip() or quote.strip():
        session.add(Note(user_id=user.id, item_id=item.id, body=body.strip(), quote=quote.strip()))
    await session.commit()
    ctx = await article_context(session, user, item, feed)
    return render(request, "partials/notes.html", ctx, user=user)


@router.post("/items/{item_id}/tag")
async def tag(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
    name: Annotated[str, Form()] = "",
    op: Annotated[str, Form()] = "add",
):
    item, feed = await load_item(session, user, item_id)
    name = name.strip()[:120]
    if name:
        state = await get_state(session, user, item.id)
        tags = list(state.tags) if state and state.tags else []
        if op == "remove":
            tags = [t for t in tags if t != name]
            ai = await session.get(ItemAI, (user.id, item.id))
            if ai and name in (ai.tags or []):
                before = list(ai.tags)
                ai.tags = [t for t in ai.tags if t != name]
                conf = dict(ai.confidences or {})
                conf.pop(name, None)
                ai.confidences = conf
                try:
                    from pensieve.ai.service import record_correction  # type: ignore[import-not-found]

                    # full before/after lists: the tagging few-shot renders "AI said [...] -> reader kept [...]"
                    await record_correction(
                        session, user, "item_tag", item.id, "tags", ",".join(before), ",".join(ai.tags)
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("record_correction unavailable: %s", exc)
        elif name not in tags:
            tags.append(name)
        await upsert_states(session, user.id, [item.id], tags=tags)
        await session.commit()
    ctx = await article_context(session, user, item, feed)
    return render(request, "partials/tags.html", ctx, user=user)


@router.post("/items/{item_id}/unmerge")
async def unmerge(
    request: Request,
    item_id: uuid.UUID,
    user: CsrfUser,
    session: DB,
):
    item, feed = await load_item(session, user, item_id)
    error = None
    try:
        from pensieve.ai.service import unmerge as ai_unmerge  # type: ignore[import-not-found]

        await ai_unmerge(session, user, item.id)
        await session.commit()
    except ImportError:
        error = "Splitting stories isn't available yet."
    except Exception as exc:  # noqa: BLE001
        log.warning("unmerge failed for %s: %s", item.id, exc)
        error = "Couldn't split this story out of its group."
    ctx = await article_context(session, user, item, feed)
    ctx["error"] = error
    return render(request, "partials/toolbar.html", ctx, user=user, headers=hx_trigger("list-changed"))


@router.get("/clusters/{cluster_id}")
async def cluster_items(
    request: Request,
    cluster_id: uuid.UUID,
    user: CurrentUser,
    session: DB,
):
    cluster = await session.get(Cluster, cluster_id)
    if cluster is None or cluster.user_id != user.id:
        raise HTTPException(status_code=404, detail="Cluster not found")
    state = aliased(ItemState)
    rows = (
        await session.execute(
            select(Item, Feed, state, ClusterItem.similarity)
            .join(ClusterItem, ClusterItem.item_id == Item.id)
            .join(Feed, Feed.id == Item.feed_id)
            .outerjoin(state, and_(state.item_id == Item.id, state.user_id == user.id))
            .where(ClusterItem.cluster_id == cluster.id, Feed.user_id == user.id, followed())
            .order_by(Item.published_at.desc())
        )
    ).all()
    members = [
        {
            "item": i,
            "feed": f,
            "is_read": bool(s and s.is_read),
            "is_starred": bool(s and s.is_starred),
            "sim": sim,
        }
        for i, f, s, sim in rows
    ]
    return render(request, "partials/cluster.html", {"cluster": cluster, "members": members}, user=user)
