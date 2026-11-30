# ruff: file-ignore[assert]
"""Offline checks for voice discovery classification and reporting."""

from discover_voices import (
    ModelInfo,
    audio_seconds,
    classify_models,
    group_tiers,
    is_speech_model,
    pricing_gaps,
    render_report,
)


def test_classification() -> None:
    """Mark new, known, and missing catalog models."""
    rows = classify_models([ModelInfo("known"), ModelInfo("new")], {"known", "gone"})
    assert [(row.name, row.status) for row in rows] == [("gone", "GONE"), ("known", "KNOWN"), ("new", "NEW")]
    assert is_speech_model("sample-tts", "", [])
    assert is_speech_model("sample", "Audio output modality", [])
    assert not is_speech_model("gemini-text", "Text only", [])


def test_tiers_and_gaps() -> None:
    """Count locales and flag unpriced offerings."""
    tiers = group_tiers(
        [
            ("en-US-Wavenet-A", "en-US"),
            ("en-US-Wavenet-B", "en-US"),
            ("en-GB-Chirp4-HD-A", "en-GB"),
            ("Achernar", "en-US"),
        ]
    )
    assert [(row.name, row.locales) for row in tiers] == [
        ("chirp4-hd", {"en-GB": 1}),
        ("wavenet", {"en-US": 2}),
    ]
    models = classify_models([ModelInfo("gemini-future-tts")], set())
    assert pricing_gaps(models, tiers) == ["Gemini gemini-future-tts", "Cloud chirp4-hd"]
    report = render_report(models, tiers, probed=False)
    assert "NEW gemini-future-tts" in report
    assert "chirp4-hd (NEW TIER, UNPRICED)" in report
    assert "Add gemini-future-tts to GEMINI_MODELS" in report


def test_pcm_duration() -> None:
    """Read raw PCM length from the sample rate in the MIME type, defaulting to 24 kHz."""
    one_second_24k = bytes(48000)
    assert abs((audio_seconds(one_second_24k, "audio/L16;codec=pcm;rate=24000") or 0) - 1.0) < 1e-9
    assert abs((audio_seconds(one_second_24k, "audio/pcm;rate=48000") or 0) - 0.5) < 1e-9
    assert abs((audio_seconds(one_second_24k, "") or 0) - 1.0) < 1e-9
    assert audio_seconds(one_second_24k, "audio/mpeg") is None


if __name__ == "__main__":
    test_classification()
    test_tiers_and_gaps()
    test_pcm_duration()
