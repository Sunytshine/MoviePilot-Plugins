"""FC2 scraper via FC2PPVDB / FC2 official."""
from __future__ import annotations

import re
from typing import List, Optional

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    m = re.search(r"(\d{5,8})", number)
    if not m:
        return None
    fid = m.group(1)

    # 1. Try FC2PPVDB
    url = f"https://fc2ppvdb.com/articles/{fid}"
    soup = client.get_soup(url)
    if soup:
        h2 = soup.select_one("h2")
        title = clean_text(h2.get_text() if h2 else "")
        if title and "404" not in title:
            img = soup.select_one("img.object-cover, .container img")
            cover_url = img.get("src") if img else ""
            if cover_url and cover_url.startswith("/"):
                cover_url = "https://fc2ppvdb.com" + cover_url
            actors: List[ActorInfo] = []
            studio = ""
            release_date = ""
            for div in soup.select("div.text-white, div.space-y-2 div"):
                txt = clean_text(div.get_text(" ", strip=True))
                if "販売者" in txt or "Seller" in txt:
                    a = div.select_one("a")
                    if a:
                        studio = clean_text(a.get_text())
                elif "女優" in txt or "Actress" in txt:
                    for a in div.select("a"):
                        an = clean_text(a.get_text())
                        if an:
                            actors.append(ActorInfo(name=an, role="女优"))
                elif "販売日" in txt or "Release" in txt:
                    dm = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", txt)
                    if dm:
                        release_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
            return JavMetadata(
                number=f"FC2-PPV-{fid}",
                title=title,
                original_title=title,
                release_date=release_date,
                year=release_date[:4] if release_date else "",
                studio=studio,
                maker=studio,
                actors=actors,
                genres=["FC2", "素人"],
                cover_url=cover_url or "",
                source="fc2ppvdb",
                source_url=url,
                sources_used=["fc2ppvdb"],
                category="fc2",
            )

    # 2. Fallback official adult.contents.fc2.com
    furl = f"https://adult.contents.fc2.com/article/{fid}/"
    fsoup = client.get_soup(furl)
    if not fsoup:
        return None
    h3 = fsoup.select_one(".items_article_headerInfo h3") or fsoup.select_one("h3")
    title = clean_text(h3.get_text() if h3 else "")
    if not title:
        return None
    img = fsoup.select_one(".items_article_MainitemThumb img")
    cover_url = img.get("src") if img else ""
    if cover_url and cover_url.startswith("//"):
        cover_url = "https:" + cover_url
    seller = fsoup.select_one(".items_article_headerInfo ul li a")
    studio = clean_text(seller.get_text()) if seller else ""
    return JavMetadata(
        number=f"FC2-PPV-{fid}",
        title=title,
        original_title=title,
        studio=studio,
        maker=studio,
        genres=["FC2", "素人"],
        cover_url=cover_url or "",
        source="fc2",
        source_url=furl,
        sources_used=["fc2"],
        category="fc2",
    )

