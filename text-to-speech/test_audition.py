"""Offline audition annotation and output checks."""

# ruff: noqa: S101

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from podcast_shared import VoiceSetting
from pydub import AudioSegment

import audition


def test_audition_file_annotates() -> None:
    """Pass a tier and full voice id annotation to the episode publisher."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "20261129-120000-Example.txt"
        _ = path.write_text("META_FROM: Example\n\nExample.\n\nHello.", encoding="utf-8")
        output = Path(directory) / "published.mp3"
        with (
            patch.object(audition, "synthesize", return_value=[AudioSegment.silent(duration=100)]),
            patch.object(audition, "finalize_episode", return_value=output) as final,
        ):
            result = audition.audition_file(path, VoiceSetting("en-US-Chirp3-HD-Charon"))
        assert result == output
        assert final.call_args.kwargs["annotation"] == "chirp3-hd en-US-Chirp3-HD-Charon"


if __name__ == "__main__":
    test_audition_file_annotates()
