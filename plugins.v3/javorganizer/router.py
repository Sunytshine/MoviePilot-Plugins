"""115 / local target directory selection, custom naming templates, and feature-based routing."""
from __future__ import annotations

import posixpath
import re
from typing import Dict, List, Optional, Tuple

from .models import JavMetadata, ParsedFile, RoutingRule
from .naming import build_named_paths

DEFAULT_TARGET_ROOT = "/云下载"
DEFAULT_ROUTING_RULES = (
    "domestic => /媒体库/小姐姐/国产传媒/{brand}\n"
    "leak => /媒体库/小姐姐/岛国AV/无码流出\n"
    "cracked => /媒体库/小姐姐/岛国AV/无码破解\n"
    "uncensored => /媒体库/小姐姐/岛国AV/无码\n"
    "chinese => /媒体库/小姐姐/岛国AV/有码中字"
)

DEFAULT_FOLDER_TEMPLATE = "{number}"
DEFAULT_FILE_TEMPLATE = "{stem}"
DEFAULT_UNKNOWN_ACTOR = "佚名"
DEFAULT_MULTI_ACTOR_LABEL = "多人合演"
DEFAULT_MULTI_ACTOR_THRESHOLD = 3

_UNSAFE_PATH_CHARS_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _sanitize_path_segment(text: str, max_len: int = 80) -> str:
    """Sanitize a single folder/file segment by removing unsafe OS/cloud path characters."""
    cleaned = _UNSAFE_PATH_CHARS_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip(" .")
    return cleaned


def _resolve_actor_values(
    meta: Optional[JavMetadata],
    unknown_actor: str = DEFAULT_UNKNOWN_ACTOR,
    multi_actor_threshold: int = DEFAULT_MULTI_ACTOR_THRESHOLD,
    multi_actor_label: str = DEFAULT_MULTI_ACTOR_LABEL,
) -> Tuple[str, str]:
    """Return (primary_actor_or_group, comma_joined_top_actors)."""
    unk = _sanitize_path_segment(unknown_actor or DEFAULT_UNKNOWN_ACTOR, max_len=40) or DEFAULT_UNKNOWN_ACTOR
    multi_lbl = _sanitize_path_segment(multi_actor_label or DEFAULT_MULTI_ACTOR_LABEL, max_len=40) or DEFAULT_MULTI_ACTOR_LABEL

    names: List[str] = []
    if meta and getattr(meta, "actors", None):
        seen: set[str] = set()
        for a in meta.actors:
            raw = getattr(a, "name", "") or ""
            nm = _sanitize_path_segment(raw, max_len=60)
            if nm and nm not in seen:
                seen.add(nm)
                names.append(nm)

    if not names:
        return unk, unk

    actors_joined = _sanitize_path_segment(", ".join(names[:3]), max_len=80) or names[0]
    if multi_actor_threshold > 0 and len(names) > multi_actor_threshold:
        primary = multi_lbl
    else:
        primary = names[0]
    return primary, actors_joined


def _build_template_context(
    parsed: ParsedFile,
    meta: Optional[JavMetadata],
    preserve_suffix: bool = True,
    unknown_actor: str = DEFAULT_UNKNOWN_ACTOR,
    multi_actor_threshold: int = DEFAULT_MULTI_ACTOR_THRESHOLD,
    multi_actor_label: str = DEFAULT_MULTI_ACTOR_LABEL,
) -> Dict[str, str]:
    stem = parsed.output_stem if preserve_suffix else f"{parsed.number}{parsed.part_suffix}"
    suffix = stem[len(parsed.number) :] if stem.startswith(parsed.number) else ""
    actor, actors = _resolve_actor_values(
        meta,
        unknown_actor=unknown_actor,
        multi_actor_threshold=multi_actor_threshold,
        multi_actor_label=multi_actor_label,
    )
    brand_raw = ""
    if meta and meta.studio and parsed.category == "domestic":
        brand_raw = meta.studio.strip()
    if not brand_raw:
        brand_raw = parsed.brand or ("其他国产" if parsed.category == "domestic" else (meta.studio if meta else "") or "其他")
    brand = _sanitize_path_segment(brand_raw, max_len=50) or "其他"

    title_raw = (meta.display_title if meta else "") or parsed.number
    orig_title_raw = (meta.original_title if meta else "") or title_raw
    studio_raw = (meta.studio if meta else "") or (brand if parsed.category == "domestic" else "未知厂商")
    maker_raw = (meta.maker if meta else "") or studio_raw

    return {
        "number": _sanitize_path_segment(parsed.number, max_len=50) or parsed.number,
        "stem": _sanitize_path_segment(stem, max_len=80) or parsed.number,
        "suffix": _sanitize_path_segment(suffix, max_len=40),
        "part": _sanitize_path_segment(parsed.part_suffix, max_len=20),
        "actor": actor,
        "actors": actors,
        "title": _sanitize_path_segment(title_raw, max_len=80) or parsed.number,
        "original_title": _sanitize_path_segment(orig_title_raw, max_len=80) or parsed.number,
        "year": _sanitize_path_segment((meta.year if meta else "") or "未知年份", max_len=10),
        "date": _sanitize_path_segment((meta.release_date if meta else "") or "未知日期", max_len=20),
        "studio": _sanitize_path_segment(studio_raw, max_len=50) or "未知厂商",
        "maker": _sanitize_path_segment(maker_raw, max_len=50) or "未知厂商",
        "label": _sanitize_path_segment((meta.label if meta else "") or "未知厂牌", max_len=50),
        "series": _sanitize_path_segment((meta.series if meta else "") or "无系列", max_len=50),
        "brand": brand,
    }


def _render_template(template: str, ctx: Dict[str, str], is_folder: bool) -> str:
    raw = str(template or "").strip()
    if not raw:
        return ctx["number"] if is_folder else ctx["stem"]
    rendered = re.sub(r"\{([a-z_]+)\}", lambda m: ctx.get(m.group(1), ""), raw)
    if is_folder:
        parts = []
        for seg in rendered.replace("\\", "/").split("/"):
            clean_seg = _sanitize_path_segment(seg, max_len=100)
            if clean_seg and clean_seg not in (".", ".."):
                parts.append(clean_seg)
        return "/".join(parts) if parts else ctx["number"]
    clean_file = _sanitize_path_segment(rendered, max_len=120)
    return clean_file if clean_file and clean_file not in (".", "..") else ctx["stem"]


def parse_routing_rules(raw_rules: str) -> List[RoutingRule]:
    rules: List[RoutingRule] = []
    if not raw_rules:
        return rules
    for line in str(raw_rules).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=>" in line:
            cond, target = line.split("=>", 1)
        elif "=" in line:
            cond, target = line.split("=", 1)
        else:
            continue
        cond = cond.strip().lower()
        target = "/" + target.strip().strip("/")
        if cond and target != "/":
            rules.append(RoutingRule(condition=cond, target_dir=target))
    return rules


def _match_condition(cond: str, parsed: ParsedFile, meta: Optional[JavMetadata] = None) -> bool:
    """Match pipe/comma-separated feature conditions."""
    tokens = [t.strip().lower() for t in cond.replace(",", "|").split("|") if t.strip()]
    studio_text = ((meta.studio if meta else "") + " " + (meta.maker if meta else "")).lower()
    tags_text = " ".join(meta.tags + meta.genres).lower() if meta else ""

    for t in tokens:
        if t in ("domestic", "国产", "國產", "麻豆") and parsed.category == "domestic":
            return True
        if t in ("leak", "流出") and parsed.is_leak:
            return True
        if t in ("uncensored", "无码", "無碼") and parsed.is_uncensored:
            return True
        if t in ("ltx",) and getattr(parsed, "is_ltx", False):
            return True
        if t in ("cracked", "破解") and parsed.is_cracked:
            return True
        if t in ("chinese", "sub", "中字") and parsed.has_chinese_sub:
            return True
        if t in ("fc2",) and parsed.category == "fc2":
            return True
        if t in ("amateur", "素人") and parsed.category == "amateur":
            return True
        if t in ("4k", "8k") and (parsed.is_4k or parsed.is_8k):
            return True
        if t.startswith("studio:") and t[7:] in studio_text:
            return True
        if t.startswith("tag:") and t[4:] in tags_text:
            return True
    return False


def resolve_target_dir(
    parsed: ParsedFile,
    default_root: str = DEFAULT_TARGET_ROOT,
    raw_rules: str = DEFAULT_ROUTING_RULES,
    meta: Optional[JavMetadata] = None,
    unknown_actor: str = DEFAULT_UNKNOWN_ACTOR,
    multi_actor_threshold: int = DEFAULT_MULTI_ACTOR_THRESHOLD,
    multi_actor_label: str = DEFAULT_MULTI_ACTOR_LABEL,
) -> str:
    """Resolve 115/local base target directory based on default root and routing rules."""
    base = normalize_library_root(default_root)
    ctx = _build_template_context(
        parsed=parsed,
        meta=meta,
        preserve_suffix=True,
        unknown_actor=unknown_actor,
        multi_actor_threshold=multi_actor_threshold,
        multi_actor_label=multi_actor_label,
    )
    brand_name = ""
    if meta and meta.studio and parsed.category == "domestic":
        brand_name = meta.studio.strip()
    if not brand_name:
        brand_name = parsed.brand or "其他国产"
    brand_name = _sanitize_path_segment(brand_name.replace("/", "-"), max_len=50) or "其他国产"
    rule_ctx = dict(ctx)
    rule_ctx["brand"] = brand_name
    if parsed.category == "domestic":
        rule_ctx["studio"] = brand_name

    for rule in parse_routing_rules(raw_rules):
        if _match_condition(rule.condition, parsed, meta):
            expanded = re.sub(r"\{([a-z_]+)\}", lambda m: rule_ctx.get(m.group(1), ""), rule.target_dir)
            segs = [
                _sanitize_path_segment(s, max_len=80)
                for s in expanded.split("/")
                if s.strip() and s.strip() not in (".", "..")
            ]
            segs = [s for s in segs if s]
            return "/" + "/".join(segs) if segs else base
    return base


def normalize_library_root(root: str) -> str:
    value = (root or DEFAULT_TARGET_ROOT).strip().replace("\\", "/")
    if re.match(r"^[a-zA-Z]:/", value):
        return value[:2] + posixpath.normpath("/" + value[2:].lstrip("/"))
    if value.startswith("//") and not value.startswith("///"):
        return posixpath.normpath(value)
    return posixpath.normpath("/" + value.lstrip("/"))


def build_target_paths(
    parsed: ParsedFile,
    default_root: str = DEFAULT_TARGET_ROOT,
    raw_rules: Optional[str] = None,
    preserve_suffix: bool = True,
    meta: Optional[JavMetadata] = None,
    library_root: Optional[str] = None,
    naming: Optional[dict] = None,
    folder_template: str = DEFAULT_FOLDER_TEMPLATE,
    file_template: str = DEFAULT_FILE_TEMPLATE,
    unknown_actor: str = DEFAULT_UNKNOWN_ACTOR,
    multi_actor_threshold: int = DEFAULT_MULTI_ACTOR_THRESHOLD,
    multi_actor_label: str = DEFAULT_MULTI_ACTOR_LABEL,
) -> Tuple[str, str, str]:
    """
    Returns (target_folder_abs, target_file_abs, rename_str_for_mp).
    If library_root is provided and target_file_abs is inside library_root,
    rename_str_for_mp is relative to library_root so MP's ensure_path_within_root passes.
    """
    base_dir = resolve_target_dir(
        parsed,
        default_root,
        raw_rules if raw_rules is not None else (DEFAULT_ROUTING_RULES if naming is None else ""),
        meta,
        unknown_actor=unknown_actor,
        multi_actor_threshold=multi_actor_threshold,
        multi_actor_label=multi_actor_label,
    )
    if naming is not None:
        folder_abs, file_abs = build_named_paths(parsed, meta, naming, base_dir, preserve_suffix)
    else:
        ctx = _build_template_context(
            parsed=parsed,
            meta=meta,
            preserve_suffix=preserve_suffix,
            unknown_actor=unknown_actor,
            multi_actor_threshold=multi_actor_threshold,
            multi_actor_label=multi_actor_label,
        )
        rel_folder = _render_template(folder_template, ctx, is_folder=True)
        file_stem = _render_template(file_template, ctx, is_folder=False)
        folder_abs = f"{base_dir}/{rel_folder}"
        file_abs = f"{folder_abs}/{file_stem}{parsed.ext}"

    rename_str = file_abs
    if library_root:
        root_prefix = normalize_library_root(str(library_root)).rstrip("/") + "/"
        if file_abs.startswith(root_prefix):
            rename_str = file_abs[len(root_prefix):]
    return folder_abs, file_abs, rename_str
