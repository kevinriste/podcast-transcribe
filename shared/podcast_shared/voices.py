"""Voice ids, settings, and list-price estimates for podcast narration."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from math import isclose
from typing import Protocol

CLASSIC_TIERS = ("standard", "wavenet", "neural2", "studio", "chirp-hd", "chirp3-hd")
GEMINI_MODELS = {
    "gemini-2.5-flash-preview-tts": "Gemini 2.5 Flash",
    "gemini-2.5-pro-preview-tts": "Gemini 2.5 Pro",
    "gemini-3.1-flash-tts-preview": "Gemini 3.1 Flash",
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
# Audio tokens per character: provisional 1.8 ratio, derived from the pipeline's
# stats/YYYY-MM-DD.json audio_tokens/audio_seconds and a spoken-text character rate.
# Stats currently record audio tokens but not source character counts, so this is an estimate.
AUDIO_TOKENS_PER_CHAR = 1.8
# AI Studio Gemini TTS audio output list price per 1M tokens, 2026-11-29.
_GEMINI_AUDIO_PRICE = {
    "gemini-2.5-flash-preview-tts": 10.0,
    "gemini-2.5-pro-preview-tts": 20.0,
    "gemini-3.1-flash-tts-preview": 20.0,
}
_CLASSIC = re.compile(r"^([a-z]{2,3})-([A-Za-z0-9]{2,4})-(.+)$")
_TIERS = ("chirp3-hd", "chirp-hd", "standard", "wavenet", "neural2", "studio", "polyglot")


@dataclass(slots=True)
class VoiceSetting:
    """A narrator voice and its applicable controls."""

    voice: str
    style_prompt: str = ""
    speed: float = 1.0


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
    """List seeded and AI Studio-listed TTS models, excluding Enterprise-only ids.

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
            if "tts" in model_id and not model_id.startswith("gemini-3.8-"):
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
        if "tts" not in model or model.startswith("gemini-3.8-"):
            errors.append(f"unsupported Gemini model: {model}")
        if speaker not in GEMINI_SPEAKERS:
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
    return errors


def gemini_cost_usd(model: str, chars: int, *, batch: bool) -> float:
    """Estimate Gemini audio output cost from characters and observed token ratio.

    Returns:
        Estimated USD.

    """
    price = _GEMINI_AUDIO_PRICE.get(model, 20.0)
    return max(0, chars) / 1_000_000 * AUDIO_TOKENS_PER_CHAR * price * (0.5 if batch else 1.0)


def estimate_cost_usd(s: VoiceSetting, chars: int, *, batch: bool) -> float:
    """Estimate list cost of a synthesis.

    Returns:
        Estimated USD.

    """
    tier = tier_of(s.voice)
    if tier in PRICES_PER_1M_CHARS:
        return max(0, chars) / 1_000_000 * PRICES_PER_1M_CHARS[tier]
    return gemini_cost_usd(tier, chars, batch=batch)
