"""YouTube intake via yt-dlp: list a playlist, read a video's details, download its audio.

YouTube episodes bypass the TTS pipeline: yt-dlp fetches the audio, FFmpeg turns it
into an MP3 in the feed directory, and the MP3 gets ID3 tags with a short summary of
the video description. Used by the imap ``youtube`` email intake and the rss
``youtube`` feed mode.

The rss mode lists playlists with yt-dlp rather than YouTube's own
``feeds/videos.xml`` endpoint, which goes down for stretches (all 404s).
"""

import logging
import pathlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import yt_dlp

from podcast_shared import apply_id3_tags, generate_summary, set_file_pub_date
from podcast_shared.json_narrow import is_json_array, is_json_object

if TYPE_CHECKING:
    from yt_dlp import _Params  # pyright: ignore[reportPrivateUsage]

logger = logging.getLogger(__name__)

# Matches the RSS feed's newest-15 window, so a last-seen video that drops out of
# the playlist can never trigger a backfill of the whole playlist.
PLAYLIST_WINDOW = 15

_GUID_PREFIX = "yt:video:"


@dataclass(frozen=True, slots=True)
class YoutubeEntry:
    """A video, shaped like the feedparser entry fields check-rss.py reads."""

    id: str
    title: str
    link: str
    published: str
    summary: str


def video_guid(video_id: str) -> str:
    """Build a video's GUID in the ``yt:video:<id>`` form YouTube's RSS feeds use.

    Returns:
        The GUID string.

    """
    return f"{_GUID_PREFIX}{video_id}"


def video_id_from_guid(guid: str) -> str:
    """Extract the video ID from a ``yt:video:<id>`` GUID.

    Returns:
        The video ID (the GUID unchanged if it has no prefix).

    """
    return guid.removeprefix(_GUID_PREFIX)


def list_playlist(playlist_url: str, limit: int = PLAYLIST_WINDOW) -> tuple[str, list[str]]:
    """List a playlist's first ``limit`` video IDs in playlist order, without per-video requests.

    Returns:
        (playlist title, video IDs). The playlist should be newest-first, like a
        channel's uploads or a show's episode playlist.

    Raises:
        RuntimeError: If yt-dlp returns no playlist entries.

    """
    opts: _Params = {"extract_flat": "in_playlist", "playlistend": limit, "quiet": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info: object = ydl.extract_info(playlist_url, download=False)
    if not is_json_object(info):
        msg = f"yt-dlp returned no playlist info for {playlist_url}"
        raise RuntimeError(msg)
    entries = info.get("entries")
    ids = [str(e["id"]) for e in entries if is_json_object(e) and e.get("id")] if is_json_array(entries) else []
    if not ids:
        msg = f"yt-dlp listed no videos for {playlist_url}"
        raise RuntimeError(msg)
    return str(info.get("title") or ""), ids[:limit]


def fetch_video_entry(video_id: str) -> YoutubeEntry:
    """Read one video's title, publish time and description (no download).

    Returns:
        The video as a :class:`YoutubeEntry`; ``published`` is an ISO-8601 UTC time.

    Raises:
        RuntimeError: If yt-dlp returns no info for the video.

    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    opts: _Params = {"quiet": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info: object = ydl.extract_info(url, download=False)
    if not is_json_object(info):
        msg = f"yt-dlp returned no info for {url}"
        raise RuntimeError(msg)
    timestamp = info.get("timestamp")
    upload_date = str(info.get("upload_date") or "")
    if isinstance(timestamp, (int, float)):
        published = datetime.fromtimestamp(timestamp, tz=UTC).isoformat()
    elif upload_date:
        published = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=UTC).isoformat()
    else:
        published = datetime.now(tz=UTC).isoformat()
    return YoutubeEntry(
        id=video_guid(video_id),
        title=str(info.get("title") or ""),
        link=str(info.get("webpage_url") or url),
        published=published,
        summary=str(info.get("description") or ""),
    )


def download_youtube_audio(
    video_url: str,
    audio_dir: str,
    *,
    pub_date: datetime | None = None,
) -> pathlib.Path | None:
    """Download ``video_url`` as a tagged MP3 into ``audio_dir``.

    Uses non-HLS audio and the Android player client, which avoids the HLS
    fragment failures the web client hits. When ``pub_date`` is given, the MP3's
    mtime is set to it so Dropcaster orders the episode by its publish date.

    Returns:
        The MP3 path, or None when yt-dlp finished without producing one.
        Download errors raised by yt-dlp propagate to the caller.

    """
    logger.info("fetching youtube audio: %s", video_url)
    ydl_opts: _Params = {
        "format": "bestaudio[protocol!=m3u8][protocol!=m3u8_native]/bestaudio/best",
        "extractor_args": {"youtube": {"player_client": ["android"]}},
        "fragment_retries": 10,
        "retries": 5,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            },
        ],
        "outtmpl": f"{audio_dir}/%(uploader)s- %(title)s.%(ext)s",
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(video_url, download=True)
        base_filename: str = str(ydl.prepare_filename(info))
    mp3_path = pathlib.Path(base_filename).with_suffix(".mp3")
    info_dict: dict[str, object] = dict(info) if info else {}
    video_title: str = str(info_dict.get("title") or "YouTube Video")
    webpage_url: str = str(info_dict.get("webpage_url") or video_url)
    video_description: str = str(info_dict.get("description") or "")
    if not mp3_path.exists():
        logger.error("Expected MP3 not found: %s", mp3_path)
        return None
    summary = generate_summary(video_description, video_title)
    description_body = summary or "Summary unavailable."
    description = (
        f'{video_title}<br/><br/>{description_body}<br/><br/>Source: <a href="{webpage_url}">{webpage_url}</a>'
    )
    apply_id3_tags(str(mp3_path), title=video_title, description=description, source_url=webpage_url, v1=1)
    if pub_date is not None:
        set_file_pub_date(str(mp3_path), pub_date)
    return mp3_path
