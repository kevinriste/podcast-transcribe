"""Narrator config compatibility and new voice-rule checks."""

# ruff: noqa: S101

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from podcast_shared import VoiceSetting
from pydub import AudioSegment

import text_to_speech as tts
from text_to_speech import NarratorRule, load_narrator_config, resolve_narrator


def _load(text: str) -> tuple[NarratorRule, list[NarratorRule]]:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "narrators.yaml"
        _ = path.write_text(text, encoding="utf-8")
        return load_narrator_config(path)


def test_old_forms_unchanged() -> None:
    """Keep legacy engine and speaker settings."""
    default, rules = _load(
        "default_voice: Sulafat\nnarrators:\n  - match_from: Example\n    engine: gemini-flash\n    voice: Kore\n    style_prompt: calm\n"
    )
    assert default.engine == "wavenet"
    assert default.voice == "en-US-Wavenet-F"
    assert rules[0].engine == "gemini-flash"
    assert rules[0].voice == "Kore"
    assert rules[0].style_prompt == "calm"


def test_new_rules() -> None:
    """Read classic rates, Gemini ids, and the default block."""
    default, rules = _load(
        "default:\n  voice: en-US-Chirp3-HD-Charon\n  speed: 1.1\nnarrators:\n  - match_from: Example\n    voice: gemini-3.1-flash-tts-preview:Kore\n"
    )
    assert default.engine == "google"
    assert default.setting.speed == 1.1
    assert rules[0].engine == "gemini-3.1-flash"
    assert resolve_narrator({"from": "Unmatched"}, rules, default).setting.voice == "en-US-Chirp3-HD-Charon"


def test_strict_errors() -> None:
    """Report every invalid setting in one exception."""
    error = ""
    try:
        _ = _load("narrators:\n  - match_from: Example\n    voice: en-US-Chirp3-HD-Nobodyy\n    speed: fast\n")
    except ValueError as exc:
        error = str(exc)
    assert "speed" in error
    assert "Nobodyy" in error


def test_classic_rule_dispatches_synthesize() -> None:
    """A classic rule uses the shared entry point and consumes the text file."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "20261129-120000-Example.txt"
        _ = path.write_text("META_FROM: Example\nMETA_TITLE: Test\n\nExample. Test.\n\nHello.", encoding="utf-8")
        rule = NarratorRule("Example", "google", "en-US-Chirp3-HD-Charon", "", 1.1)
        seen: list[VoiceSetting] = []

        def fake_synth(text: str, setting: VoiceSetting) -> list[AudioSegment]:
            seen.append(setting)
            return [AudioSegment.silent(duration=100)] if text else []

        with patch.object(tts, "synthesize", side_effect=fake_synth), patch.object(tts, "finalize_episode"):
            tts.text_to_speech(path, [rule])
        assert seen
        assert seen[0].voice == "en-US-Chirp3-HD-Charon"
        assert not path.exists()


if __name__ == "__main__":
    test_old_forms_unchanged()
    test_new_rules()
    test_strict_errors()
    test_classic_rule_dispatches_synthesize()
