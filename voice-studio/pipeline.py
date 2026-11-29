"""Import the pipeline's own config and render code from PIPELINE_ROOT."""

import os
import pathlib
import sys

PIPELINE_ROOT = pathlib.Path(os.environ.get("PIPELINE_ROOT", str(pathlib.Path(__file__).resolve().parents[1])))
TTS_DIR = PIPELINE_ROOT / "text-to-speech"
if str(TTS_DIR) not in sys.path:
    sys.path.insert(0, str(TTS_DIR))

from audition import audition_file  # ruff: ignore[module-import-not-at-top-of-file]
from multivoice import strip_markers  # ruff: ignore[module-import-not-at-top-of-file]
from text_to_speech import (  # ruff: ignore[module-import-not-at-top-of-file]
    NarratorRule,
    load_narrator_config,
    resolve_narrator,
)

__all__ = ["NarratorRule", "audition_file", "load_narrator_config", "resolve_narrator", "strip_markers"]
