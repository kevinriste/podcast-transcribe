"""On-disk preview cache and single-flight full episode renders."""

import hashlib
import json
import pathlib
import re
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from podcast_shared import (
    VoiceSetting,
    estimate_cost_usd,
    gemini_samples,
    is_json_object,
    parse_voice,
    record_gemini_sample,
    split_intro,
    split_metadata,
    synthesize,
)
from pydub import AudioSegment

from archive_index import Post
from pipeline import audition_file, strip_markers

CACHE_LIMIT_BYTES = 500 * 1024 * 1024
_cache_lock = threading.Lock()
_job_lock = threading.Lock()
_jobs: dict[str, dict[str, str]] = {}
_active_job: str | None = None


@dataclass(slots=True)
class Preview:
    """Rendered preview details and incremental cost."""

    key: str
    mp3: pathlib.Path
    chars: int
    cost_usd: float
    cached: bool


def preview_text(post: Post, body_chars: int = 2000) -> str:
    """Take the cleaned intro plus complete sentences from the body.

    Returns:
        Marker-free spoken text.

    """
    _, content = split_metadata(post.path.read_text(encoding="utf-8"))
    raw_intro, raw_body = split_intro(content)
    intro, body = strip_markers(raw_intro).strip(), strip_markers(raw_body).strip()
    if len(body) > body_chars:
        prefix = body[:body_chars]
        ends = list(re.finditer(r"[.!?](?=\s|$)", prefix))
        body = prefix[: ends[-1].end()] if ends else prefix
    return "\n\n".join(part for part in (intro, body) if part)


def _evict(cache_dir: pathlib.Path) -> None:
    files = sorted(cache_dir.glob("*.mp3"), key=lambda path: path.stat().st_mtime)
    total = sum(path.stat().st_size for path in files)
    for path in files:
        if total <= CACHE_LIMIT_BYTES:
            break
        size = path.stat().st_size
        path.unlink()
        total -= size


SAMPLES_FILE = "gemini-samples.json"
_samples_loaded: set[pathlib.Path] = set()


def load_samples(cache_dir: pathlib.Path) -> None:
    """Load persisted Gemini (chars, seconds) samples into the shared ratio once per cache dir."""
    if cache_dir in _samples_loaded:
        return
    _samples_loaded.add(cache_dir)
    path = cache_dir / SAMPLES_FILE
    if not path.is_file():
        return
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]  (JSON boundary; narrowed below)
    except (OSError, ValueError):
        return
    if not is_json_object(raw):
        return
    for model, sample in raw.items():
        if not is_json_object(sample):
            continue
        chars, seconds = sample.get("chars"), sample.get("seconds")
        if isinstance(chars, int) and isinstance(seconds, (int, float)):
            record_gemini_sample(model, chars, float(seconds))


def _save_samples(cache_dir: pathlib.Path) -> None:
    path = cache_dir / SAMPLES_FILE
    temp = cache_dir / f".{SAMPLES_FILE}.tmp"
    _ = temp.write_text(
        json.dumps({m: {"chars": c, "seconds": s} for m, (c, s) in gemini_samples().items()}), encoding="utf-8"
    )
    _ = temp.replace(path)


def render_preview(
    post: Post,
    s: VoiceSetting,
    cache_dir: pathlib.Path,
    synth: Callable[[str, VoiceSetting], list[AudioSegment]] = synthesize,
) -> Preview:
    """Synthesize a short excerpt once per text and setting.

    Returns:
        Cache path, character count, and incurred list cost.

    Raises:
        ValueError: If synthesis returned no audio.

    """
    text = preview_text(post)
    identity = json.dumps([text, s.voice, s.style_prompt, s.speed], ensure_ascii=False)
    key = hashlib.sha256(identity.encode()).hexdigest()
    path = cache_dir / f"{key}.mp3"
    with _cache_lock:
        if path.is_file():
            return Preview(key, path, len(text), 0.0, cached=True)
        parts = synth(text, s)
        if not parts:
            msg = "synthesis returned no audio"
            raise ValueError(msg)
        cache_dir.mkdir(parents=True, exist_ok=True)
        audio = AudioSegment.empty()
        for part in parts:
            audio += part
        temp = cache_dir / f".{key}.tmp"
        try:
            _ = audio.export(temp, format="mp3")
            _ = temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        _evict(cache_dir)
        _, model = parse_voice(s.voice)
        if model is not None:
            # Gemini bills a fixed 25 audio tokens per second, so each preview measures tokens per char.
            load_samples(cache_dir)
            record_gemini_sample(model, len(text), len(audio) / 1000)
            _save_samples(cache_dir)
    return Preview(key, path, len(text), estimate_cost_usd(s, len(text), batch=False), cached=False)


def _run_job(job_id: str, post: Post, setting: VoiceSetting) -> None:
    global _active_job  # ruff: ignore[global-statement]
    try:
        output = audition_file(post.path, setting)
        result = {"status": "done", "mp3": output.name}
    except Exception as exc:  # ruff: ignore[blind-except]
        result = {"status": "failed", "error": str(exc)}
    with _job_lock:
        _jobs[job_id] = result
        _active_job = None


def start_full_render(post: Post, s: VoiceSetting) -> str:
    """Start one background full render or reuse the running job id.

    Returns:
        Job id.

    """
    global _active_job  # ruff: ignore[global-statement]
    with _job_lock:
        if _active_job is not None:
            return _active_job
        job_id = uuid.uuid4().hex
        _jobs[job_id] = {"status": "running"}
        _active_job = job_id
        threading.Thread(target=_run_job, args=(job_id, post, s), daemon=True).start()
        return job_id


def job_status(job_id: str) -> dict[str, str]:
    """Return the status of a previously started full render.

    Returns:
        Status, with an MP3 name on success or an error on failure.

    """
    with _job_lock:
        return _jobs[job_id].copy()
