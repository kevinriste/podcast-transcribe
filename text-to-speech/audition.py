"""Render one text file with a chosen Gemini TTS model + voice into the podcast feed.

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

from podcast_shared import split_intro, split_metadata
from podcast_shared.voices import synthesize_gemini_sync

from text_to_speech import (
    GEMINI_TTS_MODELS,
    finalize_episode,
    join_segments,
    with_listening_time,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def main() -> None:
    """Parse arguments, synthesize the file, and publish the annotated episode.

    Raises:
        SystemExit: If the input file has no content after its metadata header.

    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("input_file", help="text file with META_ headers (e.g. from text-input-cleaned-archive)")
    _ = parser.add_argument("--engine", choices=sorted(GEMINI_TTS_MODELS), default="gemini-3.1-flash")
    _ = parser.add_argument("--voice", default="Callirrhoe", help="Gemini prebuilt voice name")
    _ = parser.add_argument("--style-prompt", default="", help="optional director's note prepended to each chunk")
    args = parser.parse_args()
    input_file = str(args.input_file)  # pyright: ignore[reportAny]
    engine = str(args.engine)  # pyright: ignore[reportAny]
    voice = str(args.voice)  # pyright: ignore[reportAny]
    style_prompt = str(args.style_prompt)  # pyright: ignore[reportAny]

    input_path = pathlib.Path(input_file)
    metadata, content_text = split_metadata(input_path.read_text(encoding="utf-8"))
    if not content_text:
        msg = f"{input_path.name} has no content"
        raise SystemExit(msg)
    intro, body = split_intro(content_text)
    model = GEMINI_TTS_MODELS[engine]
    segments = with_listening_time(
        synthesize_gemini_sync(intro, model, voice, style_prompt),
        synthesize_gemini_sync(body, model, voice, style_prompt),
        lambda phrase: join_segments(synthesize_gemini_sync(phrase, model, voice, style_prompt)),
    )
    clean_content = "\n\n".join(part for part in (intro, body) if part)
    finalize_episode(input_path.stem, metadata, clean_content, segments, annotation=f"{engine} {voice}")


if __name__ == "__main__":
    main()
