"""Validated, comment-preserving narrator YAML reads and atomic saves."""

import os
import pathlib
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isclose

from podcast_shared import VoiceSetting, is_json_array, is_json_object
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from pipeline import load_narrator_config

_save_lock = threading.Lock()


@dataclass(slots=True)
class SourceSetting:
    """A source match and its selected narrator setting."""

    match_from: str
    setting: VoiceSetting


def read_settings(path: pathlib.Path) -> tuple[VoiceSetting, list[SourceSetting]]:
    """Read defaults and source rules through the pipeline's strict loader.

    Returns:
        Default setting and ordered source settings.

    """
    default, rules = load_narrator_config(path)
    return default.setting, [SourceSetting(rule.match_from, rule.setting) for rule in rules]


def _entry(setting: VoiceSetting, *, match_from: str = "") -> CommentedMap:
    entry = CommentedMap()
    if match_from:
        entry["match_from"] = match_from
    entry["voice"] = setting.voice
    if setting.style_prompt:
        entry["style_prompt"] = setting.style_prompt
    if not isclose(setting.speed, 1.0):
        entry["speed"] = setting.speed
    if setting.cast:
        entry["cast"] = _cast_entry(setting)
    return entry


def _cast_entry(setting: VoiceSetting) -> CommentedMap:
    cast = CommentedMap()
    if setting.cast.asides:
        cast["asides"] = setting.cast.asides
    if setting.cast.quotes:
        cast["quotes"] = list(setting.cast.quotes)
    return cast


def _update_entry(target: dict[str, object], setting: VoiceSetting, *, match_from: str = "") -> None:
    desired: dict[str, object] = {"voice": setting.voice}
    if match_from:
        desired["match_from"] = match_from
    if setting.style_prompt:
        desired["style_prompt"] = setting.style_prompt
    if not isclose(setting.speed, 1.0):
        desired["speed"] = setting.speed
    if setting.cast:
        desired["cast"] = _cast_entry(setting)
    for key in ("engine", "match_from", "voice", "style", "style_prompt", "speed", "cast"):
        if key not in desired:
            _ = target.pop(key, None)
    target.update(desired)


def save_settings(
    path: pathlib.Path, default: VoiceSetting, rules: list[SourceSetting], backup_dir: pathlib.Path
) -> None:
    """Validate, back up, and atomically replace narrator settings.

    Raises:
        ValueError: If the pipeline rejects the proposed config.

    """
    with _save_lock:
        yaml = YAML(typ="rt")
        yaml.preserve_quotes = True
        # Match the hand-written style: list items indented two spaces under their key.
        yaml.map_indent = 2
        yaml.sequence_indent = 4
        yaml.sequence_dash_offset = 2
        yaml.width = 4096
        old_bytes = path.read_bytes() if path.exists() else b""
        loaded: object = yaml.load(old_bytes.decode()) if old_bytes else CommentedMap()  # pyright: ignore[reportUnknownMemberType]
        if not is_json_object(loaded):
            msg = "narrators config must be a mapping"
            raise ValueError(msg)
        existing_default = loaded.get("default")
        if is_json_object(existing_default):
            _update_entry(existing_default, default)
        else:
            loaded["default"] = _entry(default)
        existing = loaded.get("narrators")
        entries: list[object] = existing if is_json_array(existing) else []
        loaded["narrators"] = entries
        for index, rule in enumerate(rules):
            current = entries[index] if index < len(entries) else None
            if is_json_object(current):
                _update_entry(current, rule.setting, match_from=rule.match_from)
            elif index < len(entries):
                entries[index] = _entry(rule.setting, match_from=rule.match_from)
            else:
                entries.append(_entry(rule.setting, match_from=rule.match_from))
        del entries[len(rules) :]
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
        temp_path = pathlib.Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                yaml.dump(loaded, stream)  # pyright: ignore[reportUnknownMemberType]
                stream.flush()
                os.fsync(stream.fileno())
            try:
                _ = load_narrator_config(temp_path)
            except (TypeError, ValueError) as exc:
                raise ValueError(str(exc)) from exc
            if old_bytes:
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
                backup = backup_dir / f"narrators-{stamp}.yaml"
                suffix = 1
                while backup.exists():
                    backup = backup_dir / f"narrators-{stamp}-{suffix}.yaml"
                    suffix += 1
                _ = shutil.copy2(path, backup)
            _ = temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)
