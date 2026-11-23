from datetime import UTC, date, datetime
from types import SimpleNamespace

from pensieve.ai import brief_audio, brief_providers, world_brief
from pensieve.archive.storage import MemoryStorage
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
    body = {
        "stories": [
            {"section": "world", "headline": "One headline", "summary": "A summary [7, 9].", "why": "Context."}
        ]
    }
    await world_brief.save_edition(session, user, day, world_brief.KIND, body)
    await session.commit()
    from sqlalchemy import select

    from pensieve.models import Insight

    edition = await session.scalar(select(Insight).where(Insight.user_id == user.id))
    path = f"/insights/world-brief/audio/{edition.id}"
    params = {"revision": brief_audio.audio_revision(edition), "chapter": "0"}
    headers = await login(client, user)
    encoded = await client.post(path, headers=headers, data=params)
    assert encoded.status_code == 200 and encoded.headers["Content-Type"] == "audio/mpeg"
    assert encoded.content.startswith(b"ID3") and encoded.headers["Cache-Control"] == "private, no-store"
    assert (await client.post(path, headers=headers, data=params)).content == encoded.content
    assert len(calls) == 1 and calls[0][1:] == ("am_michael", "pensieve-kokoro")
    assert calls[0][0] == "A summary. Why it matters. Context."
    page = await client.get("/insights/world-brief", headers=headers)
    assert "A summary." in page.text and "[7, 9]" not in page.text
    assert "data-listen>Listen" in page.text and "narration_voice" not in page.text
    preferences = await client.get("/manage/account")
    assert 'value="am_michael" selected' in preferences.text
    saved = await client.post("/manage/account/profile", headers=headers, data={"narration_voice": "bf_emma"})
    assert saved.status_code == 303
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
        if "centralbank.ae" in url:
            if "2026-11-23" in url:
                return b"<p>Last updated: Friday 20 November 2026</p><table><tr><td>US Dollar</td><td>3.6725</td></tr></table>"
            return b"<h1>Last updated: Friday 20 November 2026</h1><table><tr><td>US Dollar</td><td>3.6725</td></tr></table>"
        raise OSError("Other providers unavailable")

    monkeypatch.setattr(brief_providers, "document", documents)
    inputs = await brief_providers.collect_public(day)
    values = {quote.instrument: quote for quote in inputs.markets}
    assert set(values) == {"VIX", "USD_AED"}
    assert values["VIX"].observed_at.date() == date(2026, 11, 20)
    assert values["USD_AED"].observed_at.date() == date(2026, 11, 20)
    assert values["USD_AED"].display_value == "3.6725"

    page = b"""<div class="panel-body"><div class="row"><div>2:00 p.m.</div>
        <div><p>Beige Book</p><p>Cancelled due to closure</p></div><div>25</div></div></div>"""
    event = brief_providers.fed_radar(page, day.replace(day=1), "https://www.federalreserve.gov/calendar")[0]
    assert event.starts_at.isoformat() == "2026-11-25T14:00:00-05:00"
    assert event.status == "cancelled"


async def test_speech_revision_changes_when_story_changes():
    original = SimpleNamespace(generated_at=datetime(2026, 11, 20, tzinfo=UTC))
    revised = SimpleNamespace(generated_at=datetime(2026, 11, 21, tzinfo=UTC))
    assert brief_audio.audio_revision(original) != brief_audio.audio_revision(revised)
