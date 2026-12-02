"""Chinese / Domestic AV scraper (Madou, Tianmei, 91, Xingkong, Mintao, Jingdong, etc.)."""
from __future__ import annotations

import re
import urllib.parse
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def _search_queries(number: str) -> List[str]:
    compact = number.upper().replace("-", "")
    queries = [compact, number.upper()]
    # For multi-part like MD-0165-6 -> also try MD0165-6 and MD0165
    m = re.match(r"^([A-Z0-9]+)-(\d+)(?:-(\d+))?$", number.upper())
    if m:
        p, d, part = m.group(1), m.group(2), m.group(3)
        if part:
            queries.insert(0, f"{p}{d}-{part}")
            queries.append(f"{p}{d}")
        else:
            queries.insert(0, f"{p}{d}")
    return list(dict.fromkeys(queries))


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    num_compact = number.upper().replace("-", "")
    detail_url = ""
    search_thumb = ""

    for q in _search_queries(number):
        url = f"https://madou.club/?s={urllib.parse.quote(q)}"
        soup = client.get_soup(url)
        if not soup:
            continue
        for a in soup.select("h2 a, article a"):
            href = a.get("href") or ""
            title_txt = clean_text(a.get_text())
            if not href.startswith("http") or "404" in title_txt:
                continue
            if num_compact in title_txt.upper().replace("-", "") or num_compact in href.upper().replace("-", ""):
                detail_url = href
                parent = a.find_parent("article") or a.find_parent("div")
                img = parent.select_one("img") if parent else None
                if img:
                    search_thumb = img.get("data-src") or img.get("src") or ""
                break
        if detail_url:
            break

    if not detail_url:
        return None

    dsoup = client.get_soup(detail_url)
    if not dsoup:
        return None

    h1 = dsoup.select_one("h1")
    raw_title = clean_text(h1.get_text() if h1 else "")
    if not raw_title:
        return None

    # Strip leading number prefix like "MD0165-6 / " or "TMW001 "
    title = re.sub(
        rf"^{re.escape(num_compact)}(?:-\d+)?\s*[/\-:\s]*",
        "",
        raw_title,
        flags=re.IGNORECASE,
    ).strip()
    if not title:
        title = raw_title

    cat_el = dsoup.select_one("a[rel='category tag']")
    studio = clean_text(cat_el.get_text()) if cat_el else ""

    cover_url = ""
    og = dsoup.select_one("meta[property='og:image']")
    if og and og.get("content"):
        cover_url = og["content"]
    if not cover_url:
        vid = dsoup.select_one("video[poster]")
        if vid and vid.get("poster"):
            cover_url = vid["poster"]
    if not cover_url:
        for img in dsoup.select("article.article-content img, .article-content img"):
            src = img.get("data-src") or img.get("src") or ""
            if src and "logo" not in src.lower():
                cover_url = src
                break
    if not cover_url:
        cover_url = search_thumb
    if cover_url:
        cover_url = re.sub(r"-\d+x\d+(?=\.\w+$)", "", cover_url)

    actors: List[ActorInfo] = []
    genres: List[str] = []
    for t in dsoup.select("a[rel='tag'], .article-tags a"):
        tag_txt = clean_text(t.get_text())
        if not tag_txt or tag_txt.upper().replace("-", "") == num_compact:
            continue
        # Heuristic: 2-4 Chinese characters without common genre suffixes often represent actress names
        if 2 <= len(tag_txt) <= 4 and not any(k in tag_txt for k in ("系列", "剧情", "传媒", "国产", "麻豆", "无套", "中文字幕")):
            if not any(a.name == tag_txt for a in actors):
                actors.append(ActorInfo(name=tag_txt, role="女优"))
        elif tag_txt not in genres:
            genres.append(tag_txt)

    release_date = ""
    tm = dsoup.select_one("time")
    if tm:
        dm = re.search(r"(\d{4}-\d{2}-\d{2})", tm.get_text())
        if dm:
            release_date = dm.group(1)
    year = release_date[:4] if release_date else ""

    return JavMetadata(
        number=number.upper(),
        title=title,
        original_title=raw_title,
        title_zh=title,
        release_date=release_date,
        year=year,
        studio=studio,
        maker=studio,
        actors=actors,
        genres=genres or (["国产传媒", studio] if studio else ["国产传媒"]),
        cover_url=cover_url,
        source="madou",
        source_url=detail_url,
        sources_used=["madou"],
        category="domestic",
    )

