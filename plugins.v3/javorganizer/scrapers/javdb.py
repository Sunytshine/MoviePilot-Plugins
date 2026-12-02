"""JavDB scraper (supports Chinese title, rating/votes, optional cookie)."""
from __future__ import annotations

import re
import urllib.parse
from typing import Dict, List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text, parse_cookie_string


def _read_actor_links(value):
    found = []
    for a in value.select("a"):
        name = clean_text(a.get_text())
        if not name:
            continue
        classes = set(a.get("class") or ())
        marker = a.find_next_sibling()
        if marker and marker.name == "strong":
            classes.update(marker.get("class") or ())
            symbol = clean_text(marker.get_text())
        else:
            symbol = ""
        male = bool(classes & {"actor-male", "male"}) or "♂" in symbol
        female = bool(classes & {"actor-female", "female"}) or "♀" in symbol
        if not male:
            found.append((name, female))
    preferred = [name for name, female in found if female]
    return list(dict.fromkeys(preferred or [name for name, _ in found]))


def scrape(client: HttpClient, number: str, cookie_str: str = "") -> Optional[JavMetadata]:
    cookies: Dict[str, str] = {"over18": "1", "locale": "zh"}
    cookies.update(parse_cookie_string(cookie_str))

    detail_href = ""
    half_compact = re.sub(r"^([A-Z0-9]+)-(\d+)", r"\1\2", number.upper())
    queries = [number, half_compact, number.replace("-", "")]
    for query in list(dict.fromkeys(queries)):
        q = urllib.parse.quote(query)
        search_url = f"https://javdb.com/search?q={q}&f=all"
        soup = client.get_soup(search_url, cookies=cookies)
        if not soup:
            continue
        for item in soup.select(".movie-list .item a.box"):
            uid_el = item.select_one(".video-title strong")
            uid_txt = clean_text(uid_el.get_text() if uid_el else "").upper()
            if uid_txt.replace("-", "") == number.upper().replace("-", ""):
                detail_href = item.get("href") or ""
                break
        if detail_href:
            break
    if not detail_href:
        return None

    detail_url = f"https://javdb.com{detail_href}" if detail_href.startswith("/") else detail_href
    dsoup = client.get_soup(detail_url, cookies=cookies)
    if not dsoup:
        return None

    title_el = dsoup.select_one("h2.title strong.current-title") or dsoup.select_one("h2.title")
    title = clean_text(title_el.get_text() if title_el else "")
    title = re.sub(rf"^{re.escape(number)}\s*", "", title, flags=re.IGNORECASE).strip()
    if not title:
        return None

    cover_el = dsoup.select_one("img.video-cover")
    cover_url = cover_el.get("src") if cover_el else ""

    release_date = ""
    runtime = 0
    director = ""
    studio = ""
    label = ""
    series = ""
    rating = 0.0
    votes = 0
    actors: List[ActorInfo] = []
    genres: List[str] = []

    for block in dsoup.select("nav.panel.movie-panel-info .panel-block"):
        strong = block.select_one("strong")
        val_el = block.select_one("span.value")
        if not strong or not val_el:
            continue
        k = clean_text(strong.get_text())
        v = clean_text(val_el.get_text())
        if "日期" in k:
            release_date = v[:10]
        elif "時長" in k or "时长" in k:
            m = re.search(r"(\d+)", v)
            if m:
                runtime = int(m.group(1))
        elif "導演" in k or "导演" in k:
            director = v
        elif "片商" in k:
            studio = v
        elif "發行" in k or "发行" in k:
            label = v
        elif "系列" in k:
            series = v
        elif "評分" in k or "评分" in k:
            rm = re.search(r"([0-9.]+)\s*分", v)
            if rm:
                # JavDB is 5-star scale -> convert to 10-point scale for Emby
                rating = round(float(rm.group(1)) * 2.0, 2)
            vm = re.search(r"(\d+)\s*人", v)
            if vm:
                votes = int(vm.group(1))
        elif "類別" in k or "类别" in k:
            for a in val_el.select("a"):
                g = clean_text(a.get_text())
                if g and g not in genres:
                    genres.append(g)
        elif "演員" in k or "演员" in k:
            for aname in _read_actor_links(val_el):
                if not any(x.name == aname for x in actors):
                    actors.append(ActorInfo(name=aname, role="女优"))

    sample_images = []
    for a in dsoup.select(".preview-images a.tile-item"):
        href = a.get("href") or ""
        if href:
            sample_images.append(href)

    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    return JavMetadata(
        number=number.upper(),
        title=title,
        title_zh=title,
        release_date=release_date,
        year=year,
        runtime=runtime,
        director=director,
        studio=studio,
        maker=studio,
        label=label,
        series=series,
        rating=rating,
        votes=votes,
        actors=actors,
        genres=genres,
        cover_url=cover_url or "",
        sample_images=sample_images[:12],
        source="javdb",
        source_url=detail_url,
        sources_used=["javdb"],
    )
