"""Render one text file with a chosen voice into the podcast feed.

An on-demand audition tool: synthesizes synchronously (standard pricing, ~2x
batch — pennies for a single article) so the result is immediate, and annotates
the output filename and ID3 title with the engine and voice so the episode is
distinguishable from the regular render in the feed.

Usage (from text-to-speech/):
    uv run python3 audition.py "../prepare-text/text-input-cleaned-archive/<file>.txt"
        --engine gemini-3.1-flash --voice Callirrhoe
"""

import argparse
import logging
import pathlib

from podcast_shared import VoiceSetting, split_intro, split_metadata
from podcast_shared.voices import parse_voice, synthesize, tier_of

from multivoice import strip_markers
from text_to_speech import (
    GEMINI_TTS_MODELS,
    finalize_episode,
    join_segments,
    with_listening_time,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def audition_file(path: pathlib.Path, s: VoiceSetting) -> pathlib.Path:
    """Render and publish an annotated full episode.

    Returns:
        The published MP3 path.

    Raises:
        ValueError: If the text file has no spoken content.

    """
    metadata, content_text = split_metadata(path.read_text(encoding="utf-8"))
    if not content_text:
        msg = f"{path.name} has no content"
        raise ValueError(msg)
    raw_intro, raw_body = split_intro(content_text)
    intro, body = strip_markers(raw_intro), strip_markers(raw_body)
    segments = with_listening_time(
        synthesize(intro, s),
        synthesize(body, s),
        lambda phrase: join_segments(synthesize(phrase, s)),
    )
    clean_content = "\n\n".join(part for part in (intro, body) if part)
    voice_name, _ = parse_voice(s.voice)
    return finalize_episode(path.stem, metadata, clean_content, segments, annotation=f"{tier_of(s.voice)} {voice_name}")


def main() -> None:
    """Parse arguments, synthesize the file, and publish the annotated episode."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("input_file", help="text file with META_ headers (e.g. from text-input-cleaned-archive)")
    _ = parser.add_argument("--engine", choices=sorted(GEMINI_TTS_MODELS), help="legacy Gemini engine alias")
    _ = parser.add_argument("--voice", default="Callirrhoe", help="classic voice id or Gemini model:speaker id")
    _ = parser.add_argument("--style-prompt", default="", help="optional director's note prepended to each chunk")
    _ = parser.add_argument("--speed", type=float, default=1.0, help="classic speaking rate, 0.25 to 4.0")
    args = parser.parse_args()
    input_file = str(args.input_file)  # pyright: ignore[reportAny]
    engine = str(args.engine) if args.engine is not None else "gemini-3.1-flash"  # pyright: ignore[reportAny]
    voice = str(args.voice)  # pyright: ignore[reportAny]
    style_prompt = str(args.style_prompt)  # pyright: ignore[reportAny]
    speed = float(args.speed)  # pyright: ignore[reportAny]
    voice_id = voice if ":" in voice or tier_of(voice) != "other" else f"{GEMINI_TTS_MODELS[engine]}:{voice}"
    _ = audition_file(pathlib.Path(input_file), VoiceSetting(voice_id, style_prompt, speed))


if __name__ == "__main__":
    main()
