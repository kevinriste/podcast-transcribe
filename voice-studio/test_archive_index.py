"""Offline cleaned archive and published-audio lookup checks."""

# ruff: file-ignore[assert]

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from podcast_shared import PRICES_PER_1M_CHARS, VoiceSetting

from archive_index import Post, Source, find_published, projected_cost, rule_for, scan_sources
from config_io import SourceSetting


def _write(path: Path, source: str, title: str, body: str) -> None:
    _ = path.write_text(f"META_FROM: {source}\nMETA_TITLE: {title}\n\n{body}", encoding="utf-8")


def test_scan_groups_and_windows() -> None:
    """Group exact source names and omit posts outside the window."""
    now = datetime(2026, 11, 29, tzinfo=UTC)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _write(root / "20261128-120000-First.txt", "Example Source", "First", "abc")
        _write(root / "20261127-120000-Second.txt", "Example Source", "Second", "abcd")
        _write(root / "20260801-120000-Old.txt", "Other Source", "Old", "abc")
        sources = scan_sources(root, now=now)
        assert len(sources) == 1
        assert sources[0].name == "Example Source"
        assert len(sources[0].posts) == 2
        assert sources[0].posts[0].title == "First"


def test_source_rule_uses_pipeline_matching() -> None:
    """The first casefold substring rule wins."""
    source = Source("Matthew Yglesias", [])
    rules = [
        SourceSetting("yglesias", VoiceSetting("en-US-Neural2-A")),
        SourceSetting("Matthew", VoiceSetting("en-US-Wavenet-F")),
    ]
    index, setting = rule_for(source, VoiceSetting("en-US-Wavenet-F"), rules)
    assert index == 0
    assert setting.voice == "en-US-Neural2-A"


def test_find_published() -> None:
    """Return none if absent and prefer the first audio directory."""
    now = datetime(2026, 11, 29, tzinfo=UTC)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        feed, archive = root / "feed", root / "archive"
        feed.mkdir()
        archive.mkdir()
        post = Post(root / "post.txt", "20261129-120000", "A", "Example", 10, now)
        assert find_published(post, [feed, archive]) is None
        first = feed / "Example- 20261129-120000-A.mp3"
        second = archive / first.name
        _ = first.write_bytes(b"ID3")
        _ = second.write_bytes(b"ID3")
        assert find_published(post, [feed, archive]) == first


def test_projected_cost_wavenet() -> None:
    """Sum the characters of posts inside the chosen window."""
    now = datetime(2026, 11, 29, tzinfo=UTC)
    posts = [
        Post(Path("a"), "20261129-120000", "A", "Example", 500_000, now),
        Post(Path("b"), "20261128-120000", "B", "Example", 500_000, now - timedelta(days=1)),
    ]
    assert (
        projected_cost(Source("Example", posts), VoiceSetting("en-US-Wavenet-F"), 30, now)
        == PRICES_PER_1M_CHARS["wavenet"]
    )


if __name__ == "__main__":
    test_scan_groups_and_windows()
    test_source_rule_uses_pipeline_matching()
    test_find_published()
    test_projected_cost_wavenet()
