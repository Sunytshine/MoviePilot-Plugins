"""Emby / Jellyfin compatible NFO XML generator."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List

from .models import JavMetadata, ParsedFile
from .naming import artwork_filename


def _add_sub(parent: ET.Element, tag: str, text: str = "", **attribs) -> ET.Element:
    el = ET.SubElement(parent, tag, attribs)
    if text:
        el.text = str(text)
    return el


def build_nfo_xml(meta: JavMetadata, parsed: ParsedFile, stem: str, *, display_title: str = "", image_prefix: bool = True) -> str:
    root = ET.Element("movie")

    title = meta.display_title
    _add_sub(root, "title", display_title or (f"{parsed.number} {title}" if not title.startswith(parsed.number) else title))
    if meta.original_title:
        _add_sub(root, "originaltitle", meta.original_title)
    _add_sub(root, "sorttitle", parsed.number)
    _add_sub(root, "num", parsed.number)

    _add_sub(root, "uniqueid", parsed.number, type="jav", default="true")

    if meta.year:
        _add_sub(root, "year", meta.year)
    if meta.release_date:
        _add_sub(root, "premiered", meta.release_date)
        _add_sub(root, "releasedate", meta.release_date)
    if meta.runtime > 0:
        _add_sub(root, "runtime", str(meta.runtime))

    if meta.rating > 0:
        ratings = ET.SubElement(root, "ratings")
        r_el = ET.SubElement(ratings, "rating", name="javdb", max="10", default="true")
        _add_sub(r_el, "value", str(meta.rating))
        _add_sub(r_el, "votes", str(meta.votes or 1))
        _add_sub(root, "rating", str(meta.rating))
        _add_sub(root, "votes", str(meta.votes or 1))

    plot = meta.display_plot
    if plot:
        _add_sub(root, "plot", plot)
        _add_sub(root, "outline", plot[:200])

    _add_sub(root, "mpaa", "NC-17")

    if meta.director:
        _add_sub(root, "director", meta.director)
    if meta.studio:
        _add_sub(root, "studio", meta.studio)
    if meta.maker:
        _add_sub(root, "maker", meta.maker)
    if meta.label:
        _add_sub(root, "label", meta.label)
    if meta.series:
        set_el = ET.SubElement(root, "set")
        _add_sub(set_el, "name", meta.series)

    for a in meta.actors:
        actor_el = ET.SubElement(root, "actor")
        _add_sub(actor_el, "name", a.name)
        _add_sub(actor_el, "role", a.role or "女优")
        if a.thumb:
            _add_sub(actor_el, "thumb", a.thumb)

    # Genres & feature tags
    seen_genres = set()
    for g in meta.genres:
        if g and g not in seen_genres:
            _add_sub(root, "genre", g)
            _add_sub(root, "tag", g)
            seen_genres.add(g)

    feature_tags: List[str] = []
    if parsed.has_chinese_sub:
        feature_tags.append("中文字幕")
    if parsed.is_leak:
        feature_tags.append("无码流出")
    elif parsed.is_cracked:
        feature_tags.append("无码破解")
    elif parsed.is_uncensored:
        feature_tags.append("无码")
    if parsed.is_8k:
        feature_tags.append("8K")
    elif parsed.is_4k:
        feature_tags.append("4K")
    if meta.series:
        feature_tags.append(meta.series)

    for ft in feature_tags:
        if ft not in seen_genres:
            _add_sub(root, "tag", ft)
            seen_genres.add(ft)

    for kind in ("poster", "thumb", "fanart"):
        _add_sub(root, kind, artwork_filename(stem, kind, image_prefix))

    ET.indent(root, space="  ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8")


def write_nfo(out_dir: Path, stem: str, meta: JavMetadata, parsed: ParsedFile, *, display_title: str = "", image_prefix: bool = True) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    nfo_path = out_dir / f"{stem}.nfo"
    nfo_path.write_text(build_nfo_xml(meta, parsed, stem, display_title=display_title, image_prefix=image_prefix), encoding="utf-8")
    return nfo_path
