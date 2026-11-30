# ruff: file-ignore[assert]
"""Offline checks for voice discovery classification and reporting."""

from discover_voices import (
    CatalogVoice,
    ModelInfo,
    audio_seconds,
    classify_models,
    group_tiers,
    is_speech_model,
    new_catalog_voices,
    pricing_gaps,
    render_catalog_module,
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


def test_catalog_voices() -> None:
    """List catalog voices we do not offer, grouped by persona in the report."""
    found = [CatalogVoice("Kore"), CatalogVoice("Zed", persona="Narrator"), CatalogVoice("Arlo", persona="Narrator")]
    extra = new_catalog_voices(found, {"Kore"})
    assert [v.name for v in extra] == ["Arlo", "Zed"]
    report = render_report([], [], probed=False, extra_voices=extra)
    assert "- Narrator (2): Arlo, Zed" in report
    assert "2 catalog voices are missing from gemini_voices.py" in report


def test_catalog_module() -> None:
    """The emitted module compiles and lists the voices by name with their labels."""
    zed = CatalogVoice("Zed", persona="Narrator", gender="male", pitch="low", description="It's warm.")
    source = render_catalog_module([zed, CatalogVoice("Arlo")])
    _ = compile(source, "gemini_voices.py", "exec")
    assert source.index("GeminiVoice('Arlo'") < source.index("GeminiVoice('Zed'")
    assert "GeminiVoice('Zed', 'Narrator', 'male', 'low', \"It's warm.\")" in source


if __name__ == "__main__":
    test_classification()
    test_tiers_and_gaps()
    test_pcm_duration()
    test_catalog_voices()
    test_catalog_module()
