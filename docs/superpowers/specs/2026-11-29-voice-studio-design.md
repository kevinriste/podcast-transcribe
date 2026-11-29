# Voice studio: per-source narrator voices with previews on past posts

## Intent

The maintainer wants one private web page that lists every podcast source and lets them pick the narrator voice
for each, with the same range of options as their Calliope chat app (every Google voice tier, Gemini speakers,
style, speed). Before committing a choice they want to hear it on that source's real past posts, next to the episode
that was actually published, and see what it would cost. Today the only way to do this is hand-editing
`text-to-speech/narrators.yaml` and running `audition.py`, and the pipeline only knows WaveNet and three Gemini models.

## Goals

- Pipeline: narrate with any Google Cloud TTS voice (Standard, WaveNet, Neural2, Studio, Chirp-HD, Chirp3-HD) with a
  speaking rate, or any Gemini TTS model/speaker the pipeline's AI Studio key serves, with a style prompt.
- Page: one row per source with its current setting; change engine, voice, style, speed; save to `narrators.yaml`.
  The default (unmatched sources) is editable the same way.
- Preview ("back test"): for a source and a candidate setting, render about the first two minutes of a few archived
  posts (latest 3 by default, or chosen), play each beside the published episode, and show what the setting would
  have cost over that source's last 30 and 90 days of posts.
- A "render this full episode into the feed" button for one archived post, with its estimated cost shown first.

## Non-goals

- Re-rendering a source's back catalogue in bulk, or replacing published episodes.
- Talking to Calliope or its shim. Options are copied from Calliope's catalog; calls use this pipeline's own
  credentials (one key per program).
- Vertex / Gemini Enterprise API (Gemini 3.8 Enterprise-only models). Stay on AI Studio; offer a Gemini model only if
  AI Studio serves it.
- Auth, multi-user, editing other config (filters, feeds, evergreen routing).

## Anti-goals

- A save that breaks the next cron run: written config must load in `text_to_speech.py`, so the page validates with
  the pipeline's own loader before writing, writes atomically, and keeps a timestamped backup.
- Losing the hand-written comments in `narrators.yaml` (round-trip with comments preserved).
- Previews that silently spend: every render shows its character count and estimated cost; previews are cached so
  replaying is free.
- Anything private in tracked files (public repo): the hostname, LAN ranges and paths live in gitignored files / `.env`.

## Constraints

- Public, generic repo (see AGENTS.md "Public Repository Standard"). New subproject follows the uv / ruff ALL /
  basedpyright "all" / script-style `test_*.py` conventions; `@dataclass(slots=True)`, no `cast()`.
- Cron runs the live checkout on main; the container reads and writes the live checkout's `narrators.yaml`, archive
  and audio. Development happens on the `feat/voice-studio` worktree; this spec is deleted before merge.
- Hosting: a Docker container on the external `nginx-proxy-certbot-docker_default` network with `VIRTUAL_HOST` and
  `LETSENCRYPT_HOST` from `.env` (cert via the existing DNS-01 acme companion). A gitignored vhost file in
  `nginx-proxy-certbot-docker/vhost/` restricts it to the LAN like the other private hosts (`allow …; deny all;`).
  The maintainer handles DNS.

## Approaches

1. **Preview on past posts (picked).** Short renders from the archive, side by side with the published episode, plus
   cost projection; one optional full render. Cheap, fast, answers "what would this source sound like".
2. Full re-run of past episodes, optionally replacing the published ones. Rejected: expensive on long posts and
   needs a publish/replace workflow nobody asked for.
3. Hand-edited YAML plus CLI audition. That is today's state.

## Design (as decided)

### Voice catalog and engines (`shared/podcast_shared/voices.py`)

- Voice ids follow Calliope's shapes: classic `en-US-Chirp3-HD-Charon` (tier read from the name), Gemini
  `<model>:<Speaker>`. A pure catalog lists the tiers, Gemini models and the 30 speakers, with list prices per 1M
  chars (copied from Calliope's `wavenet-tts/tiers.py`, noting the source and date) and Calliope's style presets
  (None, Whisper, Enthusiastic, Calm, Deadpan, Storyteller, Brisk, Custom up to 200 chars; no "Auto").
- The live classic voice list comes from Cloud TTS `voices:list` (cached), so the page shows real names per tier.
- One function synthesizes a text with a setting for both the pipeline and the page. Classic tiers call Cloud TTS
  with the pipeline's service account and `speakingRate` (0.25 to 4.0). Gemini uses the existing AI Studio key: sync
  calls for previews, the existing batch path for episodes. Speed does not apply to Gemini; style does not apply to
  classic tiers. The page greys out what does not apply.

### Pipeline (`text-to-speech/`)

- `narrators.yaml` rules gain a general form: `match_from`, `voice` (a voice id as above), optional `style`, optional
  `speed`; plus a `default` block of the same shape. Existing rules (`engine: gemini-3.1-flash` etc.) keep working.
- Classic voices get the WaveNet path's chunking, retries, listening-time intro and multi-voice quotes. Quote voices
  for a classic narrator come from the same tier, picked deterministically (builder's call on which).
- Gemini rules keep the batch path and the WaveNet fallback.
- `audition.py` accepts any setting, so the full-render button reuses it.

### Web app (`voice-studio/`)

- FastAPI serving one static page (plain HTML/JS, no build step) and a small JSON API: list sources, current
  settings, catalog, save, preview, full render, render status.
- Sources: the distinct `META_FROM` values in `prepare-text/text-input-cleaned-archive/` over the last 90 days, with
  post counts and character totals (the basis for cost projections), plus any source named in a rule.
- Preview: takes a source, a setting and 1 to 3 posts. Renders the intro plus about 2 minutes (about 2,000 chars) of
  the cleaned text into an on-disk cache keyed by text and setting, and returns audio URLs with chars and cost. The
  published episode is found in `dropcaster-docker/audio`, `audio/evergreen` or `audio-archive` by the
  `YYYYMMDD-HHMMSS` prefix and served for the side-by-side player.
- Save: validate with the pipeline's own rule loader, back up, write atomically, preserve comments.
- Full render: runs the audition path in the background, publishing into the feed; the page polls status.
- Container: mounts the live checkout's `text-to-speech/narrators.yaml` (rw), the cleaned archive and audio dirs
  (ro), and the root `.env` and the TTS service-account file (ro). It runs as the host user so writes keep ownership.

```
┌ Podcast voices ─────────────────────────────────────────────────────────────┐
│ Default        WaveNet  en-US-Wavenet-F  1.0×             ~$4/mo   [Edit]   │
│ Matt Levine    Chirp3-HD  Charon  1.1×                    ~$31/mo  [Edit]   │
│ M. Yglesias    Gemini 3.1 Flash : Callirrhoe  "Calm"      ~$9/mo   [Edit]   │
├ Edit: Matt Levine ──────────────────────────────────────────────────────────┤
│ Tier [Chirp3-HD ▾]  Voice [Charon ▾]  Speed [1.1]  Style [n/a]              │
│ Would have cost: $7.80 last 30 days · $24.10 last 90                        │
│ Preview on: [✓] Nov 24 issue  [✓] Nov 21  [✓] Nov 20   [Render previews]    │
│   Nov 24  new ▶ ─────  published ▶ ─────                                    │
│ [Save]   [Render Nov 24 in full into the feed (~$1.40)]                     │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Left to the builder

- Exact price numbers and the Gemini cost formula (audio tokens per char) for projections; say where they come from.
- Cache size cap and eviction; preview char count tuning.
- Quote-voice choice for non-WaveNet classic narrators.
- Which comment-preserving YAML library (ruamel.yaml is the obvious one).
