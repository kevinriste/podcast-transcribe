"""Index cleaned text archives and locate corresponding published episodes."""

import pathlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from podcast_shared import VoiceSetting, estimate_cost_usd, parse_voice, split_metadata

from config_io import SourceSetting
from pipeline import NarratorRule, resolve_narrator

_STAMP = re.compile(r"^(\d{8}-\d{6})")


@dataclass(slots=True)
class Post:
    """One cleaned, archived input text."""

    path: pathlib.Path
    stamp: str
    title: str
    from_name: str
    chars: int
    published: datetime


@dataclass(slots=True)
class Source:
    """A source and its recent cleaned posts, newest first."""

    name: str
    posts: list[Post]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def scan_sources(archive_dir: pathlib.Path, days: int = 90, now: datetime | None = None) -> list[Source]:
    """Read recent cleaned archives and group them by exact trimmed META_FROM.

    Returns:
        Sources sorted by post count, with newest posts first.

    """
    today = _aware(now or datetime.now(tz=UTC))
    cutoff = today - timedelta(days=days)
    grouped: dict[str, list[Post]] = {}
    seen: set[tuple[str, str]] = set()
    if not archive_dir.exists():
        return []
    for path in archive_dir.glob("*.txt"):
        match = _STAMP.match(path.name)
        if match is None:
            continue
        stamp = match.group(1)
        metadata, body = split_metadata(path.read_text(encoding="utf-8"))
        if metadata.get("body_format") == "html":
            continue
        title = metadata.get("title", "").strip() or path.stem.removeprefix(f"{stamp}-")
        source = metadata.get("from", "").strip()
        if not source or (stamp, title) in seen:
            continue
        raw_date = metadata.get("pub_date", "")
        try:
            published = (
                _aware(datetime.fromisoformat(raw_date))
                if raw_date
                else _aware(datetime.strptime(stamp, "%Y%m%d-%H%M%S"))
            )  # ruff: ignore[call-datetime-strptime-without-zone]
        except ValueError:
            published = _aware(datetime.strptime(stamp, "%Y%m%d-%H%M%S"))  # ruff: ignore[call-datetime-strptime-without-zone]
        if published < cutoff or published > today + timedelta(days=1):
            continue
        seen.add((stamp, title))
        grouped.setdefault(source, []).append(Post(path, stamp, title, source, len(body), published))
    sources = [
        Source(name, sorted(posts, key=lambda post: post.published, reverse=True)) for name, posts in grouped.items()
    ]
    return sorted(sources, key=lambda source: (-len(source.posts), source.name.casefold()))


def rule_for(source: Source, default: VoiceSetting, rules: list[SourceSetting]) -> tuple[int | None, VoiceSetting]:
    """Resolve a source using the pipeline's first matching rule semantics.

    Returns:
        Rule index (or None) and effective setting.

    """
    pipeline_rules = [NarratorRule(rule.match_from, "wavenet", "", "") for rule in rules]
    fallback = NarratorRule("", "wavenet", "", "")
    matched = resolve_narrator({"from": source.name}, pipeline_rules, fallback)
    for index, candidate in enumerate(pipeline_rules):
        if matched is candidate:
            return index, rules[index].setting
    return None, default


def find_published(post: Post, audio_dirs: list[pathlib.Path]) -> pathlib.Path | None:
    """Find the first published MP3 containing a post's receipt stamp.

    Returns:
        The path, or None if no episode exists.

    """
    for directory in audio_dirs:
        for path in sorted(directory.glob(f"*{post.stamp}*.mp3")):
            if path.is_file():
                return path
    return None


def projected_cost(source: Source, s: VoiceSetting, days: int, now: datetime) -> float:
    """Sum estimated list cost of this source's posts within a time window.

    Returns:
        Projected USD.

    """
    cutoff = _aware(now) - timedelta(days=days)
    _, model = parse_voice(s.voice)
    return sum(
        estimate_cost_usd(s, post.chars, batch=model is not None) for post in source.posts if post.published >= cutoff
    )
