"""Convert cleaned text files to MP3 podcast episodes via Google Cloud TTS or Gemini TTS.

Per-source narrator selection is configured in narrators.yaml (see
narrators.example.yaml). Sources routed to a Gemini engine are synthesized
through the Gemini Batch API: each run first collects finished batch jobs from
batch-pending/, then submits new ones. Everything else is synthesized
synchronously via Google Cloud TTS as before.
"""

import functools
import io
import json
import logging
import operator
import pathlib
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TypedDict

import yaml
from google import genai
from google.cloud import texttospeech
from google.genai import types as genai_types
from podcast_shared import (
    GEMINI_SPEAKERS,
    Cast,
    VoiceSetting,
    apply_id3_tags,
    generate_summary,
    get_gemini_client,
    is_json_array,
    is_json_object,
    listening_speed,
    listening_time_phrase,
    parse_cast,
    pub_date_from_filename,
    send_gotify_notification,
    set_file_pub_date,
    split_intro,
    split_metadata,
    tier_of,
    validate_cast,
    validate_setting,
)
from podcast_shared.voices import parse_voice, synthesize
from pydub import AudioSegment

from multivoice import (
    DEFAULT_NARRATOR_VOICE,
    DEFAULT_QUOTE_POOL,
    PAUSE_MS,
    TTS_RETRY,
    TTS_TIMEOUT,
    assign_voice,
    is_tts_outage,
    parse_segments,
    plan_article_utterances,
    plan_utterances,
    render_utterances,
    strip_markers,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

input_dir = "../prepare-text/text-input-cleaned"
final_output_dir = "../dropcaster-docker/audio"
batch_pending_dir = "batch-pending"
narrator_config_file = "narrators.yaml"
stats_dir = "stats"
# Files that keep failing for reasons other than a TTS outage are moved here after
# MAX_STRIKES runs, so one bad file doesn't alert every 20 minutes forever.
failed_dir = "tts-failed"
strikes_file = "tts-strikes.json"
MAX_STRIKES = 3

# --- Feed routing (two feeds) -------------------------------------------------
# The optional "evergreen" feed collects long-form/backlog episodes. It lives in
# a subdirectory of the main audio dir (Dropcaster globs *.mp3 non-recursively,
# so the main feed never picks these up) and is served at <domain>/<dir_name>.
# Everything else goes to the default ("topical") feed. Routing is config-driven
# via the evergreen_feed: section of narrators.yaml; when no sources are
# configured, every episode stays in the topical feed.
DEFAULT_EVERGREEN_DIR = "evergreen"

# Google Cloud TTS API limit is 5000 bytes per request (not characters)
WAVENET_MIN_STEP_BYTES = 3000
WAVENET_MAX_STEP_BYTES = 5000
# Gemini TTS accepts much larger inputs; bigger chunks keep prosody continuous
GEMINI_MIN_STEP_BYTES = 8000
GEMINI_MAX_STEP_BYTES = 12000
# Gemini TTS returns raw signed 16-bit little-endian mono PCM at 24 kHz
GEMINI_PCM_FRAME_RATE = 24000
GEMINI_PCM_SAMPLE_WIDTH = 2

GEMINI_TTS_MODELS = {
    "gemini-flash": "gemini-2.5-flash-preview-tts",
    "gemini-pro": "gemini-2.5-pro-preview-tts",
    "gemini-3.1-flash": "gemini-3.1-flash-tts-preview",
}
DEFAULT_GEMINI_VOICE = "Sulafat"
_default_narrator_rule: "NarratorRule | None" = None

BATCH_JOB_RUNNING_STATES = frozenset(
    {
        genai_types.JobState.JOB_STATE_UNSPECIFIED,
        genai_types.JobState.JOB_STATE_QUEUED,
        genai_types.JobState.JOB_STATE_PENDING,
        genai_types.JobState.JOB_STATE_RUNNING,
        genai_types.JobState.JOB_STATE_PAUSED,
        genai_types.JobState.JOB_STATE_UPDATING,
    }
)


INTAKE_TYPE_LABELS = {
    "email": "Email",
    "rss": "RSS",
    "link": "Link",
    "youtube": "YouTube",
    "archive": "Archive",
    "archive-comments": "Archive comments",
}


@dataclass(slots=True)
class NarratorRule:
    """A single narrator-selection rule from narrators.yaml."""

    match_from: str
    engine: str
    voice: str
    style_prompt: str
    speed: float = 1.0
    cast: Cast = field(default_factory=Cast)

    @property
    def setting(self) -> VoiceSetting:
        """Return the normalized voice setting for this rule."""
        if self.engine in GEMINI_TTS_MODELS:
            return VoiceSetting(f"{GEMINI_TTS_MODELS[self.engine]}:{self.voice}", self.style_prompt, cast=self.cast)
        if self.engine == "gemini":
            return VoiceSetting(self.voice, self.style_prompt, cast=self.cast)
        voice = self.voice if self.engine == "google" else DEFAULT_NARRATOR_VOICE
        return VoiceSetting(voice, speed=self.speed, cast=self.cast)


class NarratorEntry(TypedDict, total=False):
    """A single entry under narrators: in narrators.yaml."""

    match_from: str
    engine: str
    voice: str
    style_prompt: str
    speed: float
    cast: dict[str, object]


class CommentVoicesConfig(TypedDict, total=False):
    """The comment_voices: section of narrators.yaml."""

    narrator: str
    quote_pool: list[str]
    aside_voice: str


class EvergreenFeedConfig(TypedDict, total=False):
    """The evergreen_feed: section of narrators.yaml."""

    dir_name: str
    whole_sources: list[str]
    length_gated_sources: list[str]
    length_gate_words: int


class NarratorConfig(TypedDict, total=False):
    """The narrators.yaml document."""

    default_voice: str
    default: NarratorEntry
    narrators: list[NarratorEntry]
    comment_voices: CommentVoicesConfig
    evergreen_feed: EvergreenFeedConfig


@dataclass(slots=True)
class EvergreenRouting:
    """Resolved evergreen-feed routing config from narrators.yaml."""

    output_dir: str
    whole_sources: tuple[str, ...]
    length_gated_sources: tuple[str, ...]
    length_gate_words: int

    @property
    def enabled(self) -> bool:
        """Return True when any source is configured to route to the evergreen feed.

        Returns:
            True if a whole-source or length-gated source is configured.

        """
        return bool(self.whole_sources or self.length_gated_sources)


class UsageStats(TypedDict):
    """Token usage for one Gemini batch TTS episode, written to stats/YYYY-MM-DD.json."""

    timestamp: str
    model: str
    voice: str
    chunks: int
    prompt_tokens: int
    audio_tokens: int
    audio_seconds: float


@dataclass(slots=True)
class DecodedBatch:
    """Audio segments and token usage decoded from a succeeded batch job."""

    segments: list[AudioSegment]
    prompt_tokens: int
    audio_tokens: int


class BatchState(TypedDict, total=False):
    """A batch-pending/<name>.json state file for one in-flight Gemini batch job."""

    job_name: str
    engine: str
    model: str
    voice: str
    txt_file: str
    submitted_at: str
    # Leading requests that hold the author/title intro; the listening time goes after them.
    intro_chunks: int
    style_prompt: str
    # Speaker per request, when a cast voices some chunks; a pause goes wherever it changes.
    chunk_voices: list[str]


def _rule_from_entry(entry: dict[str, object], default_voice: str, label: str) -> tuple[NarratorRule | None, list[str]]:
    errors: list[str] = []
    match_from = entry.get("match_from", "")
    voice = entry.get("voice", default_voice)
    engine = entry.get("engine")
    style = entry.get("style_prompt", entry.get("style", ""))
    speed = entry.get("speed", 1.0)
    if not isinstance(match_from, str):
        errors.append(f"{label}: match_from must be a string")
        match_from = ""
    if not isinstance(voice, str):
        errors.append(f"{label}: voice must be a string")
        voice = ""
    if not isinstance(style, str):
        errors.append(f"{label}: style_prompt must be a string")
        style = ""
    if not isinstance(speed, (int, float)) or isinstance(speed, bool):
        errors.append(f"{label}: speed must be a number")
        speed = 1.0
    if engine is not None and not isinstance(engine, str):
        errors.append(f"{label}: engine must be a string")
        engine = ""
    if engine is None:
        if ":" in voice:
            model, speaker = voice.split(":", 1)
            engine = next((key for key, value in GEMINI_TTS_MODELS.items() if value == model), "gemini")
            rule_voice = speaker if engine != "gemini" else voice
        elif tier_of(voice) != "other":
            engine, rule_voice = "google", voice
        else:
            engine, rule_voice = "google", voice
    else:
        rule_voice = voice
    if engine not in {"wavenet", "google", "gemini", *GEMINI_TTS_MODELS}:
        errors.append(f"{label}: unknown engine {engine}")
    cast, cast_errors = parse_cast(entry.get("cast"), f"{label}.cast")
    errors.extend(cast_errors)
    rule = NarratorRule(match_from, engine, rule_voice, style, float(speed), cast)
    if engine != "wavenet":
        errors.extend(f"{label}: {error}" for error in validate_setting(rule.setting))
    if engine == "wavenet":  # validate_setting covers the cast for every other engine
        errors.extend(f"{label}: {error}" for error in validate_cast(rule.setting, cast))
    if engine == "google" and voice.startswith("en-US-Chirp3-HD-") and voice.rsplit("-", 1)[-1] not in GEMINI_SPEAKERS:
        errors.append(f"{label}: unknown Chirp3-HD speaker in {voice}")
    return (None if errors else rule), errors


def _load_config(path: pathlib.Path, *, strict: bool) -> tuple[NarratorRule, list[NarratorRule]]:
    default = NarratorRule("", "wavenet", DEFAULT_NARRATOR_VOICE, "")
    if not path.exists():
        return default, []
    raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
    if not is_json_object(raw):
        msg = "narrators config must be a mapping"
        raise ValueError(msg)
    config = raw
    default_voice = config.get("default_voice", DEFAULT_GEMINI_VOICE)
    if not isinstance(default_voice, str):
        default_voice = DEFAULT_GEMINI_VOICE
    errors: list[str] = []
    default_entry = config.get("default")
    if default_entry is not None:
        if is_json_object(default_entry):
            parsed, found = _rule_from_entry(default_entry, DEFAULT_NARRATOR_VOICE, "default")
            errors.extend(found)
            if parsed is not None:
                default = parsed
        else:
            errors.append("default must be a mapping")
    entries = config.get("narrators", [])
    if not is_json_array(entries):
        msg = "narrators must be a list"
        raise ValueError(msg)
    rules: list[NarratorRule] = []
    for index, entry in enumerate(entries):
        if not is_json_object(entry):
            errors.append(f"narrators[{index}] must be a mapping")
            continue
        parsed, found = _rule_from_entry(entry, default_voice, f"narrators[{index}]")
        errors.extend(found)
        if parsed is not None:
            rules.append(parsed)
    if errors:
        if strict:
            raise ValueError("; ".join(errors))
        for error in errors:
            logging.warning("Ignoring invalid narrator setting: %s", error)
    return default, rules


def load_narrator_config(path: pathlib.Path) -> tuple[NarratorRule, list[NarratorRule]]:
    """Load and strictly validate a narrator config.

    Returns:
        The default rule and ordered source rules.

    """
    return _load_config(path, strict=True)


def load_narrator_rules() -> list[NarratorRule]:
    """Load valid rules for cron, logging and skipping malformed entries.

    Returns:
        Ordered valid rules.

    """
    global _default_narrator_rule
    _default_narrator_rule, rules = _load_config(pathlib.Path(narrator_config_file), strict=False)
    return rules


def resolve_narrator(
    metadata: dict[str, str], rules: list[NarratorRule], default: NarratorRule | None = None
) -> NarratorRule:
    """Pick the narrator rule for a file by matching META_FROM; first match wins.

    Returns:
        The matching rule, or a Wavenet default when nothing matches.

    """
    meta_from = metadata.get("from", "").casefold()
    for rule in rules:
        if rule.match_from and rule.match_from.casefold() in meta_from:
            return rule
    return (
        default
        or _default_narrator_rule
        or NarratorRule(match_from="", engine="wavenet", voice=DEFAULT_NARRATOR_VOICE, style_prompt="")
    )


def build_description(
    summary: str,
    title: str,
    source_url: str,
    source_kind: str,
    source_name: str = "",
    intake_type: str = "",
    listening_time: str = "",
) -> str:
    """Build an HTML description string for the MP3 ID3 tag.

    Returns:
        HTML-formatted description: the listening time (when given), summary, title, and source link.

    """
    description_body = summary or "Summary unavailable."
    title_line = title or "Untitled"
    parts = [listening_time] if listening_time else []
    parts += [description_body, f"Title: {title_line}"]
    if intake_type:
        intake_label = INTAKE_TYPE_LABELS.get(intake_type, intake_type)
        parts.append(f"Via: {intake_label}")
    if source_url:
        display_text = source_url
        if source_kind == "beehiiv" and source_name:
            display_text = source_name
        parts.append(f'Source: <a href="{source_url}">{display_text}</a>')
    return "<br/><br/>".join(parts)


def to_base36(value: int) -> str:
    """Convert a non-negative integer to a base-36 string.

    Returns:
        The base-36 representation.

    """
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    digits: list[str] = []
    while value:
        value, remainder = divmod(value, 36)
        digits.append(alphabet[remainder])
    return "".join(reversed(digits))


def chunk_text(content_text: str, min_step_bytes: int, max_step_bytes: int) -> list[str]:
    """Split text into chunks of min-max bytes, breaking at sentence/line boundaries.

    Returns:
        The chunks, in order.

    """
    compiled_regex_for_first_whitespace = re.compile(r"(\r\n|\r|\n|\.)+\s+")
    chunks: list[str] = []
    next_text_starter_position = 0
    while next_text_starter_position < len(content_text):
        remaining = content_text[next_text_starter_position:]
        remaining_bytes = remaining.encode("utf-8")
        if len(remaining_bytes) <= max_step_bytes:
            chunks.append(remaining)
            break
        max_chunk = remaining_bytes[:max_step_bytes].decode("utf-8", errors="ignore")
        min_chars = len(remaining_bytes[:min_step_bytes].decode("utf-8", errors="ignore"))
        match = compiled_regex_for_first_whitespace.search(max_chunk, min_chars)
        if match:
            text_to_process = max_chunk[: match.end()]
        else:
            logging.info("max_step_bytes met before a boundary was found")
            text_to_process = max_chunk
        chunks.append(text_to_process)
        next_text_starter_position += len(text_to_process)
    return chunks


def synthesize_wavenet(content_text: str) -> list[AudioSegment]:
    """Synthesize text synchronously via Google Cloud TTS Wavenet.

    Returns:
        One MP3 audio segment per chunk, in order.

    """
    client = texttospeech.TextToSpeechClient()
    chunks = chunk_text(content_text, WAVENET_MIN_STEP_BYTES, WAVENET_MAX_STEP_BYTES)
    segments: list[AudioSegment] = []
    for counter, text_to_process in enumerate(chunks, start=1):
        synthesis_input = texttospeech.SynthesisInput(text=text_to_process)
        voice = texttospeech.VoiceSelectionParams(
            language_code="en-US",
            name="en-US-Wavenet-F",
        )
        audio_config = texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MP3,
            # plan.md Phase 1: tune output for the primary listening device
            effects_profile_id=["headphone-class-device"],
        )
        logging.info("Synthesizing speech for chunk %s of %s", counter, len(chunks))
        response = client.synthesize_speech(  # pyright: ignore[reportUnknownMemberType]
            request={
                "input": synthesis_input,
                "voice": voice,
                "audio_config": audio_config,
            },
            retry=TTS_RETRY,
            timeout=TTS_TIMEOUT,
        )
        segments.append(AudioSegment.from_mp3(io.BytesIO(response.audio_content)))
    return segments


def join_segments(segments: list[AudioSegment]) -> AudioSegment | None:
    """Concatenate audio segments.

    Returns:
        The joined audio, or None when there are no segments.

    """
    if not segments:
        return None
    return functools.reduce(operator.add, segments)  # pyright: ignore[reportAny]


def with_listening_time(
    intro: list[AudioSegment],
    body: list[AudioSegment],
    synth_phrase: Callable[[str], AudioSegment | None],
    pause_ms: int = 0,
) -> list[AudioSegment]:
    """Splice a spoken "Listening time: ..." sentence between the intro and the body.

    The time quoted is the whole episode's length, the sentence included, divided by
    LISTENING_SPEED. The sentence is synthesized once from the length without it; if
    adding its own length changes the spoken time, it is synthesized once more. When it
    can't be synthesized the episode goes out without it.

    Returns:
        The episode's audio segments in order, with ``pause_ms`` of silence around the
        sentence (paths that pause between utterances pass their pause length).

    """
    gap = [AudioSegment.silent(duration=pause_ms)] if pause_ms else []
    head = [*intro, *gap] if intro else []
    tail = [*gap, *body] if body else []
    base_ms = sum(len(segment) for segment in [*head, *tail])
    speed = listening_speed()
    phrase = listening_time_phrase(base_ms, speed)
    clip = synth_phrase(phrase)
    if clip is not None:
        final_phrase = listening_time_phrase(base_ms + len(clip), speed)
        if final_phrase != phrase:
            clip = synth_phrase(final_phrase) or clip
            phrase = final_phrase
    if clip is None:
        logging.warning("Could not synthesize the listening time; publishing without it")
        return [*intro, *gap, *body] if intro and body else [*intro, *body]
    logging.info("Announcing %r", phrase)
    return [*head, clip, *tail]


def synthesize_wavenet_episode(intro: str, body: str) -> list[AudioSegment]:
    """Synthesize an episode's intro and body via WaveNet with the listening time between them.

    Returns:
        The episode's audio segments in order.

    """
    return with_listening_time(
        synthesize_wavenet(intro),
        synthesize_wavenet(body),
        lambda phrase: join_segments(synthesize_wavenet(phrase)),
    )


def _gemini_speech_config(voice: str) -> genai_types.GenerateContentConfig:
    return genai_types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=genai_types.SpeechConfig(
            voice_config=genai_types.VoiceConfig(
                prebuilt_voice_config=genai_types.PrebuiltVoiceConfig(voice_name=voice),
            ),
        ),
    )


def _gemini_pcm_segment(data: bytes) -> AudioSegment:
    return AudioSegment(data=data, sample_width=GEMINI_PCM_SAMPLE_WIDTH, frame_rate=GEMINI_PCM_FRAME_RATE, channels=1)


def synthesize_gemini_phrase(text: str, model: str, voice: str, style_prompt: str) -> AudioSegment | None:
    """Synthesize one short sentence synchronously in a batch episode's Gemini voice.

    Used for the listening time, which can only be worked out once the batch audio is
    back. Falls back to WaveNet if the Gemini call fails, so a flaky sentence never
    holds up a finished episode.

    Returns:
        The sentence's audio, or None if neither engine produced any.

    """
    try:
        response = get_gemini_client().models.generate_content(  # pyright: ignore[reportUnknownMemberType]
            model=model,
            contents=f"{style_prompt}\n\n{text}" if style_prompt else text,
            config=_gemini_speech_config(voice),
        )
        candidates = response.candidates
        content = candidates[0].content if candidates else None
        parts = content.parts if content else None
        data = parts[0].inline_data.data if parts and parts[0].inline_data else None
        if data:
            return _gemini_pcm_segment(data)
        logging.warning("Gemini returned no audio for %r; using WaveNet", text)
    except Exception:
        logging.exception("Gemini synthesis of %r failed; using WaveNet", text)
    return join_segments(synthesize_wavenet(text))


def gemini_cast_runs(plan: list[tuple[str, str]], narrator: str, cast: Cast) -> list[tuple[str, str]]:
    """Assign Gemini speakers to a multi-voice plan and merge neighbours that share one.

    Without cast quote voices, quotes stay in the narrator's voice; without an asides voice, so do asides.

    Returns:
        Ordered ``(text, speaker)`` runs.

    """
    pool = [parse_voice(voice)[0] for voice in cast.quotes] or [narrator]
    aside = parse_voice(cast.asides)[0] if cast.asides else narrator
    runs: list[tuple[str, str]] = []
    for text, who in plan:
        speaker = assign_voice(who, narrator, pool, aside)
        if runs and runs[-1][1] == speaker:
            runs[-1] = (f"{runs[-1][0]}\n{text}", speaker)
        else:
            runs.append((text, speaker))
    return runs


def submit_gemini_batch(
    incoming_filename: pathlib.Path,
    intro: str,
    body: str,
    rule: NarratorRule,
    plan: list[tuple[str, str]] | None = None,
) -> None:
    """Submit one Gemini Batch API TTS job for a text file and park the file in batch-pending/.

    With a multi-voice ``plan`` (the rule has a cast and the body has quotes or asides), each run is chunked and
    voiced on its own, all in the narrator's model; the style prompt applies to narrator chunks only.

    Raises:
        RuntimeError: If the created batch job has no name to poll by.

    """
    name = incoming_filename.stem
    gemini_voice = rule.setting.voice.split(":", 1)[1]
    # The intro is chunked on its own so its audio ends where the listening time goes.
    intro_chunks = chunk_text(intro, GEMINI_MIN_STEP_BYTES, GEMINI_MAX_STEP_BYTES)
    runs = gemini_cast_runs(plan, gemini_voice, rule.cast) if plan else [(body, gemini_voice)]
    voiced = [(chunk, gemini_voice) for chunk in intro_chunks] + [
        (chunk, speaker)
        for text, speaker in runs
        for chunk in chunk_text(text, GEMINI_MIN_STEP_BYTES, GEMINI_MAX_STEP_BYTES)
    ]

    def styled(chunk: str, speaker: str) -> str:
        return f"{rule.style_prompt}\n\n{chunk}" if rule.style_prompt and speaker == gemini_voice else chunk

    requests = [
        genai_types.InlinedRequest(
            contents=[genai_types.Content(role="user", parts=[genai_types.Part(text=styled(chunk, speaker))])],
            config=_gemini_speech_config(speaker),
        )
        for chunk, speaker in voiced
    ]
    client = get_gemini_client()
    model = GEMINI_TTS_MODELS.get(rule.engine, rule.setting.voice.split(":", 1)[0])
    logging.info("Submitting %d-chunk %s batch job for %s", len(requests), model, name)
    job = client.batches.create(
        model=model,
        src=requests,
        config=genai_types.CreateBatchJobConfig(display_name=name[:118]),
    )
    if not job.name:
        msg = f"Batch job for {name} was created without a name"
        raise RuntimeError(msg)
    pending_dir = pathlib.Path(batch_pending_dir)
    pending_dir.mkdir(exist_ok=True)
    held_txt = pending_dir / incoming_filename.name
    _ = incoming_filename.rename(held_txt)
    state: BatchState = {
        "job_name": job.name,
        "engine": rule.engine,
        "model": model,
        "voice": gemini_voice,
        "txt_file": held_txt.name,
        "submitted_at": datetime.now(tz=UTC).isoformat(),
        "intro_chunks": len(intro_chunks),
        "style_prompt": rule.style_prompt,
    }
    if plan:
        state["chunk_voices"] = [speaker for _, speaker in voiced]
    state_path = pending_dir / f"{name}.json"
    _ = state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    logging.info("Batch job %s submitted; state written to %s", job.name, state_path)


def with_voice_change_pauses(segments: list[AudioSegment], chunk_voices: list[str]) -> list[AudioSegment]:
    """Put a ``PAUSE_MS`` silence between batch chunks wherever the speaker changes.

    Returns:
        The segments with pauses; unchanged when there is no per-chunk voice list (single-voice jobs).

    """
    if len(chunk_voices) != len(segments):
        return segments
    out: list[AudioSegment] = []
    for index, segment in enumerate(segments):
        if index and chunk_voices[index] != chunk_voices[index - 1]:
            out.append(AudioSegment.silent(duration=PAUSE_MS))
        out.append(segment)
    return out


def decode_batch_audio(job: genai_types.BatchJob) -> DecodedBatch | None:
    """Decode the PCM audio chunks and token usage from a succeeded batch job's inlined responses.

    Returns:
        One audio segment per request (order preserved) plus summed token counts,
        or None if any chunk is unusable.

    """
    if job.dest is None or not job.dest.inlined_responses:
        logging.error("Batch job %s has no inlined responses", job.name)
        return None
    decoded = DecodedBatch(segments=[], prompt_tokens=0, audio_tokens=0)
    for idx, inlined in enumerate(job.dest.inlined_responses):
        if inlined.error is not None:
            logging.error("Batch job %s chunk %d failed: %s", job.name, idx, inlined.error)
            return None
        response = inlined.response
        candidates = response.candidates if response else None
        content = candidates[0].content if candidates else None
        parts = content.parts if content else None
        data = parts[0].inline_data.data if parts and parts[0].inline_data else None
        if not data:
            logging.error("Batch job %s chunk %d has no audio data", job.name, idx)
            return None
        decoded.segments.append(_gemini_pcm_segment(data))
        usage = response.usage_metadata if response else None
        if usage:
            decoded.prompt_tokens += usage.prompt_token_count or 0
            decoded.audio_tokens += usage.candidates_token_count or 0
    return decoded


def record_usage_stats(name: str, state: BatchState, decoded: DecodedBatch) -> None:
    """Merge one episode's token usage into today's stats JSON file."""
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    stats_path = pathlib.Path(stats_dir) / f"{today}.json"
    all_stats: dict[str, UsageStats] = {}
    if stats_path.exists():
        all_stats = json.loads(stats_path.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
    audio_seconds = sum(segment.duration_seconds for segment in decoded.segments)
    all_stats[name] = {
        "timestamp": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "model": state.get("model", ""),
        "voice": state.get("voice", ""),
        "chunks": len(decoded.segments),
        "prompt_tokens": decoded.prompt_tokens,
        "audio_tokens": decoded.audio_tokens,
        "audio_seconds": round(audio_seconds, 1),
    }
    stats_path.parent.mkdir(parents=True, exist_ok=True)
    _ = stats_path.write_text(json.dumps(all_stats, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    logging.info(
        "Usage for %s: %d prompt + %d audio tokens for %.0f s of audio",
        name,
        decoded.prompt_tokens,
        decoded.audio_tokens,
        audio_seconds,
    )


def collect_batch_jobs() -> list[tuple[pathlib.Path, Exception]]:
    """Poll pending Gemini batch jobs; finalize finished ones, fall back to Wavenet on failure.

    Each job is handled on its own, so one broken job doesn't hold up the others. On a
    service outage the remaining jobs are left for the next run.

    Returns:
        (state file, error) for each job that raised; its files are left in place.

    """
    pending_dir = pathlib.Path(batch_pending_dir)
    state_files = sorted(pending_dir.glob("*.json"))
    if not state_files:
        return []
    client = get_gemini_client()
    failed: list[tuple[pathlib.Path, Exception]] = []
    for state_path in state_files:
        try:
            _collect_batch_job(client, pending_dir, state_path)
        except Exception as exc:
            logging.exception("Collecting batch job %s failed; leaving it for the next run", state_path.name)
            failed.append((state_path, exc))
            if is_tts_outage(exc):
                logging.exception("TTS service appears to be down; leaving the remaining batch jobs for the next run")
                break
    return failed


def _collect_batch_job(client: genai.Client, pending_dir: pathlib.Path, state_path: pathlib.Path) -> None:
    """Finalize one pending batch job if it has finished."""
    state: BatchState = json.loads(state_path.read_text(encoding="utf-8")) or {}
    job_name = state.get("job_name", "")
    held_txt = pending_dir / state.get("txt_file", "")
    job = client.batches.get(name=job_name)
    if job.state in BATCH_JOB_RUNNING_STATES:
        logging.info("Batch job %s still %s", job_name, job.state)
        return
    metadata, content_text = split_metadata(held_txt.read_text(encoding="utf-8"))
    intro, body = (strip_markers(part) for part in split_intro(content_text))
    clean_content = "\n\n".join(part for part in (intro, body) if part)
    name = held_txt.stem
    segments: list[AudioSegment] | None = None
    if job.state == genai_types.JobState.JOB_STATE_SUCCEEDED:
        decoded = decode_batch_audio(job)
        if decoded is not None:
            record_usage_stats(name, state, decoded)
            intro_count = state.get("intro_chunks", 0)
            model, voice, style_prompt = state.get("model", ""), state.get("voice", ""), state.get("style_prompt", "")
            chunk_voices = state.get("chunk_voices", [])
            body_segments = with_voice_change_pauses(decoded.segments[intro_count:], chunk_voices[intro_count:])
            segments = with_listening_time(
                decoded.segments[:intro_count],
                body_segments,
                lambda phrase: synthesize_gemini_phrase(phrase, model, voice, style_prompt),
                PAUSE_MS if chunk_voices else 0,
            )
    if segments is None:
        logging.error("Batch job %s ended in state %s; falling back to Wavenet", job_name, job.state)
        send_gotify_notification(
            "TTS batch job failed",
            f"{name}: job {job_name} ended in state {job.state}; falling back to Wavenet.",
        )
        segments = synthesize_wavenet_episode(intro, body)
    _ = finalize_episode(name, metadata, clean_content, segments)
    held_txt.unlink()
    state_path.unlink()


def load_evergreen_routing() -> EvergreenRouting:
    """Load evergreen-feed routing from the evergreen_feed: section of narrators.yaml.

    Returns:
        The resolved routing; disabled (no sources) when the config or section
        is absent, in which case every episode stays in the topical feed.

    """
    cfg: EvergreenFeedConfig = {}
    config_path = pathlib.Path(narrator_config_file)
    if config_path.exists():
        config: NarratorConfig = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        cfg = config.get("evergreen_feed", {})
    dir_name = cfg.get("dir_name", DEFAULT_EVERGREEN_DIR)
    return EvergreenRouting(
        output_dir=f"{final_output_dir}/{dir_name}",
        whole_sources=tuple(s.casefold() for s in cfg.get("whole_sources", [])),
        length_gated_sources=tuple(s.casefold() for s in cfg.get("length_gated_sources", [])),
        length_gate_words=cfg.get("length_gate_words", 0),
    )


def resolve_feed_dir(meta_from: str, content_text: str, routing: EvergreenRouting) -> str:
    """Pick the output feed directory (topical vs evergreen) for an episode.

    Whole-source matches always route to the evergreen feed; length-gated sources
    route there only when the word count reaches ``length_gate_words``. Everything
    else — and everything, when the evergreen feed is not configured — stays in
    the default feed.

    Returns:
        The output directory path for the resolved feed (``routing.output_dir``
        or ``final_output_dir``).

    """
    if not routing.enabled:
        return final_output_dir
    meta_from_folded = meta_from.casefold()
    if any(source in meta_from_folded for source in routing.whole_sources):
        return routing.output_dir
    if (
        routing.length_gate_words
        and any(source in meta_from_folded for source in routing.length_gated_sources)
        and len(content_text.split()) >= routing.length_gate_words
    ):
        return routing.output_dir
    return final_output_dir


def is_comment_episode(metadata: dict[str, str]) -> bool:
    """Return True when this file is a comment-highlights episode.

    Returns:
        True if the intake type is archive-comments.

    """
    return metadata.get("intake_type", "") == "archive-comments"


# An article needs at least this many block quotes before it is worth rendering with
# distinct quote voices; below it, the extra voices add noise, not signal.
MIN_BLOCKQUOTE_RUNS = 1


def article_multivoice_plan(content_text: str, engine: str) -> list[tuple[str, str]] | None:
    """Return a narrator/quote utterance plan when an article qualifies for multi-voice.

    Only WaveNet episodes qualify (the shared renderer is Google Cloud TTS), and only
    when the body holds at least ``MIN_BLOCKQUOTE_RUNS`` block quotes — so plain essays
    with no quotes stay single-voice.

    Returns:
        The ``(text, speaker)`` plan, or None when the episode should stay single-voice.

    """
    if engine not in {"wavenet", "google"}:
        return None
    utterances = plan_article_utterances(content_text)
    quote_runs = sum(1 for _, speaker in utterances if speaker != "NARRATOR")
    return utterances if quote_runs >= MIN_BLOCKQUOTE_RUNS else None


# Voice for embedded-content asides (tweets/images/videos/...) when none is configured.
DEFAULT_ASIDE_VOICE = "en-US-Wavenet-B"


def load_comment_voices() -> tuple[str, list[str], str]:
    """Load the narrator, quote-voice pool, and aside voice from narrators.yaml.

    Returns:
        (narrator_voice, quote_pool, aside_voice), falling back to WaveNet defaults
        when the comment_voices section is absent.

    """
    config_path = pathlib.Path(narrator_config_file)
    if not config_path.exists():
        return DEFAULT_NARRATOR_VOICE, DEFAULT_QUOTE_POOL, DEFAULT_ASIDE_VOICE
    config: NarratorConfig = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    cv = config.get("comment_voices", {})
    narrator = cv.get("narrator") or DEFAULT_NARRATOR_VOICE
    quote_pool = cv.get("quote_pool") or DEFAULT_QUOTE_POOL
    aside_voice = cv.get("aside_voice") or DEFAULT_ASIDE_VOICE
    return narrator, quote_pool, aside_voice


def parse_pub_date(metadata: dict[str, str]) -> datetime | None:
    """Parse META_PUB_DATE into a datetime.

    Returns:
        The parsed datetime, or None if absent or unparseable.

    """
    raw = metadata.get("pub_date", "")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def finalize_episode(
    name: str,
    metadata: dict[str, str],
    content_text: str,
    segments: list[AudioSegment],
    annotation: str = "",
    summary_override: str = "",
) -> pathlib.Path:
    """Stitch audio segments into the final MP3, generate the summary, and write ID3 tags.

    An annotation (e.g. "gemini-3.1-flash Callirrhoe") is appended to the output
    filename and ID3 title so audition renders are distinguishable in the feed.
    ``summary_override`` supplies a precomputed description summary (used by comment
    episodes to lead their show notes with the original article's summary).

    Raises:
        ValueError: If there are no audio segments to stitch.

    Returns:
        The published MP3 path.

    """
    meta_from = metadata.get("from", "").strip()
    meta_title = metadata.get("title", "").strip()
    meta_source_url = metadata.get("source_url", "").strip()
    meta_source_kind = metadata.get("source_kind", "").strip()
    meta_source_name = metadata.get("source_name", "").strip()
    meta_intake_type = metadata.get("intake_type", "").strip()
    if meta_title or meta_source_url:
        logging.info("Using metadata for summary and description")
    logging.info("Stitching together %d audio segments for %s", len(segments), name)
    audio = join_segments(segments)
    if audio is None:
        msg = f"No audio segments for {name}"
        raise ValueError(msg)

    summary = summary_override or generate_summary(content_text, meta_title)
    # The same figure the episode speaks after its intro: the finished audio's length at LISTENING_SPEED.
    description = build_description(
        summary,
        meta_title,
        meta_source_url,
        meta_source_kind,
        meta_source_name,
        meta_intake_type,
        listening_time=listening_time_phrase(len(audio), listening_speed()),
    )

    current_datetime = datetime.now(tz=UTC).strftime("%Y%m%d")
    if annotation:
        annotation_slug = re.sub(r"[^A-Za-z0-9.]+", "-", annotation).strip("-").lower()
        current_datetime = f"{annotation_slug}-{current_datetime}"
    # Filename format: "YYYYMMDD-HHMMSS-<rest>"
    date_match = re.match(r"^(\d{8}-\d{6})-(.+)$", name)
    if date_match:
        date_prefix = date_match.group(1) + "-"
        name_without_date = date_match.group(2)
    else:
        date_prefix = ""
        name_without_date = name
    dash_index = name_without_date.find("-")

    output_dir = resolve_feed_dir(meta_from, content_text, load_evergreen_routing())
    if dash_index != -1:
        output_filename = f"{output_dir}/{name_without_date[: dash_index + 1]} {date_prefix} {name_without_date[dash_index + 1 :]}-{current_datetime}.mp3"
    else:
        output_filename = f"{output_dir}/{name_without_date}-{date_prefix}{current_datetime}.mp3"
    output_filename = re.sub(r" {2,}", " ", output_filename)  # collapse gaps when date_prefix is empty

    logging.info("Exporting %s", output_filename)
    # Build the episode under a non-.mp3 name and rename it into place only once it is
    # tagged and dated, so a failure part-way never leaves a half-finished episode in the
    # feed directory (Dropcaster runs even when a TTS file fails).
    partial_path = pathlib.Path(f"{output_filename}.partial")
    try:
        _ = audio.export(partial_path, format="mp3")
        _tag_and_date(partial_path, output_filename, metadata, name, description, annotation)
        _ = partial_path.replace(output_filename)
    except BaseException:
        partial_path.unlink(missing_ok=True)
        raise
    return pathlib.Path(output_filename)


def _tag_and_date(
    path: pathlib.Path,
    output_filename: str,
    metadata: dict[str, str],
    name: str,
    description: str,
    annotation: str,
) -> None:
    """Write ID3 tags and the publication mtime to a freshly exported episode file."""
    meta_from = metadata.get("from", "").strip()
    meta_title = metadata.get("title", "").strip()
    meta_source_url = metadata.get("source_url", "").strip()
    file_title = pathlib.Path(output_filename).stem
    file_title = re.sub(r"-\d{8}$", "", file_title)
    if meta_from and meta_title:
        now = datetime.now(tz=UTC)
        base36_width = 6 if now.year <= 2037 else 7
        unix_seconds_base36 = to_base36(int(now.timestamp())).zfill(
            base36_width,
        )
        title_for_tag = f"{meta_from}- {unix_seconds_base36}- {meta_title}"
    else:
        title_for_tag = meta_title or file_title
    if annotation:
        title_for_tag = f"{title_for_tag} [{annotation}]"
    apply_id3_tags(str(path), title=title_for_tag, description=description, source_url=meta_source_url)

    # Set mtime so Dropcaster orders episodes by original receipt date
    # (its ID3-TRDA path is unusable via mutagen, so it falls back to file mtime).
    # Precedence: explicit META_PUB_DATE header, then the input filename's
    # YYYYMMDD-HHMMSS prefix, else leave the export time (≈ render time).
    pub_date = parse_pub_date(metadata) or pub_date_from_filename(name)
    if pub_date is not None:
        set_file_pub_date(str(path), pub_date)


def text_to_speech(incoming_filename: str | pathlib.Path, rules: list[NarratorRule]) -> None:
    """Route a single text file to its narrator: synchronous Wavenet or a Gemini batch job."""
    incoming_path = pathlib.Path(incoming_filename)
    logging.info("Synthesizing speech for %s", incoming_path.name)
    input_text_raw = incoming_path.read_text(encoding="utf-8")
    metadata, content_text = split_metadata(input_text_raw)
    if not content_text:
        logging.warning("Skipping %s: file has no content.", incoming_path.name)
        return
    name = incoming_path.stem
    if is_comment_episode(metadata):
        logging.info("Routing %s to multi-voice comment synthesis", incoming_path.name)
        narrator_voice, quote_pool, _ = load_comment_voices()
        article_summary = metadata.get("article_summary", "").strip()
        from_name, title = metadata.get("from", "").strip(), metadata.get("title", "").strip()
        utterances = plan_utterances(parse_segments(content_text), from_name, title, article_summary)
        # plan_utterances leads with the author/title header utterance whenever there is one.
        intro_count = 1 if (from_name or title) else 0

        def render_comment(utts: list[tuple[str, str]]) -> list[AudioSegment]:
            return render_utterances(utts, narrator_voice, quote_pool)

        body_segments = render_comment(utterances[intro_count:])
        if not body_segments:
            logging.error("No audio synthesized for comment episode %s; skipping", incoming_path.name)
            send_gotify_notification("Comment episode failed", f"No audio for {incoming_path.name}")
        else:
            segments = with_listening_time(
                render_comment(utterances[:intro_count]),
                body_segments,
                lambda phrase: join_segments(render_comment([(phrase, "NARRATOR")])),
                PAUSE_MS,
            )
            _ = finalize_episode(name, metadata, content_text, segments, summary_override=article_summary)
        incoming_path.unlink()
        return
    rule = resolve_narrator(metadata, rules)
    # Articles that embed block quotes get the same multi-voice treatment as comment
    # episodes when they clear the density gate; the marker is stripped for every other
    # path so it is never spoken.
    # The intro (author/title) is synthesized apart from the body so the listening time
    # can be spliced in right after it.
    raw_intro, raw_body = split_intro(content_text)
    plan = article_multivoice_plan(raw_body, rule.engine)
    intro, body = strip_markers(raw_intro), strip_markers(raw_body)
    clean_content = "\n\n".join(part for part in (intro, body) if part)
    if plan is not None:
        aside_count = sum(1 for _, speaker in plan if speaker == "ASIDE")
        quote_count = sum(1 for _, speaker in plan if speaker not in {"NARRATOR", "ASIDE"})
        logging.info(
            "Routing %s to multi-voice synthesis (%d quotes, %d asides)",
            incoming_path.name,
            quote_count,
            aside_count,
        )
        narrator_voice, quote_pool, aside_voice = load_comment_voices()
        if rule.engine == "google":
            narrator_voice = rule.voice
            same_tier = [voice for voice in quote_pool if tier_of(voice) == tier_of(narrator_voice)]
            if len(same_tier) >= 4:
                quote_pool = same_tier
            else:
                locale = "-".join(narrator_voice.split("-")[:2])
                catalog = texttospeech.TextToSpeechClient().list_voices(language_code=locale)  # pyright: ignore[reportUnknownMemberType]
                quote_pool = sorted(
                    voice.name
                    for voice in catalog.voices
                    if tier_of(voice.name) == tier_of(narrator_voice) and voice.name != narrator_voice
                )[:4] or [narrator_voice]
        if rule.cast.quotes:
            quote_pool = rule.cast.quotes
        if rule.cast.asides:
            aside_voice = rule.cast.asides
        body_segments = render_utterances(plan, narrator_voice, quote_pool, aside_voice, rule.speed)
        if body_segments:

            def narrate(text: str) -> list[AudioSegment]:
                return render_utterances([(text, "NARRATOR")], narrator_voice, quote_pool, speed=rule.speed)

            segments = with_listening_time(
                narrate(intro) if intro else [],
                body_segments,
                lambda phrase: join_segments(narrate(phrase)),
                PAUSE_MS,
            )
            _ = finalize_episode(name, metadata, clean_content, segments)
            incoming_path.unlink()
            return
        logging.error("No audio for multi-voice article %s; falling back to single voice", incoming_path.name)
        send_gotify_notification("Article multi-voice failed", f"Falling back to single voice for {incoming_path.name}")
    if rule.engine in GEMINI_TTS_MODELS or rule.engine == "gemini":
        cast_plan = plan_article_utterances(raw_body) if rule.cast else None
        if cast_plan is not None and all(speaker == "NARRATOR" for _, speaker in cast_plan):
            cast_plan = None
        logging.info(
            "Routing %s to %s (voice %s%s)", incoming_path.name, rule.engine, rule.voice, " + cast" if cast_plan else ""
        )
        submit_gemini_batch(incoming_path, intro, body, rule, cast_plan)
        return
    if rule.engine == "google":
        segments = with_listening_time(
            synthesize(intro, rule.setting),
            synthesize(body, rule.setting),
            lambda phrase: join_segments(synthesize(phrase, rule.setting)),
        )
    else:
        segments = synthesize_wavenet_episode(intro, body)
    _ = finalize_episode(name, metadata, clean_content, segments)
    logging.info("Removing original text file")
    incoming_path.unlink()


def _load_strikes() -> dict[str, int]:
    try:
        raw: object = json.loads(pathlib.Path(strikes_file).read_text(encoding="utf-8"))  # pyright: ignore[reportAny]  (JSON boundary; narrowed below)
    except (OSError, ValueError):
        return {}
    if not is_json_object(raw):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, int)}


def _save_strikes(strikes: dict[str, int]) -> None:
    path = pathlib.Path(strikes_file)
    if strikes:
        _ = path.write_text(json.dumps(strikes, indent=2), encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def _strike(strikes: dict[str, int], name: str, files: list[pathlib.Path]) -> None:
    """Count a non-outage failure; after MAX_STRIKES, move ``files`` to ``failed_dir`` and alert."""
    strikes[name] = strikes.get(name, 0) + 1
    if strikes[name] < MAX_STRIKES:
        return
    dest = pathlib.Path(failed_dir)
    dest.mkdir(exist_ok=True)
    for path in files:
        if path.exists():
            _ = shutil.move(path, dest / path.name)
    del strikes[name]
    logging.error("%s failed %d runs in a row; moved to %s", name, MAX_STRIKES, dest)
    send_gotify_notification(
        "TTS gave up on a file",
        f"{name} failed {MAX_STRIKES} runs in a row and was moved to text-to-speech/{failed_dir}/. See the log for the error.",
    )


def _held_text_files(state_path: pathlib.Path) -> list[pathlib.Path]:
    """Find the text file a batch state file holds.

    Returns:
        A one-element list, or empty if the state file can't be parsed.

    """
    try:
        raw: object = json.loads(state_path.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]  (JSON boundary; narrowed below)
    except (OSError, ValueError):
        return []
    txt = raw.get("txt_file") if is_json_object(raw) else None
    return [state_path.parent / txt] if isinstance(txt, str) and txt else []


def _remove_stale_partials() -> None:
    """Delete ``*.partial`` exports left by a run that was killed mid-export.

    Only files untouched for an hour are removed, so an export in progress outside the run
    lock (e.g. a manual audition.py) is left alone.
    """
    cutoff = datetime.now(tz=UTC).timestamp() - 3600
    for path in pathlib.Path(final_output_dir).rglob("*.partial"):
        if path.stat().st_mtime < cutoff:
            logging.warning("Removing stale partial export %s", path)
            path.unlink(missing_ok=True)


def process_files() -> None:
    """Collect finished Gemini batch jobs, then process all cleaned text files.

    One failing file never blocks the rest (or the feed publish that follows); it stays put
    and the next run retries it. If Google TTS itself is down, the remaining files are left
    for the next run rather than each waiting out its own retries. A file that fails
    ``MAX_STRIKES`` runs in a row for any other reason is moved to ``failed_dir``.

    Raises:
        RuntimeError: If anything failed (after everything else was processed).

    """
    _remove_stale_partials()
    rules = load_narrator_rules()
    strikes = _load_strikes()
    failed: list[str] = []
    try:
        failed_jobs = collect_batch_jobs()
    except Exception:
        logging.exception("Could not poll Gemini batch jobs; will retry next run")
        failed_jobs = []
        failed.append("batch-pending/")
    failed_job_names = {state_path.name for state_path, _exc in failed_jobs}
    for key in [k for k in strikes if k.endswith(".json") and k not in failed_job_names]:
        del strikes[key]  # the job has since been collected (or removed)
    for state_path, exc in failed_jobs:
        failed.append(state_path.name)
        if not is_tts_outage(exc):
            _strike(strikes, state_path.name, [state_path, *_held_text_files(state_path)])
    txt_files = sorted(pathlib.Path(input_dir).glob("*.txt"))
    for i, f in enumerate(txt_files):
        try:
            text_to_speech(f, rules)
        except Exception as exc:
            logging.exception("TTS failed for %s; leaving it for the next run", f.name)
            failed.append(f.name)
            if is_tts_outage(exc):
                remaining = len(txt_files) - i - 1
                if remaining:
                    logging.exception(
                        "Google TTS appears to be down; leaving %d more file(s) for the next run", remaining
                    )
                break
            _strike(strikes, f.name, [f])
        else:
            _ = strikes.pop(f.name, None)
    _save_strikes(strikes)
    if failed:
        msg = f"TTS failed for {len(failed)} item(s): {', '.join(failed)}"
        raise RuntimeError(msg)


if __name__ == "__main__":
    process_files()
