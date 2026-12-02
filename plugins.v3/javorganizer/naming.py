"""Render bounded naming templates without exposing plugin objects to templates."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath

from jinja2 import TemplateError, nodes
from jinja2.filters import do_default
from jinja2.sandbox import ImmutableSandboxedEnvironment

from .models import JavMetadata, ParsedFile

DEFAULT_FOLDER_TEMPLATE = (
    '{%- if category in ["FC2", "素人"] -%} {{ category }}/{{ number }} '
    '{%- else -%} {{ category }}/{{ actor | default("未知演员") }}/{{ number }} {%- endif -%}'
)
DEFAULT_TITLE_TEMPLATE = "{first_actor} {number} {title}"
DEFAULT_VIDEO_TEMPLATE = "{number}"
_CATEGORY = {"fc2": "FC2", "amateur": "素人", "domestic": "国产", "uncensored": "无码", "censored": "有码"}
_FIELDS = frozenset(
    "number series_name serial_number first_letter series category actor first_actor title originaltitle "
    "year director studio publisher runtime release source_filename filename source_path subtitle mosaic resolution".split()
)
_FORBIDDEN = re.compile(r'[/\\<>:"|?*\x00-\x1f\x7f]')
_UNPORTABLE = re.compile(r"(?i)^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)")
_BASIC = re.compile(r"\{([a-zA-Z_]\w*)\}")
_MAX_TEXT = 4096
_MAX_TEMPLATE = 1800
_ALLOWED_NODES = (
    nodes.Template, nodes.Output, nodes.TemplateData, nodes.If, nodes.CondExpr,
    nodes.Const, nodes.Name, nodes.Filter, nodes.Test, nodes.Compare, nodes.Operand,
    nodes.List, nodes.Tuple, nodes.And, nodes.Or, nodes.Not,
)


def _replace(value, old, new, count=-1):
    value, old, new = str(value), str(old), str(new)
    count = int(count)
    changes = value.count(old)
    if count >= 0:
        changes = min(changes, count)
    if len(value) + changes * max(0, len(new) - len(old)) > _MAX_TEXT:
        raise ValueError("替换结果过长")
    return value.replace(old, new, count)


_ENV = ImmutableSandboxedEnvironment(autoescape=False)
_ENV.globals.clear()
_ENV.filters = {
    name: _ENV.filters[name]
    for name in ("upper", "lower", "truncate", "first", "last", "trim", "length")
}
_ENV.filters.update(
    default=lambda value, default_value="", boolean=True: do_default(value, default_value, boolean),
    split=lambda value, sep=None: str(value).split(sep),
    replace=_replace,
)
_ENV.tests = {name: _ENV.tests[name] for name in ("defined", "undefined")}


@lru_cache(maxsize=64)
def _compile(template: str):
    tree = _ENV.parse(template)
    for item in tree.find_all(nodes.Node):
        valid = isinstance(item, _ALLOWED_NODES)
        if isinstance(item, nodes.Name):
            valid = valid and item.name in _FIELDS
        elif isinstance(item, (nodes.Filter, nodes.Test)):
            mapping = _ENV.filters if isinstance(item, nodes.Filter) else _ENV.tests
            valid = valid and item.name in mapping and not (item.dyn_args or item.dyn_kwargs or item.kwargs)
        if not valid:
            raise ValueError("存在不支持的变量、过滤器或语法")
    return _ENV.from_string(tree)


def _render(template: str, values: dict[str, str], label: str, missing: str = "未知") -> str:
    try:
        if len(template) > _MAX_TEMPLATE:
            raise ValueError("模板太长")
        if any(marker in template for marker in ("{{", "{%", "{#")):
            chunks = []
            length = 0
            for chunk in _compile(template).generate({k: v for k, v in values.items() if v}):
                length += len(chunk)
                if length > _MAX_TEXT:
                    raise ValueError("输出太长")
                chunks.append(chunk)
            result = "".join(chunks)
        else:
            result = _BASIC.sub(lambda match: values[match[1]] or missing, template)
        if len(result) > _MAX_TEXT:
            raise ValueError("输出太长")
        return result.strip()
    except (TemplateError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError(f"{label}：请检查模板变量、语法和长度（仅支持配置页列出的语法）") from exc


def _clip(value: str, limit: int) -> str:
    return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def _text(value) -> str:
    return re.sub(r"[\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]", " ", str(value or "")).strip()[:1024]


def _component(value: str, limit: int, label: str) -> str:
    if value.strip() in (".", ".."):
        raise ValueError(f"{label}：不能包含 . 或 .. 路径段")
    result = _FORBIDDEN.sub("-", value).strip(" .")
    result = _clip(result, limit).rstrip(" .")
    if not result:
        raise ValueError(f"{label}：生成的名称为空")
    if _UNPORTABLE.match(result):
        result = _clip("_" + result, limit).rstrip(" .")
    return result


def _config_int(value, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(maximum, max(minimum, int(value or default)))
    except (TypeError, ValueError, OverflowError):
        return default


@dataclass(frozen=True)
class OutputNaming:
    folder_template: str = DEFAULT_FOLDER_TEMPLATE
    title_template: str = DEFAULT_TITLE_TEMPLATE
    video_template: str = DEFAULT_VIDEO_TEMPLATE
    folder_bytes: int = 255
    image_prefix: bool = True
    actor_limit: int = 3

    @classmethod
    def from_config(cls, config):
        return cls(
            str(config.get("output_folder_template") or "").strip() or DEFAULT_FOLDER_TEMPLATE,
            str(config.get("output_title_template") or "").strip() or DEFAULT_TITLE_TEMPLATE,
            str(config.get("output_video_template") or "").strip() or DEFAULT_VIDEO_TEMPLATE,
            _config_int(config.get("output_folder_bytes"), 255, 0, 255) or 255,
            config.get("output_image_style") != "plain",
            _config_int(config.get("output_actor_limit"), 3, 0, 100) or 3,
        )

    def _values(self, parsed: ParsedFile, meta: JavMetadata | None, source_path="") -> dict[str, str]:
        meta = meta or JavMetadata(number=parsed.number)
        actor_names = list(dict.fromkeys(_text(actor.name) for actor in meta.actors if _text(actor.name)))
        prefix, _, serial = parsed.number.rpartition("-")
        inferred_prefix = re.match(r"[A-Z]+", parsed.number.upper())
        prefix = prefix or (inferred_prefix[0] if inferred_prefix else "")
        source_filename = PurePosixPath(parsed.raw_name.replace("\\", "/")).stem
        mosaic = next((name for flag, name in (
            (parsed.is_leak, "无码流出"), (parsed.is_ltx, "LTX破解"), (parsed.is_cracked, "无码破解"),
            (parsed.is_uncensored, "无码"),
        ) if flag), "有码")
        return {key: _text(value) for key, value in {
            "number": parsed.number, "series_name": prefix, "serial_number": serial,
            "first_letter": parsed.number[:1].upper(), "series": meta.series,
            "category": _CATEGORY.get(parsed.category, "其他"),
            "actor": "多人作品" if len(actor_names) > self.actor_limit else "、".join(actor_names),
            "first_actor": actor_names[0] if actor_names else "",
            "title": meta.title_zh or meta.title or meta.original_title,
            "originaltitle": meta.original_title or meta.title,
            "year": meta.year or meta.release_date[:4], "director": meta.director,
            "studio": meta.studio or meta.maker or parsed.brand, "publisher": meta.label,
            "runtime": meta.runtime, "release": meta.release_date, "source_filename": source_filename,
            "filename": source_filename, "source_path": source_path,
            "subtitle": "中字" if parsed.has_chinese_sub else "", "mosaic": mosaic,
            "resolution": "8K" if parsed.is_8k else "4K" if parsed.is_4k else "",
        }.items()}

    @staticmethod
    def _path_values(values):
        # Only a slash authored in the template can add a directory level.
        return {k: _FORBIDDEN.sub("-", v).strip(" .") for k, v in values.items()}

    def folder_parts(self, parsed: ParsedFile, meta: JavMetadata | None, source_path="") -> tuple[str, ...]:
        label = "目录命名规则"
        values = self._path_values(self._values(parsed, meta, source_path))

        def segments(context):
            raw = _render(self.folder_template, context, label)
            if raw.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", raw):
                raise ValueError("目录命名规则：请填写相对路径，不要填写入库根目录")
            if ".." in (part.strip() for part in raw.replace("\\", "/").split("/")):
                raise ValueError("目录命名规则：不能包含 .. 路径段")
            result = [part for part in raw.split("/") if part.strip()]
            if not 1 <= len(result) <= 12:
                raise ValueError("目录命名规则：目录层级须为 1 至 12 层")
            return result

        parts = segments(values)
        remaining = {i for i, part in enumerate(parts) if len(part.encode("utf-8")) > self.folder_bytes}
        if remaining and (values["title"] or values["originaltitle"]):
            # Fit title text first, retaining literal suffixes and numbers when possible.
            for budget in (224, 176, 128, 96, 64, 32, 16, 8, 4):
                shorter = dict(values, **{k: _clip(values[k], budget) for k in ("title", "originaltitle")})
                try:
                    candidate = segments(shorter)
                except ValueError:
                    continue
                if len(candidate) != len(parts):
                    continue
                for i in tuple(remaining):
                    if len(candidate[i].encode("utf-8")) < len(parts[i].encode("utf-8")):
                        parts[i] = candidate[i]
                    if len(parts[i].encode("utf-8")) <= self.folder_bytes:
                        remaining.remove(i)
                if not remaining:
                    break
        return tuple(_component(part, self.folder_bytes, label) for part in parts)

    def video_stem(self, parsed: ParsedFile, meta: JavMetadata | None, preserve_suffix=True, source_path="") -> str:
        label = "视频文件名规则"
        values = self._path_values(self._values(parsed, meta, source_path))
        base = _render(self.video_template, values, label, parsed.number or "未知") or parsed.number
        if "/" in base or "\\" in base:
            raise ValueError("视频文件名规则：只能生成文件名，不能包含路径分隔符")
        suffix = parsed.canonical_suffix if preserve_suffix else parsed.part_suffix
        if suffix and base.lower().endswith(suffix.lower()):
            base = base[:-len(suffix)] or parsed.number
        # Reserve at least 16 bytes for extensions and e.g. -poster.jpg / .zh-cn.srt.
        budget = 255 - max(16, len(parsed.ext.encode("utf-8"))) - len(suffix.encode("utf-8"))
        return _component(base, budget, label) + suffix

    def display_title(self, parsed: ParsedFile, meta: JavMetadata, source_path="") -> str:
        values = self._values(parsed, meta, source_path)
        if self.title_template == DEFAULT_TITLE_TEMPLATE:
            # Missing actors must not turn into an actual "未知" credit in the title.
            title = values["title"]
            if title.startswith(parsed.number):
                title = title[len(parsed.number):].strip()
            return " ".join(v for v in (values["first_actor"], parsed.number, title) if v)
        title = _render(self.title_template, values, "Emby/Plex 标题")
        return _text(title) or parsed.number


def artwork_filename(stem: str, kind: str, prefixed: bool = True) -> str:
    return f"{stem}-{kind}.jpg" if prefixed else f"{kind}.jpg"
