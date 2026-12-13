"""JavMenu scraper for Chinese metadata and covers on obscure/older JAV titles."""
from __future__ import annotations

import re
import urllib.parse
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    upper_num = number.upper().strip()
    url = f"https://javmenu.com/zh/{urllib.parse.quote(upper_num)}"
    soup = client.get_soup(url)
    if not soup:
        return None

    card = soup.select_one(".card-body")
    if not card:
        return None

    code_el = card.select_one(".code")
    if not code_el:
        return None
    code_txt = clean_text(code_el.get_text(" ", strip=True))
    code_val = code_txt.split(":", 1)[-1] if ":" in code_txt else code_txt
    code_norm = re.sub(r"[^A-Z0-9]", "", code_val.upper())
    if code_norm != re.sub(r"[^A-Z0-9]", "", upper_num):
        return None

    h1_el = soup.select_one("h1")
    title = clean_text(h1_el.get_text(" ", strip=True) if h1_el else "")
    title = re.sub(rf"^{re.escape(upper_num)}\s*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*(?:免费AV在线看|免費AV在線看)\s*$", "", title).strip()
    if not title or "猜你喜欢" in title or "猜你喜歡" in title:
        return None

    og_el = soup.select_one('meta[property="og:image"]')
    cover_url = clean_text(og_el.get("content") if og_el else "")
    if not cover_url or "logo" in cover_url.lower():
        cover_url = ""

    release_date = ""
    runtime = 0
    for row in card.select("div.d-flex"):
        txt = clean_text(row.get_text(" ", strip=True))
        if txt.startswith(("发佈于:", "發佈於:", "发布于:")):
            m = re.search(r"(\d{4}-\d{2}-\d{2})", txt)
            if m:
                release_date = m.group(1)
        elif txt.startswith(("时长:", "時長:")):
            m = re.search(r"(\d+)", txt)
            if m:
                runtime = int(m.group(1))

    director_el = card.select_one(".director a")
    director = clean_text(director_el.get_text() if director_el else "")

    pub_el = card.select_one(".publisher a")
    label = clean_text(pub_el.get_text() if pub_el else "")

    maker_el = card.select_one(".maker a")
    studio = clean_text(maker_el.get_text() if maker_el else "")

    series_el = card.select_one(".series a")
    series = clean_text(series_el.get_text() if series_el else "")

    genres: List[str] = []
    for a in card.select("a.genre"):
        g = clean_text(a.get_text())
        if g and g not in genres:
            genres.append(g)

    actors: List[ActorInfo] = []
    for a in card.select("a.actress"):
        an = clean_text(a.get_text())
        if an and not any(x.name == an for x in actors):
            actors.append(ActorInfo(name=an, role="女优"))

    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    return JavMetadata(
        number=upper_num,
        title=title,
        title_zh=title,
        original_title=title,
        release_date=release_date,
        year=year,
        runtime=runtime,
        director=director,
        studio=studio,
        maker=studio,
        label=label,
        series=series,
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        source="javmenu",
        source_url=url,
        sources_used=["javmenu"],
    )
