"""Per-rule cast voices: parsing, classic multi-voice and Gemini batch runs."""

# ruff: noqa: S101

import json
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from google.genai import types as genai_types
from podcast_shared import ASIDE_MARKER, BLOCKQUOTE_MARKER, Cast, is_json_array, is_json_object
from pydub import AudioSegment

import text_to_speech as tts
from multivoice import PAUSE_MS
from text_to_speech import NarratorRule, load_narrator_config

GEMINI = "gemini-3.8-flash-tts"


def _load(text: str) -> tuple[NarratorRule, list[NarratorRule]]:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "narrators.yaml"
        _ = path.write_text(text, encoding="utf-8")
        return load_narrator_config(path)


def test_cast_parsing() -> None:
    """Read a cast and reject one that mixes engines."""
    default, _ = _load(
        "default:\n  voice: en-US-Chirp3-HD-Charon\n  cast:\n    asides: en-US-Chirp3-HD-Kore\n    quotes: [en-US-Wavenet-A, en-US-Wavenet-C]\n"
    )
    assert default.cast == Cast("en-US-Chirp3-HD-Kore", ["en-US-Wavenet-A", "en-US-Wavenet-C"])
    _, rules = _load(
        f"narrators:\n  - match_from: X\n    voice: {GEMINI}:Kore\n    cast:\n      asides: {GEMINI}:Arlo\n"
    )
    assert rules[0].cast.asides == f"{GEMINI}:Arlo"
    error = ""
    try:
        _ = _load(f"default:\n  voice: {GEMINI}:Kore\n  cast:\n    asides: en-US-Wavenet-B\n")
    except ValueError as exc:
        error = str(exc)
    assert "default: cast.asides" in error


def test_gemini_cast_runs() -> None:
    """Speakers follow the cast; neighbours sharing a speaker merge; unset roles stay with the narrator."""
    plan = [("Intro text.", "NARRATOR"), ("A quote.", "A quote."), ("Footnote 1: x", "ASIDE"), ("More.", "NARRATOR")]
    runs = tts.gemini_cast_runs(plan, "Kore", Cast(f"{GEMINI}:Arlo"))
    assert runs == [("Intro text.\nA quote.", "Kore"), ("Footnote 1: x", "Arlo"), ("More.", "Kore")]
    runs = tts.gemini_cast_runs(plan, "Kore", Cast(quotes=[f"{GEMINI}:Puck"]))
    assert [speaker for _, speaker in runs] == ["Kore", "Puck", "Kore"]


@dataclass(slots=True)
class _FakeBatches:
    src: list[genai_types.InlinedRequest] = field(default_factory=list)

    def create(
        self, *, model: str, src: list[genai_types.InlinedRequest], config: genai_types.CreateBatchJobConfig
    ) -> SimpleNamespace:
        _ = model, config
        self.src = src
        return SimpleNamespace(name="batches/1")


@dataclass(slots=True)
class _FakeClient:
    batches: _FakeBatches = field(default_factory=_FakeBatches)


def _request_voice(request: genai_types.InlinedRequest) -> str:
    speech = request.config.speech_config if request.config else None
    voice = speech.voice_config if isinstance(speech, genai_types.SpeechConfig) else None
    prebuilt = voice.prebuilt_voice_config if voice else None
    return (prebuilt.voice_name if prebuilt else None) or ""


def _request_text(request: genai_types.InlinedRequest) -> str:
    dumped: object = json.loads(request.model_dump_json())  # pyright: ignore[reportAny]
    contents = dumped.get("contents") if is_json_object(dumped) else None
    first = contents[0] if is_json_array(contents) and contents else None
    parts = first.get("parts") if is_json_object(first) else None
    part = parts[0] if is_json_array(parts) and parts else None
    text = part.get("text") if is_json_object(part) else None
    return text if isinstance(text, str) else ""


def test_gemini_batch_with_cast() -> None:
    """One batch, a voice per chunk, the style prompt on narrator chunks only, voices saved in the state."""
    rule = NarratorRule("", "gemini", f"{GEMINI}:Kore", "calm")
    rule.cast = Cast(f"{GEMINI}:Arlo")
    plan = [("Body text.", "NARRATOR"), ("Footnote 1: a note.", "ASIDE")]
    client = _FakeClient()
    with TemporaryDirectory() as directory:
        source = Path(directory) / "post.txt"
        _ = source.write_text("x", encoding="utf-8")
        with (
            patch.object(tts, "get_gemini_client", return_value=client),
            patch.object(tts, "batch_pending_dir", str(Path(directory) / "pending")),
        ):
            tts.submit_gemini_batch(source, "By Someone.", "unused", rule, plan)
        state: object = json.loads((Path(directory) / "pending" / "post.json").read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
    assert [_request_voice(r) for r in client.batches.src] == ["Kore", "Kore", "Arlo"]
    assert [_request_text(r) for r in client.batches.src] == [
        "calm\n\nBy Someone.",
        "calm\n\nBody text.",
        "Footnote 1: a note.",
    ]
    assert is_json_object(state)
    assert state.get("chunk_voices") == ["Kore", "Kore", "Arlo"]
    assert state.get("voice") == "Kore"


def test_voice_change_pauses() -> None:
    """Pause only where the speaker changes; old states without voices are untouched."""
    one = AudioSegment.silent(duration=100)
    out = tts.with_voice_change_pauses([one, one, one], ["Kore", "Kore", "Arlo"])
    assert [len(s) for s in out] == [100, 100, PAUSE_MS, 100]
    assert tts.with_voice_change_pauses([one, one], []) == [one, one]


def test_classic_cast_overrides_pool() -> None:
    """A classic narrator's cast replaces the automatic quote pool and the global aside voice."""
    rule = NarratorRule("", "google", "en-US-Chirp3-HD-Charon", "")
    rule.cast = Cast("en-US-Chirp3-HD-Kore", ["en-US-Wavenet-A"])
    body = f"Own words.\n{BLOCKQUOTE_MARKER}Quoted.\n{ASIDE_MARKER}Footnote 1: x"
    seen: list[tuple[str, list[str], str]] = []

    def fake_render(
        plan: list[tuple[str, str]], narrator: str, pool: list[str], aside: str = "", speed: float = 1.0
    ) -> list[AudioSegment]:
        _ = plan, speed
        seen.append((narrator, pool, aside))
        return [AudioSegment.silent(duration=10)]

    with TemporaryDirectory() as directory:
        source = Path(directory) / "post.txt"
        _ = source.write_text(f"META_FROM: X\n\n{body}", encoding="utf-8")
        with (
            patch.object(tts, "render_utterances", fake_render),
            patch.object(tts, "resolve_narrator", return_value=rule),
            patch.object(tts, "finalize_episode", return_value=None),
            patch.object(tts, "load_comment_voices", return_value=("x", ["en-US-Chirp3-HD-Puck"] * 4, "y")),
        ):
            tts.text_to_speech(source, [])
    assert seen
    assert seen[0] == ("en-US-Chirp3-HD-Charon", ["en-US-Wavenet-A"], "en-US-Chirp3-HD-Kore")


if __name__ == "__main__":
    test_cast_parsing()
    test_gemini_cast_runs()
    test_gemini_batch_with_cast()
    test_voice_change_pauses()
    test_classic_cast_overrides_pool()
