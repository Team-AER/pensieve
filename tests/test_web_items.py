from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pensieve import models
from pensieve.web import items as items_mod
from tests.test_web_support import HX, fake_module, login, memory_limiter, seed_feed, seed_item  # noqa: F401


async def test_article_get_is_pure_and_open_marks_read(client, session, user):
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Read me", text="Body text here " * 100)
    headers = await login(client, user)
    # keep_unread suppresses the auto-open trigger entirely.
    r = await client.get(f"/items/{item.id}?keep_unread=1", headers=HX)
    assert r.status_code == 200 and "Read me" in r.text and "<html" not in r.text
    assert f"/items/{item.id}/open" not in r.text
    assert await session.get(models.ItemState, (user.id, item.id)) is None
    # A plain GET never writes; it renders the hx-post trigger that will.
    r = await client.get(f"/items/{item.id}", headers=HX)
    assert r.status_code == 200 and "HX-Trigger" not in r.headers
    assert f'hx-post="/items/{item.id}/open"' in r.text and 'hx-trigger="load"' in r.text
    assert await session.get(models.ItemState, (user.id, item.id)) is None
    assert "2 min read" in r.text
    # The POST fired after render does the write, exactly once.
    r = await client.post(f"/items/{item.id}/open", headers=headers | HX)
    assert r.status_code == 200 and "item-state" in r.headers.get("HX-Trigger", "")
    state = await session.get(models.ItemState, (user.id, item.id))
    assert state is not None and state.is_read
    r = await client.post(f"/items/{item.id}/open", headers=headers | HX)
    assert r.status_code == 200 and "HX-Trigger" not in r.headers
    # Once read, the article no longer renders the trigger.
    r = await client.get(f"/items/{item.id}", headers=HX)
    assert f"/items/{item.id}/open" not in r.text
    # Deep link renders the full reader with the article open.
    r = await client.get(f"/items/{item.id}")
    assert r.status_code == 200 and "<html" in r.text and "Read me" in r.text


async def test_state_endpoints_update_item_states(client, session, user):
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Stateful")
    headers = await login(client, user)
    r = await client.post(f"/items/{item.id}/star", headers=headers | HX)
    assert r.status_code == 200 and "Starred" in r.text
    state = await session.get(models.ItemState, (user.id, item.id))
    assert state.is_starred and state.starred_at is not None and not state.is_read
    r = await client.post(f"/items/{item.id}/read", headers=headers | HX)
    assert r.status_code == 200 and "Keep unread" in r.text
    await session.refresh(state)
    assert state.is_read and state.read_at is not None and state.is_starred
    await client.post(f"/items/{item.id}/unread", headers=headers | HX)
    await client.post(f"/items/{item.id}/unstar", headers=headers | HX)
    await session.refresh(state)
    assert not state.is_read and not state.is_starred
    # CSRF required.
    r = await client.post(f"/items/{item.id}/star", headers=HX)
    assert r.status_code == 403
    r = await client.get("/reader/starred/list", headers=HX)
    assert "All caught up" in r.text


async def test_notes_and_tags(client, session, user):
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Annotated")
    session.add(
        models.ItemAI(
            user_id=user.id,
            item_id=item.id,
            tags=["ai-tag"],
            confidences={"ai-tag": 0.77},
            content_type="tutorial",
        )
    )
    await session.commit()
    headers = await login(client, user)
    r = await client.get(f"/items/{item.id}", headers=HX)
    assert "Filed under" in r.text and "ai-tag" in r.text and "77%" not in r.text
    r = await client.post(
        f"/items/{item.id}/note", data={"body": "Follow up", "quote": "a line"}, headers=headers | HX
    )
    assert r.status_code == 200 and "Follow up" in r.text
    note = await session.scalar(select(models.Note).where(models.Note.item_id == item.id))
    assert note.body == "Follow up" and note.quote == "a line" and note.user_id == user.id
    r = await client.post(
        f"/items/{item.id}/note", data={"body": "Edited", "note_id": str(note.id)}, headers=headers | HX
    )
    await session.refresh(note)
    assert note.body == "Edited"
    r = await client.post(f"/items/{item.id}/tag", data={"name": "mine", "op": "add"}, headers=headers | HX)
    assert r.status_code == 200 and "mine" in r.text
    state = await session.get(models.ItemState, (user.id, item.id))
    assert state.tags == ["mine"]
    recorded = []

    async def record_correction(session_, user_, target_type, target_id, field, old, new):
        recorded.append((target_type, target_id, field, old, new))

    fake_module(
        pytest_monkeypatch := __import__("pytest").MonkeyPatch(),
        "pensieve.ai.service",
        record_correction=record_correction,
    )
    try:
        r = await client.post(
            f"/items/{item.id}/tag", data={"name": "ai-tag", "op": "remove"}, headers=headers | HX
        )
        assert r.status_code == 200 and "ai-tag" not in r.text
    finally:
        pytest_monkeypatch.undo()
    ai = await session.get(models.ItemAI, (user.id, item.id))
    await session.refresh(ai)
    assert ai.tags == [] and recorded == [("item_tag", item.id, "tags", "ai-tag", "")]


async def test_summarize_enqueues_and_polls(client, session, user, monkeypatch):
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Summarize me")
    calls = []

    async def enqueue(function, *args, **kwargs):
        calls.append((function, args, kwargs.get("_job_id")))

    monkeypatch.setattr(items_mod.queue, "enqueue", enqueue)
    headers = await login(client, user)
    r = await client.post(f"/items/{item.id}/summarize", headers=headers | HX)
    assert r.status_code == 200 and "Writing the summary" in r.text and f"/items/{item.id}/summary" in r.text
    assert calls == [("ai_summarize_item", (str(user.id), str(item.id)), f"ai_summarize_item:{item.id}")]
    session.add(
        models.ItemAI(
            user_id=user.id,
            item_id=item.id,
            summary="- One\n- Two\n\n**Why this matters to you**\n\nIt fits your rack.\n",
        )
    )
    await session.commit()
    r = await client.get(f"/items/{item.id}/summary", headers=HX)
    assert "every 2s" not in r.text
    # rendered, not echoed as markdown
    assert "<li>One</li>" in r.text and "<li>Two</li>" in r.text and "It fits your rack." in r.text
    assert "**" not in r.text and "- One" not in r.text


async def test_reader_mode_stores_reader_html(client, session, user, monkeypatch):
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Extract me", url="https://example.com/article")

    async def extract_reader_html(url):
        assert url == "https://example.com/article"
        return "<p>Clean reader text. " + ("Extracted paragraph text. " * 8) + "</p>"

    fake_module(monkeypatch, "pensieve.fetch.reader_mode", extract_reader_html=extract_reader_html)
    headers = await login(client, user)
    r = await client.post(f"/items/{item.id}/reader-mode", headers=headers | HX)
    assert r.status_code == 200 and "Clean reader text" in r.text and "Show feed version" in r.text
    await session.refresh(item)
    assert item.reader_html.startswith("<p>Clean reader text") and item.reader_fetched_at is not None
    r = await client.post(f"/items/{item.id}/reader-mode", data={"off": "1"}, headers=headers | HX)
    assert "Clean reader text" not in r.text


async def test_unmerge_calls_ai_service(client, session, user, monkeypatch):
    feed = await seed_feed(session, user, "Feed")
    a = await seed_item(session, feed, "A")
    b = await seed_item(session, feed, "B")
    now = datetime.now(UTC)
    cluster = models.Cluster(
        user_id=user.id,
        window_start=now - timedelta(days=1),
        window_end=now,
        canonical_item_id=a.id,
        source_count=2,
    )
    session.add(cluster)
    await session.flush()
    session.add_all(
        [
            models.ClusterItem(cluster_id=cluster.id, item_id=a.id),
            models.ClusterItem(cluster_id=cluster.id, item_id=b.id),
        ]
    )
    await session.commit()
    called = []

    async def unmerge(session_, user_, item_id):
        called.append(item_id)

    fake_module(monkeypatch, "pensieve.ai.service", unmerge=unmerge)
    headers = await login(client, user)
    r = await client.post(f"/items/{b.id}/unmerge", headers=headers | HX)
    assert r.status_code == 200 and called == [b.id]
    assert "list-changed" in r.headers.get("HX-Trigger", "")


async def test_related_history_failures_are_swallowed(client, session, user, monkeypatch):
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Robust")

    async def related_history(session_, user_, item_, limit=5):
        raise RuntimeError("gateway down")

    fake_module(monkeypatch, "pensieve.ai.service", related_history=related_history)
    await login(client, user)
    r = await client.get(f"/items/{item.id}", headers=HX)
    assert r.status_code == 200 and "Related in your reading" not in r.text


async def test_related_panel_shows_titles_and_notes(client, session, user, monkeypatch):
    from pensieve.ai.memory import RelatedItem

    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Today")
    older = await seed_item(session, feed, "Older piece")
    note = models.Note(user_id=user.id, item_id=older.id, body="Worth revisiting for the migration")
    session.add(note)
    await session.commit()

    async def related_history(session_, user_, item_, limit=5):
        return [RelatedItem(item=older, note=note, similarity=0.9)]

    fake_module(monkeypatch, "pensieve.ai.service", related_history=related_history)
    await login(client, user)
    r = await client.get(f"/items/{item.id}", headers=HX)
    assert r.status_code == 200 and "Related in your reading" in r.text
    assert "Older piece" in r.text and f'hx-get="/items/{older.id}"' in r.text
    assert "Your note: Worth revisiting for the migration" in r.text


async def test_boosted_deep_link_renders_the_whole_reader(client, session, user):
    """A digest link is a plain <a> under body[hx-boost]; the request carries HX-Request *and* HX-Boosted.
    Answering it with the bare article partial swapped the shell away (no nav, no toolbar, no way to mark
    unread), so boosted requests must get the full reader page with the article open."""
    feed = await seed_feed(session, user, "Feed")
    item = await seed_item(session, feed, "Deep link", text="Body " * 50)
    await login(client, user)
    r = await client.get(f"/items/{item.id}", headers={**HX, "HX-Boosted": "true"})
    assert r.status_code == 200 and "Deep link" in r.text
    assert "<html" in r.text and 'id="article-toolbar"' in r.text and "pane-nav" in r.text
    assert "Mark read" in r.text  # the toolbar is present, with the read toggle
    # ...and not out of band: the boosted swap would look for #article-toolbar on the page being left (the paper,
    # the digest), find none and drop the toolbar, and the mark-read-on-open aimed at it with it.
    assert 'id="article-toolbar" hx-swap-oob' not in r.text
    assert f'hx-post="/items/{item.id}/open"' in r.text
    # The pane swap still sends it out of band, into the reader's head.
    r = await client.get(f"/items/{item.id}", headers=HX)
    assert 'id="article-toolbar" hx-swap-oob="innerHTML"' in r.text
    # A Back that missed htmx's history cache asks the server for the page: the whole page, not the partial.
    r = await client.get(f"/items/{item.id}", headers={**HX, "HX-History-Restore-Request": "true"})
    assert "<html" in r.text and "pane-nav" in r.text


async def test_thin_items_open_reader_view_automatically(client, session, user, monkeypatch):
    """A link post (short body + URL) triggers Reader view on first render; a real article does not."""
    feed = await seed_feed(session, user, "HN")
    thin = await seed_item(
        session, feed, "Link post", text="Article URL: https://x.test/a Points: 17", url="https://x.test/a"
    )
    full = await seed_item(session, feed, "Essay", text="word " * 400, url="https://x.test/essay")
    await login(client, user)
    r = await client.get(f"/items/{thin.id}?keep_unread=1", headers=HX)
    assert r.status_code == 200 and f"/items/{thin.id}/reader-mode" in r.text and '"auto": 1' in r.text
    r = await client.get(f"/items/{full.id}?keep_unread=1", headers=HX)
    assert '"auto": 1' not in r.text

    # opting out on the account page turns it off
    db_user = await session.get(models.User, user.id)
    db_user.settings = {**(db_user.settings or {}), "auto_reader": False}
    await session.commit()
    r = await client.get(f"/items/{thin.id}?keep_unread=1", headers=HX)
    assert '"auto": 1' not in r.text


async def test_auto_reader_falls_back_to_the_web_page(client, session, user, monkeypatch):
    """When extraction yields nothing (JS app, paywall, image post) the auto path shows the web-page card,
    not an error banner; the explicit Reader-view button still reports the error."""
    import pensieve.fetch.reader_mode as rm

    feed = await seed_feed(session, user, "HN")
    item = await seed_item(
        session, feed, "JS-only page", text="Article URL: https://x.test/app", url="https://x.test/app"
    )
    headers = await login(client, user)

    async def nothing(_url):
        return "<nav>menu</nav>"  # too short to count as an article

    monkeypatch.setattr(rm, "extract_reader_html", nothing)
    r = await client.post(f"/items/{item.id}/reader-mode", data={"auto": "1"}, headers={**headers, **HX})
    assert r.status_code == 200
    assert (
        "Open web page" in r.text
        and 'data-embed-toggle="#embed-' in r.text
        and 'href="https://x.test/app"' in r.text
    )
    assert "flash-error" not in r.text and '"auto": 1' not in r.text  # no banner, no re-trigger loop
    r = await client.post(f"/items/{item.id}/reader-mode", headers={**headers, **HX})
    assert "flash-error" in r.text and "Open web page" in r.text

    async def article(_url):
        return "<p>" + ("real prose " * 80) + "</p>"

    monkeypatch.setattr(rm, "extract_reader_html", article)
    r = await client.post(f"/items/{item.id}/reader-mode", data={"auto": "1"}, headers={**headers, **HX})
    assert "Reader view" in r.text and "real prose" in r.text and "Open web page" not in r.text
    # cached now: the next plain open shows Reader view without a trigger
    r = await client.get(f"/items/{item.id}?keep_unread=1", headers=HX)
    assert "real prose" in r.text and '"auto": 1' not in r.text


async def test_picture_posts_are_not_link_posts(client, session, user):
    """A comic or photo entry is the whole article: it must not be sent to Reader view, which finds nothing.
    A tracking pixel in an otherwise empty link post is still chrome, so that one keeps going to Reader view."""
    feed = await seed_feed(session, user, "xkcd")
    comic = await seed_item(session, feed, "Fusion Device", text="A joke", url="https://xkcd.test/3000")
    comic.content_html = '<p><img src="https://imgs.xkcd.test/fusion.png" title="A joke"></p>'
    pixel = await seed_item(session, feed, "Link post", text="Points: 17", url="https://x.test/a")
    pixel.content_html = '<p>Points: 17</p><img src="https://px.test/t.gif" width="1" height="1">'
    await session.commit()
    await login(client, user)
    r = await client.get(f"/items/{comic.id}?keep_unread=1", headers=HX)
    assert r.status_code == 200
    assert '"auto": 1' not in r.text  # shown as it arrived
    assert "imgs.xkcd.test/fusion.png" in r.text
    r = await client.get(f"/items/{pixel.id}?keep_unread=1", headers=HX)
    assert '"auto": 1' in r.text


async def test_feed_open_mode_overrides_the_guess(client, session, user):
    """The per-subscription setting has the last word over the per-entry guess, in both directions."""
    feed = await seed_feed(session, user, "Comics")
    thin = await seed_item(session, feed, "Link post", text="Points: 17", url="https://x.test/a")
    full = await seed_item(session, feed, "Essay", text="word " * 400, url="https://x.test/essay")
    headers = await login(client, user)

    # Pinned to the feed's own body: the link post stops being pushed into Reader view.
    r = await client.post(f"/manage/feeds/{feed.id}/open-mode", data={"open_mode": "feed"}, headers=headers)
    assert r.status_code == 303
    await session.refresh(feed)
    assert feed.open_mode == "feed"
    r = await client.get(f"/items/{thin.id}?keep_unread=1", headers=HX)
    assert '"auto": 1' not in r.text

    # Pinned to Reader view: even the long article opens there.
    await client.post(f"/manage/feeds/{feed.id}/open-mode", data={"open_mode": "reader"}, headers=headers)
    r = await client.get(f"/items/{full.id}?keep_unread=1", headers=HX)
    assert '"auto": 1' in r.text

    # Back to automatic, and an unknown value is refused rather than stored.
    await client.post(f"/manage/feeds/{feed.id}/open-mode", data={"open_mode": "auto"}, headers=headers)
    r = await client.get(f"/items/{full.id}?keep_unread=1", headers=HX)
    assert '"auto": 1' not in r.text
    r = await client.post(
        f"/manage/feeds/{feed.id}/open-mode", data={"open_mode": "nonsense"}, headers=headers
    )
    assert r.status_code == 303 and "err=" in str(r.headers["location"])
    await session.refresh(feed)
    assert feed.open_mode == "auto"


async def test_feed_open_mode_shows_in_manage(client, session, user):
    """The setting is offered on every feed row, with the feed's current choice selected."""
    feed = await seed_feed(session, user, "xkcd")
    feed.open_mode = "feed"
    await session.commit()
    await login(client, user)
    r = await client.get("/manage/feeds")
    assert r.status_code == 200
    assert f"/manage/feeds/{feed.id}/open-mode" in r.text
    assert '<option value="feed" selected>' in r.text
