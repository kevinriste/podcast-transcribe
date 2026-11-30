# Discovering voice options

Run this audit monthly and when Google announces a speech model or Cloud TTS voice family. It queries **Gemini API in AI Studio** with `GEMINI_API_KEY` and Google Cloud Text-to-Speech with `GOOGLE_APPLICATION_CREDENTIALS`. It does not query Vertex AI.

From `voice-studio/`, with the program's own credentials exported:

```bash
uv run python3 discover_voices.py > /tmp/voice-discovery.md
uv run python3 discover_voices.py --probe --json /tmp/voice-discovery.json > /tmp/voice-discovery-probed.md
uv run python3 test_discover_voices.py
uv run ruff check discover_voices.py test_discover_voices.py
uv run basedpyright discover_voices.py test_discover_voices.py
```

`--probe` makes billable, short synthesis calls. The model table marks **NEW** when AI Studio lists a speech model missing from `GEMINI_MODELS`, **KNOWN** when both agree, and **GONE** when only the local catalog contains it. A GONE result can reflect key access or listing differences, so check the model directly before removing it. The Cloud table counts English voices per locale and flags new tiers. Pricing gaps mean the local estimator lacks an explicit price. A rejected probe shows the service error; an `ERROR` could be a transient outage and merits a retry. Gemini audio duration assumes raw 24 kHz mono PCM when the response has no WAV header.

## Where to look

- [Gemini speech generation](https://aistudio.google.com/docs/speech-generation) lists model IDs, the request schema, inline delivery tags and voice creation. Reread it when a model ships; the probe doesn't cover everything it describes.
- [Cloud voices and types](https://docs.cloud.google.com/text-to-speech/docs/list-voices-and-types.md.txt) lists each Cloud voice type, its launch stage and which controls it supports. Prices are on the separate pricing page linked below.
- `client.voices.list(language_code=[...], type_=["prebuilt"])` is the Gemini voice catalog. The audit pages through en-US and reports voices missing from `GEMINI_SPEAKERS`, grouped by persona. Each entry also carries context, gender, pitch, accent and description, which are useful labels for the Voice Studio picker.

When the report lists catalog voices missing from `gemini_voices.py`, regenerate the module: from `voice-studio/`, run `uv run python3 discover_voices.py --emit-catalog ../shared/podcast_shared/gemini_voices.py`, then `cd ../shared && uv run ruff format podcast_shared/gemini_voices.py`. If a new model passes the `catalog_voice` probe, add it to `FULL_CATALOG_MODELS` in `voices.py`. Voice Studio then lists the full catalog for that model, grouped by persona, with gender, pitch and description; other models keep the original 30.

Not probed yet: inline tags such as `<short pause>`, `<laugh>` and `<sigh>`; voice design, replication and remixing (stored custom voices); and `response_format` options for MIME type and sample rate. Check them by hand against the Gemini page before relying on them.

For a new Gemini model, verify its AI Studio availability with the probe. Check the official [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing) for **audio output tokens**, including batch rates and effective dates. Add its ID and display label to `GEMINI_MODELS` in `shared/podcast_shared/voices.py` and its price to `_GEMINI_AUDIO_PRICE`. Add dated changes to `_GEMINI_AUDIO_PRICE_FROM`. Update `validate_setting()` if it excludes that model, then add model and price tests in `shared/test_voices.py` and verify synchronous synthesis and batch behavior if applicable. Redeploy the Voice Studio container from the repository root with the documented Compose command, then reload the page and confirm the model appears, saves, renders a preview, and projects cost.

For a new Cloud family, check [Cloud Text-to-Speech pricing](https://cloud.google.com/text-to-speech/pricing). Add the tier to `CLASSIC_TIERS`, update `_TIERS` and `tier_of()` parsing, and add `PRICES_PER_1M_CHARS` plus tier parsing and cost tests. Check each rejected parameter in the probe before exposing it in the UI. The Cloud API reference documents `AudioConfig`, `VoiceSelectionParams`, and `SynthesisInput`; the installed `google-genai` SDK exposes `SpeechConfig`, `VoiceConfig`, and `MultiSpeakerVoiceConfig`. Inspect those types and their fields when looking for new controls. After `uv lock --upgrade-package google-genai`, check the SDK changelog and rerun discovery and probes.

## What the probe cases mean (baseline from 2026-11-29)

- `style` puts the direction in the text ("Say softly: …"); every Gemini model accepts it. `style_metadata` sends it as `Part.speech_metadata.style`; only the 3.8 models accept that, and older ones answer "Speech metadata is not supported for this model."
- `multi_speaker` is a plain `A: … / B: …` transcript; `multi_speaker_tagged` tags each `Part` with `speech_metadata.speaker`. The 2.5 and 3.1 models take only the transcript form. The 3.8 models take only the tagged form. Multi-speaker code has to pick the request shape by model.
- Cloud `prompt` is a `SynthesisInput` field, accepted only by Cloud's own Gemini-TTS voices (bare speaker names such as `Achernar`, served through Cloud rather than AI Studio). The audit leaves those voices out because this repository calls Gemini through AI Studio. The prompt rejection on every classic tier is therefore expected.
- Chirp3-HD is the only classic tier that takes `markup` (pause tags). Chirp-HD and Chirp3-HD reject `pitch`, and Chirp-HD also rejects SSML.
- The catalog's 187 en-US voices beyond the original 30 (Arlo, Storyteller 1–14, Podcaster 1–12, and others) work only on the 3.8 models. 2.5 and 3.1 reject them, so the `catalog_voice` probe line shows which models accept them. `FULL_CATALOG_MODELS` records which models get them.
- Gemini has been billing about 28–30 audio tokens per second, more than the documented 25. `GEMINI_AUDIO_TOKENS_PER_SECOND` uses 28; recheck it against the `tokens/s` column.
- One 500 per call is retried. A speaker that still shows `REJECTED ServerError` or `no audio returned` is usually flaky; rerun before treating it as removed.
