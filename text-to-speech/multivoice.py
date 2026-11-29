"""Multi-voice rendering shared by comment-highlights episodes and block-quote articles.

The shared core is a list of ``(text, speaker)`` utterances rendered through Google
Cloud TTS, where ``assign_voice`` maps each speaker to a stable voice (the narrator
voice for ``"NARRATOR"``, otherwise a deterministic pick from a rotating quote pool)
and ``render_utterances`` synthesizes them. Each concept supplies its own planner
that turns source content into utterances:

- comment briefings: ``parse_segments`` + ``plan_utterances`` (speaker-tagged
  NARRATOR / QUOTE <name> briefing, with "<name> wrote:" attributions);
- block-quote articles: ``plan_article_utterances`` (body text with block quotes
  marked by ``BLOCKQUOTE_MARKER``, each distinct quote read in a varied voice).

Voices are configured in narrators.yaml so the tier can be flipped without code
changes.
"""

import hashlib
import io
import logging
import re

import httpx
from google.api_core import retry
from google.api_core.exceptions import (
    DeadlineExceeded,
    InternalServerError,
    InvalidArgument,
    RetryError,
    ServiceUnavailable,
    TooManyRequests,
)
from google.cloud import texttospeech
from google.genai import errors as genai_errors
from podcast_shared import ASIDE_MARKER, BLOCKQUOTE_MARKER
from pydub import AudioSegment

__all__ = [
    "ASIDE_MARKER",
    "BLOCKQUOTE_MARKER",
    "DEFAULT_NARRATOR_VOICE",
    "DEFAULT_QUOTE_POOL",
    "TTS_RETRY",
    "assign_voice",
    "parse_segments",
    "plan_article_utterances",
    "plan_utterances",
    "render_utterances",
    "strip_markers",
]

# Defaults (overridable via narrators.yaml `comment_voices:`). Narrator matches the
# article default (en-US-Wavenet-F); quote pool is other WaveNet speakers.
DEFAULT_NARRATOR_VOICE = "en-US-Wavenet-F"
DEFAULT_QUOTE_POOL = ["en-US-Wavenet-D", "en-US-Wavenet-C", "en-US-Wavenet-A", "en-US-Wavenet-E"]

# Google Cloud TTS calls get no retries by default, so one transient 503 used to abort the
# whole cron run. Back off and retry transient errors for up to 5 minutes per request.
TTS_RETRY = retry.Retry(
    predicate=retry.if_exception_type(ServiceUnavailable, InternalServerError, DeadlineExceeded, TooManyRequests),
    initial=2.0,
    maximum=30.0,
    multiplier=2.0,
    timeout=300.0,
)
# Total deadline per request, retries included. Without it a hung gRPC call blocks forever
# (the default is no timeout) and the cron run holds its lock indefinitely.
TTS_TIMEOUT = 300.0
_TTS_OUTAGE_ERRORS = (
    ServiceUnavailable,
    InternalServerError,
    DeadlineExceeded,
    TooManyRequests,
    RetryError,
    genai_errors.ServerError,
    httpx.TransportError,
)


def is_tts_outage(exc: BaseException) -> bool:
    """Whether ``exc`` (or anything in its cause/context chain) means a TTS service is unavailable.

    Covers Google Cloud TTS (WaveNet) errors that survived ``TTS_RETRY`` and Gemini API
    server errors, rate limits and connection failures.

    Returns:
        True for transient service-side errors, as opposed to a problem with this particular text.

    """
    seen: BaseException | None = exc
    for _ in range(10):  # cause/context chains are short; the bound guards against cycles
        if seen is None:
            return False
        if isinstance(seen, _TTS_OUTAGE_ERRORS):
            return True
        if isinstance(seen, genai_errors.ClientError) and seen.code == 429:
            return True
        seen = seen.__cause__ or seen.__context__
    return False


PAUSE_MS = 400
_MAX_TTS_BYTES = 4800  # Google Cloud TTS hard limit is 5000 bytes per request

_QUOTE_RE = re.compile(r"^QUOTE\s+(.+?):\s*(.*)$", re.DOTALL)
_NARRATOR_RE = re.compile(r"^NARRATOR:\s*(.*)$", re.DOTALL)


def parse_segments(body: str) -> list[tuple[str, str]]:
    """Split a speaker-tagged briefing into (role, text) segments.

    Returns:
        One (role, text) tuple per non-blank segment; role is "NARRATOR" or the
        commenter name. Blocks matching neither prefix extend the previous segment.

    """
    segments: list[tuple[str, str]] = []
    for raw_block in re.split(r"\n\s*\n", body.strip()):
        block = raw_block.strip()
        if not block:
            continue
        narrator = _NARRATOR_RE.match(block)
        if narrator:
            segments.append(("NARRATOR", narrator.group(1).strip()))
            continue
        quote = _QUOTE_RE.match(block)
        if quote:
            segments.append((quote.group(1).strip(), quote.group(2).strip()))
            continue
        if segments:
            role, text = segments[-1]
            segments[-1] = (role, f"{text} {block}".strip())
    return segments


def plan_utterances(
    segments: list[tuple[str, str]],
    from_name: str,
    title: str,
    article_summary: str = "",
) -> list[tuple[str, str]]:
    """Expand parsed segments into ordered (text, speaker) utterances.

    The narrator speaks the title/author intro, the original article summary, framing,
    and each quote's attribution ("<name> wrote:"); the commenter speaker reads only
    their words.

    Returns:
        Ordered (text, speaker) pairs; speaker is "NARRATOR" or a commenter name.

    """
    header = f"{from_name}. {title}." if (from_name or title) else ""
    out: list[tuple[str, str]] = []
    if header:
        out.append((header, "NARRATOR"))
    if article_summary.strip():
        out.append((article_summary.strip(), "NARRATOR"))
    for role, text in segments:
        if not text:
            continue
        if role == "NARRATOR":
            out.append((text, "NARRATOR"))
        else:
            out.extend([(f"{role} wrote:", "NARRATOR"), (text, role)])
    if header:
        out.append((header, "NARRATOR"))
    return out


def plan_article_utterances(
    body: str, marker: str = BLOCKQUOTE_MARKER, aside_marker: str = ASIDE_MARKER
) -> list[tuple[str, str]]:
    """Turn article body text into ``(text, speaker)`` utterances for multi-voice render.

    Lines the intake prefixed with ``marker`` are quoted passages; lines prefixed with
    ``aside_marker`` are rendered embed asides (voiced by the meta-narrator aside voice);
    everything else is the author's own words, spoken by the narrator. Consecutive quote
    lines merge into one utterance so a multi-paragraph quote is read in a single voice,
    and consecutive narrator lines likewise merge (joined with newlines, matching what the
    single-voice path feeds Google TTS) so a run of the author's own paragraphs renders as
    one utterance instead of one-per-paragraph. Each quote's speaker key is its own text,
    so distinct quotes get deterministically varied voices via ``assign_voice`` — the same
    mechanism the comment path uses for commenter names; asides use the fixed ``"ASIDE"``
    speaker.

    Returns:
        Ordered ``(text, speaker)`` pairs; speaker is ``"NARRATOR"``, ``"ASIDE"``, or the
        quote text.

    """
    marker_key = marker.strip()
    aside_key = aside_marker.strip()
    out: list[tuple[str, str]] = []
    quote_run: list[str] = []
    narrator_run: list[str] = []

    def flush_quote() -> None:
        if quote_run:
            quote_text = " ".join(quote_run)
            out.append((quote_text, quote_text))
            quote_run.clear()

    def flush_narrator() -> None:
        if narrator_run:
            out.append(("\n".join(narrator_run), "NARRATOR"))
            narrator_run.clear()

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(marker_key):
            flush_narrator()
            quote_run.append(line[len(marker_key) :].strip())
        elif line.startswith(aside_key):
            flush_quote()
            flush_narrator()
            out.append((line[len(aside_key) :].strip(), "ASIDE"))
        else:
            flush_quote()
            narrator_run.append(line)
    flush_quote()
    flush_narrator()
    return out


def strip_markers(text: str, marker: str = BLOCKQUOTE_MARKER) -> str:
    """Remove block-quote markers, leaving the quoted text and layout intact.

    Used by the single-voice paths so the marker is never spoken when an episode
    falls below the multi-voice threshold or routes to a non-WaveNet engine. Removes
    both the block-quote marker and the embed-aside marker, leaving their text.

    Returns:
        The text with every marker occurrence removed.

    """
    return text.replace(marker, "").replace(ASIDE_MARKER, "")


def assign_voice(speaker: str, narrator_voice: str, quote_pool: list[str], aside_voice: str = "") -> str:
    """Return the Google TTS voice for a speaker, stable across runs.

    Returns:
        The narrator voice for "NARRATOR"; the aside voice for "ASIDE" (falling back
        to the narrator voice when unset); otherwise a pool voice chosen by a stable
        hash of the commenter name.

    """
    if speaker == "NARRATOR":
        return narrator_voice
    if speaker == "ASIDE":
        return aside_voice or narrator_voice
    digest = hashlib.sha256(speaker.encode("utf-8")).digest()
    return quote_pool[digest[0] % len(quote_pool)]


def _chunk(text: str, max_bytes: int) -> list[str]:
    """Split text into <= max_bytes chunks at sentence/space boundaries.

    Returns:
        The chunks, in order.

    """
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    chunks: list[str] = []
    current = ""
    for piece in re.split(r"(?<=[.!?])\s+", text):
        candidate = f"{current} {piece}".strip()
        if len(candidate.encode("utf-8")) > max_bytes and current:
            chunks.append(current)
            current = piece
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _synth(client: texttospeech.TextToSpeechClient, text: str, voice: str, speed: float = 1.0) -> AudioSegment | None:
    """Synthesize one utterance via Google Cloud TTS (chunked if long).

    Returns:
        The audio, or None if nothing was produced.

    """
    parts: list[AudioSegment] = []
    for chunk in _chunk(text, _MAX_TTS_BYTES):
        voice_params = texttospeech.VoiceSelectionParams(language_code="-".join(voice.split("-")[:2]), name=voice)
        synthesis_input = texttospeech.SynthesisInput(text=chunk)
        with_fx = texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MP3,
            effects_profile_id=["headphone-class-device"],
            speaking_rate=speed,
        )
        try:
            response = client.synthesize_speech(  # pyright: ignore[reportUnknownMemberType]
                request={"input": synthesis_input, "voice": voice_params, "audio_config": with_fx},
                retry=TTS_RETRY,
                timeout=TTS_TIMEOUT,
            )
        except InvalidArgument:
            # Studio / Chirp3-HD voices reject effects profiles; retry plain.
            plain = texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3, speaking_rate=speed)
            response = client.synthesize_speech(  # pyright: ignore[reportUnknownMemberType]
                request={"input": synthesis_input, "voice": voice_params, "audio_config": plain},
                retry=TTS_RETRY,
                timeout=TTS_TIMEOUT,
            )
        parts.append(AudioSegment.from_mp3(io.BytesIO(response.audio_content)))
    if not parts:
        return None
    combined = parts[0]
    for part in parts[1:]:
        combined += part
    return combined


def render_utterances(
    utterances: list[tuple[str, str]],
    narrator_voice: str,
    quote_pool: list[str],
    aside_voice: str = "",
    speed: float = 1.0,
) -> list[AudioSegment]:
    """Synthesize planned utterances, each in its assigned voice.

    Returns:
        Audio segments interleaved with short pauses, ready to stitch. Utterances
        that fail to synthesize are skipped.

    """
    client = texttospeech.TextToSpeechClient()
    pause = AudioSegment.silent(duration=PAUSE_MS)
    out: list[AudioSegment] = []
    for text, speaker in utterances:
        audio = _synth(client, text, assign_voice(speaker, narrator_voice, quote_pool, aside_voice), speed)
        if audio is None:
            logging.warning("No audio for utterance by %s; skipping", speaker)
            continue
        if out:
            out.append(pause)
        out.append(audio)
    return out
