# Voice Studio Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Narrate each podcast source with any Google Cloud TTS or Gemini voice, chosen and previewed on past posts from a private web page.

**Architecture:** A pure voice catalog plus one synthesis entry point in `shared/podcast_shared/voices.py`, used by the pipeline (`text-to-speech/`) and a new FastAPI subproject `voice-studio/`. The studio reads the live checkout's archive and audio, renders cached previews, and writes `narrators.yaml` after validating it with the pipeline's own loader.

**Tech Stack:** Python 3.12, uv, FastAPI + uvicorn, ruamel.yaml (comment-preserving round trip), google-cloud-texttospeech, google-genai (AI Studio key), pydub, plain HTML/JS page, Docker.

**Spec:** `docs/superpowers/specs/2026-11-29-voice-studio-design.md`

## Global Constraints

- Public repo: no hostnames, LAN ranges, personal source names or absolute home paths in tracked files. Hostname comes from `.env` (`VOICE_STUDIO_HOST`); the vhost access file is gitignored, with a committed `*.example` template.
- Every subproject: ruff ALL clean (repo config), `ruff format`, basedpyright `all` with zero errors, no `cast()`, no pyright-ignore for unreachable code, `@dataclass(slots=True)` (not frozen), line length 120.
- Tests are script-style `test_*.py` next to the code, run with `uv run python3 test_x.py`; no network in tests (fake the TTS clients).
- Keys: only this program's own `GEMINI_API_KEY` and `GOOGLE_APPLICATION_CREDENTIALS`. Never print or copy key values. No Vertex / Gemini Enterprise endpoints.
- Existing `narrators.yaml` files (`engine: wavenet|gemini-flash|gemini-pro|gemini-3.1-flash`, `voice`, `style_prompt`, `default_voice`) must keep loading and behaving exactly as today.
- Default narration with no rules stays `en-US-Wavenet-F` at 1.0×, with the `headphone-class-device` effects profile.
- Classic speed is clamped to 0.25 to 4.0. Gemini ignores speed; classic voices ignore style.
- Style presets, copied from Calliope: None `""`, Whisper `whispering softly and intimately`, Enthusiastic `bright, thrilled and enthusiastic`, Calm `calm, warm and unhurried`, Deadpan `dry, deadpan and understated`, Storyteller `an expressive storyteller`, Brisk `speaking briskly and clearly`, Custom (whitespace collapsed, trimmed, max 200 chars).
- Preview length: the intro plus the first 2,000 chars of the body, cut at a sentence end.
- Don't modify the live checkout `~/dev/podcast-transcribe`. Work on `feat/voice-studio` in `~/dev/podcast-transcribe-voice-studio`. Commit per task; never push.

## Review Focus

1. **A save that produces a config the pipeline rejects or misreads.** For example, a voice id typo, or speed given as a string. Save must refuse with a message and leave the file untouched. Test: Task 5 `test_save_rejects_invalid_leaves_file`.
2. **Two saves at once, or a save while cron is reading.** The write must be atomic (temp file plus `os.replace`), so a reader never sees a half-written file. Test: Task 5 `test_save_is_atomic_and_backs_up`.
3. **A post with no published episode** (e.g. filtered out or skipped). The preview still renders, and "published" shows "not found" instead of an error. Test: Task 6 `test_find_published_missing_returns_none`.
4. **A source whose name changes slightly between posts** (case, "from X" suffixes). Matching follows the pipeline's casefold-substring rule, so the page shows the rule that will actually fire. Test: Task 6 `test_source_rule_uses_pipeline_matching`.
5. **A repeat preview of the same text and setting** must come from the cache, with no API call and cost 0. Test: Task 7 `test_preview_cache_hit_skips_synthesis`.

---

### Task 1: Voice catalog and settings (`shared/podcast_shared/voices.py`)

**Files:**
- Create: `shared/podcast_shared/voices.py`, `shared/test_voices.py`
- Modify: `shared/podcast_shared/__init__.py` (exports), `shared/pyproject.toml` (add `google-cloud-texttospeech`, `google-genai` if not already present)

**Interfaces:**
- Produces:
  - `@dataclass(slots=True) class VoiceSetting: voice: str; style_prompt: str = ""; speed: float = 1.0`. Voice ids are classic `en-US-Chirp3-HD-Charon` or Gemini `<model>:<Speaker>`, e.g. `gemini-3.1-flash-tts-preview:Callirrhoe`.
  - `CLASSIC_TIERS = ("standard", "wavenet", "neural2", "studio", "chirp-hd", "chirp3-hd")`
  - `GEMINI_MODELS: dict[str, str]`: model id → label. Seed it with the three the pipeline uses (`gemini-2.5-flash-preview-tts`, `gemini-2.5-pro-preview-tts`, `gemini-3.1-flash-tts-preview`). `list_gemini_models(client) -> list[str]` adds any other `*tts*` model the AI Studio key lists.
  - `GEMINI_SPEAKERS: tuple[str, ...]`: the 30 names from Calliope's `wavenet-tts/tiers.py`.
  - `STYLE_PRESETS: dict[str, str]` (values as in Global Constraints) and `clean_custom_style(text: str) -> str`.
  - `parse_voice(voice: str) -> tuple[str, str | None]` returns (name or speaker, gemini model or None).
  - `tier_of(voice: str) -> str` returns a classic tier, a Gemini model id, or `"other"`.
  - `validate_setting(s: VoiceSetting) -> list[str]` returns error strings; empty means valid.
  - `PRICES_PER_1M_CHARS: dict[str, float]` for classic tiers, and `gemini_cost_usd(model: str, chars: int, *, batch: bool) -> float`. Put a comment by the numbers giving their source (Google list prices) and the date. The Gemini cost uses that model's per-audio-token price and an audio-tokens-per-char ratio taken from `text-to-speech/stats/*.json`; document the ratio.
  - `estimate_cost_usd(s: VoiceSetting, chars: int, *, batch: bool) -> float`

- [ ] **Step 1: Write the failing tests** in `shared/test_voices.py`:
  - `tier_of("en-US-Chirp3-HD-Charon") == "chirp3-hd"`
  - `tier_of("en-GB-Neural2-A") == "neural2"`
  - `tier_of("en-US-Wavenet-F") == "wavenet"`
  - `tier_of("gemini-3.1-flash-tts-preview:Kore") == "gemini-3.1-flash-tts-preview"`
  - `tier_of("Kore") == "other"`
  - `validate_setting(VoiceSetting("en-US-Wavenet-F", speed=5.0))` returns an error mentioning `speed`
  - `validate_setting(VoiceSetting("gemini-3.1-flash-tts-preview:Nobody"))` returns an error mentioning the speaker
  - `validate_setting(VoiceSetting("en-US-Wavenet-F", style_prompt="x" * 201))` returns an error
  - `clean_custom_style("  a \n b  ") == "a b"`
  - `estimate_cost_usd(VoiceSetting("en-US-Wavenet-F"), 1_000_000, batch=False) == PRICES_PER_1M_CHARS["wavenet"]`
- [ ] **Step 2:** Run `cd shared && uv run python3 test_voices.py`. Expected: ImportError.
- [ ] **Step 3:** Implement the interfaces above.
- [ ] **Step 4:** Run the test (passes), `uv run ruff check . && uv run basedpyright` (clean).
- [ ] **Step 5:** Commit `feat(shared): voice catalog, settings and cost estimates`.

### Task 2: One synthesis entry point (`shared/podcast_shared/voices.py`)

**Files:**
- Modify: `shared/podcast_shared/voices.py`, `shared/test_voices.py`
- Modify: `text-to-speech/audition.py` (move `synthesize_gemini_sync` out of it into shared, import it back)

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `synthesize(text: str, s: VoiceSetting, *, tts_client: TtsClientLike | None = None, gemini_client: GeminiClientLike | None = None) -> list[AudioSegment]`
    - Classic voices: chunk with the WaveNet path's 3–5 kB `chunk_text` limits (move `chunk_text` to shared if needed and re-export it from `text_to_speech`). Language code comes from the voice name's first two segments. MP3 output, `headphone-class-device`, `speaking_rate=s.speed`, and the existing `TTS_RETRY`/`TTS_TIMEOUT` (move them to shared too).
    - Gemini: synchronous `interactions.create` as in today's `audition.py`, with 8–12 kB chunks and the style prompt prepended.
  - `TtsClientLike` and `GeminiClientLike` are small `Protocol`s so tests can pass fakes.

- [ ] **Step 1: Failing tests:**
  - `test_classic_passes_voice_rate_language`: the fake TTS client records its requests. `synthesize("Hello.", VoiceSetting("en-GB-Neural2-A", speed=1.25))` makes one request with `name == "en-GB-Neural2-A"`, `language_code == "en-GB"` and `speaking_rate == 1.25`.
  - `test_gemini_prepends_style`: the fake Gemini client records `input`. The style prompt `calm, warm and unhurried` appears before the text, and the model is the model part of the id.
  - `test_long_text_chunks`: 12 kB of sentences become more than one classic request, none over 5,000 bytes.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Implement. `audition.py` imports `synthesize_gemini_sync` from shared and behaves as before.
- [ ] **Step 4:** Shared tests and `text-to-speech` tests all pass. Lint and type checks are clean in both.
- [ ] **Step 5:** Commit `feat(shared): synthesize any voice setting`.

### Task 3: Pipeline reads general voice rules (`text-to-speech/`)

**Files:**
- Modify: `text-to-speech/text_to_speech.py` (`NarratorRule`, `NarratorEntry`, `NarratorConfig`, `load_narrator_rules`, `resolve_narrator`, `text_to_speech`, `synthesize_wavenet_episode`, `article_multivoice_plan` call site), `text-to-speech/narrators.example.yaml`
- Create: `text-to-speech/test_voice_rules.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces:
  - `NarratorRule` gains `speed: float` (default 1.0) and `setting: VoiceSetting`. For a rule written in the new form, `engine` is `"google"` when the voice is classic, or the existing `GEMINI_TTS_MODELS` key when the model maps to one; any other Gemini model uses `"gemini"` with the model in the setting.
  - New YAML forms (the old forms are unchanged):
    ```yaml
    default:            # optional; unmatched sources. Absent = en-US-Wavenet-F at 1.0
      voice: en-US-Chirp3-HD-Charon
      speed: 1.1
    narrators:
      - match_from: Example Author
        voice: gemini-3.1-flash-tts-preview:Callirrhoe
        style_prompt: calm, warm and unhurried
    ```
    A rule with `voice` containing `:` or a classic name and no `engine` is the new form. An old `engine: gemini-3.1-flash` + `voice: Callirrhoe` maps to `gemini-3.1-flash-tts-preview:Callirrhoe`.
  - `load_narrator_config(path: pathlib.Path) -> tuple[NarratorRule, list[NarratorRule]]` returns (default rule, rules). It raises `ValueError` listing every invalid rule (via `validate_setting`). `load_narrator_rules()` keeps its current behavior for cron (log and skip invalid rules) by building on it. Voice Studio uses the strict function.
  - Dispatch: classic rules synthesize through `synthesize(...)` with the listening-time intro split, the same as WaveNet. Gemini rules keep the batch path. For a model not in `GEMINI_TTS_MODELS`, the batch state stores the model id. The `wavenet` engine behaves exactly as today.
  - Multi-voice articles: when the rule is classic, the narrator voice is the rule's voice. Quote voices are the `comment_voices.quote_pool` voices if they are in the same tier, else 4 voices from the same tier and accent taken from the catalog's voice list. Pick them deterministically: the first 4 alphabetically, skipping the narrator.

- [ ] **Step 1: Failing tests** in `test_voice_rules.py`, using temp YAML files:
  - `test_old_forms_unchanged`: the current example YAML gives the same `engine`, `voice` and `style_prompt` as before. A `NarratorRule` with no match is still `wavenet` with `en-US-Wavenet-F`.
  - `test_new_classic_rule`: `voice: en-US-Chirp3-HD-Charon, speed: 1.1` gives `engine == "google"` and `setting.speed == 1.1`.
  - `test_new_gemini_rule_maps_engine`: `voice: gemini-3.1-flash-tts-preview:Kore` gives `engine == "gemini-3.1-flash"`.
  - `test_default_block`: unmatched metadata resolves to the `default` block's voice.
  - `test_strict_loader_raises_on_bad_voice`: `voice: en-US-Chirp3-HD-Nobodyy` with `speed: "fast"` raises `ValueError` naming both problems. (A classic name is checked for shape only, offline. The live voice list is checked in Voice Studio.)
  - `test_classic_rule_dispatches_synthesize`: monkeypatch `synthesize` and `finalize_episode`. A classic-rule file calls `synthesize` with the rule's setting, and the text file is removed.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Implement. Document the new forms in `narrators.example.yaml` with generic names.
- [ ] **Step 4:** All `text-to-speech` tests pass, including the existing `test_feed_routing.py` etc. Lint and type checks are clean.
- [ ] **Step 5:** Commit `feat(tts): narrate with any Google or Gemini voice setting`.

### Task 4: `audition.py` takes any setting

**Files:**
- Modify: `text-to-speech/audition.py`
- Create: `text-to-speech/test_audition.py`

**Interfaces:**
- Produces: the CLI `audition.py <file> --voice <voice id> [--style-prompt …] [--speed 1.0]`. The old `--engine` + bare speaker is still accepted and mapped to an id. Also `audition_file(path: pathlib.Path, s: VoiceSetting) -> pathlib.Path`, which returns the published mp3 path. It renders intro and body via `synthesize`, adds the listening time, and calls `finalize_episode` with `annotation=f"{tier_of(s.voice)} {voice name}"`.

- [ ] **Step 1: Failing test** `test_audition_file_annotates`: with `synthesize` and `finalize_episode` monkeypatched, `audition_file(tmp, VoiceSetting("en-US-Chirp3-HD-Charon"))` passes `annotation="chirp3-hd en-US-Chirp3-HD-Charon"`.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run it (passes). Lint and type checks are clean.
- [ ] **Step 5:** Commit `feat(tts): audition any voice setting`.

### Task 5: Voice Studio config read/write (`voice-studio/config_io.py`)

**Files:**
- Create: `voice-studio/pyproject.toml` (extends root ruff/basedpyright; deps fastapi, uvicorn, ruamel.yaml, podcast-shared editable path dep, pydub, pyyaml), `voice-studio/config_io.py`, `voice-studio/test_config_io.py`, `voice-studio/.gitignore` (`cache/`, `backups/`)
- Modify: root `.gitignore` if needed

**Interfaces:**
- Consumes: Task 3 `load_narrator_config`. Import it from the `text-to-speech` directory by inserting its path into `sys.path` in one small `pipeline.py` shim, the only place that knows the path. The path comes from env `PIPELINE_ROOT`, defaulting to the repo root.
- Produces:
  - `@dataclass(slots=True) class SourceSetting: match_from: str; setting: VoiceSetting`
  - `read_settings(path: pathlib.Path) -> tuple[VoiceSetting, list[SourceSetting]]` returns the default and the rules, in order.
  - `save_settings(path: pathlib.Path, default: VoiceSetting, rules: list[SourceSetting], backup_dir: pathlib.Path) -> None`. It edits only the `default` and `narrators` keys in a ruamel round-trip, so comments and the other sections are untouched. It writes new rules in the new form, writes to a temp file in the same directory, and validates the temp file with `load_narrator_config` before anything else. On error it raises `ValueError` and deletes the temp file. Otherwise it copies the old file to `backup_dir/narrators-YYYYmmdd-HHMMSS.yaml` and calls `os.replace`.

- [ ] **Step 1: Failing tests:**
  - `test_save_round_trip_keeps_comments`: a file with a comment line and a `comment_voices` section keeps both after a save that changes one rule's voice.
  - `test_save_rejects_invalid_leaves_file`: saving speed 9.0 raises `ValueError`. The file's bytes are unchanged and no temp file remains.
  - `test_save_is_atomic_and_backs_up`: after a save, exactly one backup exists with the old bytes, and the path's inode changed (`os.replace` was used).
- [ ] **Step 2:** Run it (fails). **Step 3:** Implement. **Step 4:** Passes, lint and type checks clean. **Step 5:** Commit `feat(voice-studio): validated, comment-preserving settings save`.

### Task 6: Sources, published episodes, cost projection (`voice-studio/archive_index.py`)

**Files:**
- Create: `voice-studio/archive_index.py`, `voice-studio/test_archive_index.py`

**Interfaces:**
- Consumes: Tasks 1, 3 and 5. `resolve_narrator` comes via `pipeline.py`.
- Produces:
  - `@dataclass(slots=True) class Post: path: pathlib.Path; stamp: str; title: str; from_name: str; chars: int; published: datetime`. `stamp` is the `YYYYMMDD-HHMMSS` filename prefix. `published` comes from `META_PUB_DATE`, else the stamp.
  - `@dataclass(slots=True) class Source: name: str; posts: list[Post]`, with posts newest first.
  - `scan_sources(archive_dir: pathlib.Path, days: int = 90, now: datetime | None = None) -> list[Source]` groups by `META_FROM` (the exact string, trimmed) and sorts by post count, descending. It skips archived *raw* files (`META_BODY_FORMAT: html`) and duplicates with the same stamp and title. It reads only the headers plus `len(body)`.
  - `rule_for(source: Source, default: VoiceSetting, rules: list[SourceSetting]) -> tuple[int | None, VoiceSetting]` returns the index of the rule that matches, using the pipeline's own matching via `resolve_narrator` semantics, and its setting.
  - `find_published(post: Post, audio_dirs: list[pathlib.Path]) -> pathlib.Path | None` finds the first `*.mp3` whose name contains `post.stamp`, searching the dirs in order (feed, evergreen, archive).
  - `projected_cost(source: Source, s: VoiceSetting, days: int, now: datetime) -> float` sums `estimate_cost_usd` over posts within `days`, with `batch=True` for Gemini.

- [ ] **Step 1: Failing tests,** using a temp archive with 3 fake posts:
  - `test_scan_groups_and_windows`: a post older than 90 days is excluded and the counts are right.
  - `test_source_rule_uses_pipeline_matching`: the rule `match_from: "yglesias"` matches the source `"Matthew Yglesias"`, and a later rule doesn't win.
  - `test_find_published_missing_returns_none`
  - `test_find_published_searches_in_order`: a stamp present in both feed and archive returns the feed path.
  - `test_projected_cost_wavenet`: 2 posts of 500,000 chars at WaveNet price give `PRICES_PER_1M_CHARS["wavenet"]`.
- [ ] **Step 2:** Run it (fails). **Step 3:** Implement. **Step 4:** Passes, lint and type checks clean. **Step 5:** Commit `feat(voice-studio): source index, published lookup, cost projection`.

### Task 7: Previews and full renders (`voice-studio/render.py`)

**Files:**
- Create: `voice-studio/render.py`, `voice-studio/test_render.py`

**Interfaces:**
- Consumes: Task 2 `synthesize`, Task 4 `audition_file`, Task 6 `Post`.
- Produces:
  - `preview_text(post: Post, body_chars: int = 2000) -> str`: the intro (via `split_intro`) plus the body, cut at the last sentence end at or before `body_chars`, with markers stripped (`strip_markers`).
  - `@dataclass(slots=True) class Preview: key: str; mp3: pathlib.Path; chars: int; cost_usd: float; cached: bool`
  - `render_preview(post: Post, s: VoiceSetting, cache_dir: pathlib.Path, synth: Callable[[str, VoiceSetting], list[AudioSegment]] = synthesize) -> Preview`. The key is the sha256 of `text + voice + style + speed`. On a cache hit there is no synthesis and `cost_usd == 0`. Cache eviction drops the oldest files once the total exceeds 500 MB.
  - `start_full_render(post: Post, s: VoiceSetting) -> str` returns a job id. `job_status(job_id: str) -> dict[str, str]`, with states `running|done|failed` and, when done, the mp3 name. It runs one job at a time in a background thread, and a second request while one is running returns that one's id.

- [ ] **Step 1: Failing tests:**
  - `test_preview_text_cuts_at_sentence`: the body is cut at or before 2,000 chars, ends with `.`, and the intro is present.
  - `test_preview_cache_hit_skips_synthesis`: a counting fake synth, called twice, runs once, and the second result has `cached is True` and `cost_usd == 0`.
  - `test_preview_key_changes_with_speed`
  - `test_full_render_single_flight`: with a fake `audition_file` that blocks on an event, two starts return the same id.
- [ ] **Step 2:** Run it (fails). **Step 3:** Implement. **Step 4:** Passes, lint and type checks clean. **Step 5:** Commit `feat(voice-studio): cached previews and single-flight full renders`.

### Task 8: API and page (`voice-studio/app.py`, `voice-studio/static/index.html`)

**Files:**
- Create: `voice-studio/app.py`, `voice-studio/static/index.html` (one file: HTML + CSS + JS, no build step, works in light and dark), `voice-studio/test_app.py`

**Interfaces:**
- Consumes: Tasks 1, 5, 6 and 7.
- Produces: the JSON API, with paths read from env (`PIPELINE_ROOT`, `VOICE_STUDIO_CACHE`, `VOICE_STUDIO_BACKUPS`):
  - `GET /api/catalog`: tiers with prices, `classic_voices` grouped by tier (from Cloud TTS `voices:list`, English locales only, cached in-process for 24 h), Gemini models, speakers and style presets.
  - `GET /api/sources`: `[{name, posts, chars_30d, rule_index, setting, cost_30d, cost_90d, recent: [{stamp, title, published, chars, has_published}]}]`, plus a `default` entry.
  - `POST /api/cost {source, setting}` returns `{cost_30d, cost_90d}`.
  - `POST /api/preview {source, setting, stamps: [≤3]}` returns `[{stamp, title, url, chars, cost_usd, cached, published_url|null}]`. A `setting` failing `validate_setting` or the live voice list gets a 422 with the errors.
  - `PUT /api/settings {default, rules: [{match_from, setting}]}` returns 200 or a 422 carrying `save_settings`'s error text.
  - `POST /api/render {source, stamp, setting}` returns `{job_id, est_cost_usd}`. `GET /api/render/{job_id}` returns the status.
  - `GET /audio/preview/{key}.mp3` and `GET /audio/published/{name}`, the second only for names returned by `find_published`; reject `/` and `..`.
- The page follows the spec's sketch. There's one row per source plus Default, showing the current setting and `~$X/mo` (the 30-day cost). Edit opens a panel with these controls:
  - Tier, Voice (with Gemini model + speaker for Gemini), Speed (disabled for Gemini) and Style chips + custom box (disabled for classic).
  - Live "would have cost" for 30 and 90 days.
  - Checkboxes for the latest 3 posts, with a picker to choose others from `recent`, and "Render previews". Each post's row has a "new" and a "published" `<audio>` player.
  - Save, which writes all rules (adding a rule for a source with none uses `match_from` = the source name).
  - "Render in full into the feed (~$X)", with a confirm dialog and a status line.
  - Each render shows the chars and cost it spent.

- [ ] **Step 1: Failing tests** with FastAPI `TestClient`, a temp `PIPELINE_ROOT` fixture tree, and fake synth and voice list:
  - `test_sources_lists_default_and_source`
  - `test_preview_rejects_unknown_voice_422`
  - `test_settings_put_invalid_422_file_unchanged`
  - `test_published_audio_rejects_traversal`: `GET /audio/published/..%2F.env` returns 404 or 400.
- [ ] **Step 2:** Run it (fails). **Step 3:** Implement. **Step 4:** Tests pass, lint and type checks clean. Manual check: run `uv run uvicorn app:app --port 8765` against the real live-checkout paths, read-only (point `PIPELINE_ROOT` at a copy of `narrators.yaml`), load `/` in a browser, and render one WaveNet preview. **Step 5:** Commit `feat(voice-studio): API and page`.

### Task 9: Container, proxy, docs

**Files:**
- Create: `voice-studio/Dockerfile` (python:3.12-slim + ffmpeg + uv; `uv sync --frozen`; `uvicorn app:app --host 0.0.0.0 --port 8000`), `voice-studio/docker-compose.yml`, `nginx-proxy-certbot-docker/vhost.example/voice-studio` (generic `allow 192.168.0.0/24; deny all;` template)
- Modify: `.env.example` (`VOICE_STUDIO_HOST`, `VOICE_STUDIO_UID`, `VOICE_STUDIO_GID`), `AGENTS.md` (new subproject section, `narrators.yaml` new forms, test loop includes `voice-studio`), `README.md` (short section)

**Interfaces:**
- Compose service `voice-studio`:
  - `env_file: ../.env`, `user: "${VOICE_STUDIO_UID}:${VOICE_STUDIO_GID}"`, and `VIRTUAL_HOST=${VOICE_STUDIO_HOST}`, `LETSENCRYPT_HOST=${VOICE_STUDIO_HOST}`, `VIRTUAL_PORT=8000`.
  - Network: external `nginx-proxy-certbot-docker_default`.
  - Volumes, with each container path equal to its host path so `PIPELINE_ROOT` works unchanged:
    - `../text-to-speech/narrators.yaml` rw
    - `../text-to-speech` ro (for the loader code)
    - `../shared` ro
    - `../prepare-text/text-input-cleaned-archive` ro
    - `../dropcaster-docker/audio` rw (full renders publish here)
    - `../dropcaster-docker/audio-archive` ro
    - the service-account JSON from `GOOGLE_APPLICATION_CREDENTIALS`, ro
    - `./cache` and `./backups` rw
  - Compose reads `${…}` from a `voice-studio/.env` symlink or `--env-file ../.env`. Document whichever works with the root `.env` (which Compose can't fully parse: see the nginx note in AGENTS.md); `--env-file` plus `env_file` is the expected answer.

- [ ] **Step 1:** Build: `docker compose -f voice-studio/docker-compose.yml build` succeeds.
- [ ] **Step 2:** Docs updated. All subproject tests pass with the AGENTS.md loop plus `voice-studio`. `ruff check .` at the root is clean.
- [ ] **Step 3:** Commit `feat(voice-studio): container, proxy template, docs`.
- Deployment from the live checkout after merge is done by the parent session, not the worker.
