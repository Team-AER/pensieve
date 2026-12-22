from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pensieve.ai import brief_audio, brief_providers, jobs, narration, world_brief
from pensieve.ai.client import LLMError
from pensieve.archive.storage import MemoryStorage
from pensieve.models import Insight
from tests.test_web_support import login, make_user


async def test_gateway_audio_is_owned_and_bound_to_revision(client, session, user, monkeypatch):
    storage = MemoryStorage()
    calls = []

    async def fake_speech(text, voice, model):
        calls.append((text, voice, model))
        return b"ID3\x04" + b"test audio data"

    monkeypatch.setattr(brief_audio, "get_storage", lambda: storage)
    monkeypatch.setattr(brief_audio, "_request_speech", fake_speech)
    monkeypatch.setattr(brief_audio.get_settings(), "world_brief_speech_model", "pensieve-kokoro")

    day = date(2026, 11, 20)
    stories = [
        {"section": "world", "headline": "One headline", "summary": "A summary [7, 9].", "why": "Context.",
         "narration": "A summary."},
        {"section": "technology", "headline": "Second headline", "summary": "Another summary.", "why": "Context.",
         "narration": "Another summary."},
    ]
    body = {"stories": stories, "fact_checked": True}
    await world_brief.save_edition(session, user, day, world_brief.KIND, body)
    await session.commit()
    edition = await session.scalar(select(Insight).where(Insight.user_id == user.id))
    path = f"/insights/world-brief/audio/{edition.id}"
    params = {"revision": brief_audio.audio_revision(edition), "chapter": "0"}
    headers = await login(client, user)
    assert (await client.post(path, headers=headers, data=params)).status_code == 503
    assert "data-listen-label" not in (await client.get("/insights/world-brief")).text
    assert calls == []

    async def failed_second(text, voice, model):
        if text == "Another summary.":
            raise LLMError("Speech model unavailable")
        return await fake_speech(text, voice, model)

    monkeypatch.setattr(brief_audio, "_request_speech", failed_second)
    with pytest.raises(LLMError):
        await brief_audio.prepare(edition, "am_michael")
    assert not await brief_audio.is_ready(edition, "am_michael")
    assert (await client.post(path, headers=headers, data=params)).status_code == 503
    assert calls == [("A summary.", "am_michael", "pensieve-kokoro")]

    monkeypatch.setattr(brief_audio, "_request_speech", fake_speech)
    await brief_audio.prepare(edition, "am_michael")
    encoded = await client.post(path, headers=headers, data=params)
    assert encoded.status_code == 200 and encoded.headers["Content-Type"] == "audio/mpeg"
    assert encoded.content.startswith(b"ID3") and encoded.headers["Cache-Control"] == "private, no-store"
    assert (await client.post(path, headers=headers, data=params)).content == encoded.content
    assert calls == [
        ("A summary.", "am_michael", "pensieve-kokoro"),
        ("Another summary.", "am_michael", "pensieve-kokoro"),
    ]
    page = await client.get("/insights/world-brief", headers=headers)
    assert "A summary." in page.text and "[7, 9]" not in page.text
    assert "data-listen-label>Listen" in page.text and "narration_voice" not in page.text
    assert '<p>A summary.</p>' in page.text and '<p>A summary. Why it matters.' not in page.text
    preferences = await client.get("/manage/account")
    assert 'value="am_michael" selected' in preferences.text
    queued = []

    async def enqueue(_ctx, function, *args, job_id):
        queued.append((function, args, job_id))

    monkeypatch.setattr(jobs, "_enqueue", enqueue)
    saved = await client.post("/manage/account/profile", headers=headers, data={"narration_voice": "bf_emma"})
    assert saved.status_code == 303
    assert len(queued) == 1 and queued[0][1][-1] == "bf_emma"
    assert (await client.post(path, headers=headers, data=params)).status_code == 503
    assert len(calls) == 2
    assert (await client.post(path, headers=headers, data={**params, "voice": "am_michael"})).status_code == 200
    await brief_audio.prepare(edition, "bf_emma")
    assert (await client.post(path, headers=headers, data=params)).status_code == 200
    assert calls[-1][1:] == ("bf_emma", "pensieve-kokoro")
    assert (
        await client.post(path, headers=headers, data={**params, "revision": "0" * 24})
    ).status_code == 409
    assert (await client.post(path, headers=headers, data={**params, "voice": "unknown"})).status_code == 404
    assert (await client.post(path, data=params)).status_code == 403
    other = await make_user(session)
    headers = await login(client, other)
    assert (await client.post(path, headers=headers, data=params)).status_code == 404


async def test_public_feeds_validate_quotes_and_calendar(monkeypatch):
    day = date(2026, 11, 23)

    async def documents(url):
        if "cboe.com" in url:
            return b"DATE,CLOSE\n11/19/2026,28.44\n11/20/2026,30.99\n11/26/2026,80\n"
        if "id=DCOILBRENTEU" in url:
            return b"observation_date,DCOILBRENTEU\n2026-11-19,95.17\n2026-11-20,92.76\n2026-11-23,.\n2026-11-24,91.80\n"
        if "ind_close_all_23112026.csv" in url:
            return b"Index Name,Index Date,Closing Index Value,Change(%)\nNifty 50,23-11-2026,25600,1.25\n"
        if "dng-api.invesco.com" in url:
            return b'{"effectiveDate":"2026-11-20","cusip":"46090E103","currency":"USD","nav":609.106957}'
        if "centralbank.ae" in url:
            if "2026-11-23" in url:
                return b"<p>Last updated: Friday 20 November 2026</p><table><tr><td>US Dollar</td><td>3.6725</td></tr></table>"
            return b"<h1>Last updated: Friday 20 November 2026</h1><table><tr><td>US Dollar</td><td>3.6725</td></tr></table>"
        raise OSError("Other providers unavailable")

    monkeypatch.setattr(brief_providers, "document", documents)
    inputs = await brief_providers.collect_public(day)
    values = {quote.instrument: quote for quote in inputs.markets}
    assert set(values) == {"VIX", "USD_AED", "BRENT", "NIFTY", "QQQ"}
    assert values["VIX"].observed_at.date() == date(2026, 11, 20)
    assert values["USD_AED"].observed_at.date() == date(2026, 11, 20)
    assert values["USD_AED"].display_value == "3.6725"
    assert values["BRENT"].display_value == "$92.76 (-2.53%)"
    assert values["NIFTY"].display_value == "25,600.00 (+1.25%)"
    assert values["QQQ"].display_value == "$609.11"

    page = b"""<div class="panel-body"><div class="row"><div>2:00 p.m.</div>
        <div><p>Beige Book</p><p>Cancelled due to closure</p></div><div>25</div></div></div>"""
    event = brief_providers.fed_radar(page, day.replace(day=1), "https://www.federalreserve.gov/calendar")[0]
    assert event.starts_at.isoformat() == "2026-11-25T14:00:00-05:00"
    assert event.status == "cancelled"


async def test_speech_revision_changes_when_story_changes():
    original = SimpleNamespace(
        kind=brief_audio.PAPER_NARRATION, generated_at=datetime(2026, 11, 20, tzinfo=UTC),
        body={"chapters": ["First report."]},
    )
    revised = SimpleNamespace(
        kind=original.kind, generated_at=original.generated_at, body={"chapters": ["Corrected report."]},
    )
    assert brief_audio.audio_revision(original) != brief_audio.audio_revision(revised)


def test_transcript_uses_complete_factual_sentences():
    text = "The U.S. approved the sale at $83.50 per share [7]. Trading began on Thursday. Why it matters. Advice."
    assert narration.factual_script(text) == "The U.S. approved the sale at $83.50 per share. Trading began on Thursday."
    assert narration.factual_script("An unfinished statement …", "The sale closed") == "The sale closed."
    assert not narration.checked("Why it matters. This changes your plans.")
    edition = SimpleNamespace(
        kind=world_brief.KIND,
        body={"stories": [{"section": "world", "narration": "Old unreviewed copy."}]},
    )
    assert brief_audio.chapter_texts(edition) == []
