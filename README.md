<p align="center">
  <img src="pensieve/static/icon.svg" width="80" height="80" alt="Pensieve icon">
</p>

# Pensieve

[![CI](https://github.com/Team-AER/pensieve/actions/workflows/ci.yml/badge.svg)](https://github.com/Team-AER/pensieve/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-0f766e.svg)](LICENSE)

Pensieve is a self-hosted RSS reader built for people who want Google Reader speed, Reeder-compatible
sync, and optional local AI without sending their reading history to a hosted model provider.

It provides a responsive web and installable PWA interface, Google Reader and Fever-compatible APIs,
OPML import/export, full-text search, reader mode, rules, folders, tags, and household accounts. Connect
an OpenAI-compatible local gateway to add automatic categorization, story clustering, summaries written as
items arrive, reader memory, a Today page (every story of the day in sections, one row per story however
many sources ran it, compiled without a model call) and a daily digest—or disable AI and use Pensieve as
a straightforward feed reader.

## The product experience

The branded sign-in page introduces Pensieve with its own mark, orbital artwork and a split-panel layout.
On a fresh install, it becomes a first-account setup screen. New accounts start at **Settings → Feeds** to
subscribe to a site or import OPML; returning readers open **Today**. The product is an authenticated
reader, with its welcome experience integrated into sign-in and setup.

The [Pensieve landing page](https://aer.app/pensieve/) showcases its daily paper, reader memory,
client sync and save-for-later archive. Its illustrated reader uses sample stories to demonstrate the
three-pane layout; deploy your own instance using the steps below.

Inside the app one sidebar holds **Today**, **Unread**, **Starred**, **Saved**, **Search and ask**, your folders
and **Settings**. Opening a story folds the page into a list beside it. See the [product guide](docs/product-guide.md) for a walkthrough.

## Highlights

- **Today** as the home page: a front page and your sections, with read stories dimmed in place and Undo for
  every mark-read. With AI off, home is **Unread**
- Fast three-pane reader with draggable pane borders, a three-way unread / all / read filter on every view, keyboard shortcuts, mobile navigation, themes, per-account reading settings (text size, font, line height, width, alignment), and offline app shell
- Feed discovery, conditional fetches, reader mode, favicon caching, OPML import/export, and adaptive polling.
  Reader view opens by itself for feeds that carry only a link, while comics, photo and video posts are shown
  as they arrive; a per-subscription **Open with** setting overrides that call either way
- Reeder and NetNewsWire support through Google Reader and Fever-compatible sync APIs
- Per-user folders, tags, rules, saved items, notes, search, and household administration
- Pocket-style **Save link**: save any page from the app, a bookmarklet, the Android share sheet, an iOS
  Shortcut or the browser extension. Pensieve renders it in headless Chromium and keeps the article text
  (searchable, and what the AI reads), a static offline copy with its images, a full-page screenshot and the
  original HTML, in an S3 object store (Garage). Starred feed items are archived the same way. Pocket,
  Instapaper and bookmark exports import in the background
- **Ask about any article**: a chat under the article grounded in its text. When the article
  leaves something out, the model plans a few web searches through the bundled SearXNG, reads the pages it finds
  and answers with numbered sources; follow-ups keep the thread and its sources. Web search is a per-question toggle.
- Optional local-model workflows with configurable models and reasoning effort; summaries retry on their own (a half-hourly sweep re-queues what the eager job missed), and Today learns from "more like this" / "less" and from your notes on a why-it-matters
- PostgreSQL + pgvector storage, Redis/ARQ jobs, Alembic migrations, and Docker Compose deployment
- SSRF protections, CSRF protection, Argon2 password hashing, rate limiting, and secure proxy headers

## Quick start with Docker Compose

Requirements: Docker Engine with Compose v2 and a hostname served over HTTPS by your reverse proxy.

```bash
git clone https://github.com/Team-AER/pensieve.git
cd pensieve
cp .env.example .env
```

Generate the secrets and place them in `.env`:

```bash
openssl rand -hex 32                # PENSIEVE_POSTGRES_PASSWORD
openssl rand -hex 32                # PENSIEVE_SECRET_KEY
openssl rand -hex 32                # PENSIEVE_GARAGE_RPC_SECRET
openssl rand -hex 24                # PENSIEVE_GARAGE_ADMIN_TOKEN
echo "GK$(openssl rand -hex 12)"    # PENSIEVE_S3_ACCESS_KEY (Garage key ids are GK + 24 hex)
openssl rand -hex 32                # PENSIEVE_S3_SECRET_KEY
```

Set `PENSIEVE_BASE_URL` to the public HTTPS URL, then start the stack:

```bash
docker compose up -d --build
docker compose ps
```

Point your reverse proxy at port `8000`, visit the public URL, and create the first administrator at
`/setup`. Pensieve trusts forwarded headers inside the Compose network, so only expose port 8000 to a
trusted network or proxy. PostgreSQL and Redis are internal-only in the production compose file.

To run without an AI gateway, set:

```dotenv
PENSIEVE_AI_ENABLED=false
```

If you intentionally deploy without HTTPS on a private network, also set
`PENSIEVE_SESSION_COOKIE_SECURE=false`. HTTPS is strongly recommended.

## Configuration

All application settings use the `PENSIEVE_` prefix. The most important values are:

| Variable | Purpose |
| --- | --- |
| `PENSIEVE_POSTGRES_PASSWORD` | Password used by the Compose-managed database; use URL-safe random hex |
| `PENSIEVE_SECRET_KEY` | Signs sessions and action tokens; generate a unique random value |
| `PENSIEVE_BASE_URL` | Canonical externally reachable URL |
| `PENSIEVE_SESSION_COOKIE_SECURE` | Secure cookies and HSTS; defaults to `true` in Compose |
| `PENSIEVE_AI_ENABLED` | Enables or disables all model-backed features |
| `PENSIEVE_LLM_BASE_URL` | Base URL for an OpenAI-compatible model gateway |
| `PENSIEVE_LLM_API_KEY` | Gateway API key, if required |
| `PENSIEVE_LLM_CATALOG_URL` | Optional endpoint used to populate model choices |
| `PENSIEVE_TIMEZONE` | IANA timezone for scheduled insights |
| `PENSIEVE_LLM_FAST_CONCURRENCY`, `PENSIEVE_LLM_LONG_CONCURRENCY`, `PENSIEVE_AI_MAX_JOBS` | Requests in flight per model and AI jobs at once (default 2 each); the Gateway card on Settings → AI and memory overrides them live |
| `PENSIEVE_GARAGE_RPC_SECRET`, `PENSIEVE_GARAGE_ADMIN_TOKEN` | Secrets of the bundled Garage object store |
| `PENSIEVE_S3_ACCESS_KEY`, `PENSIEVE_S3_SECRET_KEY` | The archive's bucket credentials; `storage-init` imports them into Garage on every start |
| `PENSIEVE_GARAGE_CAPACITY_GB` | Size the Garage node advertises (default 200) |
| `PENSIEVE_CAPTURE_CONCURRENCY` | Pages captured at once by `worker-capture` (default 2) |
| `PENSIEVE_TIKA_URL` | Optional Apache Tika `/tika` endpoint for PDFs whose local text extraction is empty |
| `PENSIEVE_SEARCH_URL` | SearXNG (JSON API) that article chat searches; Compose points it at the bundled `search` service, empty turns web search off |
| `PENSIEVE_SEARXNG_SECRET` | Secret of the bundled SearXNG |

See [.env.example](.env.example) and [`pensieve/config.py`](pensieve/config.py) for the full set of defaults.
Keep `.env` private; it is excluded from Git and the Docker build context.

### Saved links and the page archive

`docker compose up` also starts **garage** (S3 API, internal only), a one-shot **storage-init** that
bootstraps it (layout, key, bucket; idempotent), **worker-capture**, and **browser**: headless Chromium on its
own network with no route to the database, Redis or Garage. Every request the browser makes passes the same
SSRF check as feed fetches. Archived pages are served back with a CSP that runs no script and loads nothing
but Pensieve's own archive assets.

Save from anywhere: the **Save** button (or `b`), the bookmarklet and phone setup under **Manage > Saving and
archive**, `POST /api/v1/save` with `Authorization: Bearer <token>`, or the extension in [`extension/`](extension).
Without S3 credentials (for example when running outside Compose) saving still works but keeps only the text.

Use one archive maintenance command at a time (replace the example email):

```bash
docker compose exec worker-capture python -m pensieve.archive check
docker compose exec worker-capture python -m pensieve.archive recapture reader@example.com
docker compose exec worker-capture python -m pensieve.archive archive-starred reader@example.com
```

The `gc` subcommand deletes objects that no snapshot references. Back up the `garage-meta` and
`garage-data` volumes along with PostgreSQL before maintenance.

### Updating

Back up the PostgreSQL and Garage volumes before an upgrade, then pull and recreate the services. The web container
runs pending Alembic migrations before it accepts traffic.

```bash
git pull --ff-only
docker compose up -d --build
```

## Local development

Pensieve requires Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker, and Docker Compose.

```bash
cp .env.example .env
# For local-only development, set PENSIEVE_POSTGRES_PASSWORD=pensieve,
# PENSIEVE_BASE_URL=http://localhost:8000, and PENSIEVE_SESSION_COOKIE_SECURE=false.
# Replace the secret and Garage/S3 placeholders using the generators above.
# Leave PENSIEVE_DATABASE_URL at its example localhost value for this workflow.
# Set PENSIEVE_AI_ENABLED=false unless a model gateway is configured.
uv sync --all-extras
make dev-db
make migrate
make dev
```

Run the fetch, AI and capture workers in separate terminals with `make worker`, `make worker-ai` and
`make worker-capture`. `make dev-db` also starts Garage and the browser on loopback. Quality checks:

```bash
make lint
make test
docker compose build
```

The test suite expects the development PostgreSQL service on `127.0.0.1:5432`; `make dev-db` publishes
database and Redis ports only on loopback through `docker-compose.dev.yaml`.

## Daily World Brief

Open the briefings menu (the clock) on **Today**, then **World Brief**, to browse dated editions, listen to a chapter,
or generate today's edition. Readers can opt in to daily generation at their digest time.
The worker uses the configured long model and the reader's subscribed items. Today
and the daily digest have their own controls and history.

Household admins can assign the **Daily World Brief** source bundle on invitation or add it
to an existing user. Already subscribed URLs are skipped. The source list is previewable
before invitation. After polling, the World Brief's **Source health** shows the latest
article, last successful poll and any fetch errors. Recipients set their own passwords
with a one-use activation link that expires in 48 hours.

The market ticker uses Cboe, Taiwan Stock Exchange, FRED, NSE India, Invesco,
State Street and CBUAE. The three US equity proxies show the ETFs' closing NAVs.
The radar reads the Federal Reserve and NYSE schedules. The ticker shows each
quote's observation date and source. The unavailable-quotes disclosure lists the
remaining instruments. An operator can provide KOSPI, Fed decision odds, other
licensed market series, or aviation and company calendars through structured inputs.
A provider can
serve the same format from `PENSIEVE_WORLD_BRIEF_INPUTS_URL`, with optional `{date}`
substitution. To override it, store a dated file for one reader:

```bash
uv run python -m pensieve.ai world-brief reader@example.com --day 2026-11-20 --inputs inputs.json --inputs-only
```

Remove `--inputs-only` to generate the edition immediately. The JSON object accepts
`markets`, `radar` and `coverage`. Each quote carries an instrument, value, source,
timestamp, status and market session. Each radar entry carries its source, local time
zone and status. Inspect the input schema with:

```bash
uv run python -c 'import json; from pensieve.ai.world_brief import EditionInputs; print(json.dumps(EditionInputs.model_json_schema(), indent=2))'
```

For server narration, set `PENSIEVE_WORLD_BRIEF_SPEECH_MODEL` to an OpenAI-compatible
speech model served by the same self-hosted `PENSIEVE_LLM_BASE_URL`. Three Kokoro
voices are supported. The authenticated chapter endpoint synthesizes from the edition
and caches the MP3 in the configured archive bucket using its revision and voice.
Installs without a gateway speech alias can use a device-local voice or the transcript.

## Architecture

```mermaid
flowchart LR
    Clients["Web / PWA / sync clients / extension"] --> Web["FastAPI + Jinja + HTMX"]
    Web --> DB["PostgreSQL + pgvector"]
    Web --> Redis["Redis / ARQ queues"]
    Web --> Store["Garage / S3 archive"]
    Redis --> Fetch["Feed worker"]
    Redis --> AI["AI worker"]
    Redis --> Capture["Capture worker"]
    Fetch --> Feeds["RSS / Atom sites"]
    Fetch --> DB
    AI --> Gateway["Optional model gateway"]
    AI --> DB
    Capture --> Browser["Isolated Chromium"]
    Browser --> Sites["Public web pages"]
    Capture --> Store
    Capture --> DB
```

The app is server-rendered and intentionally avoids a Node build pipeline. Static assets, including HTMX,
are vendored so the interface does not depend on a public CDN at runtime. See
[the architecture guide](docs/architecture.md) for service responsibilities and deployment boundaries.

## Security

Please report vulnerabilities privately as described in [SECURITY.md](SECURITY.md). Do not open a public
issue for an undisclosed security problem.

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and review
expectations, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for community standards.

## Project and acknowledgements

Pensieve is maintained by [Team AER](https://github.com/Team-AER). Its reader experience is inspired by
Google Reader and Reeder, and its save-for-later workflow by Pocket. It builds on FastAPI, HTMX,
PostgreSQL/pgvector, Redis/ARQ, Garage and the other open-source dependencies listed in
[pyproject.toml](pyproject.toml). Those projects retain their own licenses and attribution.

## License

Pensieve is available under the [MIT License](LICENSE).
