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
    ASIDE_MARKER,
    BLOCKQUOTE_MARKER,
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
from pipeline import PAUSE_MS, assign_voice, audition_file, plan_article_utterances, strip_markers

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


CAST_FALLBACK = {
    "asides": "Footnote 1: This is how footnotes, tweets and image descriptions will sound.",
    "quotes": "This is how a passage the author quotes will sound, read in its own voice.",
}


def _sentences(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[:limit]
    ends = list(re.finditer(r"[.!?](?=\s|$)", prefix))
    return prefix[: ends[-1].end()] if ends else prefix


def _is_marked(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith((BLOCKQUOTE_MARKER.strip(), ASIDE_MARKER.strip()))


def preview_text(post: Post, body_chars: int = 2000, *, keep_markers: bool = False) -> str:
    """Take the cleaned intro plus complete sentences from the body.

    With ``keep_markers`` the body excerpt starts just before the first quote or aside and keeps the markers, so
    a cast preview has something for the cast to read.

    Returns:
        Spoken text (marker-free unless ``keep_markers``).

    """
    _, content = split_metadata(post.path.read_text(encoding="utf-8"))
    raw_intro, raw_body = split_intro(content)
    intro = strip_markers(raw_intro).strip()
    if keep_markers:
        lines = [line for line in raw_body.splitlines() if line.strip()]
        first = next((i for i, line in enumerate(lines) if _is_marked(line)), 0)
        body = _sentences("\n".join(lines[max(0, first - 1) :]), body_chars)
    else:
        body = _sentences(strip_markers(raw_body).strip(), body_chars)
    return "\n\n".join(part for part in (intro, body) if part)


def cast_sample_text(post: Post | None, role: str, limit: int = 500) -> str:
    """Pick the post's first footnote/embed (``asides``) or quote (``quotes``), else a stock sentence.

    Returns:
        Marker-free text for a cast voice sample.

    """
    marker = (ASIDE_MARKER if role == "asides" else BLOCKQUOTE_MARKER).strip()
    if post is not None:
        _, content = split_metadata(post.path.read_text(encoding="utf-8"))
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith(marker) and stripped[len(marker) :].strip():
                return _sentences(stripped[len(marker) :].strip(), limit)
    return CAST_FALLBACK.get(role, CAST_FALLBACK["quotes"])


def synthesize_with_cast(
    text: str, s: VoiceSetting, synth: Callable[[str, VoiceSetting], list[AudioSegment]] = synthesize
) -> list[AudioSegment]:
    """Read marked text the way the pipeline would with this cast, pausing between voices.

    Roles the cast leaves unset are read by the narrator here; the pipeline gives unset classic asides its shared
    embed voice and picks classic quote voices automatically.

    Returns:
        Audio segments in order.

    """
    pool = s.cast.quotes or [s.voice]
    aside = s.cast.asides or s.voice
    out: list[AudioSegment] = []
    for utterance, who in plan_article_utterances(text):
        voice = assign_voice(who, s.voice, pool, aside)
        parts = synth(utterance, VoiceSetting(voice, s.style_prompt if voice == s.voice else "", s.speed))
        if out and parts:
            out.append(AudioSegment.silent(duration=PAUSE_MS))
        out.extend(parts)
    return out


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
    """Synthesize a short excerpt once per text and setting, with the cast when one is set.

    Returns:
        Cache path, character count, and incurred list cost.

    """
    if s.cast:
        text = preview_text(post, keep_markers=True)
        return render_text(text, s, cache_dir, lambda marked, setting: synthesize_with_cast(marked, setting, synth))
    return render_text(preview_text(post), s, cache_dir, synth)


def render_text(
    text: str,
    s: VoiceSetting,
    cache_dir: pathlib.Path,
    synth: Callable[[str, VoiceSetting], list[AudioSegment]] = synthesize,
) -> Preview:
    """Synthesize text once per text and setting into the preview cache.

    Returns:
        Cache path, spoken character count, and incurred list cost.

    Raises:
        ValueError: If synthesis returned no audio.

    """
    identity = json.dumps(
        [text, s.voice, s.style_prompt, s.speed, s.cast.asides, s.cast.quotes]
        if s.cast
        else [text, s.voice, s.style_prompt, s.speed],
        ensure_ascii=False,
    )
    key = hashlib.sha256(identity.encode()).hexdigest()
    spoken = len(strip_markers(text))
    path = cache_dir / f"{key}.mp3"
    with _cache_lock:
        if path.is_file():
            return Preview(key, path, spoken, 0.0, cached=True)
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
        if model is not None and not s.cast:
            # Gemini bills a fixed 25 audio tokens per second, so each preview measures tokens per char.
            load_samples(cache_dir)
            record_gemini_sample(model, spoken, len(audio) / 1000)
            _save_samples(cache_dir)
    return Preview(key, path, spoken, estimate_cost_usd(s, spoken, batch=False), cached=False)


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
