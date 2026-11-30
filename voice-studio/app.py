"""Private FastAPI settings, previews, and full render page."""

import os
import pathlib
import re
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from google.cloud import texttospeech
from podcast_shared import (
    CLASSIC_TIERS,
    GEMINI_MODELS,
    GEMINI_SPEAKERS,
    GEMINI_VOICE_CATALOG,
    PRICES_PER_1M_CHARS,
    STYLE_PRESETS,
    Cast,
    VoiceSetting,
    estimate_cost_usd,
    gemini_speakers,
    get_gemini_client,
    list_gemini_models,
    tier_of,
    validate_setting,
)
from pydantic import BaseModel, Field

from archive_index import Post, Source, find_published, projected_cost, rule_for, scan_sources
from config_io import SourceSetting, read_settings, save_settings
from render import cast_sample_text, job_status, load_samples, render_preview, render_text, start_full_render

app = FastAPI(title="Podcast Voice Studio")
_voice_cache: tuple[float, dict[str, list[str]]] | None = None
_model_cache: tuple[float, list[str]] | None = None


class CastInput(BaseModel):
    """Optional supporting voices: footnotes/embeds and quoted passages."""

    asides: str = ""
    quotes: list[str] = Field(default_factory=list)


class SettingInput(BaseModel):
    """JSON voice setting with explicit defaults."""

    voice: str
    style_prompt: str = ""
    speed: float = 1.0
    cast: CastInput = Field(default_factory=CastInput)

    def setting(self) -> VoiceSetting:
        """Convert to the shared setting type.

        Returns:
            A voice setting.

        """
        return VoiceSetting(self.voice, self.style_prompt, self.speed, Cast(self.cast.asides, list(self.cast.quotes)))


class CastSampleInput(BaseModel):
    """One cast voice to hear, reading the post's own footnote or quote when it has one."""

    source: str
    stamp: str = ""
    role: str
    voice: str
    speed: float = 1.0


class RuleInput(BaseModel):
    """One source narrator rule."""

    match_from: str
    setting: SettingInput


class SettingsInput(BaseModel):
    """Complete editable narrator settings payload."""

    default: SettingInput
    rules: list[RuleInput]


class CostInput(BaseModel):
    """Projected source cost request."""

    source: str
    setting: SettingInput


class PreviewInput(CostInput):
    """Up to three archived posts to preview."""

    stamps: list[str]


class RenderInput(CostInput):
    """A single archived post to render in full."""

    stamp: str


def _root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("PIPELINE_ROOT", str(pathlib.Path(__file__).resolve().parents[1])))


def _config() -> pathlib.Path:
    return _root() / "text-to-speech" / "narrators.yaml"


def _archive() -> pathlib.Path:
    return _root() / "prepare-text" / "text-input-cleaned-archive"


def _cache() -> pathlib.Path:
    cache = pathlib.Path(os.environ.get("VOICE_STUDIO_CACHE", str(_root() / "voice-studio" / "cache")))
    load_samples(cache)
    return cache


def _backups() -> pathlib.Path:
    return pathlib.Path(os.environ.get("VOICE_STUDIO_BACKUPS", str(_root() / "voice-studio" / "backups")))


def _audio_dirs() -> list[pathlib.Path]:
    audio = _root() / "dropcaster-docker" / "audio"
    return [audio, audio / "evergreen", _root() / "dropcaster-docker" / "audio-archive"]


def get_classic_voices() -> dict[str, list[str]]:
    """Fetch English Cloud TTS voice names, cached for 24 hours.

    Returns:
        Voice names grouped by tier.

    """
    global _voice_cache  # ruff: ignore[global-statement]
    if _voice_cache is not None and time.monotonic() - _voice_cache[0] < 86400:
        return _voice_cache[1]
    grouped: dict[str, list[str]] = {tier: [] for tier in CLASSIC_TIERS}
    response = texttospeech.TextToSpeechClient().list_voices()  # pyright: ignore[reportUnknownMemberType]
    for voice in response.voices:
        name = voice.name
        tier = tier_of(name)
        if name.startswith("en-") and tier in grouped:
            grouped[tier].append(name)
    grouped = {tier: sorted(set(names)) for tier, names in grouped.items()}
    _voice_cache = (time.monotonic(), grouped)
    return grouped


def get_gemini_models() -> list[str]:
    """List AI Studio TTS models, cached for 24 hours.

    Returns:
        Available model ids.

    """
    global _model_cache  # ruff: ignore[global-statement]
    if _model_cache is not None and time.monotonic() - _model_cache[0] < 86400:
        return _model_cache[1]
    models = list_gemini_models(get_gemini_client())
    _model_cache = (time.monotonic(), models)
    return models


def _validated(setting: SettingInput) -> VoiceSetting:
    selected = setting.setting()
    errors = validate_setting(selected)
    classic = [selected.voice, selected.cast.asides, *selected.cast.quotes]
    classic = [voice for voice in classic if voice and tier_of(voice) in CLASSIC_TIERS]
    if not errors and classic:
        available = {name for voices in get_classic_voices().values() for name in voices}
        errors.extend(f"Unknown Cloud TTS voice: {voice}" for voice in classic if voice not in available)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    return selected


def _sources() -> list[Source]:
    sources = scan_sources(_archive())
    _, rules = read_settings(_config())
    names = {source.name for source in sources}
    sources.extend(Source(rule.match_from, []) for rule in rules if rule.match_from not in names)
    return sources


def _source(name: str) -> Source:
    if name == "Default":
        default, rules = read_settings(_config())
        posts = [post for source in _sources() if rule_for(source, default, rules)[0] is None for post in source.posts]
        return Source("Default", posts)
    for source in _sources():
        if source.name == name:
            return source
    raise HTTPException(status_code=404, detail="Source not found")


def _post(source: Source, stamp: str) -> Post:
    for post in source.posts:
        if post.stamp == stamp:
            return post
    raise HTTPException(status_code=404, detail="Post not found")


@app.get("/")
def page() -> FileResponse:
    """Serve the single-file Voice Studio page.

    Returns:
        The static page.

    """
    return FileResponse(pathlib.Path(__file__).parent / "static" / "index.html")


@app.get("/api/catalog")
def catalog() -> dict[str, object]:
    """Serve available tiers, voices, styles, and list prices.

    Returns:
        Catalog data.

    """
    return {
        "tiers": [{"id": tier, "price_per_1m_chars": PRICES_PER_1M_CHARS[tier]} for tier in CLASSIC_TIERS],
        "classic_voices": get_classic_voices(),
        "gemini_models": [{"id": model, "label": GEMINI_MODELS.get(model, model)} for model in get_gemini_models()],
        "gemini_prices_per_1m_chars": {
            model: estimate_cost_usd(VoiceSetting(f"{model}:Kore"), 1_000_000, batch=False)
            for model in get_gemini_models()
        },
        "gemini_speakers": GEMINI_SPEAKERS,
        "gemini_speakers_by_model": {model: gemini_speakers(model) for model in get_gemini_models()},
        "gemini_voice_info": {
            v.name: {"persona": v.persona, "gender": v.gender, "pitch": v.pitch, "description": v.description}
            for v in GEMINI_VOICE_CATALOG
        },
        "style_presets": STYLE_PRESETS,
    }


@app.get("/api/sources")
def sources() -> list[dict[str, object]]:
    """List sources, current settings, costs and recent published availability.

    Returns:
        The default and all source rows.

    """
    _ = _cache()  # loads observed Gemini token ratios
    now = datetime.now(tz=UTC)
    default, rules = read_settings(_config())
    indexed = _sources()
    rows: list[dict[str, object]] = []
    for indexed_source in [Source("Default", []), *indexed]:
        if indexed_source.name == "Default":
            setting = default
            source = _source("Default")
            rule_index = None
        else:
            source = indexed_source
            rule_index, setting = rule_for(source, default, rules)
        rows.append(
            {
                "name": source.name,
                "posts": len(source.posts),
                "chars_30d": sum(post.chars for post in source.posts if post.published >= now - timedelta(days=30)),
                "rule_index": rule_index,
                "setting": asdict(setting),
                "cost_30d": projected_cost(source, setting, 30, now),
                "cost_90d": projected_cost(source, setting, 90, now),
                "recent": [
                    {
                        "stamp": post.stamp,
                        "title": post.title,
                        "published": post.published.isoformat(),
                        "chars": post.chars,
                        "has_published": find_published(post, _audio_dirs()) is not None,
                    }
                    for post in source.posts
                ],
            }
        )
    return rows


@app.get("/api/settings")
def current_settings() -> dict[str, object]:
    """Return editable default and ordered source rules.

    Returns:
        Current settings as JSON.

    """
    default, rules = read_settings(_config())
    return {
        "default": asdict(default),
        "rules": [{"match_from": rule.match_from, "setting": asdict(rule.setting)} for rule in rules],
    }


@app.post("/api/cost")
def cost(payload: CostInput) -> dict[str, float]:
    """Project a candidate setting over 30 and 90 days.

    Returns:
        Costs in USD.

    """
    _ = _cache()  # loads observed Gemini token ratios
    setting = _validated(payload.setting)
    source = _source(payload.source)
    now = datetime.now(tz=UTC)
    return {"cost_30d": projected_cost(source, setting, 30, now), "cost_90d": projected_cost(source, setting, 90, now)}


@app.post("/api/preview")
def preview(payload: PreviewInput) -> list[dict[str, object]]:
    """Render one to three short archived post excerpts.

    Returns:
        Preview URLs, costs, and published episode URLs.

    Raises:
        HTTPException: If the request is invalid.

    """
    if not 1 <= len(payload.stamps) <= 3 or len(set(payload.stamps)) != len(payload.stamps):
        raise HTTPException(status_code=422, detail="Choose one to three distinct posts")
    setting = _validated(payload.setting)
    source = _source(payload.source)
    rows: list[dict[str, object]] = []
    for stamp in payload.stamps:
        post = _post(source, stamp)
        result = render_preview(post, setting, _cache())
        published = find_published(post, _audio_dirs())
        rows.append(
            {
                "stamp": stamp,
                "title": post.title,
                "url": f"/audio/preview/{result.key}.mp3",
                "chars": result.chars,
                "cost_usd": result.cost_usd,
                "cached": result.cached,
                "published_url": f"/audio/published/{quote(published.name)}" if published else None,
            }
        )
    return rows


@app.post("/api/cast-sample")
def cast_sample(payload: CastSampleInput) -> dict[str, object]:
    """Render a short sample of one cast voice.

    Returns:
        The sample URL, the text read and its cost.

    Raises:
        HTTPException: If the role or voice is invalid.

    """
    if payload.role not in {"asides", "quotes"}:
        raise HTTPException(status_code=422, detail="role must be asides or quotes")
    gemini = ":" in payload.voice
    setting = _validated(SettingInput(voice=payload.voice, speed=1.0 if gemini else payload.speed))
    post = _post(_source(payload.source), payload.stamp) if payload.stamp else None
    text = cast_sample_text(post, payload.role)
    result = render_text(text, setting, _cache())
    return {
        "url": f"/audio/preview/{result.key}.mp3",
        "text": text,
        "cost_usd": result.cost_usd,
        "cached": result.cached,
    }


@app.put("/api/settings")
def settings(payload: SettingsInput) -> dict[str, str]:
    """Validate and atomically save all narrator settings.

    Returns:
        A save confirmation.

    Raises:
        HTTPException: If the pipeline rejects the proposed config.

    """
    default = _validated(payload.default)
    rules = [SourceSetting(rule.match_from, _validated(rule.setting)) for rule in payload.rules]
    try:
        save_settings(_config(), default, rules, _backups())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "saved"}


@app.post("/api/render")
def full_render(payload: RenderInput) -> dict[str, str | float]:
    """Start one full episode render in the background.

    Returns:
        Job id and estimated synchronous synthesis cost.

    """
    setting = _validated(payload.setting)
    post = _post(_source(payload.source), payload.stamp)
    return {
        "job_id": start_full_render(post, setting),
        "est_cost_usd": estimate_cost_usd(setting, post.chars, batch=False),
    }


@app.get("/api/render/{job_id}")
def render_status(job_id: str) -> dict[str, str]:
    """Return a background render's state.

    Returns:
        State and result name or error.

    Raises:
        HTTPException: If the job does not exist.

    """
    try:
        return job_status(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc


@app.get("/audio/preview/{key}.mp3")
def preview_audio(key: str) -> FileResponse:
    """Serve a cached preview by its content hash.

    Returns:
        Cached MP3.

    Raises:
        HTTPException: If the hash or file is unknown.

    """
    if re.fullmatch(r"[0-9a-f]{64}", key) is None:
        raise HTTPException(status_code=404, detail="Preview not found")
    path = _cache() / f"{key}.mp3"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Preview not found")
    return FileResponse(path, media_type="audio/mpeg")


@app.get("/audio/published/{name}")
def published_audio(name: str) -> FileResponse:
    """Serve only published files referenced by indexed posts.

    Returns:
        Published MP3.

    Raises:
        HTTPException: If the name is unsafe or not indexed.

    """
    if "/" in name or ".." in name or "\\" in name:
        raise HTTPException(status_code=404, detail="Episode not found")
    for source in _sources():
        for post in source.posts:
            path = find_published(post, _audio_dirs())
            if path is not None and path.name == name:
                return FileResponse(path, media_type="audio/mpeg")
    raise HTTPException(status_code=404, detail="Episode not found")
