"""Offline checks for the voice catalog and settings."""

# ruff: noqa: S101

from podcast_shared.voices import (
    PRICES_PER_1M_CHARS,
    VoiceSetting,
    clean_custom_style,
    estimate_cost_usd,
    tier_of,
    validate_setting,
)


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


if __name__ == "__main__":
    test_voice_catalog()
    test_validation_and_cost()
