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

For a new Gemini model, verify its AI Studio availability with the probe. Check the official [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing) for **audio output tokens**, including batch rates and effective dates. Add its ID and display label to `GEMINI_MODELS` in `shared/podcast_shared/voices.py` and its price to `_GEMINI_AUDIO_PRICE`. Add dated changes to `_GEMINI_AUDIO_PRICE_FROM`. Update `validate_setting()` if it excludes that model, then add model and price tests in `shared/test_voices.py` and verify synchronous synthesis and batch behavior if applicable. Redeploy the Voice Studio container from the repository root with the documented Compose command, then reload the page and confirm the model appears, saves, renders a preview, and projects cost.

For a new Cloud family, check [Cloud Text-to-Speech pricing](https://cloud.google.com/text-to-speech/pricing). Add the tier to `CLASSIC_TIERS`, update `_TIERS` and `tier_of()` parsing, and add `PRICES_PER_1M_CHARS` plus tier parsing and cost tests. Check each rejected parameter in the probe before exposing it in the UI. The Cloud API reference documents `AudioConfig`, `VoiceSelectionParams`, and `SynthesisInput`; the installed `google-genai` SDK exposes `SpeechConfig`, `VoiceConfig`, and `MultiSpeakerVoiceConfig`. Inspect those types and their fields when looking for new controls. After `uv lock --upgrade-package google-genai`, check the SDK changelog and rerun discovery and probes.
