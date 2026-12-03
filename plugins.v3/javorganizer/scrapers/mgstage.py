"""MGStage scraper for amateur/indie releases (SIRO, LUXU, MIUM, MAAN, etc.)."""
from __future__ import annotations

import re
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .avbase import _amateur_number_candidates, _strip_leading_zero_number
from .base import HttpClient, clean_text


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    upper_num = number.upper().strip()
    raw_candidates = [upper_num] + _amateur_number_candidates(upper_num)
    alt_num = _strip_leading_zero_number(upper_num)
    if alt_num:
        raw_candidates.extend([alt_num] + _amateur_number_candidates(alt_num))
    candidates = list(dict.fromkeys(raw_candidates))
    soup = None
    url = ""
    title = ""
    for cand in candidates:
        cand_url = f"https://www.mgstage.com/product/product_detail/{cand}/"
        cand_soup = client.get_soup(cand_url, cookies={"adc": "1"})
        if not cand_soup:
            continue
        h1 = cand_soup.select_one("h1.tag")
        cand_title = clean_text(h1.get_text() if h1 else "")
        if cand_title:
            soup = cand_soup
            url = cand_url
            title = cand_title
            break
    if not soup or not title:
        return None

    cover_el = soup.select_one("a#EnlargeImage") or soup.select_one("div.detail_photo img.enlarge_image")
    cover_url = ""
    if cover_el:
        cover_url = cover_el.get("href") or cover_el.get("src") or ""

    plot_el = soup.select_one("p.txt.introduction")
    plot = clean_text(plot_el.get_text() if plot_el else "")

    release_date = ""
    runtime = 0
    studio = ""
    label = ""
    series = ""
    actors: List[ActorInfo] = []
    genres: List[str] = []

    for tr in soup.select("div.detail_data table tr"):
        th = tr.select_one("th")
        td = tr.select_one("td")
        if not th or not td:
            continue
        k = clean_text(th.get_text())
        v = clean_text(td.get_text())
        if "出演" in k:
            for a in td.select("a"):
                an = clean_text(a.get_text())
                if an:
                    actors.append(ActorInfo(name=an, role="女优"))
            if not actors and v:
                actors.append(ActorInfo(name=v, role="女优"))
        elif "メーカー" in k:
            studio = v
        elif "収録時間" in k:
            m = re.search(r"(\d+)", v)
            if m:
                runtime = int(m.group(1))
        elif "配信開始日" in k or "商品発売日" in k:
            m = re.search(r"(\d{4})/(\d{2})/(\d{2})", v)
            if m:
                release_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        elif "シリーズ" in k:
            series = v
        elif "レーベル" in k:
            label = v
        elif "ジャンル" in k:
            for a in td.select("a"):
                g = clean_text(a.get_text())
                if g and g not in genres:
                    genres.append(g)

    year = release_date[:4] if len(release_date) >= 4 else ""
    sample_images = [
        a.get("href")
        for a in soup.select("dl#sample-photo a.sample_image")
        if a.get("href")
    ]

    return JavMetadata(
        number=number.upper(),
        title=title,
        original_title=title,
        plot=plot,
        release_date=release_date,
        year=year,
        runtime=runtime,
        studio=studio,
        maker=studio,
        label=label,
        series=series,
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        sample_images=sample_images[:12],
        source="mgstage",
        source_url=url,
        sources_used=["mgstage"],
        category="amateur",
    )
