"""JavGG fallback scraper (strictly scoped to #cover .data to avoid sidebar pollution)."""
from __future__ import annotations

import re
import urllib.parse
from datetime import datetime
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def _parse_javgg_date(raw: str) -> str:
    txt = clean_text(raw)
    if not txt:
        return ""
    for fmt in ("%b. %d, %Y", "%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(txt, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    upper_num = number.upper().strip()
    lower_num = upper_num.lower()
    search_url = f"https://javgg.net/?s={urllib.parse.quote(upper_num)}"
    search_soup = client.get_soup(search_url)
    if not search_soup:
        return None

    detail_url = ""
    for a in search_soup.select('a[href*="/jav/"]'):
        href = (a.get("href") or "").strip()
        m = re.search(r"/jav/([^/?#]+)/?$", href, flags=re.IGNORECASE)
        if not m:
            continue
        slug = m.group(1).lower()
        if slug == lower_num or slug.startswith(f"{lower_num}-"):
            detail_url = href
            break
    if not detail_url:
        return None

    soup = client.get_soup(detail_url)
    if not soup:
        return None

    data_div = soup.select_one("#cover .data") or soup.select_one("div.data")
    if not data_div:
        return None

    h1_el = data_div.select_one("h1")
    title = clean_text(h1_el.get_text(" ", strip=True) if h1_el else "")
    title = re.sub(r"\s*[-–—]\s*JavGG\.net\s*$", "", title, flags=re.IGNORECASE)
    title = re.sub(rf"^{re.escape(upper_num)}\b", "", title, flags=re.IGNORECASE)
    title = re.sub(
        r"^(?:[-–—:\s]+|(?:Reduce Mosaic|Uncensored Leak|Uncensored|Decensored)\b)+",
        "",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(r"^[-–—:\s]+", "", title).strip()
    if not title:
        return None

    og_el = soup.select_one('meta[property="og:image"]')
    cover_url = clean_text(og_el.get("content") if og_el else "").replace(" ", "%20")
    if not cover_url or "logo" in cover_url.lower():
        cover_url = ""

    date_el = data_div.select_one(".extra .date")
    release_date = _parse_javgg_date(date_el.get_text() if date_el else "")
    rt_el = data_div.select_one(".extra .runtime")
    runtime = 0
    if rt_el:
        rt_m = re.search(r"(\d+)", rt_el.get_text())
        if rt_m:
            runtime = int(rt_m.group(1))

    actors: List[ActorInfo] = []
    genres: List[str] = []
    studio = ""
    label = ""
    director = ""

    for row in data_div.select(".jav-meta-row"):
        key_el = row.select_one(".owye2")
        if not key_el:
            continue
        key = clean_text(key_el.get_text()).rstrip(":").lower()
        tags = [clean_text(a.get_text()) for a in row.select(".taglist a") if clean_text(a.get_text())]
        if not tags:
            continue
        if key == "cast":
            for an in tags:
                if not any(x.name == an for x in actors):
                    actors.append(ActorInfo(name=an, role="女优"))
        elif key == "genres":
            for g in tags:
                if g not in genres:
                    genres.append(g)
        elif key == "maker":
            studio = tags[0]
        elif key == "label":
            for t in tags:
                low_t = t.lower()
                if lower_num not in low_t and "reduce mosaic" not in low_t:
                    label = t
                    break
        elif key == "director":
            director = tags[0]

    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    return JavMetadata(
        number=upper_num,
        title=title,
        original_title=title,
        release_date=release_date,
        year=year,
        runtime=runtime,
        director=director,
        studio=studio,
        maker=studio,
        label=label,
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        source="javgg",
        source_url=detail_url,
        sources_used=["javgg"],
    )
