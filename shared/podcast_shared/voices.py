"""Voice ids, settings, and list-price estimates for podcast narration."""

import base64
import io
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from math import isclose
from typing import Protocol

from google import genai
from google.api_core import retry
from google.api_core.exceptions import (
    DeadlineExceeded,
    InternalServerError,
    InvalidArgument,
    ServiceUnavailable,
    TooManyRequests,
)
from google.cloud import texttospeech
from google.genai.interactions import Interaction
from pydub import AudioSegment

from podcast_shared.gemini_voices import GEMINI_VOICE_CATALOG
from podcast_shared.json_narrow import is_json_array, is_json_object

CLASSIC_TIERS = ("standard", "wavenet", "neural2", "studio", "chirp-hd", "chirp3-hd")
GEMINI_MODELS = {
    "gemini-2.5-flash-preview-tts": "Gemini 2.5 Flash",
    "gemini-2.5-pro-preview-tts": "Gemini 2.5 Pro",
    "gemini-3.1-flash-tts-preview": "Gemini 3.1 Flash",
    "gemini-3.8-flash-tts": "Gemini 3.8 Flash",
    "gemini-3.8-flash-lite-tts": "Gemini 3.8 Flash-Lite",
}
GEMINI_SPEAKERS = (
    "Achernar",
    "Achird",
    "Algenib",
    "Algieba",
    "Alnilam",
    "Aoede",
    "Autonoe",
    "Callirrhoe",
    "Charon",
    "Despina",
    "Enceladus",
    "Erinome",
    "Fenrir",
    "Gacrux",
    "Iapetus",
    "Kore",
    "Laomedeia",
    "Leda",
    "Orus",
    "Puck",
    "Pulcherrima",
    "Rasalgethi",
    "Sadachbia",
    "Sadaltager",
    "Schedar",
    "Sulafat",
    "Umbriel",
    "Vindemiatrix",
    "Zephyr",
    "Zubenelgenubi",
)
# Models that accept every voice in gemini_voices.GEMINI_VOICE_CATALOG (discover_voices.py's catalog_voice probe,
# 2026-11-29). The older models accept only the original GEMINI_SPEAKERS.
FULL_CATALOG_MODELS = frozenset({"gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"})


def gemini_speakers(model: str) -> tuple[str, ...]:
    """Speaker names a Gemini model accepts.

    Returns:
        The full catalog for FULL_CATALOG_MODELS, otherwise the original 30 speakers.

    """
    if model in FULL_CATALOG_MODELS:
        return tuple(v.name for v in GEMINI_VOICE_CATALOG)
    return GEMINI_SPEAKERS


STYLE_PRESETS = {
    "None": "",
    "Whisper": "whispering softly and intimately",
    "Enthusiastic": "bright, thrilled and enthusiastic",
    "Calm": "calm, warm and unhurried",
    "Deadpan": "dry, deadpan and understated",
    "Storyteller": "an expressive storyteller",
    "Brisk": "speaking briskly and clearly",
    "Custom": "",
}
# Google Cloud Text-to-Speech list prices, USD per 1M chars, from Calliope tiers.py,
# checked 2026-11-29. Chirp-HD shares the Chirp3-HD estimate pending a distinct SKU.
PRICES_PER_1M_CHARS = {
    "standard": 4.0,
    "wavenet": 4.0,
    "neural2": 16.0,
    "studio": 160.0,
    "chirp-hd": 30.0,
    "chirp3-hd": 30.0,
}
# Audio tokens per character of input text. Default measured 2026-11-29 from the one real Gemini batch episode in
# text-to-speech/stats (gemini-3.1-flash-tts-preview: 25,909 chars of cleaned text -> 36,563 audio tokens = 1.41).
# Google documents 25 audio tokens per second, but usage_metadata in discover_voices.py --probe (2026-11-29) billed
# 27-30 per second on every model, so 28 is used. Every Gemini preview is also a measurement: the
# Voice Studio records (chars, seconds) per model and tokens_per_char() prefers that once there is enough of it.
AUDIO_TOKENS_PER_CHAR = 1.41
GEMINI_AUDIO_TOKENS_PER_SECOND = 28
MIN_SAMPLE_CHARS = 2000
_gemini_samples: dict[str, tuple[int, float]] = {}  # model -> (chars, audio seconds), summed


def record_gemini_sample(model: str, chars: int, audio_seconds: float) -> None:
    """Add one Gemini synthesis (input chars, output audio seconds) to the observed ratio for its model."""
    if chars <= 0 or audio_seconds <= 0:
        return
    old_chars, old_seconds = _gemini_samples.get(model, (0, 0.0))
    _gemini_samples[model] = (old_chars + chars, old_seconds + audio_seconds)


def gemini_samples() -> dict[str, tuple[int, float]]:
    """Copy the observed samples, for persisting.

    Returns:
        Model id -> (chars, audio seconds).

    """
    return dict(_gemini_samples)


def tokens_per_char(model: str) -> float:
    """Audio tokens per input char for a model.

    Returns:
        The observed ratio, or the measured default while fewer than MIN_SAMPLE_CHARS are sampled.

    """
    chars, seconds = _gemini_samples.get(model, (0, 0.0))
    if chars < MIN_SAMPLE_CHARS:
        return AUDIO_TOKENS_PER_CHAR
    return seconds * GEMINI_AUDIO_TOKENS_PER_SECOND / chars


# AI Studio Gemini TTS audio output list price per 1M tokens, 2026-11-29.
_GEMINI_AUDIO_PRICE = {
    "gemini-2.5-flash-preview-tts": 10.0,
    "gemini-2.5-pro-preview-tts": 20.0,
    "gemini-3.1-flash-tts-preview": 20.0,
    # ai.google.dev/gemini-api/docs/pricing, checked 2026-11-29: Standard tier through 2026-12-31 (batch is half).
    "gemini-3.8-flash-tts": 9.0,
    "gemini-3.8-flash-lite-tts": 6.0,
}
# Announced price changes: model -> (first day, new price per 1M audio tokens). Flash-Lite's 2027 price isn't listed.
_GEMINI_AUDIO_PRICE_FROM: dict[str, tuple[str, float]] = {
    "gemini-3.8-flash-tts": ("2027-01-01", 18.0),
}
_CLASSIC = re.compile(r"^([a-z]{2,3})-([A-Za-z0-9]{2,4})-(.+)$")
_TIERS = ("chirp3-hd", "chirp-hd", "standard", "wavenet", "neural2", "studio", "polyglot")
TTS_RETRY = retry.Retry(
    predicate=retry.if_exception_type(ServiceUnavailable, InternalServerError, DeadlineExceeded, TooManyRequests),
    initial=2.0,
    maximum=30.0,
    multiplier=2.0,
    timeout=300.0,
)
TTS_TIMEOUT = 300.0


MAX_CAST_QUOTES = 6


@dataclass(slots=True)
class Cast:
    """Optional supporting voices for a narrator: footnotes/embeds (asides) and quoted passages."""

    asides: str = ""
    quotes: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        """Whether any cast voice is set.

        Returns:
            True when asides or quote voices are configured.

        """
        return bool(self.asides or self.quotes)


@dataclass(slots=True)
class VoiceSetting:
    """A narrator voice and its applicable controls."""

    voice: str
    style_prompt: str = ""
    speed: float = 1.0
    cast: Cast = field(default_factory=Cast)


def parse_cast(raw: object, label: str = "cast") -> tuple[Cast, list[str]]:
    """Read a narrators.yaml ``cast:`` mapping (``asides``, ``quotes``); None or absent means no cast.

    Returns:
        The cast and any shape errors.

    """
    if raw is None:
        return Cast(), []
    if not is_json_object(raw):
        return Cast(), [f"{label} must be a mapping"]
    errors: list[str] = []
    unknown = sorted(key for key in raw if key not in {"asides", "quotes"})
    if unknown:
        errors.append(f"{label}: unknown keys {', '.join(unknown)}")
    asides = raw.get("asides", "")
    if not isinstance(asides, str):
        errors.append(f"{label}.asides must be a voice id")
        asides = ""
    raw_quotes = raw.get("quotes", [])
    quotes = [q for q in raw_quotes if isinstance(q, str)] if is_json_array(raw_quotes) else []
    if not is_json_array(raw_quotes) or len(quotes) != len(raw_quotes):
        errors.append(f"{label}.quotes must be a list of voice ids")
    return Cast(asides, quotes), errors


def validate_cast(narrator: VoiceSetting, cast: Cast, label: str = "cast") -> list[str]:
    """Check that cast voices share the narrator's engine (a Gemini cast also shares its model).

    A Gemini episode is one batch job, and a batch has one model, so Gemini cast voices must be speakers of the
    narrator's model. Classic cast voices may come from any classic tier.

    Returns:
        All detected errors.

    """
    errors: list[str] = []
    if len(cast.quotes) > MAX_CAST_QUOTES:
        errors.append(f"{label}.quotes allows at most {MAX_CAST_QUOTES} voices")
    _, model = parse_voice(narrator.voice)
    roles = [(f"{label}.asides", cast.asides)] if cast.asides else []
    roles += [(f"{label}.quotes[{i}]", voice) for i, voice in enumerate(cast.quotes)]
    for role, voice in roles:
        speaker, cast_model = parse_voice(voice)
        if model is None:
            if cast_model is not None or tier_of(voice) == "other":
                errors.append(f"{role}: {voice} is not a classic voice id (the narrator is a classic voice)")
        elif cast_model != model:
            errors.append(f"{role}: {voice} must be a {model} speaker, like the narrator")
        elif speaker not in gemini_speakers(model):
            errors.append(f"{role}: unknown speaker {speaker} for {model}")
    return errors


class ModelsLike(Protocol):
    """The AI Studio models listing surface."""

    def list(self) -> object:
        """List available models."""


class GeminiModelClientLike(Protocol):
    """Minimal Gemini client for model discovery."""

    @property
    def models(self) -> ModelsLike:
        """Model discovery interface."""
        ...


def list_gemini_models(client: GeminiModelClientLike) -> list[str]:
    """List seeded and AI Studio-listed TTS models (AI Studio serves the 3.8 models too).

    Returns:
        The sorted model ids.

    """
    models = set(GEMINI_MODELS)
    listing = client.models.list()
    if not isinstance(listing, Iterable):
        return sorted(models)
    for model in listing:
        name = getattr(model, "name", "")
        if isinstance(name, str):
            model_id = name.removeprefix("models/")
            if "tts" in model_id:
                models.add(model_id)
    return sorted(models)


def clean_custom_style(text: str) -> str:
    """Collapse whitespace and cap a custom style at 200 characters.

    Returns:
        Cleaned style text.

    """
    return " ".join(text.split())[:200].strip()


def parse_voice(voice: str) -> tuple[str, str | None]:
    """Parse a voice id.

    Returns:
        (speaker, model) for Gemini, or (voice, None) for classic.

    """
    if ":" in voice:
        model, speaker = voice.split(":", 1)
        if model and speaker:
            return speaker, model
    return voice, None


def tier_of(voice: str) -> str:
    """Classify a voice id by Google tier or Gemini model.

    Returns:
        Tier id, model id, or ``other``.

    """
    _, model = parse_voice(voice)
    if model is not None:
        return model
    match = _CLASSIC.fullmatch(voice)
    if match is None:
        return "other"
    rest = match.group(3).lower()
    for tier in _TIERS:
        if rest.startswith(f"{tier}-"):
            return "neural2" if tier == "polyglot" else tier
    return "other"


def validate_setting(s: VoiceSetting) -> list[str]:
    """Validate a setting offline.

    Returns:
        All detected errors.

    """
    errors: list[str] = []
    speaker, model = parse_voice(s.voice)
    if model is not None:
        if "tts" not in model:
            errors.append(f"unsupported Gemini model: {model}")
        if speaker not in gemini_speakers(model):
            errors.append(f"unknown speaker: {speaker}")
        if not isclose(s.speed, 1.0):
            errors.append("speed does not apply to Gemini")
    elif tier_of(s.voice) == "other":
        errors.append(f"invalid classic voice shape: {s.voice}")
    if not 0.25 <= s.speed <= 4.0:
        errors.append("speed must be between 0.25 and 4.0")
    if len(s.style_prompt) > 200:
        errors.append("style_prompt must be at most 200 characters")
    if model is None and s.style_prompt:
        errors.append("style_prompt only applies to Gemini")
    errors.extend(validate_cast(s, s.cast))
    return errors


def gemini_cost_usd(model: str, chars: int, *, batch: bool, on: date | None = None) -> float:
    """Estimate Gemini audio output cost from characters and observed token ratio.

    Returns:
        Estimated USD.

    """
    price = _GEMINI_AUDIO_PRICE.get(model, 20.0)
    change = _GEMINI_AUDIO_PRICE_FROM.get(model)
    if change is not None and (on or datetime.now(tz=UTC).date()).isoformat() >= change[0]:
        price = change[1]
    return max(0, chars) / 1_000_000 * tokens_per_char(model) * price * (0.5 if batch else 1.0)


def estimate_cost_usd(s: VoiceSetting, chars: int, *, batch: bool) -> float:
    """Estimate list cost of a synthesis.

    Returns:
        Estimated USD.

    """
    tier = tier_of(s.voice)
    if tier in PRICES_PER_1M_CHARS:
        return max(0, chars) / 1_000_000 * PRICES_PER_1M_CHARS[tier]
    return gemini_cost_usd(tier, chars, batch=batch)


def chunk_text(content_text: str, min_step_bytes: int, max_step_bytes: int) -> list[str]:
    """Break text at sentence boundaries within a byte limit.

    Returns:
        Ordered chunks, each no larger than ``max_step_bytes``.

    """
    chunks: list[str] = []
    pos = 0
    while pos < len(content_text):
        remaining = content_text[pos:]
        if len(remaining.encode()) <= max_step_bytes:
            chunks.append(remaining)
            break
        max_chunk = remaining.encode()[:max_step_bytes].decode(errors="ignore")
        min_chars = len(remaining.encode()[:min_step_bytes].decode(errors="ignore"))
        match = re.search(r"(\r\n|\r|\n|\.)+\s+", max_chunk[min_chars:])
        end = min_chars + match.end() if match else len(max_chunk)
        chunks.append(remaining[:end])
        pos += end
    return chunks


class TtsClientLike(Protocol):
    """Small Cloud TTS request surface for offline tests."""

    def synthesize_speech(self, *, request: dict[str, object], retry: object, timeout: float) -> object:
        """Synthesize a single chunk."""
        ...


class _GoogleTtsAdapter:
    def __init__(self) -> None:
        self.client: texttospeech.TextToSpeechClient = texttospeech.TextToSpeechClient()

    def synthesize_speech(self, *, request: dict[str, object], retry: object, timeout: float) -> object:
        return self.client.synthesize_speech(request=request, retry=retry, timeout=timeout)  # pyright: ignore[reportUnknownMemberType]


class GeminiInteractionsLike(Protocol):
    """Small Gemini interactions surface for offline tests."""

    def create(
        self,
        *,
        model: str,
        input: str,  # noqa: A002
        response_modalities: list[str],
        generation_config: dict[str, object],
        store: bool,
    ) -> object:
        """Create a synchronous audio interaction."""
        ...


class GeminiClientLike(Protocol):
    """Small Gemini client surface for offline tests."""

    @property
    def interactions(self) -> GeminiInteractionsLike:
        """Interaction API."""
        ...


class _GeminiInteractionsAdapter:
    def __init__(self) -> None:
        """Create a client with this program's AI Studio key."""
        self.client: genai.Client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    def create(
        self,
        *,
        model: str,
        input: str,  # noqa: A002
        response_modalities: list[str],
        generation_config: dict[str, object],
        store: bool,
    ) -> object:
        """Forward a synchronous audio request.

        Returns:
            The complete interaction.

        """
        return self.client.interactions.create(
            model=model,
            input=input,
            response_modalities=response_modalities,
            generation_config=generation_config,
            store=store,
        )


class _GeminiAdapter:
    @property
    def interactions(self) -> GeminiInteractionsLike:
        """Return a minimal interaction API."""
        return _GeminiInteractionsAdapter()


def synthesize_gemini_sync(
    content_text: str, model: str, voice: str, style_prompt: str, client: GeminiClientLike | None = None
) -> list[AudioSegment]:
    """Synthesize chunks with synchronous AI Studio Gemini interactions.

    Returns:
        Ordered PCM audio segments.

    Raises:
        TypeError: If the service streamed instead of returning an interaction.
        TypeError: If an interaction lacks audio.

    """
    active = client or _GeminiAdapter()
    segments: list[AudioSegment] = []
    for index, chunk in enumerate(chunk_text(content_text, 8000, 12000), start=1):
        interaction = active.interactions.create(
            model=model,
            input=f"{style_prompt}\n\n{chunk}" if style_prompt else chunk,
            response_modalities=["audio"],
            generation_config={"speech_config": [{"voice": voice}]},
            store=False,
        )
        if not isinstance(interaction, Interaction):
            msg = f"Chunk {index}: expected a complete interaction, got a stream"
            raise TypeError(msg)
        audio = interaction.output_audio
        data = base64.b64decode(audio.data) if audio is not None and audio.data else None
        if not data:
            msg = f"Chunk {index}: no audio data in response"
            raise TypeError(msg)
        segments.append(AudioSegment(data=data, sample_width=2, frame_rate=24000, channels=1))
    return segments


def synthesize(
    text: str,
    s: VoiceSetting,
    *,
    tts_client: TtsClientLike | None = None,
    gemini_client: GeminiClientLike | None = None,
) -> list[AudioSegment]:
    """Synthesize text with the selected classic or Gemini voice.

    Returns:
        Ordered audio segments.

    Raises:
        ValueError: If the setting is invalid.
        TypeError: If a service response has the wrong shape.
        InvalidArgument: If Cloud TTS rejects a request unrelated to the effects profile.

    """
    errors = validate_setting(s)
    if errors:
        raise ValueError("; ".join(errors))
    voice, model = parse_voice(s.voice)
    if model is not None:
        return synthesize_gemini_sync(text, model, voice, s.style_prompt, gemini_client)
    active = tts_client or _GoogleTtsAdapter()
    language_code = "-".join(s.voice.split("-")[:2])
    segments: list[AudioSegment] = []
    for chunk in chunk_text(text, 3000, 5000):
        request: dict[str, object] = {
            "input": texttospeech.SynthesisInput(text=chunk),
            "voice": texttospeech.VoiceSelectionParams(language_code=language_code, name=s.voice),
            "audio_config": texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.MP3,
                effects_profile_id=["headphone-class-device"],
                speaking_rate=s.speed,
            ),
        }
        try:
            response = active.synthesize_speech(request=request, retry=TTS_RETRY, timeout=TTS_TIMEOUT)
        except InvalidArgument as exc:
            if "effects" not in str(exc).casefold():
                raise
            request["audio_config"] = texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.MP3,
                speaking_rate=s.speed,
            )
            response = active.synthesize_speech(request=request, retry=TTS_RETRY, timeout=TTS_TIMEOUT)
        data = getattr(response, "audio_content", None)
        if not isinstance(data, bytes):
            msg = "Cloud TTS response has no audio_content"
            raise TypeError(msg)
        segments.append(AudioSegment.from_mp3(io.BytesIO(data)))
    return segments
