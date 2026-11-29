"""The per-feed ``include_pattern`` filter for check-rss.py."""

import re


def compile_include_pattern(pattern: str | None) -> re.Pattern[str] | None:
    """Compile a feed's ``include_pattern`` (case-insensitive).

    Returns:
        The compiled pattern, or None when the feed has no pattern.

    """
    return re.compile(pattern, re.IGNORECASE) if pattern else None


def entry_is_included(include_pattern: re.Pattern[str] | None, entry: object) -> bool:
    """Whether a feed entry passes the feed's ``include_pattern`` filter.

    Searches the entry title and summary (YouTube feeds put the video
    description in the summary). A feed without a pattern includes everything.

    Returns:
        True if there is no pattern or it matches the title or summary.

    """
    if include_pattern is None:
        return True
    title = str(getattr(entry, "title", "") or "")
    summary = str(getattr(entry, "summary", "") or "")
    return include_pattern.search(f"{title}\n{summary}") is not None
