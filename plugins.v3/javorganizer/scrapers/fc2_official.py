"""Metadata from FC2's official product page, used after primary sources fail."""
from __future__ import annotations

import json
import re
from typing import Optional
from urllib.parse import urljoin

from ..models import JavMetadata
from .base import HttpClient, clean_text


BASE_URL = "https://adult.contents.fc2.com"
_DATE_RE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
_NUMBER_RE = re.compile(r"(?:FC2[-_ ]?(?:PPV[-_ ]?)?)?(\d{5,8})", re.I)


def _image_url(value: str) -> str:
    return urljoin(BASE_URL, value.strip()) if value else ""


def _release_date(soup) -> str:
    for selector in (".items_article_Releasedate p", ".items_article_softDevice p"):
        node = soup.select_one(selector)
        match = _DATE_RE.search(node.get_text(" ", strip=True)) if node else None
        if match:
            return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return ""


def _runtime(soup) -> int:
    node = soup.select_one("p.items_article_info")
    value = clean_text(node.get_text(" ", strip=True) if node else "")
    match = re.search(r"(\d{1,2}):(\d{2})(?::\d{2})?", value)
    if not match:
        return 0
    return int(match.group(1)) * 60 + int(match.group(2)) if value.count(":") >= 2 else int(match.group(1))


def _rating(soup) -> float:
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.string or node.get_text())
        except (TypeError, ValueError):
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            aggregate = item.get("aggregateRating")
            if isinstance(aggregate, dict):
                try:
                    return float(aggregate.get("ratingValue") or 0)
                except (TypeError, ValueError):
                    pass
    return 0.0


def _plot(soup) -> str:
    section = soup.select_one("section.items_article_Contents")
    if not section:
        return ""
    for node in section.select("script, iframe"):
        node.decompose()
    parts = [clean_text(text) for text in section.stripped_strings]
    parts = [part for part in parts if part not in {"商品説明", "商品说明", "Product description", "Description", "もっとみる", "See more"}]
    plot = "\n".join(dict.fromkeys(parts)).strip()
    if plot.startswith(("FC2-PPV-", "FC2 PPV ")) or any(word in plot for word in ("本作品はFC2", "18歳未満", "出演承諾書類", "年齢確認書類")):
        return ""
    return plot


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    match = _NUMBER_RE.fullmatch(number.upper().strip())
    if not match:
        return None
    fid = match.group(1)
    url = f"{BASE_URL}/article/{fid}/"
    soup = client.get_soup(url)
    if not soup or not soup.select_one("section.items_article_wrapper") or not soup.select_one('div[data-section="userInfo"]'):
        return None

    heading = soup.select_one('div[data-section="userInfo"] h3')
    if not heading:
        return None
    title = clean_text(" ".join(str(item) for item in heading.find_all(string=True, recursive=False)))
    if not title:
        title = clean_text(heading.get_text(" ", strip=True))
    title = re.sub(rf"^FC2(?:[- ]PPV)?[- ]?{fid}\s*", "", title, flags=re.I).strip()
    if not title:
        return None

    images = [_image_url(a.get("href", "")) for a in soup.select("ul.items_article_SampleImagesArea li a")]
    images = list(dict.fromkeys(url for url in images if url))
    cover = images[0] if images else ""
    if not cover:
        image = soup.select_one(".items_article_MainitemThumb img")
        cover = _image_url(image.get("src", "")) if image else ""
    if not cover:
        return None

    seller = soup.select_one(".items_article_headerInfo ul li:last-child a")
    studio = clean_text(seller.get_text(" ", strip=True) if seller else "")
    date = _release_date(soup)
    tags = [clean_text(node.get_text(" ", strip=True)) for node in soup.select("a.tag.tagTag")]
    tags = [tag for tag in tags if tag and tag != "無修正"]
    return JavMetadata(
        number=f"FC2-PPV-{fid}", title=title, original_title=title,
        plot=_plot(soup), release_date=date, year=date[:4], runtime=_runtime(soup),
        studio=studio, maker=studio, rating=_rating(soup),
        genres=["FC2", "素人", *tags], cover_url=cover, sample_images=images,
        source="fc2_official", source_url=url, sources_used=["fc2_official"], category="fc2",
    )
