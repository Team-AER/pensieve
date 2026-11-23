"""Verifiable public inputs for the World Brief. Paid and custom feeds use EditionInputs JSON."""

from __future__ import annotations

import asyncio
import calendar
import csv
import json
import logging
import re
from collections.abc import Awaitable
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from lxml import etree, html

from pensieve.ai.world_brief import EditionInputs, MarketObservation, RadarEvent
from pensieve.fetch.http import get

log = logging.getLogger(__name__)
EASTERN = ZoneInfo("America/New_York")
VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
VIX_SOURCE = "https://www.cboe.com/tradable_products/vix/vix_historical_data"
TAIEX_URL = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
TAIEX_SOURCE = "https://www.twse.com.tw/en/trading/historical/fmtqik.html"
BRENT_URL = "https://www.eia.gov/dnav/pet/hist/RBRTED.htm"
CBUAE_URL = "https://centralbank.ae/en/forex-eibor/exchange-rates/"
CBUAE_DATES_URL = "https://centralbank.ae/umbraco/Surface/Exchange/GetExchangeRateAllCurrencyDate"
NYSE_URL = "https://www.nyse.com/markets/hours-calendars"
NIKKEI_SOURCE = "https://fred.stlouisfed.org/series/NIKKEI225/"
MAX_AGE = timedelta(days=7)


async def document(url: str) -> bytes:
    async with asyncio.timeout(18):
        response = await get(url, max_bytes=900_000)
        response.raise_for_status()
        return response.content


def number(value: str) -> Decimal:
    result = Decimal(value.replace(",", "").strip())
    if not result.is_finite():
        raise InvalidOperation
    return result


def local_date(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, zone)


def latest_two(rows: list[tuple[date, Decimal]], day: date) -> list[tuple[date, Decimal]]:
    eligible = {session: value for session, value in rows if day - MAX_AGE <= session <= day}
    return sorted(eligible.items())[-2:]


def close_quote(
    rows: list[tuple[date, Decimal]],
    day: date,
    *,
    instrument: str,
    label: str,
    source: str,
    url: str,
    zone: ZoneInfo,
    display_prefix: str = "",
    session: str = "Official daily close",
) -> list[MarketObservation]:
    recent = latest_two(rows, day)
    if not recent:
        return []
    observed_day, value = recent[-1]
    change = (value / recent[-2][1] - 1) * 100 if len(recent) == 2 and recent[0][1] > 0 else None
    suffix = f" ({change:+.2f}%)" if change is not None else ""
    direction = "up" if change and change > 0 else "down" if change and change < 0 else "flat"
    return [
        MarketObservation(
            instrument=instrument,
            label=label,
            display_value=f"{display_prefix}{value:,.2f}{suffix}",
            observed_at=local_date(observed_day, zone),
            observed_precision="date",
            session=session,
            status="close",
            direction=direction,
            source=source,
            url=url,
        )
    ]


async def cboe_vix(day: date) -> list[MarketObservation]:
    data = (await document(VIX_URL)).decode("utf-8-sig")
    rows = [
        (datetime.strptime(row["DATE"], "%m/%d/%Y").replace(tzinfo=EASTERN).date(), number(row["CLOSE"]))
        for row in csv.DictReader(data.splitlines())
        if row.get("DATE") and row.get("CLOSE")
    ]
    return close_quote(rows, day, instrument="VIX", label="VIX", source="Cboe", url=VIX_SOURCE, zone=EASTERN)


async def twse_taiex(day: date) -> list[MarketObservation]:
    query = urlencode({"date": day.strftime("%Y%m01"), "response": "json"})
    try:
        response = await document(f"https://www.twse.com.tw/exchangeReport/FMTQIK?{query}")
        values = json.loads(response).get("data", [])
    except (OSError, httpx.HTTPError, ValueError):
        values = []
    if not values:
        data = json.loads(await document(TAIEX_URL))
        values = [(row["Date"], "", "", "", row["TAIEX"]) for row in data]
    rows = []
    for local, _, _, _, value, *_ in values:
        digits = local.replace("/", "")
        if len(digits) == 7:
            rows.append((date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:])), number(value)))
    return close_quote(
        rows,
        day,
        instrument="TAIEX",
        label="TAIEX",
        source="Taiwan Stock Exchange",
        url=TAIEX_SOURCE,
        zone=ZoneInfo("Asia/Taipei"),
    )


async def eia_brent(day: date) -> list[MarketObservation]:
    root = html.fromstring(await document(BRENT_URL))
    rows = []
    for row in root.xpath('//tr[td[@class="B6"] and td[@class="B3"]]'):
        label = " ".join(row[0].text_content().split())
        match = re.match(r"^(\d{4}) ([A-Z][a-z]{2})-\s*(\d{1,2}) to ", label)
        if not match:
            continue
        monday = datetime.strptime(" ".join(match.groups()), "%Y %b %d").replace(tzinfo=EASTERN).date()
        if not day - MAX_AGE - timedelta(days=7) <= monday <= day:
            continue
        for offset, cell in enumerate(row.xpath('./td[@class="B3"]')):
            try:
                rows.append((monday + timedelta(days=offset), number(cell.text_content())))
            except InvalidOperation:
                continue
    return close_quote(
        rows,
        day,
        instrument="BRENT",
        label="Brent spot",
        source="US EIA",
        url=BRENT_URL,
        zone=ZoneInfo("Europe/London"),
        display_prefix="$",
        session="Published spot assessment",
    )


async def fred_nikkei(day: date) -> list[MarketObservation]:
    query = urlencode({"id": "NIKKEI225", "cosd": str(day - MAX_AGE), "coed": str(day)})
    data = (await document(f"https://fred.stlouisfed.org/graph/fredgraph.csv?{query}")).decode("utf-8-sig")
    rows = []
    for row in csv.DictReader(data.splitlines()):
        if not row.get("NIKKEI225") or row["NIKKEI225"] == ".":
            continue
        session = row.get("observation_date") or row.get("DATE")
        if session:
            rows.append((date.fromisoformat(session), number(row["NIKKEI225"])))
    return close_quote(
        rows,
        day,
        instrument="NIKKEI",
        label="Nikkei 225",
        source="Nikkei via FRED",
        url=NIKKEI_SOURCE,
        zone=ZoneInfo("Asia/Tokyo"),
    )


async def cbuae_usd(day: date) -> list[MarketObservation]:
    for delta in range(4):
        observed = day - timedelta(days=delta)
        if observed.weekday() >= 5:
            continue
        root = html.fromstring(await document(f"{CBUAE_DATES_URL}?dateTime={observed}"))
        values = root.xpath('//tr[td[normalize-space(.)="US Dollar"]]/td[last()]')
        headers = " ".join(" ".join(root.itertext()).split())
        # Do not attribute a stale server response to the date in our query.
        if not values or not re.search(
            rf"\b0?{observed.day} {calendar.month_name[observed.month]} {observed.year}\b",
            headers,
            re.IGNORECASE,
        ):
            continue
        return [
            MarketObservation(
                instrument="USD_AED",
                label="USD/AED",
                display_value=f"{number(values[0].text_content()):.4f}",
                observed_at=local_date(observed, ZoneInfo("Asia/Dubai")),
                observed_precision="date",
                session="CBUAE reference rate",
                status="indicative",
                source="Central Bank of the UAE",
                url=CBUAE_URL,
            )
        ]
    return []


def fed_radar(data: bytes, month: date, url: str) -> list[RadarEvent]:
    root = html.fromstring(data)
    events = []
    for row in root.xpath(
        '//div[contains(concat(" ",normalize-space(@class)," ")," panel-body ")]/div[@class="row"]'
    ):
        parts = row.xpath("./div")
        if len(parts) != 3:
            continue
        timing, body, date_part = (" ".join(" ".join(part.itertext()).split()) for part in parts)
        descriptions = [" ".join(p.text_content().split()) for p in parts[1].xpath("./p")]
        title = next((p for p in descriptions if p), body)
        if not title or not re.fullmatch(r"\d{1,2}(?:\s*,\s*\d{1,2})*", date_part):
            continue
        if title.startswith(("CP -", "H.15 -")):
            continue
        clock = time.min
        if timing:
            try:
                clock = (
                    datetime.strptime(timing.replace(".", "").upper(), "%I:%M %p")
                    .replace(tzinfo=EASTERN)
                    .time()
                )
            except ValueError:
                continue
        for raw_day in date_part.split(","):
            try:
                scheduled = month.replace(day=int(raw_day.strip()))
            except ValueError:
                continue
            lower = body.lower()
            status = (
                "cancelled"
                if re.search(r"\bcancell?ed\b", lower)
                else "revised"
                if re.search(r"\bpostponed|rescheduled|will be released on\b", lower)
                else "tentative"
                if "approximate" in lower
                else "scheduled"
            )
            events.append(
                RadarEvent(
                    title=title[:160],
                    starts_at=datetime.combine(scheduled, clock, EASTERN),
                    timezone=EASTERN.key,
                    all_day=not timing,
                    status=status,
                    source="Federal Reserve Board",
                    url=url,
                    note=" ".join(descriptions[1:])[:280],
                )
            )
    return events


async def federal_reserve(day: date) -> list[RadarEvent]:
    months = sorted({value.replace(day=1) for value in (day, day + timedelta(days=7))})
    events = []
    for month in months:
        url = f"https://www.federalreserve.gov/newsevents/{month.year}-{calendar.month_name[month.month].lower()}.htm"
        events.extend(fed_radar(await document(url), month, url))
    return events


async def nyse_holidays(day: date) -> list[RadarEvent]:
    root = html.fromstring(await document(NYSE_URL))
    events = []
    for table in root.xpath("//table[.//th[normalize-space(.)='Holiday']]"):
        heading = table.xpath(".//tr[th[normalize-space(.)='Holiday']][1]/th")
        for index, column in enumerate(heading[1:]):
            year_text = column.text_content().strip()
            if not year_text.isdigit():
                continue
            year = int(year_text)
            for row in table.xpath(".//tr[td]"):
                cells = row.xpath("./td")
                titles = row.xpath("./th")
                if not titles or index >= len(cells):
                    continue
                match = re.search(r"([A-Za-z]+ \d{1,2})", cells[index].text_content())
                if not match:
                    continue
                holiday = datetime.strptime(f"{match[1]} {year}", "%B %d %Y").replace(tzinfo=EASTERN).date()
                if not day < holiday <= day + timedelta(days=7):
                    continue
                title = " ".join(titles[0].text_content().split())
                events.append(
                    RadarEvent(
                        title=f"NYSE closed for {title}"[:160],
                        starts_at=local_date(holiday, EASTERN),
                        timezone=EASTERN.key,
                        all_day=True,
                        source="NYSE",
                        url=NYSE_URL,
                    )
                )
                if "***" in cells[index].text_content() and "thanksgiving" in title.lower():
                    early = holiday + timedelta(days=1)
                    events.append(
                        RadarEvent(
                            title="NYSE early close after Thanksgiving",
                            starts_at=datetime.combine(early, time(13), EASTERN),
                            timezone=EASTERN.key,
                            source="NYSE",
                            url=NYSE_URL,
                        )
                    )
    return events


async def collect_public(day: date) -> EditionInputs:
    markets = (cboe_vix, twse_taiex, eia_brent, fred_nikkei, cbuae_usd)
    calendars = (federal_reserve, nyse_holidays)

    async def collect(source: str, request: Awaitable) -> list:
        try:
            return await request
        except (
            KeyError,
            ValueError,
            TypeError,
            InvalidOperation,
            etree.LxmlError,
            OSError,
            httpx.HTTPError,
        ) as exc:
            log.warning("World Brief source %s failed (%s)", source, type(exc).__name__)
            return []

    result = await asyncio.gather(
        *(collect(source.__name__, source(day)) for source in (*markets, *calendars))
    )
    return EditionInputs(
        markets=[value for readings in result[: len(markets)] for value in readings],
        radar=[
            event
            for entries in result[len(markets) :]
            for event in entries
            if day < event.starts_at.date() <= day + timedelta(days=7)
        ][:60],
    )
