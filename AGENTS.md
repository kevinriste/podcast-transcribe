# AGENTS.md

This file provides comprehensive guidance for AI agents and assistants working in this repository.

## Public Repository Standard

This repository is public and must stay generic and portable — free of the maintainer's private specifics so anyone can clone and run it. Nothing private lives in tracked files: every private or machine-specific value is supplied by a gitignored file or an environment variable. The following are gitignored, each with a committed `*.example.*` template using generic placeholders:

- **Content-source identities** — specific publications/blogs/newsletters/podcasts/authors, their feed URLs, and source-specific routing/classification. Pipeline code stays source-agnostic and config-driven. Generic *platforms* (Substack, Beehiiv) are fine — detected structurally.
- **Personal feed identity** — feed titles, descriptions, cover art, landing-page copy, and domains for the maintainer's own feeds.
- **Infrastructure & secrets** — real domains/hostnames, tokens/keys, account emails, cloud project IDs, credential filenames, absolute home paths. Scripts use `$HOME`/repo-relative paths and read secrets/locations from `.env`; ports default to `localhost:PORT`.
- **Active config & state** — real `*.yaml`/`*.json` config and runtime state; each has a committed `*.example.*` template.

Machine-specific values live in a gitignored root `.env` (copy from `.env.example`). Personal one-off/scratch scripts are not committed. The server runs `main` directly with these gitignored files — no private branch.

### Branch Conventions
Design/planning docs and specs under `docs/superpowers/` are encouraged on feature branches but **must be deleted before merging to `main`**.

---

## What This Project Does

Converts incoming emails (Substack/Beehiiv newsletters, web links, YouTube videos), RSS feeds, and blog archives into podcast episodes using Google Cloud TTS or Gemini TTS, published via Dropcaster. Runs every 20 minutes via cron (`process-caller.sh` → `process.sh`).

---

## Commands & Development Workflow

There are 7 independent uv-managed Python subprojects: `imap/`, `rss/`, `archive/`, `prepare-text/`, `text-to-speech/`, `shared/`, and `voice-studio/`. Always `cd` into the subproject directory first.

```bash
# Install dependencies for all subprojects
cd imap && uv sync
cd rss && uv sync
cd archive && uv sync
cd prepare-text && uv sync
cd text-to-speech && uv sync
cd shared && uv sync
cd voice-studio && uv sync

# Run pipeline components individually
cd imap && uv run python3 parse_email.py
cd rss && uv run python3 check-rss.py
cd archive && uv run python3 check-archive.py
cd prepare-text && uv run python3 prepare_text.py
cd text-to-speech && uv run python3 text_to_speech.py

# One-off audition: render a text file with a chosen classic or Gemini voice id
# into the feed, annotated (synchronous, not batch)
cd text-to-speech && uv run python3 audition.py "<file.txt>" --voice en-US-Chirp3-HD-Charon --speed 1.1

# Lint and format (run from a subproject; the root pyproject only holds shared tool config)
uv run ruff check .
uv run ruff check --fix .
uv run ruff format .

# Type checking (run from subproject directory)
uv run basedpyright
```

Tests are script-style `test_*.py` files next to the code in each subproject (no pytest dependency, no CI). Run one with `uv run python3 test_x.py` from its subproject directory; a test that fails raises `AssertionError`. Also do manual validation for anything that depends on live services or config.

```bash
# Run every test script in every subproject
for d in imap rss archive prepare-text text-to-speech shared voice-studio; do (cd "$d" && for t in test_*.py; do [ -f "$t" ] || continue; UV_PYTHON=3.12 uv run python3 "$t" >/dev/null || exit 1; done) || exit 1; done
```

---

## Linting & Type Checking Standards

Root `pyproject.toml` defines shared `ruff` and `basedpyright` configs; subproject `pyproject.toml` files extend them.

- **ruff**: ALL rules enabled except CPY (copyright) and specific complexity/style rules (`C901`, `PLR0911-PLR2004`, `LOG015`, `TRY300`, `COM812`, `E501`). Docstring rules (D) enabled with `D213`/`D203` ignored. Preview mode on. Target Python 3.12, line length 120.
- **ruff format**: Enabled, line length 120. `E501` is not linted — the formatter handles wrapping.
- **basedpyright**: `typeCheckingMode = "all"`, Python 3.12.8. Zero errors across all subprojects. Untyped library boundaries must be narrowed with `isinstance()`, `str()`, or `getattr()` — **never use `cast()`**.

---

## Pipeline Architecture & Execution Flow

Orchestrated by `process-caller.sh` (cron wrapper with timestamped logging) → `process.sh`.

```
IMAP (parse_email.py)   ─┐
RSS (check-rss.py)       ├─► prepare-text/text-input-raw/ ─► prepare_text.py ─► text-input-cleaned/
Archive (check-archive) ─┘                                        │
                                                                  ▼
                                                      text_to_speech.py (TTS)
                                                                  │
                                                                  ▼
                                                      dropcaster-docker/audio/ ─► Dropcaster (Docker)
```

### 1. `imap/parse_email.py` (Intake)
Fetches unseen Gmail messages. Three intake modes based on email subject:
- **Default (newsletters)**: Detects platform (Substack, Beehiiv, or a configured custom source) and extracts the canonical source URL.
  - HTML-body sources (Substack, Beehiiv, custom sources with `use_html_body`) write the email's HTML as the raw body with `META_BODY_FORMAT: html`; prepare-text's HTML stage turns it into text (see section 4). An email with no HTML part, or a source without `use_html_body`, writes its plain text instead. Emails are marked seen once written.
  - Publisher-specific link extraction and scraping rules are configured in `imap/sources.yaml` (`sources.example.yaml`).
- **`link`**: Fetches full article via Playwright + trafilatura. URLs matching configured authenticated domains route to the authenticated scraper (`http://localhost:3002/fetch`), others to the general scraper (`http://localhost:3001/fetch`).
- **`youtube`**: Downloads audio directly via `yt-dlp` (`shared/podcast_shared/youtube.py`, also used by the rss `youtube` mode) using non-HLS audio format and Android player client (`bestaudio[protocol!=m3u8][protocol!=m3u8_native]/bestaudio/best`, `{"youtube": {"player_client": ["android"]}}`). Writes ID3 tags directly, bypassing the TTS pipeline.
- Prepends `META_` headers and writes raw text files to `prepare-text/text-input-raw/`.

### 2. `rss/check-rss.py` (Intake)
Polls feeds configured in `rss/feeds.yaml` (`feeds.example.yaml`).
- Modes: `content` (parses `entry.content`), `description` (uses entry summary for podcast-like feeds), `full_scraper` (fetches full article via local authenticated scraper, verified by per-feed check phrases; on failure sends Gotify alert and keeps GUID for retry), or `youtube` (a YouTube playlist/channel feed, `https://www.youtube.com/feeds/videos.xml?playlist_id=…`; each new video's audio goes straight into the topical feed via `podcast_shared.youtube.download_youtube_audio`, the same download as the imap `youtube` intake, dated by the video's publish time; on failure sends Gotify alert and keeps GUID for retry). YouTube feeds list only the latest 15 videos.
- `include_pattern` (optional, any mode; `rss/feed_filter.py`): a case-insensitive regex searched in each entry's title and summary. Non-matching entries are skipped and their GUID recorded as seen.
- Tracks processed GUIDs in `rss/feed-guids/<FeedTitle>.txt`.
- Writes text files with `META_` headers to `prepare-text/text-input-raw/`.

### 3. `archive/check-archive.py` (Intake)
Scheduled intake that walks a blog/archive one post per day from `archive/posts.json` (gitignored), tracking state in `state.json`.
- Source display name is configured in `archive/source.yaml` (`source.example.yaml`).
- With a `content_selector` (CSS selector for the post body element), the page HTML is written as the raw body with `META_BODY_FORMAT: html`, `META_CONTENT_SELECTOR` and a `META_PREFACE` ("Originally published: <date>"), and goes through prepare-text's HTML stage like a newsletter email. A selector that matches nothing (or an empty article) raises at intake (Gotify alert) instead of publishing junk.
- Without a selector, the article text is pulled out at intake with trafilatura (`archive/article_extract.py`) and goes down the plain-text path, headed by the title and publish date.
- When a post has sufficient comments, generates a multi-voice "Highlights From The Comments" companion episode (`archive/comment_briefing.py` using OpenAI Responses API model specified in `COMMENT_BRIEFING_MODEL`, default `gpt-5-mini`).
- Writes to `prepare-text/text-input-raw/`.

### 4. `prepare-text/prepare_text.py` (Filtering & Cleaning)
Processes raw files from `prepare-text/text-input-raw/` according to rules in `prepare-text/filters.yaml` (`filters.example.yaml`):
- **HTML stage** (`prepare-text/html_stage.py`, `shared/podcast_shared/html_body.py`): a raw file with `META_BODY_FORMAT: html` is converted to text before filters and cleaning see it. Plain-text raw files skip it.
  - The article region is the element matching `META_CONTENT_SELECTOR`, else the detected Substack/Beehiiv/`<article>` container, else the whole document. Only a matched region sets `META_EXTRACTION: structured`; the whole-document fallback stays `plaintext` and keeps the plain-text cleaning.
  - The structural extractor (`shared/podcast_shared/structural_extract.py`) walks the region into an ordered `Block` tree. Quotes are marked with `BLOCKQUOTE_MARKER`; embedded content (tweets, images, videos, link cards, footnotes, data tables read row by row) becomes `ASIDE_MARKER` asides. Lines broken only by `<br>` stay separate lines. Relative image URLs resolve against `META_SOURCE_URL`. `META_PREFACE`, if set, opens the body.
  - Content images and tweet media are described via OpenAI Responses API vision (`shared/podcast_shared/describe.py`), gated by `EMBED_VISION` (`1`=enabled, `0`=disabled) and `EMBED_DROP_TYPES`. Vision replies `DECORATIVE` for page chrome (logos, icons, dividers, banners), and those images are dropped.
  - Vision failures are classified. An image the API refuses (a 400/422 whose code or param names the image) falls back to caption/alt text at once and is reported in a Gotify alert. A URL the API can't download is retried 3 times (5 s and 20 s waits) and then defers only that file. Everything else counts as an outage: bad key or model (401/403/404), any other invalid-request 400, or connection/5xx errors after 3 attempts. An outage defers the file and trips a per-run circuit. Once the circuit trips, or 5 minutes of vision time have been spent in the run, later HTML files are skipped until the next run: they stay in `text-input-raw/`, no attempt is counted and no alert is sent, but their 24-hour clock starts. So an outage alerts once per file only when that file is actually tried, and a long outage can't hold back episodes indefinitely.
  - Deferred files stay in `text-input-raw/` and are tracked in `prepare-text/vision-deferrals.json` (atomic writes, `shared/podcast_shared/vision_deferral.py`), keyed by file name. Descriptions already obtained are cached, including those from a skipped run, so a retry only asks for the missing ones. A deferred file is retried at most hourly. Gotify alerts once when a file is first deferred. After 24 hours it publishes, with caption/alt text for any image that still fails, plus a second alert. Entries for files no longer in `text-input-raw/` are pruned.
- **Filtering Actions**:
  - `skip`: Skips text synthesis entirely.
  - `notify`: Dispatches a Gotify push alert (can be gated by Gemini via `llm_check`).
  - `podly_process`: Whitelists the episode in Podly and skips local TTS. The episode is matched by GUID, then download URL, then exact title within the feed whose name matches `from`. Connection settings come only from `PODLY_URL`/`PODLY_USERNAME`/`PODLY_PASSWORD`. If the enable fails, the file is still filtered, the recorded reason says it failed, and a Gotify alert asks you to enable it manually.
  - Match fields: `from`, `title`, `source_url`, `source_kind`, `source_name`, `intake_type`, `guid`. Unknown filter keys are rejected at load time.
- **Cleaning**:
  - Applies general cleaning steps (URL stripping, bracket removal, whitespace collapse, Beehiiv footer/anchor cleanup).
  - Executes regex text removals (`text_removals`) and substitutions (`text_replacements`).
  - `archive-comments` episodes bypass content-mutating cleaning steps to preserve load-bearing speaker tags.
- Prepends an author/title header unless the body already leads with its byline (a body that leads with the bare title gets just the author line), and writes a `LISTENING_TIME_MARKER` line where that intro ends (`shared/podcast_shared/listening_time.py`).
- Archives raw and cleaned files under `prepare-text/text-input-archive/`. Writes output to `prepare-text/text-input-cleaned/`.

### 5. `text-to-speech/text_to_speech.py` (Synthesis & ID3 Tagging)
Reads `prepare-text/text-input-cleaned/*.txt`, parses `META_` headers, and routes synthesis according to `text-to-speech/narrators.yaml` (`narrators.example.yaml`):
- **Narrator rules**: A new rule can specify a classic Cloud TTS voice id (`voice: en-US-Chirp3-HD-Charon`, optional `speed: 1.1`) or a Gemini model and speaker (`voice: gemini-3.1-flash-tts-preview:Callirrhoe`, optional `style_prompt: calm, warm and unhurried`) without an `engine`. An optional `default:` block sets the voice for unmatched sources. Existing `engine:` rules and `default_voice:` still load. The first case-insensitive `match_from` substring wins. Classic speed is 0.25–4.0; Gemini style is at most 200 characters. An optional `cast: {asides, quotes}` sets who reads embed asides (footnotes, tweets, images) and quoted passages. Cast voices must use the narrator's engine, and a Gemini cast must use the narrator's model; there can be up to 6 quote voices. Without a cast, behavior is unchanged.
- **Engines**:
  - `wavenet` (default): Chunks into 3–5 kB segments and calls Google Cloud TTS (`en-US-Wavenet-F`) synchronously. If the article contains at least one `BLOCKQUOTE_MARKER`, it is rendered multi-voice (narrator + deterministically assigned quote voices from `multivoice.py`). If quote-free, markers are stripped for single-voice reading.
  - `gemini-flash` (`gemini-2.5-flash-preview-tts`), `gemini-pro` (`gemini-2.5-pro-preview-tts`), `gemini-3.1-flash` (`gemini-3.1-flash-tts-preview`): Chunks into 8–12 kB segments and submits as a Gemini Batch API job (~50% audio token discount). Parked in `text-to-speech/batch-pending/` with a state JSON. Finished batch jobs are collected on subsequent runs; failed batch jobs send a Gotify alert and fall back to WaveNet. When the rule has a cast and the body has quotes or asides, the batch carries one request per chunk of each run in that run's speaker. The style prompt applies to narrator chunks only, the state's `chunk_voices` records the speakers, and collection adds `PAUSE_MS` silence wherever the speaker changes.
  - Comment episodes: Rendered multi-voice via Google Cloud TTS using `comment_voices` from `narrators.yaml` (narrator voice, quote voice pool, aside voice).
  - General classic rules render synchronously through `shared/podcast_shared/voices.py`, including the selected rate and same-tier quote voices. Gemini voice ids keep the batch path.
- **Listening time**: Every TTS episode (not YouTube) announces "Listening time: 2 minutes, 30 seconds." right after its author/title intro. The intro and body are synthesized separately (split at `LISTENING_TIME_MARKER`; no marker means the announcement goes first), and the quoted time is the whole episode's length, the announcement included, divided by `LISTENING_SPEED`. Comment and multi-voice episodes announce in the narrator voice. Gemini batch episodes record their intro chunk count in the batch state and announce with one synchronous Gemini call in the same voice when collected, falling back to WaveNet if that call fails.
- **Summaries**:
  - Generated via Gemini `gemini-3.1-flash-lite` (`SUMMARY_MODEL`) in 2–3 concise sentences.
- **ID3 Tags & Descriptions**:
  - Title format: `<from>- <base36_timestamp>- <title>` (or `<title>` if from is missing).
  - HTML description format:
    ```html
    <summary>
    <br/><br/>
    Title: <title>
    <br/><br/>
    Via: <IntakeType>
    <br/><br/>
    Source: <a href="<source_url>"><display_text></a>
    ```
    (For Beehiiv sources, `display_text` uses `META_SOURCE_NAME` with URL in `href`).
  - Sets file modification time (`mtime`) explicitly from `META_PUB_DATE` or filename `YYYYMMDD-HHMMSS` prefix to ensure deterministic publication dates in Dropcaster.
- **Feed Routing**:
  - Default: Topical feed (`dropcaster-docker/audio/`).
  - Evergreen: Long-form / backlog episodes routed to `dropcaster-docker/audio/<evergreen_dir>/` based on `evergreen_feed` rules in `narrators.yaml` (by whole source or word count threshold).

- **Failures**: Google TTS calls retry transient errors (503/500/429/timeouts) with backoff, under a 5-minute total deadline per request, so a hung call can't hold the run lock. A file that still fails stays in `text-input-cleaned/` for the next run. The other files are still processed, each Gemini batch job is collected on its own, and the feeds still regenerate; the run then exits nonzero so `process-caller.sh` sends a Gotify alert. If the failure is a service outage (Google Cloud TTS or Gemini: 5xx, 429, connection errors), the remaining files or batch jobs are left for the next run instead of each waiting out its own retries, and outages never count toward the limit below. A file or batch job that fails 3 runs in a row for any other reason (counted in `text-to-speech/tts-strikes.json`) is moved to `text-to-speech/tts-failed/`, with one alert. Episodes are exported to `<name>.mp3.partial`, tagged and dated, then renamed into place, so Dropcaster never publishes a half-written or untagged file; a `.partial` left by a killed run is deleted at the start of the next.

### 6. Dropcaster & Retention
- **Dropcaster (Docker)**: Runs `dropcaster` to regenerate `audio/index.rss` and `audio/evergreen/index.rss` whenever audio files change.
  - Template: `dropcaster-docker/dropcaster/templates/channel.rss.erb`.
  - RSS titles derive from ID3 title tags if present, otherwise filename.
- **Retention**:
  - Prior to Dropcaster execution, topical audio files older than `PODCAST_RETENTION_WEEKS` (default 8) are moved to `dropcaster-docker/audio-archive/` (moved, never deleted).
  - The evergreen feed directory (`audio/evergreen/`) is excluded from retention cuts and accumulates continuously.

### 7. `voice-studio/` (Private narrator editor)
FastAPI serves a single HTML page to compare narrator voices on cleaned archived posts. It reads `META_FROM` sources from `prepare-text/text-input-cleaned-archive/`, projects 30- and 90-day list cost, and serves cached short previews beside the published MP3. One full audition can run at a time in the background. Each setting can carry a cast (a footnotes/embeds voice and up to 6 quote voices). Its previews start near the post's first quote or footnote, and `/api/cast-sample` plays one cast voice. Saving edits only `default` and `narrators` in a comment-preserving YAML round trip, validates with the pipeline's strict loader, backs up the original, and atomically replaces it. Cache and backups live in gitignored `voice-studio/cache/` and `voice-studio/backups/` (override with `VOICE_STUDIO_CACHE` and `VOICE_STUDIO_BACKUPS`).

For deployment, set `VOICE_STUDIO_HOST`, `VOICE_STUDIO_UID`, and `VOICE_STUDIO_GID` in root `.env`, create the cache/backups directories owned by that uid/gid, and from the repository root run `set -a; . ./.env; set +a; docker compose -f voice-studio/docker-compose.yml up -d --build`. The root `.env` has a shell include, so Compose cannot parse it with `--env-file`; sourcing it exports values without writing a second secrets file. Copy `nginx-proxy-certbot-docker/vhost.example/voice-studio` to the gitignored `vhost/<VOICE_STUDIO_HOST>` and set the actual LAN range there. The container joins `nginx-proxy-certbot-docker_default`; the proxy handles the certificate. Compose uses the repository-root `$PWD` for bind mount destinations, so run it from that root. This page has no application login; restrict access at the proxy. For monthly voice and parameter discovery, see `voice-studio/DISCOVERING-VOICES.md`.

---

## Shared Module (`shared/podcast_shared`)

Configured as an editable path dependency (`{ path = "../shared", editable = true }`) across all subprojects. Edits in `shared/` are immediately active.

Key exports:
- `get_gemini_client`: Singleton Gemini client initialized from `GEMINI_API_KEY`.
- `generate_summary`: Generates 2–3 sentence summary using `gemini-3.1-flash-lite`.
- `send_gotify_notification`: Push alerts via Gotify (intentionally fails open without swallowing errors).
- `split_metadata`: Parses `META_` header key-value lines from raw text.
- `apply_id3_tags`: Writes ID3 tags (TIT2, TT3 description, WXXX source URL) via Mutagen.
- `set_file_pub_date`, `pub_date_from_filename`: File `mtime` management for Dropcaster sorting.
- `BLOCKQUOTE_MARKER`, `ASIDE_MARKER`: Canonical marker prefixes for quotes and embed asides.
- `structural_extract.py`: Offline parser turning HTML into structured `Block` trees.
- `aside_render.py`: Renders embedded blocks into meta-narrator spoken asides.
- `describe.py`: OpenAI vision descriptions for images and tweets.
- `html_body.py`: The HTML stage's extraction: article region, blocks, image descriptions, serialization.
- `vision_deferral.py`: Deferral state, per-run circuit and describer wrapper for failed image descriptions.
- `openai_routing.py`: Picks the OpenAI key per model (share vs noshare project) and sends billed noshare calls at the Flex tier with a standard-tier fallback.
- `podly.py`: Podly API client for remote post whitelisting and processing.

---

## Environment Variables

Configured in gitignored root `.env` (template in `.env.example`):

| Variable | Description |
| :--- | :--- |
| `GMAIL_PODCAST_ACCOUNT` | Gmail address polled for incoming podcast emails. |
| `GMAIL_PODCAST_ACCOUNT_APP_PASSWORD` | App-specific password for Gmail IMAP access. |
| `GEMINI_API_KEY` | Gemini API key for summaries, LLM filter checks, and Gemini TTS. |
| `GOOGLE_APPLICATION_CREDENTIALS` | Absolute path to Google Cloud service account JSON for WaveNet TTS. |
| `OPENAI_API_KEY` | OpenAI API key for comment briefings and embed image vision descriptions. |
| `OPENAI_API_KEY_NOSHARE` | (Optional) Key for a separate OpenAI project with data sharing off; `NOSHARE_MODELS` use it and are billed. |
| `NOSHARE_MODELS` | (Optional) Comma-separated models routed to `OPENAI_API_KEY_NOSHARE` (default `gpt-6-luna`). |
| `OPENAI_FLEX` | Set `0` to stop sending billed noshare calls at the Flex tier (default on; a Flex 429 or timeout falls back to the standard tier). |
| `OPENAI_FLEX_TIMEOUT` | (Optional) Seconds a Flex request may take before the standard-tier fallback (default `900`; vision uses 60 to stay inside its per-run time budget). |
| `COMMENT_BRIEFING_MODEL` | (Optional) Model for comment briefing summaries (default `gpt-5-mini`). |
| `EMBED_VISION` | Set `0` to disable OpenAI vision descriptions of embed images (default enabled). |
| `EMBED_VISION_MODEL` | (Optional) Model for vision descriptions (default `gpt-6-luna`). |
| `EMBED_DROP_TYPES` | (Optional) Comma-separated embed types to drop (e.g. `video,card`). |
| `GOTIFY_SERVER` | Base URL of Gotify push server (`https://gotify.example.com`). |
| `GOTIFY_TOKEN` | Application token for Gotify notifications. |
| `PODLY_URL` | Base URL for Podly server (`http://localhost:5001`). |
| `PODLY_USERNAME` | Username for Podly authentication. |
| `PODLY_PASSWORD` | Password for Podly authentication. |
| `PODCAST_DOMAIN_PRIMARY` | Primary domain for Dropcaster RSS feed URLs. Required: `process.sh` fails before regenerating feeds if it is empty. |
| `PODCAST_DOMAIN_SECONDARY` | Secondary domain for feed mirrors. |
| `PODCAST_RETENTION_WEEKS` | Weeks of audio to keep in topical feed before archiving (default `8`). |
| `LISTENING_SPEED` | Playback speed the spoken listening time is quoted at (default `1.0`). |
| `TZ` | Timezone for log timestamps (default `UTC`). |
| `LOG_DIR` | Per-run execution log directory for `process-caller.sh`. |
| `VOICE_STUDIO_HOST`, `VOICE_STUDIO_UID`, `VOICE_STUDIO_GID` | Private Voice Studio hostname and host uid/gid for Docker writes. |
| `PIPELINE_ROOT`, `VOICE_STUDIO_CACHE`, `VOICE_STUDIO_BACKUPS` | Optional direct-run path overrides for Voice Studio. |
| `GMAIL_PRIMARY_ACCOUNT`, `CF_TOKEN`, `CF_ACCOUNT_ID` | Cloudflare DNS and email for ACME certificate renewal. |

---

## Key Paths & State Directories

- **Intake raw inputs**: `prepare-text/text-input-raw/`
- **Cleaned text inputs**: `prepare-text/text-input-cleaned/`
- **Input text archive**: `prepare-text/text-input-archive/`
- **RSS GUID history**: `rss/feed-guids/<FeedTitle>.txt`
- **Gemini batch jobs in-flight**: `text-to-speech/batch-pending/`
- **TTS token usage stats**: `text-to-speech/stats/YYYY-MM-DD.json`
- **Published audio**: `dropcaster-docker/audio/`
- **Evergreen feed audio**: `dropcaster-docker/audio/evergreen/`
- **Archived audio**: `dropcaster-docker/audio-archive/`
- **Vision deferrals** (HTML raw files awaiting image descriptions): `prepare-text/vision-deferrals.json`
- **Voice Studio preview cache and config backups**: `voice-studio/cache/`, `voice-studio/backups/`

---

## Common Administrative Tasks

- **Reprocess an RSS item**: Edit `rss/feed-guids/<FeedTitle>.txt` and revert/delete the latest GUID.
- **Audition a voice**:
  ```bash
  cd text-to-speech && uv run python3 audition.py "<file.txt>" --voice gemini-3.1-flash-tts-preview:Callirrhoe --style-prompt "calm, warm and unhurried"
  ```
- **Force reinstating editable shared module**:
  ```bash
  uv sync --reinstall-package podcast-shared
  ```
- **Deploying a new instance**:
  1. `cp .env.example .env` and populate secrets.
  2. Copy each `*.example.*` file to its corresponding active file:
     - `rss/feeds.example.yaml` → `rss/feeds.yaml`
     - `imap/sources.example.yaml` → `imap/sources.yaml`
     - `archive/source.example.yaml` → `archive/source.yaml`
     - `prepare-text/filters.example.yaml` → `prepare-text/filters.yaml`
     - `text-to-speech/narrators.example.yaml` → `text-to-speech/narrators.yaml`
     - `dropcaster-docker/audio/channel.example.yml` → `dropcaster-docker/audio/channel.yml`
  3. Place `posts.json` in `archive/` if running archive intake.
  4. For the TLS reverse proxy, copy `nginx-proxy-certbot-docker/.env.example` to `nginx-proxy-certbot-docker/.env`. Compose fills `${PODCAST_DOMAIN_PRIMARY}`, `${GMAIL_PRIMARY_ACCOUNT}`, `${CF_TOKEN}` and `${CF_ACCOUNT_ID}` from that file, not from the root `.env` (which Compose can't parse). Without it, a recreated container gets empty values.
