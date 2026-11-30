"""Voice Studio YAML round-trip safety checks."""

# ruff: file-ignore[assert]

from pathlib import Path
from tempfile import TemporaryDirectory

from podcast_shared import Cast, VoiceSetting

from config_io import SourceSetting, read_settings, save_settings

SAMPLE = "# Keep this comment\ndefault_voice: Sulafat\nnarrators:\n  - match_from: Example Source # Keep source comment\n    engine: gemini-flash\n    voice: Kore # Keep voice comment\ncomment_voices:\n  narrator: en-US-Wavenet-F\n"


def test_save_round_trip_keeps_comments() -> None:
    """Keep unrelated config and comments when changing a source setting."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "narrators.yaml"
        backups = Path(directory) / "backups"
        _ = path.write_text(SAMPLE, encoding="utf-8")
        save_settings(
            path,
            VoiceSetting("en-US-Wavenet-F"),
            [SourceSetting("Example Source", VoiceSetting("en-US-Neural2-A"))],
            backups,
        )
        written = path.read_text(encoding="utf-8")
        assert "# Keep this comment" in written
        assert "# Keep source comment" in written
        assert "# Keep voice comment" in written
        assert "comment_voices:" in written
        assert read_settings(path)[1][0].setting.voice == "en-US-Neural2-A"


def test_save_rejects_invalid_leaves_file() -> None:
    """An invalid setting leaves the original file byte-for-byte intact."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "narrators.yaml"
        backups = Path(directory) / "backups"
        old = SAMPLE.encode()
        _ = path.write_bytes(old)
        error = ""
        try:
            save_settings(path, VoiceSetting("en-US-Wavenet-F", speed=9.0), [], backups)
        except ValueError as exc:
            error = str(exc)
        assert "speed" in error
        assert path.read_bytes() == old
        assert not list(Path(directory).glob("*.tmp"))


def test_save_is_atomic_and_backs_up() -> None:
    """Replace the original inode and save its old bytes as one backup."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "narrators.yaml"
        backups = Path(directory) / "backups"
        old = SAMPLE.encode()
        _ = path.write_bytes(old)
        inode = path.stat().st_ino
        save_settings(path, VoiceSetting("en-US-Wavenet-F"), [], backups)
        assert path.stat().st_ino != inode
        copies = list(backups.glob("narrators-*.yaml"))
        assert len(copies) == 1
        assert copies[0].read_bytes() == old


def test_save_writes_and_removes_cast() -> None:
    """Write a cast under the rule, then drop the key when the cast is cleared."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "narrators.yaml"
        backups = Path(directory) / "backups"
        _ = path.write_text(SAMPLE, encoding="utf-8")
        cast = Cast("en-US-Wavenet-B", ["en-US-Wavenet-A", "en-US-Wavenet-C"])
        rule = SourceSetting("Example Source", VoiceSetting("en-US-Neural2-A", cast=cast))
        save_settings(path, VoiceSetting("en-US-Wavenet-F"), [rule], backups)
        written = path.read_text(encoding="utf-8")
        assert "cast:" in written
        assert "# Keep source comment" in written
        assert read_settings(path)[1][0].setting.cast == cast
        save_settings(
            path,
            VoiceSetting("en-US-Wavenet-F"),
            [SourceSetting("Example Source", VoiceSetting("en-US-Neural2-A"))],
            backups,
        )
        assert "cast:" not in path.read_text(encoding="utf-8")
        assert not read_settings(path)[1][0].setting.cast


if __name__ == "__main__":
    test_save_round_trip_keeps_comments()
    test_save_rejects_invalid_leaves_file()
    test_save_is_atomic_and_backs_up()
    test_save_writes_and_removes_cast()
