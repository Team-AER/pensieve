import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from pensieve import models
from pensieve.web import insights as insights_mod
from pensieve.web import items as items_mod
from tests.test_web_support import HX, login, memory_limiter, seed_feed, seed_item  # noqa: F401


async def test_insights_renders_stored_daily_digest(client, session, user):
    feed = await seed_feed(session, user, "Feed")
    top = await seed_item(session, feed, "Kernel 7.0 lands")
    skip1 = await seed_item(session, feed, "Repost one")
    skip2 = await seed_item(session, feed, "Repost two")
    starred = await seed_item(session, feed, "Starred but unread")
    insight = models.Insight(
        user_id=user.id,
        kind="daily",
        period="2026-09-17",
        title="A quiet Thursday with one big kernel release",
        body={
            "summary": "Mostly kernel news; the rest can wait.",
            "top_stories": [
                {
                    "cluster_id": None,
                    "item_id": str(top.id),
                    "title": top.title,
                    "why": "You read every kernel release note.",
                    "sources": 4,
                    "tag": "linux",
                    "affinity": 0.92,
                }
            ],
            "safe_to_skip": {
                "count": 2,
                "story_count": 1,
                "item_ids": [str(skip1.id), str(skip2.id)],
                "reason": "Reposts of a story you already read.",
            },
            "starred_unread": [{"item_id": str(starred.id), "title": starred.title}],
            "trends": [{"name": "Rust in kernel", "series": [1, 2, 2, 5, 8, 7, 9], "delta": 6}],
        },
    )
    session.add(insight)
    await session.commit()
    headers = await login(client, user)
    r = await client.get("/insights/digest")
    assert r.status_code == 200
    assert "Thursday, 17 September" in r.text
    assert "Kernel 7.0 lands" in r.text and "You read every kernel release note." in r.text
    assert "4 sources" in r.text and "92% match" in r.text
    assert "Rust in kernel" in r.text and "<polyline" in r.text and "+6" in r.text
    assert "2 items" in r.text and "Mark these read" in r.text
    assert "Starred but unread" in r.text
    await session.refresh(insight)
    assert insight.opened_at is not None
    # Mark safe-to-skip items read.
    r = await client.post(f"/insights/{insight.id}/skip-read", headers=headers | HX)
    assert r.status_code == 200 and "Marked 2 items as read" in r.text
    for iid in (skip1.id, skip2.id):
        state = await session.get(models.ItemState, (user.id, iid))
        assert state is not None and state.is_read
    assert await session.get(models.ItemState, (user.id, top.id)) is None
    r = await client.get(f"/insights/{insight.id}")
    assert r.status_code == 200 and "Marked 2 items as read" in r.text


async def test_insights_empty_state_enqueues_digest(client, session, user, monkeypatch):
    calls = []

    async def enqueue(function, *args, **kwargs):
        calls.append((function, args))

    monkeypatch.setattr(insights_mod.queue, "enqueue", enqueue)
    headers = await login(client, user)
    r = await client.get("/insights/digest")
    assert (
        r.status_code == 200
        and "Nothing written yet" in r.text
        and "Daily digest" in r.text
        and "/insights/generate" in r.text
    )
    r = await client.post("/insights/generate", data={"kind": "daily"}, headers=headers)
    assert r.status_code == 303 and r.headers["location"] == "/insights/digest?queued=1"
    assert calls == [("ai_daily_digest", (str(user.id),))]
    r = await client.get("/insights/weekly")
    assert r.status_code == 200 and "Weekly review" in r.text and "Nothing written yet" in r.text


async def test_insights_scoped_by_user(client, session, user):
    from tests.test_web_support import make_user

    other = await make_user(session)
    theirs = models.Insight(user_id=other.id, kind="daily", period="2026-09-18", title="Not yours", body={})
    session.add(theirs)
    await session.commit()
    await login(client, user)
    r = await client.get("/insights/digest")
    assert "Not yours" not in r.text
    r = await client.get(f"/insights/{theirs.id}")
    assert r.status_code == 404


async def seed_paper(session, user):
    a, b = await seed_feed(session, user, "Alpha"), await seed_feed(session, user, "Beta")
    s1 = await seed_item(session, a, "Big launch")
    s2 = await seed_item(session, b, "Big launch again")
    single = await seed_item(session, a, "Lone AI post")
    phone = await seed_item(session, b, "Phone review")
    cluster = models.Cluster(
        user_id=user.id,
        headline="Big launch everywhere",
        window_start=s1.published_at,
        window_end=s2.published_at,
        canonical_item_id=s1.id,
        source_count=2,
        kind="story",
    )
    session.add(cluster)
    await session.flush()
    session.add_all(
        [
            models.ClusterItem(cluster_id=cluster.id, item_id=s1.id),
            models.ClusterItem(cluster_id=cluster.id, item_id=s2.id),
        ]
    )
    session.add_all(
        [
            models.ItemAI(
                user_id=user.id,
                item_id=s1.id,
                tags=["ai"],
                confidences={"ai": 0.9},
                summary="- Launch bullet\n- Two\n- Three\n\n**Why this matters to you**\n\nBecause you follow launches.\n",
            ),
            models.ItemAI(user_id=user.id, item_id=single.id, tags=["ai"], confidences={"ai": 0.8}),
            models.ItemAI(user_id=user.id, item_id=phone.id, tags=["apple"], confidences={"apple": 0.9}),
        ]
    )
    session.add(models.Tag(user_id=user.id, name="ai", kind="ai"))
    session.add(models.Tag(user_id=user.id, name="apple", kind="ai"))
    await session.commit()
    return {"a": a, "b": b, "s1": s1, "s2": s2, "single": single, "phone": phone, "cluster": cluster}


def row(page: str, item) -> str:
    """The opening tag of a story's row in Today."""
    return (
        "<a "
        + page.split(f'id="item-{item.id}"')[0].rsplit("<a ", 1)[1]
        + page.split(f'id="item-{item.id}"')[1].split(">")[0]
    )


async def todays_edition(session, user):
    return await session.scalar(
        select(models.Insight).where(models.Insight.user_id == user.id, models.Insight.kind == "paper")
    )


async def test_today_is_home_and_renders_sections(client, session, user):
    w = await seed_paper(session, user)
    user.settings = {
        "paper": {"front_page": 0, "min_section": 1}
    }  # three stories would all make the front page
    await session.commit()
    headers = await login(client, user)
    r = await client.get("/")
    assert r.status_code == 200 and 'data-view="today"' in r.text and "3 of 3 stories left" in r.text
    assert r.text.index('id="sec-ai"') < r.text.index('id="sec-apple"')
    assert r.text.index('data-for="sec-ai"') < r.text.index('data-for="sec-apple"')  # the bar over the page
    assert "Big launch everywhere" in r.text and "2 sources" in r.text and "Launch bullet" in r.text
    assert "Lone AI post" in r.text and " read" not in row(r.text, w["single"])
    edition = await todays_edition(session, user)
    assert edition is not None and edition.opened_at is not None
    # an HTMX refresh returns the list alone
    r = await client.get("/insights?refresh=1", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text and 'id="sec-ai"' in r.text
    # remove the story: gone from the edition and kept out on recompile, but not read
    key = f"c:{w['cluster'].id}"
    r = await client.post(f"/insights/paper/{edition.id}/hide", data={"key": key}, headers=headers | HX)
    assert r.status_code == 204 and "story-removed" in r.headers.get("HX-Trigger", "")
    state = await session.get(models.ItemState, (user.id, w["s1"].id))
    assert state is None or not state.is_read
    r = await client.get("/insights?refresh=1")
    assert "Big launch everywhere" not in r.text and "Lone AI post" in r.text


async def test_today_mark_read_and_undo(client, session, user):
    w = await seed_paper(session, user)
    user.settings = {"paper": {"front_page": 0, "min_section": 1}}
    await session.commit()
    headers = await login(client, user)
    await client.get("/")
    edition = await todays_edition(session, user)
    url = f"/insights/paper/{edition.id}/read"
    # reader.js names the rows it changed, several at a time
    keys = [f"i:{w['single'].id}", f"i:{w['phone'].id}"]
    r = await client.post(url, data={"key": keys}, headers=headers | HX)
    assert r.status_code == 200 and set(r.json()["read"]) == {str(w["single"].id), str(w["phone"].id)}
    page = (await client.get("/")).text
    assert "1 of 3 stories left" in page and " read" in row(page, w["single"])  # dimmed where it stood
    # Undo puts back exactly those
    r = await client.post(
        "/items/undo-read", data={"token": r.json()["undo"], "view": "today"}, headers=headers | HX
    )
    assert r.status_code == 204 and "counts-changed" in r.headers["HX-Trigger"]
    assert "3 of 3 stories left" in (await client.get("/")).text
    # a section, then everything, without scripts: back to the page
    r = await client.post(url, data={"section": "apple"}, headers=headers)
    assert r.status_code == 303 and "2 of 3 stories left" in (await client.get("/")).text
    r = await client.post(url, headers=headers)
    assert r.status_code == 303 and "All 3 stories read" in (await client.get("/")).text


async def test_sidebar_and_unread_when_today_is_off(client, session, user):
    feed = await seed_feed(session, user, "Feed")
    await seed_item(session, feed, "Only story")
    await login(client, user)
    page = (await client.get("/")).text
    assert page.count('aria-current="page"') == 1 and "Today" in page and 'data-key="ga"' in page
    user.settings = {"paper": False}
    await session.commit()
    page = (await client.get("/")).text
    assert 'data-view="unread"' in page and "Only story" in page


async def test_today_dims_stories_read_elsewhere(client, session, user):
    w = await seed_paper(session, user)
    user.settings = {"paper": {"front_page": 0, "min_section": 1}}
    await session.commit()
    headers = await login(client, user)
    assert "3 of 3 stories left" in (await client.get("/")).text
    r = await client.post(f"/items/{w['phone'].id}/read", headers=headers | HX)
    assert r.status_code == 200
    page = (await client.get("/")).text
    assert "2 of 3 stories left" in page and " read" in row(page, w["phone"])
    # one copy of a two-source story read: it is not read until every copy is
    await client.post(f"/items/{w['s1'].id}/read", headers=headers | HX)
    assert "2 of 3 stories left" in (await client.get("/")).text


async def test_paper_read_marks_every_copy_of_the_article(client, session, user):
    w = await seed_paper(session, user)
    old = datetime.now(UTC) - timedelta(days=3)
    c = await seed_feed(session, user, "Gamma")  # the same link and the same text in another feed
    # in the story's cluster but too old for the paper
    older = await seed_item(session, w["a"], "Big launch, first word", published_at=old)
    session.add(models.ClusterItem(cluster_id=w["cluster"].id, item_id=older.id))
    relink = await seed_item(session, c, "Launch link", published_at=old, url=w["s2"].url)
    rehash = await seed_item(session, c, "Big launch", published_at=old)
    rehash.hash = w["s1"].hash
    # a series groups different episodes: reading one reads no other
    episode = await seed_item(session, w["a"], "Launch recap #2", published_at=old)
    series = models.Cluster(
        user_id=user.id, window_start=old, window_end=old, canonical_item_id=episode.id, kind="series"
    )
    saved = models.Feed(
        user_id=user.id, url=models.SAVED_FEED_URL, title="Saved", kind=models.FEED_KIND_SAVED
    )
    session.add_all([series, saved])
    await session.flush()
    session.add_all(
        [
            models.ClusterItem(cluster_id=series.id, item_id=episode.id),
            models.ClusterItem(cluster_id=series.id, item_id=w["s1"].id),
        ]
    )
    await session.commit()
    # saved on purpose: stays in My list
    kept = await seed_item(session, saved, "Saved launch", url=w["s1"].url)
    read = {it.title: it.id for it in (w["s1"], w["s2"], older, relink, rehash)}
    unread = {it.title: it.id for it in (episode, kept, w["single"], w["phone"])}
    headers = await login(client, user)
    r = await client.get("/insights")
    edition = await session.scalar(
        select(models.Insight).where(models.Insight.user_id == user.id, models.Insight.kind == "paper")
    )
    r = await client.post(
        f"/insights/paper/{edition.id}/read", data={"key": f"c:{w['cluster'].id}"}, headers=headers | HX
    )
    assert r.status_code == 200 and {str(w["s1"].id), *map(str, read.values())} == set(r.json()["read"])
    for title, iid in read.items():
        state = await session.get(models.ItemState, (user.id, iid))
        assert state is not None and state.is_read, title
    for title, iid in unread.items():
        state = await session.get(models.ItemState, (user.id, iid))
        assert state is None or not state.is_read, title


async def test_paper_read_link_reads_every_copy_when_the_article_opens(client, session, user):
    """Opening a story from the paper is reading it: the article's mark-read-on-open reads its other copies too,
    so the story reads as done in Today. Opening it in Unread reads only the item opened."""
    w = await seed_paper(session, user)
    headers = await login(client, user)
    r = await client.get("/insights")
    edition = await todays_edition(session, user)
    assert f'data-edition="{edition.id}"' in r.text  # reader.js names it when it marks or removes stories
    s1, s2 = w["s1"].id, w["s2"].id
    assert f'href="/items/{s1}?from=paper"' in r.text and f"{s2}" in row(r.text, w["s1"])
    # the story lists who carries it, and opens beside the same edition when followed as a link
    r = await client.get(f"/items/{s1}?from=paper", headers=HX)
    assert f'hx-post="/items/{s1}/open?copies=1"' in r.text and f'href="/items/{s2}?from=paper"' in r.text
    r = await client.get(f"/items/{s1}?from=paper")
    assert 'data-story="1"' in r.text and "Lone AI post" in r.text
    r = await client.get(f"/items/{s1}", headers=HX)
    assert f'hx-post="/items/{s1}/open"' in r.text
    r = await client.post(f"/items/{s1}/open?copies=1", headers=headers | HX)
    assert r.status_code == 200 and "item-state" in r.headers.get("HX-Trigger", "")
    for iid in (s1, s2):
        state = await session.get(models.ItemState, (user.id, iid))
        assert state is not None and state.is_read
    single = await session.get(models.ItemState, (user.id, w["single"].id))
    assert single is None or not single.is_read
    r = await client.get("/insights")
    assert " read" in row(r.text, w["s1"]) and " read" not in row(r.text, w["single"])


async def test_paper_front_page_daily_limits_and_sources(client, session, user):
    w = await seed_paper(session, user)
    extra = [await seed_item(session, w["a"], f"Alpha extra {n}") for n in range(3)]
    session.add_all(
        [models.ItemAI(user_id=user.id, item_id=i.id, tags=["ai"], confidences={"ai": 0.5}) for i in extra]
    )
    user.settings = {"paper": {"front_page": 2}}
    await session.commit()
    headers = await login(client, user)
    r = await client.get("/insights")
    assert r.status_code == 200
    # the front page comes first (bar and section) and shows the summary's first bullet under the headline
    assert r.text.index('data-for="sec-front-page"') < r.text.index('data-for="sec-ai"')
    assert r.text.index('id="sec-front-page"') < r.text.index('id="sec-ai"')
    front = r.text.split('id="sec-front-page"')[1].split("<section")[0]
    assert front.count('class="item st') == 2 and "Launch bullet" in front and "Mark Front page read" in front
    # its settings list sources busiest first with their volume and an "A day" box
    r = await client.get("/manage/today")
    sources = r.text.split('class="source-rows"')[1]
    assert sources.index("Alpha") < sources.index("Beta") and "5 a week" in sources
    assert f'name="feed_limit:{w["a"].id}"' in sources and 'name="front_page"' in r.text
    edition = await session.scalar(
        select(models.Insight).where(models.Insight.user_id == user.id, models.Insight.kind == "paper")
    )
    r = await client.post(
        f"/insights/paper/{edition.id}/read", data={"section": "front-page"}, headers=headers | HX
    )
    assert r.status_code == 200 and len(r.json()["read"]) == 3  # the two-source story counts both copies
    # a daily limit of 1 on Alpha: one Alpha single stays, the rest are held back and named in the settings
    r = await client.post(
        "/insights/paper/settings",
        data={"group_by": "tag", "window_hours": "24", "per_section": "4", "min_sources": "1", "front_page": "0",
              "show_summaries": "1", "auto_sections": "1", f"feed_limit:{w['a'].id}": "1",
              f"feed_limit:{w['b'].id}": ""},
        headers=headers,
    )  # fmt: skip
    assert r.status_code == 303
    await session.refresh(user)
    cfg = user.settings["paper"]
    assert cfg["front_page"] == 0 and cfg["feed_limits"] == {str(w["a"].id): 1}
    r = await client.get("/manage/today")
    # Alpha has four singles: its best one stays (a read one first), three are held back and named
    assert "Daily limits held back 3 stories" in r.text and "Alpha 3" in r.text


async def test_paper_settings_reorder_hide_and_mute(client, session, user):
    w = await seed_paper(session, user)
    headers = await login(client, user)
    r = await client.post(
        "/insights/paper/settings",
        data={"group_by": "tag", "window_hours": "48", "per_section": "3", "min_sources": "2",
              "show_summaries": "1", "auto_sections": "1", "section": ["apple", "ai"],
              "section_on": ["apple", "ai"], "limit:ai": "1", "muted_feed": str(w["b"].id)},
        headers=headers,
    )  # fmt: skip
    assert r.status_code == 303 and r.headers["location"] == "/?saved=1"
    await session.refresh(user)
    cfg = user.settings["paper"]
    assert cfg["window_hours"] == 48 and cfg["min_sources"] == 2 and cfg["muted_feeds"] == [str(w["b"].id)]
    assert cfg["sections"] == [
        {"key": "apple", "on": True, "limit": None},
        {"key": "ai", "on": True, "limit": 1},
    ]
    r = await client.get("/?saved=1")
    assert "Today is updated" in r.text
    # Beta is muted: the story lost a source and waits behind "N more" under min_sources=2; apple is gone entirely
    assert 'id="sec-apple"' not in r.text and "2 more" in r.text and " folded" in row(r.text, w["s1"])
    # from the settings panel the same form comes back to the panel
    r = await client.post(
        "/insights/paper/settings",
        data={"section": ["apple", "ai"], "section_on": ["apple", "ai"]},
        headers=headers | {"HX-Request": "true", "HX-Boosted": "true", "HX-Target": "settings-body"},
    )
    assert r.status_code == 303 and r.headers["location"] == "/manage/today?msg=today_saved"
    r = await client.post("/insights/paper/hide-section", data={"key": "ai"}, headers=headers)
    assert r.status_code == 303
    await session.refresh(user)
    assert {s["key"]: s["on"] for s in user.settings["paper"]["sections"]}["ai"] is False
    r = await client.get("/insights")
    assert 'id="sec-ai"' not in r.text
    r = await client.post("/insights/paper/mute-feed", data={"feed_id": str(w["a"].id)}, headers=headers)
    assert r.status_code == 303
    await session.refresh(user)
    assert str(w["a"].id) in user.settings["paper"]["muted_feeds"]
    # with a number, it is a daily limit instead
    r = await client.post(
        "/insights/paper/mute-feed", data={"feed_id": str(w["b"].id), "limit": "3"}, headers=headers
    )
    assert r.status_code == 303
    await session.refresh(user)
    assert user.settings["paper"]["feed_limits"] == {str(w["b"].id): 3}


async def test_paper_off_and_other_users_edition(client, session, user):
    from tests.test_web_support import make_user

    other = await make_user(session)
    theirs = models.Insight(
        user_id=other.id, kind="paper", period="2026-09-18", title="Their paper", body={"sections": []}
    )
    session.add(theirs)
    user.settings = {"paper": False}
    await session.commit()
    headers = await login(client, user)
    r = await client.get("/insights")
    assert r.status_code == 200 and "switched off" in r.text
    r = await client.get(f"/insights/{theirs.id}")
    assert r.status_code == 404
    r = await client.post(f"/insights/paper/{theirs.id}/hide", data={"key": "x"}, headers=headers)
    assert r.status_code == 404


async def test_paper_tune_more_less_reset_records_corrections(client, session, user):
    w = await seed_paper(session, user)
    headers = await login(client, user)
    await client.get("/")
    r = await client.get("/manage/today")
    assert 'name="tune_tag:' not in r.text and "Nothing tuned yet" in r.text
    edition = await todays_edition(session, user)
    url = f"/items/{w['s1'].id}/tune"
    assert "More like this" in (await client.get(f"/items/{w['s1'].id}", headers=HX)).text
    key = f"c:{w['cluster'].id}"
    r = await client.post(url, data={"direction": "more"}, headers=headers | HX)
    assert r.status_code == 200 and "paper-tuned-more" in r.headers.get("HX-Trigger", "")
    assert 'class="pill on"' in r.text and "<html" not in r.text
    assert "AI +1 · Beta +0.5 · Alpha +0.5" in r.text and ">Reset<" in r.text
    await session.refresh(user)
    tuning = user.settings["paper"]["tuning"]
    assert tuning["tags"] == {"ai": 1.0} and tuning["feeds"] == {str(w["a"].id): 0.5, str(w["b"].id): 0.5}
    # the edition was recompiled with the new weights
    await session.refresh(edition)
    story = next(s for sec in edition.body["sections"] for s in sec["stories"] if s["key"] == key)
    assert story["boost"] == 1.5
    r = await client.post(url, data={"direction": "less"}, headers=headers | HX)
    assert (
        r.status_code == 200 and 'class="pill on"' not in r.text and ">Reset<" not in r.text
    )  # back to zero
    await session.refresh(user)
    assert user.settings["paper"]["tuning"] == {"tags": {}, "feeds": {}}
    r = await client.post(url, data={"direction": "less"}, headers=headers | HX)
    assert 'class="pill on"' in r.text and "AI -1" in r.text
    rows = list(
        await session.scalars(
            select(models.Correction)
            .where(models.Correction.user_id == user.id)
            .order_by(models.Correction.created_at)
        )
    )
    assert [c.new_value for c in rows] == [
        "more of: ai, Beta, Alpha",
        "less of: ai, Beta, Alpha",
        "less of: ai, Beta, Alpha",
    ]
    assert (
        rows[0].target_type == "paper_story"
        and rows[0].field == "preference"
        and rows[0].old_value == "Big launch"
    )
    # the settings list the weights, and saving them with an edited weight sticks
    r = await client.get("/manage/today")
    assert 'name="tune_tag:ai"' in r.text and f'name="tune_feed:{w["a"].id}"' in r.text
    r = await client.post(
        "/insights/paper/settings",
        data={"tune_tag:ai": "2", f"tune_feed:{w['a'].id}": "0", "section": ["ai"], "section_on": ["ai"]},
        headers=headers,
    )
    assert r.status_code == 303
    await session.refresh(user)
    assert user.settings["paper"]["tuning"] == {"tags": {"ai": 2.0}, "feeds": {str(w["b"].id): -0.5}}
    r = await client.post(url, data={"direction": "reset"}, headers=headers | HX)
    assert r.status_code == 200 and "paper-tuned-reset" in r.headers.get("HX-Trigger", "")
    await session.refresh(user)
    assert user.settings["paper"]["tuning"] == {"tags": {}, "feeds": {}}
    r = await client.post(url, data={"direction": "sideways"}, headers=headers | HX)
    assert r.status_code == 400
    r = await client.post(f"/items/{uuid.uuid4()}/tune", data={"direction": "more"}, headers=headers | HX)
    assert r.status_code == 404


async def test_paper_summary_prefs_rewrite_and_missing(client, session, user, monkeypatch):
    calls = []

    async def enqueue(function, *args, **kwargs):
        calls.append((function, args, kwargs.get("_job_id")))

    monkeypatch.setattr(insights_mod.queue, "enqueue", enqueue)
    monkeypatch.setattr(items_mod.queue, "enqueue", enqueue)
    w = await seed_paper(session, user)
    headers = await login(client, user)
    await client.get("/")
    r = await client.get("/manage/today")
    assert "2 stories without a summary" in r.text and "Write them now" in r.text
    edition = await todays_edition(session, user)
    s1, single = f"/items/{w['s1'].id}", f"/items/{w['single'].id}"
    assert 'data-confirm-title="Rewrite this summary?"' in (await client.get(s1, headers=HX)).text
    # summary preferences ride on the customize form
    r = await client.post(
        "/insights/paper/settings",
        data={
            "bullets": "5",
            "why": "general",
            "focus": " homelab  stuff ",
            "show_summaries": "1",
            "section": ["ai"],
            "section_on": ["ai"],
        },
        headers=headers,
    )
    assert r.status_code == 303
    await session.refresh(user)
    assert user.settings["summaries"] == {"bullets": 5, "why": "general", "focus": "homelab stuff"}
    r = await client.get("/manage/today")
    assert (
        'value="5" selected' in r.text and 'value="general" selected' in r.text and "homelab stuff" in r.text
    )
    # Rewriting a story's summary: a correction and a rewrite job carrying the dialog's note
    r = await client.post(f"{s1}/rewrite", data={"note": "no funding talk"}, headers=headers | HX)
    assert r.status_code == 200 and "Rewriting" in r.text and f'hx-get="{s1}/summary?n=1&amp;old=' in r.text
    old = r.text.split("old=")[1].split('"')[0]
    assert calls[-1][0] == "ai_summarize_item" and calls[-1][1] == (
        str(user.id),
        str(w["s1"].id),
        "no funding talk",
    )
    corr = await session.scalar(select(models.Correction).where(models.Correction.user_id == user.id))
    assert (
        corr.target_type == "item_summary"
        and corr.field == "why_it_matters"
        and corr.new_value == "no funding talk"
    )
    assert corr.old_value.startswith("- Launch bullet")
    # polling: still the old text -> pending; a new summary -> rendered, and in Today at the next compile
    r = await client.get(f"{s1}/summary", params={"old": old, "n": 1}, headers=headers | HX)
    assert r.status_code == 200 and "Rewriting" in r.text and "n=2" in r.text
    ai = await session.get(models.ItemAI, (user.id, w["s1"].id))
    ai.summary = "- New bullet\n\n**Why this matters to you**\n\nBetter why.\n"
    await session.commit()
    r = await client.get(f"{s1}/summary", params={"old": old, "n": 2}, headers=headers | HX)
    assert "New bullet" in r.text and "Better why." in r.text and "Rewriting" not in r.text
    assert "New bullet" in (await client.get("/insights?refresh=1")).text
    # a failed job within the last minutes surfaces as an error with a retry
    r = await client.post(f"{single}/summarize", headers=headers | HX)
    assert (
        r.status_code == 200
        and "Writing the summary" in r.text
        and calls[-1][1] == (str(user.id), str(w["single"].id))
    )
    session.add(
        models.AIJob(
            kind="summarize",
            user_id=user.id,
            target_id=w["single"].id,
            status="failed",
            last_error="boom",
            finished_at=datetime.now(UTC),
        )
    )
    await session.commit()
    r = await client.get(f"{single}/summary", params={"n": 1}, headers=headers | HX)
    assert "The summary failed: boom" in r.text and "Try again</button>" in r.text
    # after too many polls it gives up politely
    await session.execute(delete(models.AIJob))
    await session.commit()
    r = await client.get(f"{single}/summary", params={"n": 40}, headers=headers | HX)
    assert "taking longer than usual" in r.text
    # "write them now" queues one summaries job for the stories without one
    n_before = len(calls)
    r = await client.post(f"/insights/paper/{edition.id}/summaries", headers=headers)
    assert r.status_code == 303 and r.headers["location"] == "/manage/today?msg=summaries_queued"
    assert calls[n_before][0] == "ai_summarize_items" and set(calls[n_before][1][1]) == {
        str(w["single"].id),
        str(w["phone"].id),
    }
    r = await client.get("/manage/today?msg=summaries_queued")
    assert 'role="status"' in r.text and "summar" in r.text.split('role="status"')[1][:300].lower()
    # why "off" hides the why paragraph even when the stored summary carries one
    user.settings = dict(user.settings, summaries={"why": "off"})
    await session.commit()
    r = await client.get(s1, headers=HX)
    assert "New bullet" in r.text and "Better why." not in r.text


async def test_settings_panel_serves_manage_pages(client, session, user):
    folder = models.Folder(user_id=user.id, name="Tech")
    session.add(folder)
    await session.flush()
    feed = await seed_feed(session, user, "Waiting feed")
    feed.suggested_folder_id, feed.suggested_folder_confidence = folder.id, 0.9
    await session.commit()
    headers = await login(client, user)
    panel = {"HX-Request": "true", "HX-Boosted": "true", "HX-Target": "settings-body"}
    for path in ("feeds", "today", "rules", "ai", "account"):
        r = await client.get(f"/manage/{path}", headers=panel)
        assert r.status_code == 200 and "<html" not in r.text and 'class="settings-tab on"' in r.text, path
        r = await client.get(f"/manage/{path}")
        assert r.status_code == 200 and "<html" in r.text and "settings-tabs" not in r.text, path
    r = await client.get("/manage/feeds", headers=panel)
    assert "Waiting for a folder" in r.text and "Waiting feed" in r.text
    r = await client.post("/manage/feeds/accept-suggestions", headers=headers | panel)
    assert r.status_code == 303
    await session.refresh(feed)
    assert feed.folder_id == folder.id and feed.suggested_folder_id is None


async def test_add_feed_from_the_dialog(client, session, user, monkeypatch):
    headers = await login(client, user)
    dialog = headers | HX | {"HX-Target": "save-result"}
    r = await client.post("/manage/feeds", data={"url": ""}, headers=dialog)
    assert r.status_code == 200 and "Enter a feed or site URL." in r.text and "<html" not in r.text
