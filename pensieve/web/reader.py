"""Three-pane reader: views, list partials with infinite scroll, nav counts, mark-all-read with undo."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import and_, exists, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pensieve.ai.common import ai_on
from pensieve.models import (
    FEED_KIND_SAVED,
    Cluster,
    ClusterItem,
    Feed,
    Folder,
    Item,
    ItemAI,
    ItemState,
    Tag,
    User,
)
from pensieve.subscriptions import followed
from pensieve.web.cursor import decode_cursor, encode_cursor
from pensieve.web.queries import (
    NavCounts,
    get_cached_nav_counts,
    is_unread,
    mark_read_where,
    not_hidden,
    parse_uuid,
    set_cached_nav_counts,
    undo_read,
)
from pensieve.web.templating import (
    DB,
    CsrfUser,
    CurrentUser,
    hx_trigger,
    is_htmx,
    local_time,
    render,
    snippet,
    summary_blocks,
)
from pensieve.web.undo import load_undo, save_undo

router = APIRouter()

PAGE_SIZE = 40
VIEW_KINDS = {"all", "unread", "starred", "folder", "feed", "tag", "saved"}
KEYED_KINDS = {"folder", "feed", "tag", "saved"}
#: Pages with a place in the sidebar that are not lists of items.
PAGE_VIEWS = {"today": "Today", "search": "Search and ask", "settings": "Settings", "briefings": "Briefings"}
#: Saved-links views, Pocket style: My list (unread), Archive (read), All.
SAVED_KEYS = {None: "My list", "archive": "Archive", "all": "All saved"}
#: Three-way read filter on the list, orthogonal to the view.
STATUSES = ("unread", "all", "read")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


@dataclass
class View:
    kind: str
    key: str | None = None
    title: str = ""
    folder_id: uuid.UUID | None = None
    feed_id: uuid.UUID | None = None
    tag: str | None = None

    @property
    def path(self) -> str:
        if self.kind == "today":
            return "/"
        return f"/reader/{self.kind}" + (f"/{self.key}" if self.key else "")

    @property
    def name(self) -> str:
        return self.kind + (f"/{self.key}" if self.key else "")


@dataclass
class ListOptions:
    grouped: bool = True
    sort: str = "newest"
    status: str = "unread"
    """One of :data:`STATUSES`; what the list keeps, inside whatever the view already selects."""
    after: str | None = None
    """Keyset cursor (``<published_usec>.<id hex>``) of the last row of the previous page; None = first page."""

    @property
    def query(self) -> str:
        return self.q()

    def q(self, grouped: bool | None = None, sort: str | None = None, status: str | None = None) -> str:
        """This page's query string with some options replaced: the one way templates build list links."""
        g = self.grouped if grouped is None else grouped
        return f"grouped={1 if g else 0}&sort={sort or self.sort}&status={status or self.status}"

    @property
    def first_page(self) -> bool:
        return not self.after


@dataclass
class Row:
    item: Item
    feed: Feed
    is_read: bool
    is_starred: bool
    cluster_id: uuid.UUID | None = None
    source_count: int = 1
    favicons: list[str | None] = field(default_factory=list)
    line: str = ""
    """One line about the item: the first bullet of its summary, else the start of its text."""
    heading: str = ""
    """Set on the first row of each stretch of time ("Last 3 hours", "Yesterday"); empty on the others."""


@dataclass
class FolderNav:
    folder: Folder | None
    feeds: list[tuple[Feed, int]]
    count: int


@dataclass
class NavData:
    view: View
    total_unread: int
    starred: int
    saved: int
    folders: list[FolderNav]
    inbox: list[tuple[Feed, int]]
    inbox_count: int
    user_tags: list[tuple[str, int]]
    ai_tags: list[tuple[str, int]]


def status_applies(view: View) -> bool:
    """False where the view is itself a read state: "All unread" and the Saved tabs already are the filter."""
    return view.kind not in {"unread", "saved"}


def view_status(view: View) -> str:
    """The read state a view without the filter stands for, so its control still reads true."""
    if view.kind == "unread":
        return "unread"
    if view.kind == "saved":
        return {None: "unread", "archive": "read"}.get(view.key, "all")
    return default_status(view)


def default_status(view: View) -> str:
    """Unread first, except where the view's own name promises everything it holds."""
    return "all" if view.kind in {"all", "starred"} else "unread"


def list_options(request: Request, view: View | None = None) -> ListOptions:
    params = request.query_params
    grouped_raw = params.get("grouped")
    grouped = True if grouped_raw is None else grouped_raw in {"1", "true", "on"}
    sort = params.get("sort", "newest")
    if sort not in {"newest", "oldest"}:
        sort = "newest"
    if view is None:
        status = "all"
    elif not status_applies(view):
        status = view_status(view)
    else:
        status = params.get("status") or ""
        if status not in STATUSES:
            status = default_status(view)
    after = params.get("after") or None
    if after and decode_cursor(after) is None:
        after = None
    return ListOptions(grouped=grouped, sort=sort, status=status, after=after)


async def resolve_view(session: AsyncSession, user: User, kind: str, key: str | None) -> View:
    if kind not in VIEW_KINDS:
        raise HTTPException(status_code=404, detail="Unknown view")
    if kind == "all":
        return View("all", title="All items")
    if kind == "unread":
        return View("unread", title="Unread")
    if kind == "starred":
        return View("starred", title="Starred")
    if kind == "saved":
        if key not in SAVED_KEYS:
            raise HTTPException(status_code=404, detail="Unknown view")
        return View("saved", key=key, title=SAVED_KEYS[key])
    if kind == "folder":
        folder_id = parse_uuid(key)
        folder = await session.get(Folder, folder_id) if folder_id else None
        if folder is None or folder.user_id != user.id:
            raise HTTPException(status_code=404, detail="Folder not found")
        return View("folder", key=str(folder.id), title=folder.name, folder_id=folder.id)
    if kind == "feed":
        feed_id = parse_uuid(key)
        feed = await session.get(Feed, feed_id) if feed_id else None
        if feed is None or feed.user_id != user.id:
            raise HTTPException(status_code=404, detail="Feed not found")
        return View("feed", key=str(feed.id), title=feed.title or feed.url, feed_id=feed.id)
    if not key:
        raise HTTPException(status_code=404, detail="Tag not found")
    return View("tag", key=key, title=f"#{key}", tag=key)


def cluster_subquery(user_id: uuid.UUID):
    active = (
        select(ClusterItem.cluster_id, func.count(func.distinct(Item.feed_id)).label("source_count"))
        .join(Item, Item.id == ClusterItem.item_id)
        .join(Feed, Feed.id == Item.feed_id)
        .where(Feed.user_id == user_id, followed())
        .group_by(ClusterItem.cluster_id)
        .subquery()
    )
    return (
        select(
            ClusterItem.item_id.label("item_id"),
            ClusterItem.cluster_id.label("cluster_id"),
            Cluster.canonical_item_id.label("canonical_item_id"),
            func.coalesce(active.c.source_count, 1).label("source_count"),
        )
        .join(Cluster, Cluster.id == ClusterItem.cluster_id)
        .outerjoin(active, active.c.cluster_id == Cluster.id)
        .where(Cluster.user_id == user_id)
        .subquery("uc")
    )


def apply_view_filter(stmt, view: View, user_id: uuid.UUID, state, status: str | None = None):
    if view.kind not in {"starred", "saved"}:
        stmt = stmt.where(followed())
    # Saved links live in their own view (Pocket's list), not in the feed river.
    if view.kind in {"unread", "all"}:
        stmt = stmt.where(Feed.kind != FEED_KIND_SAVED)
    if view.kind == "unread":
        stmt = stmt.where(Feed.delivery == "normal")
    if view.kind == "saved":
        stmt = stmt.where(Feed.kind == FEED_KIND_SAVED)
        if view.key is None:
            stmt = stmt.where(is_unread(state))
        elif view.key == "archive":
            stmt = stmt.where(state.is_read.is_(True))
    if view.kind == "unread":
        stmt = stmt.where(is_unread(state))
    elif view.kind == "starred":
        stmt = stmt.where(state.is_starred.is_(True))
    elif view.kind == "folder":
        stmt = stmt.where(Feed.folder_id == view.folder_id)
    elif view.kind == "feed":
        stmt = stmt.where(Feed.id == view.feed_id)
    elif view.kind == "tag":
        ai_has = exists().where(
            ItemAI.item_id == Item.id, ItemAI.user_id == user_id, ItemAI.tags.any(view.tag)
        )
        stmt = stmt.where(or_(state.tags.any(view.tag), ai_has))
    # The three-way read filter, on top of the view. Counts pass status=None: the header reports the whole view.
    if status and status_applies(view):
        if status == "unread":
            stmt = stmt.where(is_unread(state))
        elif status == "read":
            stmt = stmt.where(state.is_read.is_(True))
    return stmt


def _filtered_stmt(view: View, user_id: uuid.UUID, columns, state, uc, status: str | None = None):
    stmt = (
        select(*columns)
        .select_from(Item)
        .join(Feed, Item.feed_id == Feed.id)
        .outerjoin(state, and_(state.item_id == Item.id, state.user_id == user_id))
        .outerjoin(uc, uc.c.item_id == Item.id)
        .where(Feed.user_id == user_id)
        .where(not_hidden(state))
    )
    return apply_view_filter(stmt, view, user_id, state, status)


def view_items_stmt(view: View, user_id: uuid.UUID, grouped: bool, status: str | None = None):
    """Base select of (Item, Feed, ItemState, cluster_id, source_count) for a view, user-scoped.

    Grouped: one row per cluster, represented by the cluster's canonical item when the view's filter keeps it,
    otherwise by the newest member that passes the filter (so an unread member still shows after the canonical
    was read, and a feed view shows its own member of a cross-feed story).
    """
    state = aliased(ItemState)
    uc = cluster_subquery(user_id)
    stmt = _filtered_stmt(
        view, user_id, [Item, Feed, state, uc.c.cluster_id, uc.c.source_count], state, uc, status
    )
    if grouped:
        representatives = (
            _filtered_stmt(view, user_id, [Item.id], state, uc, status)
            .where(uc.c.cluster_id.is_not(None))
            .distinct(uc.c.cluster_id)
            .order_by(
                uc.c.cluster_id,
                (uc.c.canonical_item_id == Item.id).desc(),
                Item.published_at.desc(),
                Item.id.desc(),
            )
            .correlate(None)
        )
        stmt = stmt.where(or_(uc.c.cluster_id.is_(None), Item.id.in_(representatives)))
    return stmt


#: A Hacker News entry's text is its links and score, which says nothing about the story.
_LINK_CHROME_RE = re.compile(r"^\s*Article URL:", re.IGNORECASE)


def row_line(item: Item, summary: str | None) -> str:
    if summary and (bullets := summary_blocks(summary)["bullets"]):
        return bullets[0]
    return "" if _LINK_CHROME_RE.match(item.content_text or "") else snippet(item.content_text, 140)


def time_heading(at: datetime, now: datetime | None = None) -> str:
    """The stretch of time a list row falls in, in the reader's timezone."""
    now = now or datetime.now(UTC)
    if now - at < timedelta(hours=3):
        return "Last 3 hours"
    day, this_day = local_time(at).date(), local_time(now).date()
    if day >= this_day:
        return "Earlier today"
    if day == this_day - timedelta(days=1):
        return "Yesterday"
    if this_day - day < timedelta(days=7):
        return day.strftime("%A")
    return _month(day, this_day)


def _month(day: date, this_day: date) -> str:
    return day.strftime("%B") if day.year == this_day.year else day.strftime("%B %Y")


def cursor_time(after: str | None) -> datetime | None:
    cursor = decode_cursor(after)
    return cursor[0] if cursor else None


async def list_rows(
    session: AsyncSession, user: User, view: View, opts: ListOptions
) -> tuple[list[Row], bool]:
    """One page of rows after the keyset cursor in ``opts.after``; stable when items arrive between pages."""
    stmt = view_items_stmt(view, user.id, opts.grouped, opts.status)
    key = tuple_(Item.published_at, Item.id)
    cursor = decode_cursor(opts.after)
    if opts.sort == "newest":
        stmt = stmt.order_by(Item.published_at.desc(), Item.id.desc())
        if cursor is not None:
            stmt = stmt.where(key < cursor)
    else:
        stmt = stmt.order_by(Item.published_at.asc(), Item.id.asc())
        if cursor is not None:
            stmt = stmt.where(key > cursor)
    stmt = stmt.limit(PAGE_SIZE + 1)
    result = (await session.execute(stmt)).all()
    has_more = len(result) > PAGE_SIZE
    rows: list[Row] = []
    for item, feed, state, cluster_id, source_count in result[:PAGE_SIZE]:
        rows.append(
            Row(
                item=item,
                feed=feed,
                is_read=bool(state and state.is_read),
                is_starred=bool(state and state.is_starred),
                cluster_id=cluster_id if opts.grouped else None,
                source_count=int(source_count or 1) if opts.grouped else 1,
            )
        )
    summaries = dict(
        (
            await session.execute(
                select(ItemAI.item_id, ItemAI.summary).where(
                    ItemAI.user_id == user.id, ItemAI.item_id.in_([r.item.id for r in rows])
                )
            )
        ).all()
    ) if rows else {}  # fmt: skip
    above = cursor_time(opts.after)
    last = time_heading(above) if above else ""
    for r in rows:
        r.line = row_line(r.item, summaries.get(r.item.id))
        heading = time_heading(r.item.published_at)
        r.heading, last = (heading if heading != last else ""), heading
    cluster_ids = [r.cluster_id for r in rows if r.cluster_id]
    if cluster_ids:
        fav = await session.execute(
            select(ClusterItem.cluster_id, Feed.icon_url)
            .join(Item, Item.id == ClusterItem.item_id)
            .join(Feed, Feed.id == Item.feed_id)
            .where(ClusterItem.cluster_id.in_(cluster_ids), Feed.user_id == user.id, followed())
        )
        icons: dict[uuid.UUID, list[str | None]] = {}
        for cid, icon in fav:
            icons.setdefault(cid, []).append(icon)
        for r in rows:
            if r.cluster_id:
                r.favicons = icons.get(r.cluster_id, [])[:4]
    return rows, has_more


async def view_counts(session: AsyncSession, user: User, view: View) -> tuple[int, int]:
    """(unread, total) for the current view."""
    state = aliased(ItemState)
    base = (
        select(func.count(Item.id), func.count(Item.id).filter(is_unread(state)))
        .select_from(Item)
        .join(Feed, Item.feed_id == Feed.id)
        .outerjoin(state, and_(state.item_id == Item.id, state.user_id == user.id))
        .where(Feed.user_id == user.id, not_hidden(state))
    )
    # The unread view counts every item in scope as "total" so the header reads "3 unread · 40 total".
    if view.kind == "unread":
        base = base.where(Feed.delivery == "normal")
    scope = View("all", title=view.title) if view.kind == "unread" else view
    base = apply_view_filter(base, scope, user.id, state)
    total, unread = (await session.execute(base)).one()
    return int(unread or 0), int(total or 0)


async def _nav_counts(session: AsyncSession, user: User) -> NavCounts:
    """Unread per feed, starred total and per-tag unread counts; cached ``NAV_CACHE_TTL_S`` per user."""
    cached = get_cached_nav_counts(user.id)
    if cached is not None:
        return cached
    state = aliased(ItemState)
    unread_join = (
        select(Feed.id, func.count(Item.id))
        .select_from(Item)
        .join(Feed, Item.feed_id == Feed.id)
        .outerjoin(state, and_(state.item_id == Item.id, state.user_id == user.id))
        .where(Feed.user_id == user.id, followed(), not_hidden(state), is_unread(state))
        .group_by(Feed.id)
    )
    unread_by_feed = {fid: int(n) for fid, n in await session.execute(unread_join)}
    starred = await session.scalar(
        select(func.count(ItemState.item_id)).where(
            ItemState.user_id == user.id, ItemState.is_starred.is_(True), ItemState.hidden.is_(False)
        )
    )
    # Tag counts (unread items per tag), for user tags on item_states and AI tags on item_ai.
    user_sq = (
        select(func.unnest(ItemState.tags).label("tag"))
        .select_from(ItemState)
        .join(Item, Item.id == ItemState.item_id)
        .join(Feed, Feed.id == Item.feed_id)
        .where(
            ItemState.user_id == user.id,
            followed(),
            ItemState.hidden.is_(False),
            ItemState.is_read.is_(False),
        )
        .subquery()
    )
    user_tag_counts = {
        t: int(n)
        for t, n in await session.execute(select(user_sq.c.tag, func.count()).group_by(user_sq.c.tag))
    }
    ai_sq = (
        select(func.unnest(ItemAI.tags).label("tag"))
        .select_from(ItemAI)
        .outerjoin(state, and_(state.item_id == ItemAI.item_id, state.user_id == user.id))
        .join(Item, Item.id == ItemAI.item_id)
        .join(Feed, Feed.id == Item.feed_id)
        .where(ItemAI.user_id == user.id, followed(), not_hidden(state), is_unread(state))
        .subquery()
    )
    ai_tag_counts = {
        t: int(n) for t, n in await session.execute(select(ai_sq.c.tag, func.count()).group_by(ai_sq.c.tag))
    }
    counts = NavCounts(
        unread_by_feed=unread_by_feed,
        starred=int(starred or 0),
        user_tag_counts=user_tag_counts,
        ai_tag_counts=ai_tag_counts,
    )
    set_cached_nav_counts(user.id, counts)
    return counts


async def nav_data(session: AsyncSession, user: User, view: View) -> NavData:
    counts = await _nav_counts(session, user)
    unread_by_feed = counts.unread_by_feed
    starred = counts.starred
    user_tag_counts = counts.user_tag_counts
    ai_tag_counts = counts.ai_tag_counts
    all_feeds = list(
        await session.scalars(
            select(Feed).where(Feed.user_id == user.id, followed()).order_by(Feed.position, Feed.title)
        )
    )
    feeds = [f for f in all_feeds if f.kind != FEED_KIND_SAVED]
    saved_unread = sum(unread_by_feed.get(f.id, 0) for f in all_feeds if f.kind == FEED_KIND_SAVED)
    folders = list(
        await session.scalars(
            select(Folder).where(Folder.user_id == user.id).order_by(Folder.position, Folder.name)
        )
    )
    by_folder: dict[uuid.UUID | None, list[tuple[Feed, int]]] = {}
    for f in feeds:
        by_folder.setdefault(f.folder_id, []).append((f, unread_by_feed.get(f.id, 0)))
    folder_navs = [
        FolderNav(
            folder=fo, feeds=by_folder.get(fo.id, []), count=sum(n for _, n in by_folder.get(fo.id, []))
        )
        for fo in folders
    ]
    inbox = by_folder.get(None, [])
    tags = list(
        await session.scalars(select(Tag).where(Tag.user_id == user.id).order_by(Tag.position, Tag.name))
    )
    user_tags = sorted({t.name for t in tags if t.kind == "user"} | set(user_tag_counts))
    ai_tags = sorted({t.name for t in tags if t.kind == "ai"} | set(ai_tag_counts))
    return NavData(
        view=view,
        total_unread=sum(n for f in feeds if f.delivery == "normal" and (n := unread_by_feed.get(f.id, 0))),
        starred=int(starred or 0),
        saved=saved_unread,
        folders=folder_navs,
        inbox=inbox,
        inbox_count=sum(n for _, n in inbox),
        user_tags=[(t, user_tag_counts.get(t, 0)) for t in user_tags],
        ai_tags=[(t, ai_tag_counts.get(t, 0)) for t in ai_tags],
    )


async def mark_view_read(
    session: AsyncSession, user: User, view: View, older_than: str | None, status: str | None = None
) -> list[uuid.UUID]:
    """Mark the view's unread items read in one server-side statement; returns the affected ids."""
    state = aliased(ItemState)
    stmt = (
        select(Item.id)
        .join(Feed, Item.feed_id == Feed.id)
        .outerjoin(state, and_(state.item_id == Item.id, state.user_id == user.id))
        .where(Feed.user_id == user.id, followed(), not_hidden(state), is_unread(state))
    )
    stmt = apply_view_filter(stmt, view, user.id, state, status)
    delta = {"1d": timedelta(days=1), "1w": timedelta(weeks=1)}.get(older_than or "")
    if delta:
        stmt = stmt.where(Item.published_at < datetime.now(UTC) - delta)
    return await mark_read_where(session, user.id, stmt)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


async def render_reader(
    request: Request,
    session: AsyncSession,
    user: User,
    view: View,
    *,
    article_html: str | None = None,
):
    opts = list_options(request, view)
    rows, has_more = await list_rows(session, user, view, opts)
    unread, total = await view_counts(session, user, view)
    nav = await nav_data(session, user, view)
    ctx = {
        "view": view,
        "opts": opts,
        "rows": rows,
        "has_more": has_more,
        "next_cursor": encode_cursor(rows[-1].item) if rows and has_more else None,
        "unread": unread,
        "total": total,
        "nav": nav,
        "article_html": article_html,
        "list_url": f"{view.path}/list",
        "pane": "article" if article_html else "list",
        "chat_on": ai_on(user, "chat"),
    }
    return render(request, "reader.html", ctx, partial="partials/list.html", user=user)


@router.get("/")
async def home(request: Request, user: CurrentUser, session: DB):
    """Today, or what is unread for a reader who turned Today off."""
    if ai_on(user, "paper"):
        from pensieve.web.insights import paper_today

        return await paper_today(request, user, session)
    view = await resolve_view(session, user, "unread", None)
    return await render_reader(request, session, user, view)


@router.get("/reader/nav")
async def nav_partial(
    request: Request,
    user: CurrentUser,
    session: DB,
    view: str = "unread",
):
    kind, _, key = view.partition("/")
    try:
        v = (
            View(kind, title=PAGE_VIEWS[kind])
            if kind in PAGE_VIEWS
            else await resolve_view(session, user, kind or "unread", key or None)
        )
    except HTTPException:
        v = View("unread", title="Unread")
    nav = await nav_data(session, user, v)
    return render(request, "partials/nav.html", {"nav": nav, "view": v}, user=user)


@router.get("/reader/states")
async def row_states(user: CurrentUser, session: DB, ids: str = ""):
    """Read and starred flags of the rows a page shows (at most 500), for pages restored from history: htmx puts back
    a snapshot taken before whatever was read since, and refetching the list would lose the reader's place in it."""
    wanted = [u for u in (parse_uuid(x) for x in ids.split(",")[:500]) if u]
    if not wanted:
        return {"read": [], "starred": []}
    rows = (
        await session.execute(
            select(ItemState.item_id, ItemState.is_read, ItemState.is_starred).where(
                ItemState.user_id == user.id, ItemState.item_id.in_(wanted)
            )
        )
    ).all()
    return {
        "read": [str(i) for i, read, _ in rows if read],
        "starred": [str(i) for i, _, starred in rows if starred],
    }


@router.get("/reader/{kind}")
async def reader_simple(
    request: Request,
    kind: str,
    user: CurrentUser,
    session: DB,
):
    if kind in {"folder", "feed", "tag"}:
        raise HTTPException(status_code=404)
    if kind == "today":
        return RedirectResponse("/", status_code=303)
    view = await resolve_view(session, user, kind, None)
    return await render_reader(request, session, user, view)


@router.get("/reader/{kind}/list")
async def reader_simple_list(
    request: Request,
    kind: str,
    user: CurrentUser,
    session: DB,
):
    view = await resolve_view(session, user, kind, None)
    return await render_list(request, session, user, view)


@router.get("/reader/{kind}/{key}")
async def reader_keyed(
    request: Request,
    kind: str,
    key: str,
    user: CurrentUser,
    session: DB,
):
    if kind not in KEYED_KINDS:
        raise HTTPException(status_code=404)
    view = await resolve_view(session, user, kind, key)
    return await render_reader(request, session, user, view)


@router.get("/reader/{kind}/{key}/list")
async def reader_keyed_list(
    request: Request,
    kind: str,
    key: str,
    user: CurrentUser,
    session: DB,
):
    view = await resolve_view(session, user, kind, key)
    return await render_list(request, session, user, view)


async def render_list(
    request: Request, session: AsyncSession, user: User, view: View, extra: dict | None = None
):
    opts = list_options(request, view)
    rows, has_more = await list_rows(session, user, view, opts)
    ctx = {
        "view": view,
        "opts": opts,
        "rows": rows,
        "has_more": has_more,
        "next_cursor": encode_cursor(rows[-1].item) if rows and has_more else None,
        "list_url": f"{view.path}/list",
    }
    if not opts.first_page and is_htmx(request):
        return render(request, "partials/rows.html", ctx, user=user)
    unread, total = await view_counts(session, user, view)
    ctx.update({"unread": unread, "total": total})
    if extra:
        ctx.update(extra)
    if not is_htmx(request):
        nav = await nav_data(session, user, view)
        ctx.update({"nav": nav, "article_html": None, "pane": "list", "chat_on": ai_on(user, "chat")})
        return render(request, "reader.html", ctx, user=user)
    return render(request, "partials/list.html", ctx, user=user)


async def _mark_read_common(request, session, user, view: View, older_than: str | None):
    # Marks what the list is showing: filtered to Read it finds nothing, which the toast says.
    ids = await mark_view_read(session, user, view, older_than, list_options(request, view).status)
    await session.commit()
    token = await save_undo(user.id, ids)
    extra = {"undo_token": token, "undo_count": len(ids), "undo_marked": True}
    headers = hx_trigger("counts-changed")
    response = await render_list(request, session, user, view, extra=extra)
    if not is_htmx(request):
        return RedirectResponse(view.path, status_code=303, headers=headers)
    for k, v in headers.items():
        response.headers[k] = v
    return response


@router.post("/reader/{kind}/mark-read")
async def mark_read_simple(
    request: Request,
    kind: str,
    session: DB,
    user: CsrfUser,
    older_than: Annotated[str | None, Form()] = None,
):
    view = await resolve_view(session, user, kind, None)
    return await _mark_read_common(request, session, user, view, older_than)


@router.post("/reader/{kind}/{key}/mark-read")
async def mark_read_keyed(
    request: Request,
    kind: str,
    key: str,
    session: DB,
    user: CsrfUser,
    older_than: Annotated[str | None, Form()] = None,
):
    view = await resolve_view(session, user, kind, key)
    return await _mark_read_common(request, session, user, view, older_than)


@router.post("/items/undo-read")
async def undo_read_route(
    request: Request,
    session: DB,
    user: CsrfUser,
    token: Annotated[str, Form()] = "",
    ids: Annotated[str, Form()] = "",
    view: Annotated[str, Form()] = "unread",
):
    """Undo a mark-all-read batch by token (ids are looked up in the undo store, never trusted from the form).
    A raw ``ids`` list is still accepted for offline replays, capped at the same batch size."""
    item_ids = await load_undo(user.id, token)
    if not item_ids and ids:
        from pensieve.config import get_settings

        item_ids = [u for u in (parse_uuid(p) for p in ids.split(",")) if u][
            : get_settings().undo_batch_max_ids
        ]
    await undo_read(session, user.id, item_ids)
    await session.commit()
    headers = hx_trigger("counts-changed")
    if view == "today":  # its rows are still on the page: reader.js puts their marks back
        if is_htmx(request):
            return Response(status_code=204, headers=headers)
        return RedirectResponse("/", status_code=303, headers=headers)
    kind, _, key = view.partition("/")
    v = await resolve_view(session, user, kind or "unread", key or None)
    if not is_htmx(request):
        return RedirectResponse(v.path, status_code=303, headers=headers)
    response = await render_list(request, session, user, v)
    for k, val in headers.items():
        response.headers[k] = val
    return response
