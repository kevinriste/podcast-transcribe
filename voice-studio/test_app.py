"""Voice Studio API checks with a temporary pipeline tree."""

# ruff: file-ignore[assert]

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from podcast_shared import is_json_array, is_json_object

import app as studio
from render import Preview


def _tree(root: Path) -> Path:
    config = root / "text-to-speech" / "narrators.yaml"
    config.parent.mkdir(parents=True)
    _ = config.write_text(
        "default:\n  voice: en-US-Wavenet-F\nnarrators:\n  - match_from: Example\n    voice: en-US-Neural2-A\n",
        encoding="utf-8",
    )
    archive = root / "prepare-text" / "text-input-cleaned-archive"
    archive.mkdir(parents=True)
    _ = (archive / "20261128-120000-Example.txt").write_text(
        "META_FROM: Example\nMETA_TITLE: First\n\nExample. First.\n\nHello world.", encoding="utf-8"
    )
    return config


def test_sources_lists_default_and_source() -> None:
    """List the default row and one indexed source."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _ = _tree(root)
        with patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}), TestClient(studio.app) as client:
            response = client.get("/api/sources")
        assert response.status_code == 200
        raw: object = response.json()  # pyright: ignore[reportAny]
        assert is_json_array(raw)
        names = [item.get("name") for item in raw if is_json_object(item)]
        assert "Default" in names
        assert "Example" in names


def test_preview_rejects_unknown_voice_422() -> None:
    """Reject a classic name absent from the live voice list."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _ = _tree(root)
        with (
            patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}),
            patch.object(studio, "get_classic_voices", return_value={"wavenet": ["en-US-Wavenet-F"]}),
            TestClient(studio.app) as client,
        ):
            response = client.post(
                "/api/preview",
                json={"source": "Example", "setting": {"voice": "en-US-Wavenet-ZZZ"}, "stamps": ["20261128-120000"]},
            )
        assert response.status_code == 422


def test_settings_put_invalid_422_file_unchanged() -> None:
    """An invalid save never changes the active YAML bytes."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        config = _tree(root)
        before = config.read_bytes()
        with patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}), TestClient(studio.app) as client:
            response = client.put(
                "/api/settings", json={"default": {"voice": "en-US-Wavenet-F", "speed": "fast"}, "rules": []}
            )
        assert response.status_code == 422
        assert config.read_bytes() == before


def test_published_audio_rejects_traversal() -> None:
    """A URL cannot escape the published audio directories."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _ = _tree(root)
        with patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}), TestClient(studio.app) as client:
            response = client.get("/audio/published/..%2F.env")
        assert response.status_code in {400, 404}


def test_page_and_preview_with_fake_render() -> None:
    """Serve the page and return a fake preview without a TTS call."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _ = _tree(root)
        fake = Preview("a" * 64, root / "fake.mp3", 100, 0.0004, cached=False)
        with (
            patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}),
            patch.object(studio, "get_classic_voices", return_value={"wavenet": ["en-US-Wavenet-F"]}),
            patch.object(studio, "render_preview", return_value=fake),
            TestClient(studio.app) as client,
        ):
            page = client.get("/")
            preview = client.post(
                "/api/preview",
                json={"source": "Example", "setting": {"voice": "en-US-Wavenet-F"}, "stamps": ["20261128-120000"]},
            )
        assert page.status_code == 200
        assert "Podcast voices" in page.text
        assert preview.status_code == 200
        raw: object = preview.json()  # pyright: ignore[reportAny]
        assert is_json_array(raw)
        assert is_json_object(raw[0])
        assert raw[0].get("cached") is False


def test_settings_put_rejects_mixed_engine_cast() -> None:
    """A classic cast voice on a Gemini narrator is refused and the file is untouched."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        config = _tree(root)
        before = config.read_bytes()
        default = {"voice": "gemini-3.8-flash-tts:Kore", "cast": {"asides": "en-US-Wavenet-B"}}
        with patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}), TestClient(studio.app) as client:
            response = client.put("/api/settings", json={"default": default, "rules": []})
        assert response.status_code == 422
        assert config.read_bytes() == before


def test_cast_sample_endpoint() -> None:
    """Render a cast voice sample through the preview cache."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        _ = _tree(root)
        rendered: list[str] = []

        def fake_render(text: str, setting: object, cache: Path) -> Preview:
            _ = setting
            rendered.append(text)
            return Preview("k", cache / "k.mp3", len(text), 0.01, cached=False)

        with (
            patch.dict(os.environ, {"PIPELINE_ROOT": str(root)}),
            patch.object(studio, "render_text", fake_render),
            TestClient(studio.app) as client,
        ):
            ok = client.post(
                "/api/cast-sample",
                json={"source": "Example", "role": "asides", "voice": "gemini-3.8-flash-tts:Arlo"},
            )
            bad = client.post("/api/cast-sample", json={"source": "Example", "role": "x", "voice": "m:Kore"})
        assert ok.status_code == 200
        assert rendered
        assert bad.status_code == 422


if __name__ == "__main__":
    test_sources_lists_default_and_source()
    test_preview_rejects_unknown_voice_422()
    test_settings_put_invalid_422_file_unchanged()
    test_published_audio_rejects_traversal()
    test_page_and_preview_with_fake_render()
    test_settings_put_rejects_mixed_engine_cast()
    test_cast_sample_endpoint()
