"""Preview and full-render orchestration checks without live synthesis."""

# ruff: file-ignore[assert]

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from podcast_shared import ASIDE_MARKER, BLOCKQUOTE_MARKER, Cast, VoiceSetting
from pydub import AudioSegment

import render
from archive_index import Post


def _post(root: Path, text: str) -> Post:
    path = root / "20261129-120000-Example.txt"
    _ = path.write_text(f"META_FROM: Example\nMETA_TITLE: First\n\n{text}", encoding="utf-8")
    return Post(path, "20261129-120000", "First", "Example", len(text), datetime(2026, 11, 29, tzinfo=UTC))


def test_preview_text_cuts_at_sentence() -> None:
    """Keep intro and end the body at a sentence within the limit."""
    with TemporaryDirectory() as directory:
        post = _post(Path(directory), "Example. First.\n\n" + "A sentence. " * 400)
        result = render.preview_text(post)
        assert result.startswith("Example. First.")
        assert result.endswith(".")
        assert len(result) <= 2_100


def test_preview_cache_hit_skips_synthesis() -> None:
    """A repeat preview costs zero and never calls the synthesis fake twice."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        post = _post(root, "Example. First.\n\nHello world.")
        calls = 0

        def fake_synth(text: str, setting: VoiceSetting) -> list[AudioSegment]:
            nonlocal calls
            _ = (text, setting)
            calls += 1
            return [AudioSegment.silent(duration=100)]

        first = render.render_preview(post, VoiceSetting("en-US-Wavenet-F"), root / "cache", synth=fake_synth)
        second = render.render_preview(post, VoiceSetting("en-US-Wavenet-F"), root / "cache", synth=fake_synth)
        assert calls == 1
        assert first.mp3 == second.mp3
        assert second.cached is True
        assert second.cost_usd == 0


def test_preview_key_changes_with_speed() -> None:
    """Speed changes invalidate the cached render."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        post = _post(root, "Example. First.\n\nHello world.")

        def fake_synth(text: str, setting: VoiceSetting) -> list[AudioSegment]:
            _ = (text, setting)
            return [AudioSegment.silent(duration=100)]

        first = render.render_preview(post, VoiceSetting("en-US-Wavenet-F"), root / "cache", synth=fake_synth)
        second = render.render_preview(
            post, VoiceSetting("en-US-Wavenet-F", speed=1.2), root / "cache", synth=fake_synth
        )
        assert first.key != second.key


def test_full_render_single_flight() -> None:
    """A second request while one render is active receives the same job id."""
    with TemporaryDirectory() as directory:
        post = _post(Path(directory), "Example. First.\n\nHello world.")
        started = threading.Event()
        release = threading.Event()

        def fake_audition(path: Path, setting: VoiceSetting) -> Path:
            _ = (path, setting)
            started.set()
            assert release.wait(timeout=5)
            return Path(directory) / "rendered.mp3"

        with patch.object(render, "audition_file", side_effect=fake_audition):
            first = render.start_full_render(post, VoiceSetting("en-US-Wavenet-F"))
            assert started.wait(timeout=5)
            second = render.start_full_render(post, VoiceSetting("en-US-Wavenet-F"))
            assert first == second
            release.set()


def test_gemini_preview_records_token_sample() -> None:
    """A Gemini preview persists (chars, seconds) and a fresh load feeds the shared ratio."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        post = _post(root, "Example. First.\n\nHello world.")
        model = "gemini-3.1-flash-tts-preview"

        def fake_synth(text: str, setting: VoiceSetting) -> list[AudioSegment]:
            _ = (text, setting)
            return [AudioSegment.silent(duration=2000)]

        preview = render.render_preview(post, VoiceSetting(f"{model}:Kore"), root / "cache", synth=fake_synth)
        saved = json.loads((root / "cache" / render.SAMPLES_FILE).read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
        assert saved[model]["chars"] >= preview.chars  # earlier loads in this process may add to it
        assert saved[model]["seconds"] >= 2.0


def test_cast_preview_reads_marked_passages_in_cast_voices() -> None:
    """A cast preview starts near the first marker and gives each role its voice, with no style on the cast."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        body = (
            "Example. First.\n\n"
            + "Filler. " * 400
            + f"\nLead in.\n{BLOCKQUOTE_MARKER}Quoted words.\n{ASIDE_MARKER}Footnote 1: x."
        )
        post = _post(root, body)
        seen: list[tuple[str, str, str]] = []

        def fake_synth(text: str, setting: VoiceSetting) -> list[AudioSegment]:
            seen.append((text, setting.voice, setting.style_prompt))
            return [AudioSegment.silent(duration=50)]

        setting = VoiceSetting("m:Kore", "calm", cast=Cast("m:Arlo", ["m:Puck"]))
        result = render.render_preview(post, setting, root / "cache", synth=fake_synth)
        assert ("Quoted words.", "m:Puck", "") in seen
        assert ("Footnote 1: x.", "m:Arlo", "") in seen
        assert all(style == "calm" for _, voice, style in seen if voice == "m:Kore")
        assert "Filler. Filler." not in " ".join(text for text, _, _ in seen)
        assert BLOCKQUOTE_MARKER.strip() not in " ".join(text for text, _, _ in seen)
        assert result.cached is False


def test_cast_sample_text() -> None:
    """Use the post's own footnote or quote, else a stock sentence."""
    with TemporaryDirectory() as directory:
        post = _post(Path(directory), f"Intro.\n{ASIDE_MARKER}Footnote 2: real note.\n{BLOCKQUOTE_MARKER}A real quote.")
        assert render.cast_sample_text(post, "asides") == "Footnote 2: real note."
        assert render.cast_sample_text(post, "quotes") == "A real quote."
        assert render.cast_sample_text(None, "asides") == render.CAST_FALLBACK["asides"]


if __name__ == "__main__":
    test_preview_text_cuts_at_sentence()
    test_preview_cache_hit_skips_synthesis()
    test_preview_key_changes_with_speed()
    test_full_render_single_flight()
    test_gemini_preview_records_token_sample()
    test_cast_preview_reads_marked_passages_in_cast_voices()
    test_cast_sample_text()
