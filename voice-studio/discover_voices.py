# pyright: reportAny=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownVariableType=false, reportExplicitAny=false
# ruff: file-ignore[docstring-missing-returns, manual-list-comprehension]
"""Audit AI Studio Gemini and Google Cloud TTS voices against the local catalog."""

import argparse
import json
import re
import sys
import wave
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path

from google import genai
from google.api_core.exceptions import InvalidArgument
from google.cloud import texttospeech
from google.genai import types
from podcast_shared import voices


@dataclass(slots=True)
class ModelInfo:
    """Public metadata returned by AI Studio."""

    name: str
    status: str = ""
    description: str = ""
    version: str = ""
    supported_actions: list[str] = field(default_factory=list)
    input_token_limit: int | None = None
    output_token_limit: int | None = None
    probe: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class TierInfo:
    """One Cloud TTS voice family, with locale counts and probe outcomes."""

    name: str
    locales: dict[str, int] = field(default_factory=dict)
    examples: list[str] = field(default_factory=list)
    probe: dict[str, str] = field(default_factory=dict)


SAMPLE = "Hello, and welcome to the show."


@dataclass(slots=True)
class CatalogVoice:
    """One prebuilt voice from the Gemini voice catalog (``client.voices.list``)."""

    name: str
    persona: str = ""
    context: str = ""
    gender: str = ""
    description: str = ""


def new_catalog_voices(found: list[CatalogVoice], known: set[str]) -> list[CatalogVoice]:
    """Catalog voices that GEMINI_SPEAKERS does not offer yet, by persona then name."""
    return sorted((v for v in found if v.name not in known), key=lambda v: (v.persona, v.name))


def model_id(value: str) -> str:
    """Strip the API resource prefix from a model name."""
    return value.removeprefix("models/")


def is_speech_model(name: str, description: str, actions: list[str]) -> bool:
    """Recognize speech output models from their public listing metadata."""
    content = " ".join([name, description, *actions]).lower()
    return bool(
        re.search(r"tts|text.to.speech|speech.generation|audio.output|generate.audio|audio.generation", content)
    )


def classify_models(found: list[ModelInfo], known: set[str]) -> list[ModelInfo]:
    """Mark listed models and add catalog entries absent from the listing."""
    observed = {item.name for item in found}
    for item in found:
        item.status = "KNOWN" if item.name in known else "NEW"
    return sorted([*found, *(ModelInfo(name=name, status="GONE") for name in known - observed)], key=lambda x: x.name)


def tier_segment(name: str) -> str:
    """Extract the family between locale and the terminal voice name."""
    parts = name.split("-")
    if len(parts) < 4:
        return "other"
    return "-".join(parts[2:-1]).lower()


def group_tiers(items: list[tuple[str, str]]) -> list[TierInfo]:
    """Count voices by tier and locale."""
    grouped: dict[str, TierInfo] = {}
    for name, locale in items:
        tier = tier_segment(name)
        if tier == "other":
            continue  # Bare speaker names ("Achernar") are Cloud's Gemini-TTS voices; this repo uses AI Studio for those.
        row = grouped.setdefault(tier, TierInfo(name=tier))
        row.locales[locale] = row.locales.get(locale, 0) + 1
        if not row.examples:
            row.examples.append(name)
    return sorted(grouped.values(), key=lambda x: x.name)


def pricing_gaps(models: list[ModelInfo], tiers: list[TierInfo]) -> list[str]:
    """Find offered voice families with no explicit local list price."""
    return [
        *[f"Gemini {m.name}" for m in models if m.status != "GONE" and m.name not in voices._GEMINI_AUDIO_PRICE],  # ruff: ignore[private-member-access]  # pyright: ignore[reportPrivateUsage]
        *[f"Cloud {t.name}" for t in tiers if t.name not in voices.PRICES_PER_1M_CHARS],
    ]


def _attr_str(value: object, key: str) -> str:
    raw = getattr(value, key, None)
    return str(raw) if raw is not None else ""


def _attr_int(value: object, key: str) -> int | None:
    raw = getattr(value, key, None)
    return raw if isinstance(raw, int) else None


def _actions(value: object) -> list[str]:
    raw = getattr(value, "supported_actions", None) or getattr(value, "supported_generation_methods", None)
    return [str(x) for x in raw] if isinstance(raw, (list, tuple)) else []


def discover_gemini(client: genai.Client) -> list[ModelInfo]:
    """Fetch model list and full metadata for speech candidates."""
    result: list[ModelInfo] = []
    for entry in client.models.list():
        name = model_id(_attr_str(entry, "name"))
        if not is_speech_model(name, _attr_str(entry, "description"), _actions(entry)):
            continue
        try:
            detail: object = client.models.get(model=name)
        except Exception:  # ruff: ignore[blind-except]
            detail = entry
        result.append(
            ModelInfo(
                name=name,
                description=_attr_str(detail, "description"),
                version=_attr_str(detail, "version"),
                supported_actions=_actions(detail),
                input_token_limit=_attr_int(detail, "input_token_limit"),
                output_token_limit=_attr_int(detail, "output_token_limit"),
            )
        )
    return classify_models(result, set(voices.GEMINI_MODELS))


def discover_cloud(client: texttospeech.TextToSpeechClient) -> list[TierInfo]:
    """List English voices from Cloud TTS."""
    items: list[tuple[str, str]] = []
    for voice in client.list_voices().voices:
        for locale in voice.language_codes:
            if locale.startswith("en-"):
                items.append((voice.name, locale))
    return group_tiers(items)


def discover_voice_catalog(client: genai.Client, language: str = "en-US") -> list[CatalogVoice]:
    """Page through the prebuilt voices offered for one language."""
    found: list[CatalogVoice] = []
    token: str | None = None
    while True:
        page: object = client.voices.list(language_code=[language], type_=["prebuilt"], page_size=100, page_token=token)
        for voice in getattr(page, "voices", None) or []:
            found.append(
                CatalogVoice(
                    name=_attr_str(voice, "display_name"),
                    persona=_attr_str(voice, "persona"),
                    context=_attr_str(voice, "context"),
                    gender=_attr_str(voice, "gender"),
                    description=_attr_str(voice, "description"),
                )
            )
        token = _attr_str(page, "next_page_token") or None
        if token is None:
            return found


def audio_seconds(data: bytes, mime: str) -> float | None:
    """Length of returned audio: WAV header if present, else raw 16-bit mono PCM at the MIME rate."""
    if "wav" in mime:
        try:
            with wave.open(BytesIO(data)) as audio:
                return audio.getnframes() / audio.getframerate()
        except (wave.Error, EOFError, ZeroDivisionError):
            return None
    lowered = mime.lower()
    if "pcm" in lowered or "l16" in lowered or not mime:
        rate = re.search(r"rate=(\d+)", lowered)
        return len(data) / (2 * (int(rate.group(1)) if rate else 24000))  # Gemini PCM: signed 16-bit mono.
    return None


def _gemini_call(client: genai.Client, model: str, text: str | types.Content, config: types.SpeechConfig) -> str:
    request = types.GenerateContentConfig(response_modalities=["AUDIO"], speech_config=config)
    try:
        response = client.models.generate_content(model=model, contents=text, config=request)
    except genai.errors.ServerError:  # 500s are often transient; one retry keeps them out of the report.
        response = client.models.generate_content(model=model, contents=text, config=request)
    candidates = response.candidates or []
    parts = candidates[0].content.parts if candidates and candidates[0].content else []
    audio = next((part.inline_data for part in (parts or []) if part.inline_data is not None), None)
    if audio is None or not audio.data:
        return "no audio returned"
    seconds = audio_seconds(audio.data, audio.mime_type or "")
    usage: object = response.usage_metadata
    tokens = _attr_int(usage, "candidates_tokens_count") or _attr_int(usage, "total_token_count")
    duration = f"{seconds:.2f}s" if seconds is not None else "duration unknown"
    ratio = f", {tokens / seconds:.1f} tokens/s" if tokens and seconds else ""
    return f"OK {duration}{ratio}"


def probe_gemini(client: genai.Client, models: list[ModelInfo], extra_voices: list[CatalogVoice]) -> None:
    """Try small synthesis configurations, one catalog voice we lack, and the catalog speaker names."""
    prebuilt = types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Kore"))
    for item in models:
        if item.status == "GONE":
            continue
        multi = types.MultiSpeakerVoiceConfig(
            speaker_voice_configs=[
                types.SpeakerVoiceConfig(speaker="A", voice_config=prebuilt),
                types.SpeakerVoiceConfig(
                    speaker="B",
                    voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Puck")),
                ),
            ]
        )
        tagged = types.Content(
            role="user",
            parts=[
                types.Part(text=SAMPLE, speech_metadata=types.SpeechMetadata(speaker="A")),
                types.Part(text="Glad to be here.", speech_metadata=types.SpeechMetadata(speaker="B")),
            ],
        )
        styled = types.Content(
            role="user", parts=[types.Part(text=SAMPLE, speech_metadata=types.SpeechMetadata(style="softly"))]
        )
        single = types.SpeechConfig(voice_config=prebuilt)
        multi_config = types.SpeechConfig(multi_speaker_voice_config=multi)
        cases: dict[str, tuple[str | types.Content, types.SpeechConfig]] = {
            "prebuilt": (SAMPLE, single),
            "style": (f"Say softly: {SAMPLE}", single),
            "style_metadata": (styled, single),
            "multi_speaker": (f"A: {SAMPLE}\nB: Glad to be here.", multi_config),
            "multi_speaker_tagged": (tagged, multi_config),
            "language_code": (SAMPLE, types.SpeechConfig(voice_config=prebuilt, language_code="en-US")),
        }
        for label, (sample, config) in cases.items():
            try:
                item.probe[label] = _gemini_call(client, item.name, sample, config)
            except Exception as exc:  # ruff: ignore[blind-except]
                item.probe[label] = f"REJECTED {type(exc).__name__}: {exc}"
    if extra_voices:
        for item in models:
            if item.status == "GONE":
                continue
            name = extra_voices[0].name
            config = types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=name))
            )
            try:
                item.probe[f"catalog_voice:{name}"] = _gemini_call(client, item.name, SAMPLE, config)
            except Exception as exc:  # ruff: ignore[blind-except]
                item.probe[f"catalog_voice:{name}"] = f"REJECTED {type(exc).__name__}: {exc}"
    active = next(
        (item for item in models if item.status != "GONE" and item.probe.get("prebuilt", "").startswith("OK")), None
    )
    if active is not None:
        for speaker in voices.GEMINI_SPEAKERS:
            config = types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=speaker))
            )
            try:
                active.probe[f"speaker:{speaker}"] = _gemini_call(client, active.name, SAMPLE, config)
            except Exception as exc:  # ruff: ignore[blind-except]
                active.probe[f"speaker:{speaker}"] = f"REJECTED {type(exc).__name__}: {exc}"


def probe_cloud(client: texttospeech.TextToSpeechClient, tiers: list[TierInfo]) -> None:
    """Try each Cloud control against one voice per family."""
    for tier in tiers:
        name = tier.examples[0]
        locale = "-".join(name.split("-")[:2])
        cases: dict[str, dict[str, object]] = {
            "speaking_rate": {"speaking_rate": 1.1},
            "pitch": {"pitch": 1.0},
            "effects_profile_id": {"effects_profile_id": ["headphone-class-device"]},
            "SSML": {},
            "markup": {},
            "prompt": {},
        }
        for label, options in cases.items():
            try:  # ruff: ignore[too-many-statements-in-try-clause]
                content = (
                    texttospeech.SynthesisInput(ssml="<speak>Hi.</speak>")
                    if label == "SSML"
                    else texttospeech.SynthesisInput(text="Hi.")
                )
                if label == "markup":
                    content = texttospeech.SynthesisInput(markup="Hi.")
                if label == "prompt":  # Cloud's prompt is a SynthesisInput field, not an AudioConfig one.
                    content = texttospeech.SynthesisInput(text="Hi.", prompt="Read this calmly.")
                request = texttospeech.SynthesizeSpeechRequest(
                    input=content,
                    voice=texttospeech.VoiceSelectionParams(language_code=locale, name=name),
                    audio_config=texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.LINEAR16),
                )
                for key, value in options.items():
                    setattr(request.audio_config, key, value)
                result = client.synthesize_speech(request=request, timeout=20)
                tier.probe[label] = f"OK {len(result.audio_content)} bytes"
            except (InvalidArgument, ValueError, TypeError) as exc:
                tier.probe[label] = f"REJECTED {type(exc).__name__}: {exc}"
            except Exception as exc:  # ruff: ignore[blind-except]
                tier.probe[label] = f"ERROR {type(exc).__name__}: {exc}"


def render_report(
    models: list[ModelInfo], tiers: list[TierInfo], *, probed: bool, extra_voices: list[CatalogVoice] | None = None
) -> str:
    """Render an audit and concrete follow-up checklist."""
    extra = extra_voices or []
    gaps = pricing_gaps(models, tiers)
    lines = ["# Voice discovery report", "", "## Gemini AI Studio models", ""]
    for item in models:
        lines.extend(
            (
                f"### {item.status} {item.name}",
                f"Version: {item.version or 'unknown'}; actions: {', '.join(item.supported_actions) or 'unknown'}; input tokens: {item.input_token_limit}; output tokens: {item.output_token_limit}.",
                f"Description: {item.description or 'none'}",
            )
        )
        if probed:
            lines.extend(f"- {key}: {value}" for key, value in item.probe.items())
        lines.append("")
    lines.extend(["## Gemini voice catalog (en-US prebuilt voices not in GEMINI_SPEAKERS)", ""])
    by_persona: dict[str, list[str]] = {}
    for voice in extra:
        by_persona.setdefault(voice.persona or "unspecified", []).append(voice.name)
    lines.extend(f"- {persona} ({len(names)}): {', '.join(names)}" for persona, names in by_persona.items())
    lines.extend([] if extra else ["- None"])
    lines.extend(["", "## Cloud TTS English tiers", ""])
    for tier in tiers:
        flags = [
            x
            for x, bad in (
                ("NEW TIER", tier.name not in voices.CLASSIC_TIERS),
                ("UNPRICED", tier.name not in voices.PRICES_PER_1M_CHARS),
            )
            if bad
        ]
        lines.extend(
            (
                f"### {tier.name} ({', '.join(flags) or 'KNOWN'})",
                f"Locales: {', '.join(f'{locale}={count}' for locale, count in sorted(tier.locales.items()))}; example: {tier.examples[0]}",
            )
        )
        if probed:
            lines.extend(f"- {key}: {value}" for key, value in tier.probe.items())
        lines.append("")
    lines.extend(["## Pricing gaps", ""])
    lines.extend([f"- {gap}" for gap in gaps] or ["- None"])
    lines.extend(["", "## Next steps", ""])
    for item in models:
        if item.status == "NEW":
            lines.append(
                f"- [ ] Add {item.name} to GEMINI_MODELS and _GEMINI_AUDIO_PRICE after checking the official price; update validation and tests."
            )
        elif item.status == "GONE":
            lines.append(
                f"- [ ] Check whether {item.name} was retired or hidden by this key before removing it from GEMINI_MODELS."
            )
    if extra:
        lines.append(
            f"- [ ] {len(extra)} catalog voices are missing from GEMINI_SPEAKERS; check the catalog_voice probe for which models accept them before offering them per model."
        )
    for tier in tiers:
        if tier.name not in voices.CLASSIC_TIERS:
            lines.append(
                f"- [ ] Add {tier.name} to CLASSIC_TIERS and tier_of() parsing; review probe results and tests."
            )
    for gap in gaps:
        lines.append(f"- [ ] Add a verified price for {gap} in voices.py.")
    if not lines[-1]:
        lines.append("- [ ] No catalog edits found; review probe rejections and rerun next month.")
    return "\n".join(lines) + "\n"


def main() -> None:
    """Run discovery with the current program credentials."""
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--probe", action="store_true", help="Make billable short synthesis calls")
    _ = parser.add_argument("--json", type=Path, help="Write structured results to this path")
    args = parser.parse_args()
    probe = bool(args.probe)
    json_path = args.json if isinstance(args.json, Path) else None
    gemini = genai.Client()
    cloud = texttospeech.TextToSpeechClient()
    models = discover_gemini(gemini)
    tiers = discover_cloud(cloud)
    extra = new_catalog_voices(discover_voice_catalog(gemini), set(voices.GEMINI_SPEAKERS))
    if probe:
        probe_gemini(gemini, models, extra)
        probe_cloud(cloud, tiers)
    if json_path is not None:
        _ = json_path.write_text(
            json.dumps(
                {
                    "models": [asdict(x) for x in models],
                    "tiers": [asdict(x) for x in tiers],
                    "pricing_gaps": pricing_gaps(models, tiers),
                    "new_catalog_voices": [asdict(x) for x in extra],
                },
                indent=2,
            )
            + "\n"
        )
    _ = sys.stdout.write(render_report(models, tiers, probed=probe, extra_voices=extra))


if __name__ == "__main__":
    main()
