# ruff: noqa: F811 -- the `gateway` fixture is imported, then named as a test parameter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from arq import Retry
from sqlalchemy import delete, select

from pensieve import models, queue
from pensieve.ai import brief_audio, jobs, ledger
from pensieve.ai.jobs import CRON_JOBS, FUNCTIONS
from pensieve.archive.storage import MemoryStorage
from pensieve.config import get_settings
from tests.test_ai_helpers import (
    gateway,  # noqa: F401
    make_feed,
    make_item,
    now,
)

settings = get_settings()


def tagging(n):
    return {
        "items": [
            {"index": i, "tags": [{"name": "ai", "confidence": 0.9}], "content_type": "article"}
            for i in range(n)
        ]
    }


async def seed(session, user, n=2):
    feed = make_feed(user, "Feed")
    session.add(feed)
    await session.flush()
    items = [make_item(feed, f"Item {i}", "text " * 30) for i in range(n)]
    session.add_all(items)
    await session.commit()
    return feed, items


@pytest.fixture(autouse=True)
def enqueued(monkeypatch):
    """Record what a job hands to the ledger when its ctx carries no arq redis (never touch a real Redis or DB row)."""
    calls = []

    async def fake_enqueue(function, *args, job_id=None, redis=None):
        if redis is not None:  # a test's own FakeRedis in ctx sees the job as the worker's pool would
            return await redis.enqueue_job(function, *args, _job_id=job_id)
        calls.append((function, args, job_id))

    monkeypatch.setattr(jobs.ledger, "enqueue", fake_enqueue)
    return calls


async def ai_job(session, kind, target_id):
    stmt = select(models.AIJob).where(models.AIJob.kind == kind, models.AIJob.target_id == target_id)
    rows = (await session.scalars(stmt.execution_options(populate_existing=True))).all()
    assert len(rows) == 1
    return rows[0]


def test_function_registry_matches_queue_contract():
    assert [f.__name__ for f in FUNCTIONS] == [
        queue.AI_PROCESS_NEW_ITEMS,
        queue.AI_FILE_FEED,
        queue.AI_DAILY_DIGEST,
        queue.AI_WEEKLY_REVIEW,
        queue.AI_FEED_REVIEW,
        queue.AI_REFRESH_PROFILE,
        queue.AI_SUMMARIZE_ITEM,
        queue.AI_SUMMARIZE_ITEMS,
        queue.AI_DAILY_PAPER,
        queue.AI_WORLD_BRIEF,
        queue.AI_EDITION_AUDIO,
        queue.AI_SUMMARY_SWEEP,
    ]
    names = {c.coroutine.__name__: c for c in CRON_JOBS}
    assert set(names) == {"ai_dispatch_daily", "ai_dispatch_weekly", "ai_summary_sweep", "ai_requeue_lost"}
    assert names["ai_requeue_lost"].minute == set(range(2, 60, 5))
    assert names["ai_summary_sweep"].minute == {5, 35} and names["ai_summary_sweep"].hour is None
    assert names["ai_dispatch_weekly"].weekday == 6 and names["ai_dispatch_weekly"].hour == 8
    assert names["ai_dispatch_daily"].minute == {0, 15, 30, 45} and names["ai_dispatch_daily"].hour is None
    from pensieve.worker import AIWorkerSettings, WorkerSettings

    assert WorkerSettings.timezone == ZoneInfo(settings.timezone)
    assert AIWorkerSettings.job_timeout == jobs.job_timeout_s() == settings.ai_job_timeout_min * 60
    assert AIWorkerSettings.queue_name == "pensieve:ai" and WorkerSettings.queue_name == "arq:queue"


async def test_process_new_items_runs_all_steps_and_mirrors_done(session, user, gateway, enqueued):
    feed, items = await seed(session, user)
    gateway.chat_by_workflow({"tag_items": tagging(2), "cluster": {"same_story": True, "headline": "h"}})
    await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "done" and row.attempts == 1 and row.started_at and row.finished_at
    # eager summaries are a follow-up job of their own, queued once tagging and clustering are committed
    assert [(c[0], c[1][0], sorted(c[1][1])) for c in enqueued] == [
        (queue.AI_SUMMARIZE_ITEMS, str(user.id), sorted(str(i.id) for i in items))
    ]
    assert enqueued[0][2].startswith(f"{queue.AI_SUMMARIZE_ITEMS}:{feed.id}:")
    assert row.tokens_in > 0 and row.tokens_out > 0 and row.last_error is None
    assert (
        len(
            (
                await session.scalars(
                    select(models.Embedding).where(models.Embedding.item_id.in_([i.id for i in items]))
                )
            ).all()
        )
        == 2
    )
    assert (
        len((await session.scalars(select(models.ItemAI).where(models.ItemAI.user_id == user.id))).all()) == 2
    )


async def test_process_new_items_notes_embeddings_unavailable(session, user, gateway):
    feed, items = await seed(session, user)
    gateway.embeddings(available=False)
    gateway.chat_by_workflow({"tag_items": tagging(2)})
    await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "done" and "embeddings unavailable" in (row.last_error or "")
    assert (
        len((await session.scalars(select(models.ItemAI).where(models.ItemAI.user_id == user.id))).all()) == 2
    )


async def test_process_new_items_defers_when_gateway_down(session, user, gateway):
    feed, items = await seed(session, user)
    gateway.health(ok=False)
    with pytest.raises(Retry) as exc:
        await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    assert exc.value.defer_score == int(timedelta(minutes=10).total_seconds() * 1000)
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "queued" and row.last_error == "gateway unhealthy" and row.run_after > row.created_at
    assert gateway.chat_calls == [] and gateway.embed_calls == []


async def test_process_new_items_retries_on_llm_error_then_finishes(session, user, gateway):
    feed, items = await seed(session, user)
    gateway.chat(httpx.Response(500, text="boom"))
    with pytest.raises(Retry):
        await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "queued" and "tag failed" not in (row.last_error or "") and "500" in row.last_error
    # final attempt: embeddings + clustering worked, tagging did not -> "partial", never "done"
    await jobs.ai_process_new_items({"job_try": jobs.MAX_TRIES}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "partial" and row.attempts == jobs.MAX_TRIES and "tag failed" in row.last_error


async def test_items_the_model_leaves_out_are_never_done(session, user, gateway):
    feed, items = await seed(session, user, n=3)
    # the model answers for an index that is not in the batch, so every item is left out on every try
    stray = {"items": [{"index": 9, "tags": [{"name": "ai", "confidence": 0.9}], "content_type": "article"}]}
    gateway.chat_by_workflow({"tag_items": stray, "cluster": {"same_story": False, "headline": ""}})
    with pytest.raises(Retry):
        await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "queued" and "left out or mangled" in row.last_error
    await jobs.ai_process_new_items({"job_try": jobs.MAX_TRIES}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    # embeddings were written, tagging was not: partial, never done
    assert (
        row.status == "partial"
        and "tag failed: tag_items: the model left out or mangled 3 of 3" in row.last_error
    )


async def test_process_new_items_all_steps_failing_is_failed(session, user, gateway):
    feed, items = await seed(session, user)
    gateway.embeddings(available=True)
    gateway.router.post(f"{settings.llm_base_url.rstrip('/')}/embeddings").mock(
        return_value=httpx.Response(500, text="boom")
    )
    gateway.chat(httpx.Response(500, text="boom"))
    await jobs.ai_process_new_items({"job_try": jobs.MAX_TRIES}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "failed" and "embed failed" in row.last_error and "tag failed" in row.last_error


async def test_mirror_rows_keyed_by_arq_job_id(session, user, gateway):
    feed, items = await seed(session, user, n=4)
    gateway.chat_by_workflow({"tag_items": tagging(2)})
    a, b = [str(i.id) for i in items[:2]], [str(i.id) for i in items[2:]]
    await jobs.ai_process_new_items({"job_try": 1, "job_id": "backfill:x:0"}, str(feed.id), a)
    await jobs.ai_process_new_items({"job_try": 1, "job_id": "backfill:x:1"}, str(feed.id), b)
    rows = (
        await session.scalars(
            select(models.AIJob).where(
                models.AIJob.kind == "process_items", models.AIJob.target_id == feed.id
            )
        )
    ).all()
    assert len(rows) == 2 and {r.id for r in rows} == {
        jobs.mirror_id({"job_id": "backfill:x:0"}, "process_items", feed.id),
        jobs.mirror_id({"job_id": "backfill:x:1"}, "process_items", feed.id),
    }
    # a retry of the same job id updates its own row
    await jobs.ai_process_new_items({"job_try": 2, "job_id": "backfill:x:0"}, str(feed.id), a)
    rows = (
        await session.scalars(
            select(models.AIJob)
            .where(models.AIJob.kind == "process_items")
            .execution_options(populate_existing=True)
        )
    ).all()
    assert len(rows) == 2 and {r.attempts for r in rows} == {1, 2}


async def test_cap_remainder_is_requeued_in_chunks(session, user, gateway, monkeypatch):
    feed, items = await seed(session, user, n=5)
    monkeypatch.setattr(settings, "ai_max_items_per_job", 2)
    gateway.chat_by_workflow({"tag_items": tagging(2)})
    redis = FakeRedis()
    await jobs.ai_process_new_items({"job_try": 1, "redis": redis}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "done" and "3 more re-queued in 2 job(s)" in row.last_error
    newest_first = sorted(items, key=lambda i: i.published_at, reverse=True)
    expected = [[str(i.id) for i in newest_first[2:4]], [str(newest_first[4].id)]]
    process = [c for c in redis.calls if c[0] == queue.AI_PROCESS_NEW_ITEMS]
    assert len(process) == 2 and [c[0] for c in redis.calls][-1] == queue.AI_SUMMARIZE_ITEMS
    assert [list(c[1][1]) for c in process] == expected
    assert [c[2] for c in process] == [
        jobs.remainder_job_id(feed.id, n, ch) for n, ch in enumerate(expected, 1)
    ]
    assert all(c[2].startswith(f"process:{feed.id}:") for c in process)
    # summaries are queued for the two items this job actually processed
    assert sorted(redis.calls[-1][1][1]) == sorted(str(i.id) for i in newest_first[:2])
    # only the newest two were tagged by this job
    tagged = (
        await session.scalars(select(models.ItemAI.item_id).where(models.ItemAI.user_id == user.id))
    ).all()
    assert set(tagged) == {i.id for i in newest_first[:2]}


async def test_reaper_fails_stale_running_rows(session, user, gateway):
    stale = models.AIJob(
        kind="digest",
        user_id=user.id,
        status="running",
        started_at=now() - timedelta(seconds=jobs.job_timeout_s() + 5),
    )
    fresh = models.AIJob(kind="digest", user_id=user.id, status="running", started_at=now())
    session.add_all([stale, fresh])
    await session.commit()
    assert await jobs.reap_stale_jobs() == 1
    await session.refresh(stale)
    await session.refresh(fresh)
    assert stale.status == "failed" and "reaped" in stale.last_error and stale.finished_at is not None
    assert fresh.status == "running"


async def test_file_feed_job(session, user, gateway):
    folder = models.Folder(user_id=user.id, name="AI")
    session.add(folder)
    feed, _ = await seed(session, user)
    gateway.chat({"folder": "AI", "new_folder": None, "confidence": 0.95})
    await jobs.ai_file_feed({"job_try": 1}, str(feed.id))
    row = await ai_job(session, "file_feed", feed.id)
    assert row.status == "done" and row.last_error == "suggested AI"
    await session.refresh(feed)
    assert feed.folder_id == folder.id


async def test_daily_digest_and_profile_jobs(session, user, gateway):
    _feed, _items = await seed(session, user)
    gateway.chat_by_workflow(
        {
            "digest": {
                "summary": "s",
                "top_stories": [{"cluster_ref": 1, "why": "w"}],
                "safe_to_skip_reason": "",
            },
            "profile": {"profile_text": "You read Feed."},
            "weekly_review": {"summary": "w", "highlights": [], "suggestions": []},
        }
    )
    await jobs.ai_daily_digest({"job_try": 1}, str(user.id))
    await jobs.ai_refresh_profile({"job_try": 1}, str(user.id))
    await jobs.ai_weekly_review({"job_try": 1}, str(user.id))
    kinds = {
        r.kind: r
        for r in (await session.scalars(select(models.AIJob).where(models.AIJob.user_id == user.id))).all()
    }
    assert {k for k, r in kinds.items() if r.status == "done"} == {"digest", "profile", "weekly"}
    insights = (await session.scalars(select(models.Insight).where(models.Insight.user_id == user.id))).all()
    assert {i.kind for i in insights} == {"daily", "weekly"}
    profile = await session.scalar(select(models.Profile).where(models.Profile.user_id == user.id))
    assert profile.body_text == "You read Feed."


async def test_summarize_item_job(session, user, gateway):
    _feed, items = await seed(session, user, n=1)
    gateway.chat({"bullets": ["a", "b", "c"], "why_it_matters": "why"})
    await jobs.ai_summarize_item({"job_try": 1}, str(user.id), str(items[0].id))
    row = await ai_job(session, "summarize", items[0].id)
    assert row.status == "done" and row.user_id == user.id
    ai = await session.scalar(select(models.ItemAI).where(models.ItemAI.item_id == items[0].id))
    assert ai.summary.startswith("- a")


async def test_process_new_items_respects_summaries_toggle(session, user, gateway, enqueued):
    feed, items = await seed(session, user)
    user.settings = {"summarize_items": False}
    await session.commit()
    gateway.chat_by_workflow({"tag_items": tagging(2)})
    await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    assert enqueued == []


def summaries(n):
    return {
        "items": [{"index": i, "bullets": ["a", "b", "c"], "why_it_matters": f"why {i}"} for i in range(n)]
    }


async def test_summarize_items_job(session, user, gateway):
    _feed, items = await seed(session, user, n=3)
    gateway.chat_by_workflow({"summarize_items": summaries(3)})
    await jobs.ai_summarize_items({"job_try": 1}, str(user.id), [str(i.id) for i in items])
    row = await ai_job(session, "summarize_items", items[0].id)
    assert row.status == "done" and row.user_id == user.id and "summarised 3 of 3" in row.last_error
    rows = (await session.scalars(select(models.ItemAI).where(models.ItemAI.user_id == user.id))).all()
    assert len(rows) == 3 and all(r.summary and r.summary.startswith("- a") for r in rows)
    assert all(r.tags == [] and r.prompt_version == "" for r in rows)  # summary-only rows still need tagging
    # a second run has nothing to do and makes no model call
    before = len(gateway.chat_calls)
    await jobs.ai_summarize_items({"job_try": 1, "job_id": "again"}, str(user.id), [str(i.id) for i in items])
    assert len(gateway.chat_calls) == before


async def test_summarize_item_job_rewrite_carries_the_readers_note(session, user, gateway):
    _feed, items = await seed(session, user, n=1)
    session.add(models.ItemAI(user_id=user.id, item_id=items[0].id, summary="- old\n"))
    user.settings = {"summaries": {"bullets": 2, "why": "personal", "focus": "self-hosting only"}}
    await session.commit()
    gateway.chat({"bullets": ["a", "b"], "why_it_matters": "why"})
    await jobs.ai_summarize_item(
        {"job_try": 1, "job_id": "rw"}, str(user.id), str(items[0].id), "I do not care about funding"
    )
    row = await ai_job(session, "summarize", items[0].id)
    assert row.status == "done" and row.last_error == "rewritten on request"
    ai = await session.scalar(select(models.ItemAI).where(models.ItemAI.item_id == items[0].id))
    assert ai.summary.startswith("- a\n- b")
    prompt = gateway.chat_calls[0]["messages"][1]["content"]
    assert "rejected the previous summary" in prompt and "I do not care about funding" in prompt
    assert (
        "self-hosting only" in prompt
        and "exactly two crisp bullets" in gateway.chat_calls[0]["messages"][0]["content"]
    )


async def test_summary_sweep_requeues_missed_stories(session, user, gateway):
    _feed, items = await seed(session, user, n=5)
    # items[0] has a summary; items[1] is a member of a story that items[0] covers; items[4] is too fresh
    session.add(models.ItemAI(user_id=user.id, item_id=items[0].id, summary="- s\n"))
    cluster = models.Cluster(
        user_id=user.id, headline="h", window_start=now(), window_end=now(), canonical_item_id=items[0].id,
        source_count=2, kind="story",
    )  # fmt: skip
    session.add(cluster)
    await session.flush()
    session.add_all([models.ClusterItem(cluster_id=cluster.id, item_id=i.id) for i in items[:2]])
    for i in items[:4]:
        i.published_at = now() - timedelta(hours=2)
    items[4].published_at = now() - timedelta(minutes=5)
    await session.commit()
    redis = FakeRedis()
    at = now()
    assert await jobs.ai_summary_sweep({"redis": redis}, at=at) == 2
    assert len(redis.calls) == 1 and redis.calls[0][0] == queue.AI_SUMMARIZE_ITEMS
    assert set(redis.calls[0][1][1]) == {str(items[2].id), str(items[3].id)}
    assert redis.calls[0][2] == jobs.sweep_job_id(user.id, at, 0)
    # a summaries job already queued for the user means the sweep leaves them alone
    session.add(models.AIJob(kind="summarize_items", user_id=user.id, target_id=items[2].id, status="queued"))
    await session.commit()
    assert await jobs.ai_summary_sweep({"redis": FakeRedis()}, at=at) == 0
    # summaries off: nothing either
    await session.execute(delete(models.AIJob))
    user.settings = {"summarize_items": False}
    await session.commit()
    assert await jobs.ai_summary_sweep({"redis": FakeRedis()}, at=at) == 0


async def test_daily_paper_job(session, user, gateway, enqueued, monkeypatch):
    calls = []
    storage = MemoryStorage()

    async def synthesize(text, voice, model):
        calls.append((text, voice, model))
        return b"ID3" + b"test audio content"

    monkeypatch.setattr(settings, "world_brief_speech_model", "pensieve-kokoro")
    monkeypatch.setattr(brief_audio, "get_storage", lambda: storage)
    monkeypatch.setattr(brief_audio, "_request_speech", synthesize)
    _feed, items = await seed(session, user, n=2)
    session.add(models.ItemAI(user_id=user.id, item_id=items[0].id, tags=["ai"], confidences={"ai": 0.9}))
    await session.commit()
    await jobs.ai_daily_paper({"job_try": 1}, str(user.id))
    row = await ai_job(session, "paper", user.id)
    assert row.status == "done" and "2 stories" in row.last_error and gateway.chat_calls == []
    edition = await session.scalar(select(models.Insight).where(models.Insight.kind == "paper"))
    # two unread stories both fit on the front page, so no section is left under it
    assert edition is not None and [s["key"] for s in edition.body["sections"]] == ["front-page"]
    script = await session.scalar(select(models.Insight).where(models.Insight.kind == brief_audio.PAPER_NARRATION))
    assert set(brief_audio.chapter_texts(script)) == {"Item 0.", "Item 1."}
    function, args, job_id = enqueued[-1]
    assert function == queue.AI_EDITION_AUDIO and args[:2] == (str(user.id), str(script.id))
    await ledger.record(function, list(args), job_id)
    queued = await ai_job(session, "edition_audio", script.id)
    assert queued.user_id == user.id and queued.status == "queued"
    await jobs.ai_edition_audio({"job_try": 1, "job_id": job_id}, *args)
    assert (await ai_job(session, "edition_audio", script.id)).status == "done"
    assert len(calls) == 2 and all(voice == "am_michael" for _, voice, _ in calls)
    assert await brief_audio.is_ready(script, "am_michael")
    assert await brief_audio.read_prepared(script, 0, "am_michael")
    assert len(calls) == 2


async def test_jobs_skip_when_ai_disabled(session, user, gateway):
    feed, items = await seed(session, user)
    user.ai_enabled = False
    await session.commit()
    await jobs.ai_process_new_items({"job_try": 1}, str(feed.id), [str(i.id) for i in items])
    row = await ai_job(session, "process_items", feed.id)
    assert row.status == "done" and row.last_error == "ai disabled" and gateway.chat_calls == []


class FakeRedis:
    def __init__(self):
        self.calls = []

    async def enqueue_job(self, function, *args, _job_id=None, **kwargs):
        self.calls.append((function, args, _job_id))


def at_local(hour: int, minute: int) -> datetime:
    return datetime.now(ZoneInfo(settings.timezone)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )


async def test_dispatchers_enqueue_per_user(session, user):
    other = models.User(
        email="off@example.com", password_hash="x", settings={"digest": False, "memory": True}
    )
    session.add(other)
    await session.commit()
    redis = FakeRedis()
    when = at_local(settings.digest_hour_local, settings.digest_minute_local)
    n = await jobs.ai_dispatch_daily({"redis": redis}, at=when)
    assert n == 1 and redis.calls[0][0] == queue.AI_DAILY_DIGEST and redis.calls[0][1] == (str(user.id),)
    assert redis.calls[0][2] == jobs.digest_job_id(user.id, when.date())
    assert redis.calls[0][2].startswith(f"{queue.AI_DAILY_DIGEST}:{user.id}:")
    # the paper is compiled at digest time too, so the edition is on record even if nobody opens it
    assert [c[0] for c in redis.calls] == [queue.AI_DAILY_DIGEST, queue.AI_DAILY_PAPER]
    assert redis.calls[1][2] == jobs.paper_job_id(user.id, when.date())
    redis = FakeRedis()
    await jobs.ai_dispatch_weekly({"redis": redis})
    funcs = sorted((c[0], c[1][0]) for c in redis.calls)
    assert funcs == sorted(
        [
            (queue.AI_WEEKLY_REVIEW, str(user.id)),
            (queue.AI_FEED_REVIEW, str(user.id)),
            (queue.AI_FEED_REVIEW, str(other.id)),
            (queue.AI_REFRESH_PROFILE, str(user.id)),
            (queue.AI_REFRESH_PROFILE, str(other.id)),
        ]
    )


async def test_dispatch_daily_honours_per_user_digest_time(session, user):
    early = models.User(email="early@example.com", password_hash="x", settings={"digest_time": "06:10"})
    session.add(early)
    user.settings = {"digest_time": "21:50"}
    await session.commit()
    redis = FakeRedis()
    # 06:00 slot: only the 06:10 user; the default (07:30) and the 21:50 user are not due
    assert await jobs.ai_dispatch_daily({"redis": redis}, at=at_local(6, 3)) == 1
    assert redis.calls[0][1] == (str(early.id),)
    redis = FakeRedis()
    assert await jobs.ai_dispatch_daily({"redis": redis}, at=at_local(21, 45)) == 1
    assert redis.calls[0][1] == (str(user.id),)
    assert await jobs.ai_dispatch_daily({"redis": FakeRedis()}, at=at_local(12, 0)) == 0
    assert jobs.user_digest_time(models.User(settings={"digest_time": "nonsense"})) == (
        settings.digest_hour_local,
        settings.digest_minute_local,
    )
    assert jobs.weekly_job_id(user.id, "2026-W38") == f"{queue.AI_WEEKLY_REVIEW}:{user.id}:2026-W38"
