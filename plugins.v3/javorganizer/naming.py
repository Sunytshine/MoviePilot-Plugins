"""NGi-style configurable Jinja2 naming and classification for 115 paths."""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Dict, Optional

from jinja2.sandbox import SandboxedEnvironment

from .models import JavMetadata, ParsedFile


DEFAULT_DIRECTORY_TEMPLATE = (
    '{%- if category in ["FC2", "素人"] -%}'
    '{{ category }}/{{ number }}'
    '{%- else -%}'
    '{{ category }}/{{ actor | default("未知演员", true) }}/{{ number }}'
    '{%- endif -%}'
)
_OLD_DIRECTORY_TEMPLATE = "{{category}}/{{number}}"
DEFAULT_VIDEO_TEMPLATE = "{{ number }}"
DEFAULT_SUFFIX_TEMPLATE = "{{ subtitle }}{{ mosaic }}{{ resolution }}"
DEFAULT_MEDIA_TITLE_TEMPLATE = "{{ first_actor }} {{ number }} {{ title }}"
CATEGORY_DEFAULTS = {
    "ltx": "LTX", "censored": "日本有码", "uncensored": "日本无码",
    "amateur": "素人", "fc2": "FC2", "domestic": "国产",
    "western": "欧美", "unknown": "未知",
}
MOSAIC_DEFAULTS = {
    "ltx": "LTX破解", "cracked": "破解", "leak": "流出",
    "uncensored": "无码", "censored": "有码",
}

_env = SandboxedEnvironment(autoescape=False)
_env.filters["split"] = lambda value, sep=None: str(value).split(sep)


def _safe_segment(value: Any) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", str(value or "")).strip(" .")
    return text[:255]


def _limit_bytes(value: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        max_bytes = 255
    return value.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore").rstrip(" .")


def _render(template: str, context: Dict[str, Any], fallback: str) -> str:
    try:
        return _env.from_string(template or fallback).render(**context).strip()
    except Exception:
        return _env.from_string(fallback).render(**context).strip()


def normalize_directory_template(template: Any) -> str:
    value = str(template or "").strip()
    compact = re.sub(r"\s+", "", value).rstrip("\\")
    if not compact or compact == _OLD_DIRECTORY_TEMPLATE:
        return DEFAULT_DIRECTORY_TEMPLATE
    if compact in {
        re.sub(r"\s+", "", DEFAULT_DIRECTORY_TEMPLATE),
        re.sub(r"\s+", "", DEFAULT_DIRECTORY_TEMPLATE.replace(", true", "")),
    }:
        return DEFAULT_DIRECTORY_TEMPLATE
    return value


def migrate_naming_config(config: Dict[str, Any]) -> bool:
    """Remove the old root override and fold the suffix switch into the naming template."""
    migrated = "routing_rules" in config
    config.pop("routing_rules", None)
    if "preserve_suffix" in config:
        enabled = bool(config.pop("preserve_suffix"))
        if not enabled:
            config["video_suffix_template"] = ""
        elif config.get("video_suffix_template") == "":
            # The old renderer treated an empty suffix field as the default.
            config["video_suffix_template"] = DEFAULT_SUFFIX_TEMPLATE
        migrated = True
    previous_directory = config.get("directory_template")
    config["directory_template"] = normalize_directory_template(previous_directory)
    return migrated or bool(previous_directory and config["directory_template"] != previous_directory)


def validate_naming_templates(config: Dict[str, Any]) -> None:
    _env.from_string(normalize_directory_template(config.get("directory_template")))
    for key in ("video_template", "video_suffix_template", "resolution_template", "media_title_template"):
        if config.get(key):
            _env.from_string(str(config[key]))


def _category(parsed: ParsedFile, config: Dict[str, Any]) -> str:
    for line in str(config.get("category_rules", "") or "").splitlines():
        if "=>" not in line or line.lstrip().startswith("#"):
            continue
        pattern, label = [part.strip() for part in line.split("=>", 1)]
        if not pattern or not label or len(pattern) > 200:
            continue
        try:
            if re.search(pattern, parsed.number, flags=re.IGNORECASE):
                return _safe_segment(label)
        except re.error:
            continue
    key = "ltx" if parsed.is_ltx else parsed.category
    if key not in CATEGORY_DEFAULTS:
        key = "unknown"
    return _safe_segment(config.get(f"category_{key}", CATEGORY_DEFAULTS[key]))


def naming_context(parsed: ParsedFile, meta: Optional[JavMetadata], config: Dict[str, Any]) -> Dict[str, Any]:
    number = parsed.number
    actors = list(dict.fromkeys(name for actor in (meta.actors if meta else []) if (name := _safe_segment(actor.name))))
    try:
        threshold = max(0, int(config.get("multi_actor_threshold", 0) or 0))
    except (TypeError, ValueError):
        threshold = 0
    actor_folder = ", ".join(actors) or _safe_segment(config.get("unknown_actor", ""))
    if threshold and len(actors) > threshold:
        actor_folder = _safe_segment(config.get("multi_actor_label") or "多人合演")
    mosaic_key = (
        "ltx" if parsed.is_ltx else "leak" if parsed.is_leak else
        "cracked" if parsed.is_cracked else "uncensored" if parsed.is_uncensored else "censored"
    )
    resolution = "8K" if parsed.is_8k else "4K" if parsed.is_4k else ""
    enabled_resolution = {x.strip().upper() for x in str(config.get("resolution_types", "4K,8K")).split(",")}
    if resolution not in enabled_resolution:
        resolution = ""
    subtitle = str(config.get("subtitle_yes", "中字") if parsed.has_chinese_sub else config.get("subtitle_no", "") or "").strip()
    mosaic = str(config.get(f"mosaic_{mosaic_key}", MOSAIC_DEFAULTS[mosaic_key]) or "").strip()
    resolution_text = _render(str(config.get("resolution_template", "{{ resolution_text }}")), {"resolution_text": resolution}, "{{ resolution_text }}") if resolution else str(config.get("resolution_unknown", "") or "")
    source_name = PurePosixPath(parsed.raw_name).stem
    prefix, _, serial = number.partition("-")
    return {
        "number": number, "publish_number": number, "series_name": prefix,
        "serial_number": serial, "first_letter": prefix[:1],
        "category": _category(parsed, config), "actor": actor_folder,
        "first_actor": actors[0] if actors else "",
        "title": meta.display_title if meta else number,
        "originaltitle": meta.original_title if meta else "",
        "year": meta.year if meta else "", "director": meta.director if meta else "",
        "studio": meta.studio if meta else "", "publisher": meta.label if meta else "",
        "runtime": meta.runtime if meta else 0, "release": meta.release_date if meta else "",
        "series": meta.series if meta else "", "source_filename": source_name,
        "filename": source_name, "source_path": parsed.raw_name,
        "subtitle": f"-{subtitle}" if subtitle else "",
        "mosaic": f"-{mosaic}" if mosaic else "",
        "resolution": f"-{resolution_text}" if resolution_text else "",
        "resolution_text": resolution,
    }


def build_named_paths(parsed: ParsedFile, meta: Optional[JavMetadata], config: Dict[str, Any], root: str) -> tuple[str, str]:
    context = naming_context(parsed, meta, config)
    raw_dir = _render(normalize_directory_template(config.get("directory_template")), context, DEFAULT_DIRECTORY_TEMPLATE)
    try:
        max_bytes = max(0, min(int(config.get("directory_max_bytes", 0) or 0), 255))
    except (TypeError, ValueError):
        max_bytes = 0
    parts = [_limit_bytes(_safe_segment(part), max_bytes) for part in raw_dir.replace("\\", "/").split("/")]
    parts = [part for part in parts if part and part not in (".", "..")]
    if not parts:
        parts = [parsed.number]
    folder = f"{root.rstrip('/')}/{'/'.join(parts)}"
    stem = _safe_segment(_render(str(config.get("video_template", DEFAULT_VIDEO_TEMPLATE)), context, DEFAULT_VIDEO_TEMPLATE)) or parsed.number
    suffix_template = str(config.get("video_suffix_template", DEFAULT_SUFFIX_TEMPLATE) or "").strip()
    if suffix_template:
        stem += _safe_segment(_render(suffix_template, context, DEFAULT_SUFFIX_TEMPLATE))
    if parsed.part_suffix and not stem.endswith(parsed.part_suffix):
        stem += parsed.part_suffix
    return folder, f"{folder}/{_limit_bytes(stem, 240)}{parsed.ext}"


def media_title(parsed: ParsedFile, meta: JavMetadata, config: Dict[str, Any]) -> str:
    context = naming_context(parsed, meta, config)
    title = _render(str(config.get("media_title_template", DEFAULT_MEDIA_TITLE_TEMPLATE)), context, DEFAULT_MEDIA_TITLE_TEMPLATE)
    return re.sub(r"\s+", " ", title).strip() or f"{parsed.number} {meta.display_title}"
