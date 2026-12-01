"""AVBase scraper."""
from __future__ import annotations

import re
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    url = f"https://www.avbase.net/works/{number.upper()}"
    soup = client.get_soup(url)
    if not soup:
        return None

    h1 = soup.select_one("h1")
    title = clean_text(h1.get_text() if h1 else "")
    if not title or "404" in title:
        return None
    title = re.sub(rf"^{re.escape(number.upper())}\s*", "", title, flags=re.IGNORECASE).strip()

    cover_url = ""
    og_img = soup.select_one("meta[property='og:image']")
    if og_img and og_img.get("content"):
        cover_url = og_img["content"]

    actors: List[ActorInfo] = []
    for a in soup.select("a[href^='/talents/']"):
        name = clean_text(a.get_text())
        if name and not any(x.name == name for x in actors):
            actors.append(ActorInfo(name=name, role="女优"))

    genres: List[str] = []
    for a in soup.select("a[href*='/works?genre=']"):
        g = clean_text(a.get_text())
        if g and g not in genres:
            genres.append(g)

    text_all = soup.get_text(" ", strip=True)
    release_date = ""
    dm = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", text_all)
    if dm:
        release_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
    year = release_date[:4] if release_date else ""

    return JavMetadata(
        number=number.upper(),
        title=title,
        original_title=title,
        release_date=release_date,
        year=year,
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        source="avbase",
        source_url=url,
        sources_used=["avbase"],
    )
