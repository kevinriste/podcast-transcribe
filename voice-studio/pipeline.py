"""Import the pipeline's own config and render code from PIPELINE_ROOT."""

import os
import pathlib
import sys

PIPELINE_ROOT = pathlib.Path(os.environ.get("PIPELINE_ROOT", str(pathlib.Path(__file__).resolve().parents[1])))
tts_dir = PIPELINE_ROOT / "text-to-speech"
if not (tts_dir / "text_to_speech.py").exists():
    tts_dir = pathlib.Path(__file__).resolve().parents[1] / "text-to-speech"
if str(tts_dir) not in sys.path:
    sys.path.insert(0, str(tts_dir))

from audition import audition_file  # ruff: ignore[module-import-not-at-top-of-file]
from multivoice import (  # ruff: ignore[module-import-not-at-top-of-file]
    PAUSE_MS,
    assign_voice,
    plan_article_utterances,
    strip_markers,
)
from text_to_speech import (  # ruff: ignore[module-import-not-at-top-of-file]
    NarratorRule,
    load_narrator_config,
    resolve_narrator,
)

__all__ = [
    "PAUSE_MS",
    "NarratorRule",
    "assign_voice",
    "audition_file",
    "load_narrator_config",
    "plan_article_utterances",
    "resolve_narrator",
    "strip_markers",
]
