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
from io import BytesIO
from itertools import pairwise
from urllib.parse import urlencode
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

import httpx
from lxml import etree, html

from pensieve.ai.world_brief import MARKETS, EditionInputs, MarketObservation, RadarEvent
from pensieve.fetch.http import get

log = logging.getLogger(__name__)
EASTERN = ZoneInfo("America/New_York")
VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
VIX_SOURCE = "https://www.cboe.com/tradable_products/vix/vix_historical_data"
TAIEX_URL = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
TAIEX_SOURCE = "https://www.twse.com.tw/en/trading/historical/fmtqik.html"
CBUAE_URL = "https://centralbank.ae/en/forex-eibor/exchange-rates/"
CBUAE_DATES_URL = "https://centralbank.ae/umbraco/Surface/Exchange/GetExchangeRateAllCurrencyDate"
NYSE_URL = "https://www.nyse.com/markets/hours-calendars"
FRED_URL = "https://fred.stlouisfed.org"
NIFTY_ARCHIVE = "https://archives.nseindia.com/content/indices"
SSGA_ARCHIVE = "https://www.ssga.com/library-content/products/fund-data/etfs/us"
SPREADSHEET_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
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
    reported_change: Decimal | None = None,
) -> list[MarketObservation]:
    recent = latest_two(rows, day)
    if not recent:
        return []
    observed_day, value = recent[-1]
    change = reported_change
    if change is None and len(recent) == 2 and recent[0][1] > 0:
        change = (value / recent[-2][1] - 1) * 100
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


async def fred_rows(series: str, day: date) -> list[tuple[date, Decimal]]:
    query = urlencode({"id": series, "cosd": str(day - MAX_AGE), "coed": str(day)})
    data = (await document(f"{FRED_URL}/graph/fredgraph.csv?{query}")).decode("utf-8-sig")
    rows = []
    for row in csv.DictReader(data.splitlines()):
        value = row.get(series)
        session = row.get("observation_date") or row.get("DATE")
        if session and value and value != ".":
            rows.append((date.fromisoformat(session), number(value)))
    return rows


async def eia_brent(day: date) -> list[MarketObservation]:
    series = "DCOILBRENTEU"
    return close_quote(
        await fred_rows(series, day),
        day,
        instrument="BRENT",
        label="Brent spot",
        source="US EIA via FRED",
        url=f"{FRED_URL}/series/{series}",
        zone=ZoneInfo("Europe/London"),
        display_prefix="$",
        session="USD per barrel · Spot assessment",
    )


async def fred_nikkei(day: date) -> list[MarketObservation]:
    series = "NIKKEI225"
    return close_quote(
        await fred_rows(series, day),
        day,
        instrument="NIKKEI",
        label=MARKETS["NIKKEI"],
        source="Nikkei via FRED",
        url=f"{FRED_URL}/series/{series}",
        zone=ZoneInfo("Asia/Tokyo"),
    )


async def nse_nifty(day: date) -> list[MarketObservation]:
    for offset in range(MAX_AGE.days + 1):
        observed = day - timedelta(days=offset)
        url = f"{NIFTY_ARCHIVE}/ind_close_all_{observed:%d%m%Y}.csv"
        try:
            data = (await document(url)).decode("utf-8-sig")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            continue
        for row in csv.DictReader(data.splitlines()):
            if row.get("Index Name") != "Nifty 50" or row.get("Index Date") != f"{observed:%d-%m-%Y}":
                continue
            return close_quote(
                [(observed, number(row["Closing Index Value"]))],
                day,
                instrument="NIFTY",
                label=MARKETS["NIFTY"],
                source="NSE India",
                url=url,
                zone=ZoneInfo("Asia/Kolkata"),
                reported_change=number(row["Change(%)"]),
            )
    return []


def nav_rows(workbook: bytes, symbol: str) -> list[tuple[date, Decimal]]:
    # Read only the two expected parts, with a limit independent of the compressed download size.
    with ZipFile(BytesIO(workbook)) as archive:
        names = ("xl/sharedStrings.xml", "xl/worksheets/sheet1.xml")
        if any(archive.getinfo(name).file_size > 3_000_000 for name in names):
            raise ValueError("Oversized NAV workbook")
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        strings, sheet = (etree.fromstring(archive.read(name), parser) for name in names)

    shared = ["".join(item.itertext()) for item in strings]
    rows = []
    header_seen = False
    for row in sheet.xpath("x:sheetData/x:row", namespaces=SPREADSHEET_NS):
        cells = row.xpath("x:c[position() <= 2]/x:v/text()", namespaces=SPREADSHEET_NS)
        if len(cells) != 2:
            continue
        if row.get("r") == "2" and shared[int(cells[1])] != symbol:
            raise ValueError("Unexpected NAV workbook ticker")
        if not header_seen:
            header_seen = all(cell.isdigit() for cell in cells) and [shared[int(cell)] for cell in cells] == [
                "Date",
                "NAV",
            ]
            continue
        try:
            observed = datetime.strptime(shared[int(cells[0])], "%d-%b-%Y").replace(tzinfo=EASTERN).date()
            rows.append((observed, number(cells[1])))
        except (IndexError, ValueError, InvalidOperation):
            continue
    return rows


async def state_street_nav(day: date, symbol: str) -> list[MarketObservation]:
    url = f"{SSGA_ARCHIVE}/navhist-us-en-{symbol.lower()}.xlsx"
    return close_quote(
        nav_rows(await document(url), symbol),
        day,
        instrument=symbol,
        label=MARKETS[symbol],
        source="State Street",
        url=url,
        zone=EASTERN,
        display_prefix="$",
        session="ETF NAV at close",
    )


async def invesco_qqq(day: date) -> list[MarketObservation]:
    url = "https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/46090E103"
    query = urlencode({"idType": "cusip", "productType": "ETF"})
    data = json.loads(await document(f"{url}/prices?{query}&variationType=priceListing"), parse_float=Decimal)
    if data.get("cusip") != "46090E103" or data.get("currency") != "USD":
        return []
    effective = date.fromisoformat(data["effectiveDate"])
    rows = [(effective, number(str(data["nav"])))]
    if effective > day:
        history = json.loads(await document(f"{url}/navs?{query}"), parse_float=Decimal)
        if history.get("cusip") != "46090E103" or history.get("currency") != "USD":
            return []
        navs = next((series["data"] for series in history["lineChartData"] if series["type"] == "NAV"), [])
        # The chart carries the last NAV forward across non-trading days.
        dated = sorted(
            (
                datetime.strptime(entry["date"], "%m/%d/%Y").replace(tzinfo=EASTERN).date(),
                number(str(entry["value"])),
            )
            for entry in navs
        )
        rows = [current for previous, current in pairwise(dated) if previous[1] != current[1]]
    return close_quote(
        rows,
        day,
        instrument="QQQ",
        label=MARKETS["QQQ"],
        source="Invesco",
        url="https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html",
        zone=EASTERN,
        display_prefix="$",
        session="ETF NAV at close",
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
    markets = (
        ("cboe_vix", cboe_vix(day)),
        ("twse_taiex", twse_taiex(day)),
        ("eia_brent", eia_brent(day)),
        ("fred_nikkei", fred_nikkei(day)),
        ("cbuae_usd", cbuae_usd(day)),
        ("nse_nifty", nse_nifty(day)),
        ("invesco_qqq", invesco_qqq(day)),
        ("state_street_spy", state_street_nav(day, "SPY")),
        ("state_street_dia", state_street_nav(day, "DIA")),
    )
    calendars = (("federal_reserve", federal_reserve(day)), ("nyse_holidays", nyse_holidays(day)))

    async def collect(source: str, request: Awaitable) -> list:
        try:
            return await request
        except (
            KeyError,
            IndexError,
            BadZipFile,
            ValueError,
            TypeError,
            InvalidOperation,
            etree.LxmlError,
            OSError,
            httpx.HTTPError,
        ) as exc:
            log.warning("World Brief source %s failed (%s)", source, type(exc).__name__)
            return []

    result = await asyncio.gather(*(collect(source, request) for source, request in (*markets, *calendars)))
    return EditionInputs(
        markets=[value for readings in result[: len(markets)] for value in readings],
        radar=[
            event
            for entries in result[len(markets) :]
            for event in entries
            if day < event.starts_at.date() <= day + timedelta(days=7)
        ][:60],
    )
