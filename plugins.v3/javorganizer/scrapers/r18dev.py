"""R18.dev structured JSON scraper."""
from __future__ import annotations

import re
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def _number_to_cid_candidates(number: str) -> List[str]:
    m = re.match(r"^([A-Za-z0-9]+)-(\d+)$", number.strip())
    if not m:
        return [number.lower().replace("-", "")]
    prefix = m.group(1).lower()
    digits = m.group(2)
    cands = [
        f"{prefix}{digits.zfill(5)}",
        f"1{prefix}{digits.zfill(5)}",
        f"118{prefix}{digits.zfill(5)}",
        f"{prefix}{digits.zfill(3)}",
        f"1{prefix}{digits.zfill(3)}",
        f"118{prefix}{digits.zfill(3)}",
        f"{prefix}{digits}",
        f"{prefix}00{digits}",
    ]
    # Deduplicate preserving order
    return list(dict.fromkeys(cands))


def _resolve_cid(client: HttpClient, number: str) -> Optional[str]:
    # 1. Try direct dvd_id lookup endpoint if available
    dvd_url = f"https://r18.dev/videos/vod/movies/detail/-/dvd_id={number.upper()}/json"
    data = client.get_json(dvd_url)
    if isinstance(data, dict) and data.get("content_id"):
        return data.get("content_id")

    # 2. Try common CID candidates
    for cid in _number_to_cid_candidates(number):
        url = f"https://r18.dev/videos/vod/movies/detail/-/combined={cid}/json"
        data = client.get_json(url)
        if isinstance(data, dict) and (data.get("title_ja") or data.get("title_en") or data.get("content_id")):
            dvd_id = (data.get("dvd_id") or "").upper()
            if not dvd_id or dvd_id.replace("-", "") == number.upper().replace("-", ""):
                return cid
    return None


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    data = client.get_json(f"https://r18.dev/videos/vod/movies/detail/-/dvd_id={number.upper()}/json")
    if not (isinstance(data, dict) and (data.get("title_ja") or data.get("title_en"))):
        cid = _resolve_cid(client, number)
        if not cid:
            return None
        data = client.get_json(f"https://r18.dev/videos/vod/movies/detail/-/combined={cid}/json")
    if not isinstance(data, dict):
        return None

    title_ja = clean_text(data.get("title_ja") or data.get("title_en") or "")
    if not title_ja:
        return None

    release_date = clean_text(data.get("release_date") or "")[:10]
    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    actors: List[ActorInfo] = []
    for a in data.get("actresses") or []:
        if not isinstance(a, dict):
            continue
        name = clean_text(a.get("name_kanji") or a.get("name_romaji") or "")
        if not name:
            continue
        img = a.get("image_url") or ""
        if img and not img.startswith("http"):
            img = f"https://pics.dmm.co.jp/mono/actjpgs/{img}"
        actors.append(ActorInfo(name=name, thumb=img, role="女优"))

    genres: List[str] = []
    for c in data.get("categories") or []:
        if isinstance(c, dict):
            g = clean_text(c.get("name_ja") or c.get("name_en") or "")
            if g and g not in genres:
                genres.append(g)

    directors = [
        clean_text(d.get("name_kanji") or d.get("name_romaji") or "")
        for d in (data.get("directors") or [])
        if isinstance(d, dict)
    ]
    directors = [d for d in directors if d]

    sample_images: List[str] = []
    for g in data.get("gallery") or []:
        if isinstance(g, dict):
            u = g.get("image_full") or g.get("image_thumb") or ""
            if u:
                sample_images.append(u)

    cover_url = data.get("jacket_full_url") or ""
    if cover_url and re.search(r"p[st]\.jpg(?:\?|$)", cover_url, re.IGNORECASE):
        upgraded = re.sub(r"p[st]\.jpg", "pl.jpg", cover_url, flags=re.IGNORECASE)
        resp = client.get(upgraded)
        cover_url = upgraded if (resp and len(resp.content) > 25000) else ""

    poster_url = data.get("jacket_thumb_url") or ""
    if poster_url and re.search(r"p[st]\.jpg(?:\?|$)", poster_url, re.IGNORECASE):
        # ps.jpg on DMM is low-res (147x200); let artwork crop high-res pl.jpg instead
        poster_url = ""

    return JavMetadata(
        number=number.upper(),
        title=title_ja,
        original_title=title_ja,
        plot=clean_text(data.get("comment_ja") or data.get("comment_en") or ""),
        release_date=release_date,
        year=year,
        runtime=int(data.get("runtime_mins") or 0),
        director=", ".join(directors),
        studio=clean_text(data.get("maker_name_ja") or data.get("maker_name_en") or ""),
        maker=clean_text(data.get("maker_name_ja") or data.get("maker_name_en") or ""),
        label=clean_text(data.get("label_name_ja") or data.get("label_name_en") or ""),
        series=clean_text(data.get("series_name_ja") or data.get("series_name_en") or ""),
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        poster_url=poster_url,
        sample_images=sample_images[:12],
        source="r18dev",
        source_url=f"https://r18.dev/videos/vod/movies/detail/-/combined={data.get('content_id', '')}",
        sources_used=["r18dev"],
    )
