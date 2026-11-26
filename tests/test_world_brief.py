import json
from datetime import UTC, date, datetime

from lxml import html
from sqlalchemy import select

from pensieve import models
from pensieve.ai import world_brief
from pensieve.config import Settings
from tests.test_web_support import login, make_user, seed_feed


async def test_edition_uses_owned_evidence_and_keeps_market_and_calendar_inputs(client, session, user):
    other = await make_user(session)
    own_feed = await seed_feed(session, user, title="Science source")
    other_feed = await seed_feed(session, other, title="Private source")
    day = date(2026, 11, 20)
    published = datetime(2026, 11, 20, 11, tzinfo=UTC)
    session.add_all(
        models.Item(
            feed_id=feed.id,
            guid=key,
            hash=key,
            title=key,
            content_text=content,
            reader_html=reader_html,
            published_at=published,
            url=f"https://{key}.example/story",
        )
        for feed, key, content, reader_html in (
            (own_feed, "Science", "A published study reports a discovery. Researchers have a result to test.", None),
            (
                own_feed, "Offering", "Earlier investors placed bets before the IPO.",
                "<p>" + "Earlier investors placed bets before the IPO. " * 24 + "</p>"
                "<p>Trading began on November 19.</p>",
            ),
            (other_feed, "OtherAccount", "OtherAccount", None),
        )
    )
    await session.commit()

    class Editor:
        settings = Settings(timezone="Asia/Kolkata")

        async def chat_json(self, _model, _system, prompt, _schema, *, workflow, **_kwargs):
            assert "Science" in prompt and "OtherAccount" not in prompt
            data = json.loads(prompt)
            if workflow == "world_brief_review":
                assert data["drafts"][0]["narration"] == "A published study reports a discovery."
                assert data["drafts"][0]["why"] == "Research has a new result."
                ids = data["drafts"][0]["evidence"]
                verdicts = [{
                    "story": 1, "supported": True,
                    "citations": {"takeaway": ids, "summary": [99, *ids], "why": [99], "narration": ids},
                }]
                if len(data["drafts"]) > 1:
                    assert "Trading began on November 19." in prompt
                    verdicts.insert(0, {
                        "story": 2, "supported": False,
                        "citations": {"takeaway": [], "summary": [], "why": [], "narration": []},
                    })
                return {"stories": verdicts}
            assert "Trading began on November 19." in prompt
            evidence_id = {source["title"]: source["id"] for source in data["sources"]}
            return {
                "stories": [
                    {
                        "section": "science",
                        "headline": "Source-backed discovery",
                        "takeaway": "A discovery",
                        "summary": "A published study reports a discovery.",
                        "why": "Research has a new result.",
                        "evidence": [evidence_id["Science"]],
                    },
                    {
                        "section": "markets",
                        "headline": "IPO still ahead",
                        "takeaway": "Offering has yet to trade.",
                        "summary": "The IPO is still upcoming.",
                        "why": "Speculation.",
                        "evidence": [evidence_id["Offering"]],
                    },
                    {
                        "section": "world",
                        "headline": "Invented citation",
                        "takeaway": "Unsupported",
                        "summary": "Unsupported.",
                        "why": "Unsupported.",
                        "evidence": [12],
                    },
                ]
            }

    inputs = world_brief.EditionInputs.model_validate(
        {
            "markets": [
                {
                    "instrument": "QQQ",
                    "label": "QQQ proxy",
                    "display_value": value,
                    "observed_at": published,
                    "session": "Intraday",
                    "status": "delayed",
                    "source": provider,
                    "url": f"https://{provider}.example",
                }
                for value, provider in (("−2%", "provider-a"), ("−3%", "provider-b"))
            ],
            "radar": [
                {
                    "title": "Release next Friday",
                    "starts_at": "2026-11-27T09:00:00-05:00",
                    "timezone": "America/New_York",
                    "source": "Calendar",
                    "url": "https://calendar.example",
                },
                {
                    "title": "Asia release",
                    "starts_at": "2026-11-27T16:00:00+09:00",
                    "timezone": "Asia/Seoul",
                    "source": "Asia calendar",
                    "url": "https://asia-calendar.example",
                },
                {
                    "title": "Earlier notice",
                    "starts_at": "2026-11-26T14:30:00+05:30",
                    "timezone": "Asia/Kolkata",
                    "status": "revised",
                    "note": "The announcement was rescheduled.",
                    "source": "Calendar",
                    "url": "https://calendar.example",
                },
            ],
        }
    )
    body = await world_brief.generate(session, user, Editor(), day, inputs=inputs, interests="")
    await session.commit()
    assert body["fact_checked"] is True
    assert len(body["stories"]) == 1 and body["stories"][0]["sources"][0]["title"] == "Science"
    assert body["stories"][0]["citations"] == {"takeaway": [1], "summary": [1], "why": [], "narration": [1]}
    assert body["markets"][0]["alternatives"][0]["display_value"] == "−2%"
    assert [event["date"] for event in body["radar"]] == ["2026-11-26", "2026-11-27", "2026-11-27"]

    await login(client, user)
    response = await client.get("/insights/world-brief?edition=2026-11-20")
    assert response.status_code == 200 and "Source-backed discovery" in response.text
    assert "A published study reports a discovery." in response.text
    assert "Sources disagree" in response.text and "Invented citation" not in response.text
    assert "IPO still ahead" not in response.text
    assert '<p class="wb-edition-scope chip">Edition scope <strong>Spectacular</strong></p>' in response.text
    assert 'aria-label="Market quotes"' in response.text and "Unavailable quotes (10)" in response.text
    page = html.fromstring(response.text)
    agenda = page.xpath("//ol[@class='wb-radar-days']/li")
    assert [day.xpath("./time/@datetime") for day in agenda] == [["2026-11-26"], ["2026-11-27"]]
    assert [day.xpath("./ul/li/strong/text()") for day in agenda] == [
        ["Earlier notice"], ["Asia release", "Release next Friday"],
    ]
    assert agenda[0].xpath(".//span[@class='wb-radar-status']/text()") == ["Revised"]
    assert agenda[0].xpath(".//p[@class='wb-radar-note']/text()") == ["The announcement was rescheduled."]
    assert agenda[1].xpath(".//div[@class='wb-radar-meta']/time/text()") == ["16:00 KST", "09:00 EST"]
    assert page.xpath("//section[@id='radar']/preceding-sibling::div//section[@id='brief-audio']")
    assert page.xpath("//footer[@class='wb-edition-footer']//form/@action") == [
        "/insights/world-brief/schedule", "/insights/world-brief/generate",
    ]
    for paragraph in ("p[@class='wb-lead-deck']", "p[@class='wb-summary']",
                      "aside[@class='wb-quick']//li", "div[@data-brief-transcript-chapter]/p"):
        links = page.xpath(f"//{paragraph}//a[@class='wb-citation']")
        assert [(link.text, link.get("href")) for link in links] == [("1", "https://Science.example/story")]
    assert not page.xpath("//*[@class='wb-sources'] | //p[@class='wb-why']//a[@class='wb-citation']")
    edition = await session.scalar(select(models.Insight).where(models.Insight.kind == world_brief.KIND))
    legacy_story = {key: value for key, value in body["stories"][0].items() if key != "citations"}
    edition.body = {**body, "stories": [legacy_story]}
    refreshed = await world_brief.regenerate_citations(session, Editor(), edition)
    assert refreshed == body["stories"]
    await login(client, other)
    response = await client.get("/insights/world-brief?edition=2026-11-20")
    assert response.status_code == 404 and "Source-backed discovery" not in response.text
    response = await client.get("/insights/world-brief")
    assert response.status_code == 200 and "No edition yet" in response.text
    assert "Generate today’s edition" in response.text
