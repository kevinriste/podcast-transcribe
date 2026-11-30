"""Offline checks for the voice catalog and settings."""

# ruff: noqa: S101

import base64
from datetime import date
from math import isclose
from typing import override
from unittest.mock import patch

from google.api_core.exceptions import InvalidArgument
from google.genai.interactions import Interaction
from pydub import AudioSegment

from podcast_shared import voices
from podcast_shared.voices import (
    PRICES_PER_1M_CHARS,
    VoiceSetting,
    clean_custom_style,
    estimate_cost_usd,
    synthesize,
    tier_of,
    validate_setting,
)


class FakeTts:
    """Record Google TTS requests without making network calls."""

    def __init__(self) -> None:
        """Start with no requests."""
        self.requests: list[dict[str, object]] = []

    def synthesize_speech(self, *, request: dict[str, object], retry: object, timeout: float) -> object:
        """Record a request and return a small fake MP3 payload.

        Returns:
            A fake response with audio bytes.

        """
        _ = (retry, timeout)
        self.requests.append(request.copy())
        return type("Response", (), {"audio_content": b"ID3"})()


def test_classic_request() -> None:
    """Pass the selected voice, locale and rate to Cloud TTS."""
    fake = FakeTts()
    with patch.object(AudioSegment, "from_mp3", return_value=AudioSegment.silent(duration=10)):
        _ = synthesize("Hello.", VoiceSetting("en-GB-Neural2-A", speed=1.25), tts_client=fake)
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert getattr(request["voice"], "name", None) == "en-GB-Neural2-A"
    assert getattr(request["voice"], "language_code", None) == "en-GB"
    rate = getattr(request["audio_config"], "speaking_rate", None)
    assert isinstance(rate, float)
    assert isclose(rate, 1.25)


def test_long_text_chunks() -> None:
    """Keep classic request text within the 5,000 byte Cloud TTS limit."""
    fake = FakeTts()
    with patch.object(AudioSegment, "from_mp3", return_value=AudioSegment.silent(duration=10)):
        _ = synthesize("A sentence. " * 1000, VoiceSetting("en-US-Wavenet-F"), tts_client=fake)
    assert len(fake.requests) > 1
    texts = [getattr(request.get("input"), "text", None) for request in fake.requests]
    assert all(isinstance(value, str) and len(value.encode()) <= 5000 for value in texts)


def test_effects_profile_fallback() -> None:
    """Retry a classic voice without effects if its tier rejects the profile."""

    class RejectEffects(FakeTts):
        @override
        def synthesize_speech(self, *, request: dict[str, object], retry: object, timeout: float) -> object:
            response = super().synthesize_speech(request=request, retry=retry, timeout=timeout)
            if len(self.requests) == 1:
                msg = "effects profile unsupported"
                raise InvalidArgument(msg)
            return response

    fake = RejectEffects()
    with patch.object(AudioSegment, "from_mp3", return_value=AudioSegment.silent(duration=10)):
        _ = synthesize("Hello.", VoiceSetting("en-US-Chirp3-HD-Charon"), tts_client=fake)
    assert len(fake.requests) == 2
    first_config = fake.requests[0]["audio_config"]
    second_config = fake.requests[1]["audio_config"]
    assert getattr(first_config, "effects_profile_id", None)
    assert not getattr(second_config, "effects_profile_id", None)


class FakeInteractions:
    """Record Gemini requests and return a complete fake interaction."""

    def __init__(self) -> None:
        """Start with no calls."""
        self.calls: list[tuple[str, str]] = []

    def create(
        self,
        *,
        model: str,
        input: str,  # noqa: A002
        response_modalities: list[str],
        generation_config: dict[str, object],
        store: bool,
    ) -> object:
        """Return one frame of fake PCM.

        Returns:
            A complete interaction with audio.

        """
        _ = (response_modalities, generation_config, store)
        self.calls.append((model, input))
        return Interaction.model_validate(
            {"status": "completed", "output_audio": {"data": base64.b64encode(b"\0\0").decode()}}
        )


class FakeGemini:
    """Provide fake interactions to the synthesis path."""

    def __init__(self) -> None:
        """Create a fake interaction surface."""
        self._interactions: FakeInteractions = FakeInteractions()

    @property
    def interactions(self) -> FakeInteractions:
        """Return the recording interaction surface."""
        return self._interactions


def test_gemini_prepends_style() -> None:
    """Pass model and director's note before the spoken text."""
    fake = FakeGemini()
    _ = synthesize(
        "Hello.",
        VoiceSetting("gemini-3.1-flash-tts-preview:Kore", style_prompt="calm, warm and unhurried"),
        gemini_client=fake,
    )
    assert fake.interactions.calls == [("gemini-3.1-flash-tts-preview", "calm, warm and unhurried\n\nHello.")]


def test_voice_catalog() -> None:
    """Classify classic and Gemini voice ids."""
    assert tier_of("en-US-Chirp3-HD-Charon") == "chirp3-hd"
    assert tier_of("en-GB-Neural2-A") == "neural2"
    assert tier_of("en-US-Wavenet-F") == "wavenet"
    assert tier_of("gemini-3.1-flash-tts-preview:Kore") == "gemini-3.1-flash-tts-preview"
    assert tier_of("Kore") == "other"


def test_validation_and_cost() -> None:
    """Reject invalid controls and estimate classic list cost."""
    assert any("speed" in error for error in validate_setting(VoiceSetting("en-US-Wavenet-F", speed=5.0)))
    assert any("speaker" in error for error in validate_setting(VoiceSetting("gemini-3.1-flash-tts-preview:Nobody")))
    assert validate_setting(VoiceSetting("en-US-Wavenet-F", style_prompt="x" * 201))
    assert clean_custom_style("  a \n b  ") == "a b"
    assert estimate_cost_usd(VoiceSetting("en-US-Wavenet-F"), 1_000_000, batch=False) == PRICES_PER_1M_CHARS["wavenet"]


def test_observed_gemini_ratio() -> None:
    """Too few sampled chars keep the measured default; enough samples switch to 25 tokens/s over chars."""
    model = "gemini-test-ratio-tts"
    assert voices.tokens_per_char(model) == voices.AUDIO_TOKENS_PER_CHAR
    voices.record_gemini_sample(model, 1000, 60.0)
    assert voices.tokens_per_char(model) == voices.AUDIO_TOKENS_PER_CHAR
    voices.record_gemini_sample(model, 1000, 60.0)
    expected = 120 * voices.GEMINI_AUDIO_TOKENS_PER_SECOND / 2000
    assert abs(voices.tokens_per_char(model) - expected) < 1e-9
    voices.record_gemini_sample(model, 0, 10.0)  # ignored
    assert abs(voices.tokens_per_char(model) - expected) < 1e-9


def test_gemini_38_prices() -> None:
    """3.8 models are offered and priced; Flash doubles from 2027-01-01."""
    assert "gemini-3.8-flash-tts" in voices.GEMINI_MODELS
    assert "gemini-3.8-flash-lite-tts" in voices.GEMINI_MODELS
    ratio = voices.tokens_per_char("gemini-3.8-flash-tts")
    december, january = date(2026, 12, 1), date(2027, 1, 1)
    cost = voices.gemini_cost_usd
    assert abs(cost("gemini-3.8-flash-tts", 1_000_000, batch=False, on=december) - 9.0 * ratio) < 1e-9
    assert abs(cost("gemini-3.8-flash-tts", 1_000_000, batch=True, on=january) - 9.0 * ratio) < 1e-9


def test_catalog_speakers_per_model() -> None:
    """3.8 models accept the whole catalog; older models keep the original 30 speakers."""
    assert set(voices.GEMINI_SPEAKERS) <= set(voices.gemini_speakers("gemini-3.8-flash-tts"))
    assert "Storyteller 1" in voices.gemini_speakers("gemini-3.8-flash-lite-tts")
    assert voices.gemini_speakers("gemini-3.1-flash-tts-preview") == voices.GEMINI_SPEAKERS
    assert voices.validate_setting(voices.VoiceSetting("gemini-3.8-flash-tts:Storyteller 1")) == []
    assert voices.validate_setting(voices.VoiceSetting("gemini-3.8-flash-tts:Kore")) == []
    assert voices.validate_setting(voices.VoiceSetting("gemini-3.1-flash-tts-preview:Storyteller 1")) == [
        "unknown speaker: Storyteller 1"
    ]


def test_cast_validation() -> None:
    """Cast voices must share the narrator's engine, and a Gemini cast its model."""
    classic = voices.VoiceSetting("en-US-Chirp3-HD-Charon")
    gemini = voices.VoiceSetting("gemini-3.8-flash-tts:Kore")
    assert voices.validate_cast(classic, voices.Cast("en-US-Wavenet-B", ["en-US-Chirp3-HD-Puck"])) == []
    assert voices.validate_cast(gemini, voices.Cast("gemini-3.8-flash-tts:Storyteller 1")) == []
    assert voices.validate_cast(classic, voices.Cast("gemini-3.8-flash-tts:Kore")) == [
        "cast.asides: gemini-3.8-flash-tts:Kore is not a classic voice id (the narrator is a classic voice)"
    ]
    assert voices.validate_cast(gemini, voices.Cast(quotes=["gemini-3.1-flash-tts-preview:Puck"])) == [
        "cast.quotes[0]: gemini-3.1-flash-tts-preview:Puck must be a gemini-3.8-flash-tts speaker, like the narrator"
    ]
    assert voices.validate_cast(gemini, voices.Cast(quotes=["en-US-Wavenet-B"])) != []
    assert voices.validate_cast(gemini, voices.Cast("gemini-3.8-flash-tts:Nobody")) == [
        "cast.asides: unknown speaker Nobody for gemini-3.8-flash-tts"
    ]
    assert voices.validate_cast(classic, voices.Cast(quotes=["en-US-Wavenet-A"] * 7)) == [
        "cast.quotes allows at most 6 voices"
    ]
    assert voices.parse_cast(None) == (voices.Cast(), [])
    assert voices.parse_cast({"asides": "en-US-Wavenet-B", "quotes": ["en-US-Wavenet-A"]}) == (
        voices.Cast("en-US-Wavenet-B", ["en-US-Wavenet-A"]),
        [],
    )
    assert voices.parse_cast({"quote": []})[1] == ["cast: unknown keys quote"]
    assert voices.parse_cast("x")[1] == ["cast must be a mapping"]
    assert not voices.Cast()


if __name__ == "__main__":
    test_voice_catalog()
    test_validation_and_cost()
    test_classic_request()
    test_long_text_chunks()
    test_effects_profile_fallback()
    test_gemini_prepends_style()
    test_observed_gemini_ratio()
    test_gemini_38_prices()
    test_catalog_speakers_per_model()
    test_cast_validation()
