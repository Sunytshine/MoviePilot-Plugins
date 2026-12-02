"""JavBus scraper (censored & uncensored)."""
from __future__ import annotations

import re
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    url = f"https://www.javbus.com/{number}"
    soup = client.get_soup(url, cookies={"existmag": "mag"})
    if not soup or not soup.select_one("h3"):
        return None

    title_raw = clean_text(soup.select_one("h3").get_text())
    if not title_raw:
        return None
    title = re.sub(rf"^{re.escape(number)}\s*", "", title_raw, flags=re.IGNORECASE).strip()

    cover_url = ""
    big_img = soup.select_one("a.bigImage img") or soup.select_one("a.bigImage")
    if big_img:
        cover_url = big_img.get("src") or big_img.get("href") or ""
        if cover_url.startswith("/"):
            cover_url = "https://www.javbus.com" + cover_url

    release_date = ""
    runtime = 0
    director = ""
    studio = ""
    label = ""
    series = ""
    genres: List[str] = []

    info_box = soup.select_one("div.col-md-3.info")
    if info_box:
        for p in info_box.select("p"):
            txt = clean_text(p.get_text(" ", strip=True))
            if txt.startswith("發行日期:") or txt.startswith("发行日期:"):
                release_date = txt.split(":", 1)[1].strip()[:10]
            elif txt.startswith("長度:") or txt.startswith("长度:"):
                m = re.search(r"(\d+)", txt)
                if m:
                    runtime = int(m.group(1))
            elif txt.startswith("導演:") or txt.startswith("导演:"):
                a = p.select_one("a")
                director = clean_text(a.get_text()) if a else ""
            elif txt.startswith("製作商:") or txt.startswith("制作商:"):
                a = p.select_one("a")
                studio = clean_text(a.get_text()) if a else ""
            elif txt.startswith("發行商:") or txt.startswith("发行商:"):
                a = p.select_one("a")
                label = clean_text(a.get_text()) if a else ""
            elif txt.startswith("系列:"):
                a = p.select_one("a")
                series = clean_text(a.get_text()) if a else ""
        for g in info_box.select("span.genre label a, span.genre a"):
            gt = clean_text(g.get_text())
            if gt and gt not in genres and "多選" not in gt:
                genres.append(gt)

    actors: List[ActorInfo] = []
    for star in soup.select("#star-box .star-name a, .star-box .star-name a"):
        name = clean_text(star.get_text())
        if name and not any(x.name == name for x in actors):
            img_el = star.find_parent("li")
            thumb = ""
            if img_el and img_el.select_one("img"):
                thumb = img_el.select_one("img").get("src") or ""
                if thumb.startswith("/"):
                    thumb = "https://www.javbus.com" + thumb
            actors.append(ActorInfo(name=name, thumb=thumb, role="女优"))

    sample_images: List[str] = []
    for a in soup.select("#sample-waterfall a.sample-box"):
        href = a.get("href") or ""
        if href.startswith("/"):
            href = "https://www.javbus.com" + href
        if href:
            sample_images.append(href)

    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    return JavMetadata(
        number=number.upper(),
        title=title,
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
        sample_images=sample_images[:12],
        source="javbus",
        source_url=url,
        sources_used=["javbus"],
    )

