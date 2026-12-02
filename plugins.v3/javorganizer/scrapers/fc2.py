"""FC2PPVDB scraper. The FC2 official site is a separate fallback source."""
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

    url = f"https://fc2ppvdb.com/articles/{fid}"
    soup = client.get_soup(url)
    if soup:
        h2 = soup.select_one("h2")
        title = clean_text(h2.get_text() if h2 else "")
        if title and not re.search(r"404|not found|login|ログイン|登录|登入", title, re.I):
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

    return None

