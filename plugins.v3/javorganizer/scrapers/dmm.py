"""DMM / FANZA scraper with Amazon JP high-res cover fallback."""
from __future__ import annotations

import hashlib
import re
import urllib.parse
from typing import Any, Dict, List, Optional

from bs4 import BeautifulSoup

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text

_NOW_PRINTING_MD5S = {"8c6455760bf9c0c487142280fcef1877"}


def is_placeholder_image_response(resp: Any) -> bool:
    """Return True when an image response is missing, redirected to noimage/now_printing, or tiny DMM placeholder."""
    if resp is None or getattr(resp, "status_code", 0) != 200:
        return True
    content = getattr(resp, "content", b"") or b""
    final_url = str(getattr(resp, "url", "") or "").lower()
    if "now_printing" in final_url or "noimage" in final_url:
        return True
    if hashlib.md5(content).hexdigest() in _NOW_PRINTING_MD5S:
        return True
    if ("dmm.co" in final_url or "dmm.com" in final_url) and len(content) < 25000:
        return True
    return False

FANZA_GQL_URL = "https://api.video.dmm.co.jp/graphql"
_FANZA_EXT_QUERY = (
    "query ContentPageData($id: ID!) { "
    "ppvContent(id: $id) { "
    "id title description makerContentId releaseDate duration "
    "packageImage { largeUrl mediumUrl } "
    "maker { name } label { name } series { name } "
    "directors { name } actresses { name } genres { name } "
    "sampleImages { largeImageUrl } "
    "} }"
)
_FANZA_MIN_QUERY = (
    "query ContentPageData($id: ID!) { "
    "ppvContent(id: $id) { "
    "id title description makerContentId "
    "packageImage { largeUrl mediumUrl } "
    "maker { name } actresses { name } "
    "} }"
)


def _parse_fanza_graphql_content(content: Dict[str, Any], number: str, cid: str) -> Optional[JavMetadata]:
    if not isinstance(content, dict) or not content.get("title"):
        return None
    title = clean_text(content.get("title") or "")
    if not title:
        return None
    plot = clean_text(content.get("description") or "")
    pkg = content.get("packageImage") or {}
    cover_url = pkg.get("largeUrl") or f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}pl.jpg"
    release_date = clean_text(str(content.get("releaseDate") or ""))[:10]
    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""
    duration = int(content.get("duration") or 0)
    runtime = duration // 60 if duration > 360 else duration

    maker = clean_text((content.get("maker") or {}).get("name") or "")
    label = clean_text((content.get("label") or {}).get("name") or "")
    series = clean_text((content.get("series") or {}).get("name") or "")
    directors = [
        clean_text(d.get("name") or "")
        for d in (content.get("directors") or [])
        if isinstance(d, dict) and d.get("name")
    ]
    actors = [
        ActorInfo(name=clean_text(a.get("name") or ""), role="女优")
        for a in (content.get("actresses") or [])
        if isinstance(a, dict) and clean_text(a.get("name") or "")
    ]
    genres = [
        clean_text(g.get("name") or "")
        for g in (content.get("genres") or [])
        if isinstance(g, dict) and clean_text(g.get("name") or "")
    ]
    sample_images = [
        s.get("largeImageUrl")
        for s in (content.get("sampleImages") or [])
        if isinstance(s, dict) and s.get("largeImageUrl")
    ]

    return JavMetadata(
        number=number.upper(),
        title=title,
        original_title=title,
        plot=plot,
        release_date=release_date,
        year=year,
        runtime=runtime,
        director=", ".join(directors),
        studio=maker,
        maker=maker,
        label=label,
        series=series,
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        sample_images=sample_images[:12],
        source="dmm",
        source_url=f"https://video.dmm.co.jp/av/content/?id={cid}",
        sources_used=["dmm"],
    )


def _scrape_fanza_graphql(client: HttpClient, number: str) -> Optional[JavMetadata]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://video.dmm.co.jp",
        "Referer": "https://video.dmm.co.jp/",
    }
    for cid in _cid_candidates(number)[:6]:
        for query in (_FANZA_EXT_QUERY, _FANZA_MIN_QUERY):
            res = client.post_json(
                FANZA_GQL_URL,
                {"operationName": "ContentPageData", "variables": {"id": cid}, "query": query},
                headers=headers,
            )
            if isinstance(res, dict):
                content = (res.get("data") or {}).get("ppvContent")
                if isinstance(content, dict) and content.get("title"):
                    meta = _parse_fanza_graphql_content(content, number, cid)
                    if meta:
                        return meta
                # If extended query had schema errors, retry minimal query; if ppvContent was null, break to next cid
                if "errors" not in res:
                    break
    return None


def fetch_jav321_plot(client: HttpClient, number: str) -> str:
    """Fallback synopsis fetch from jav321.com when primary sources lack plot."""
    for cid in _cid_candidates(number)[:6]:
        soup = client.get_soup(f"https://www.jav321.com/video/{cid}")
        if not soup:
            continue
        panel = soup.select_one("div.panel.panel-info div.panel-body")
        if not panel:
            continue
        rows = panel.select(":scope > div.row")
        for row in rows[1:]:
            txt = clean_text(row.get_text(" ", strip=True))
            if len(txt) > 20 and not txt.startswith("http"):
                return txt
    return ""


def fetch_jav321_cover(client: HttpClient, number: str) -> str:
    """Fallback cover fetch from jav321.com when primary sources lack valid non-placeholder cover."""
    candidates_urls: List[str] = []
    try:
        resp = client.session.post(
            "https://www.jav321.com/search",
            data={"sn": number.upper()},
            timeout=client.timeout,
            allow_redirects=True,
        )
        if resp and getattr(resp, "status_code", 0) == 200 and isinstance(getattr(resp, "text", None), str):
            soup = BeautifulSoup(resp.text, "lxml")
            for img in soup.select("div.panel.panel-info img.img-responsive, img.img-responsive"):
                src = (img.get("src") or "").strip()
                if src.startswith("//"):
                    src = "https:" + src
                if src.startswith("http") and src not in candidates_urls:
                    candidates_urls.append(src)
    except Exception:
        pass

    if not candidates_urls:
        for cid in _cid_candidates(number)[:4]:
            try:
                soup = client.get_soup(f"https://www.jav321.com/video/{cid}")
            except Exception:
                soup = None
            if not soup:
                continue
            for img in soup.select("div.panel.panel-info img.img-responsive, img.img-responsive"):
                src = (img.get("src") or "").strip()
                if src.startswith("//"):
                    src = "https:" + src
                if src.startswith("http") and src not in candidates_urls:
                    candidates_urls.append(src)
            if candidates_urls:
                break

    for src in candidates_urls:
        low = src.lower()
        if "now_printing" in low or "noimage" in low or re.search(r"(?:p[st]|_s|js)\.jpg(?:\?|$)", low):
            continue
        r = client.get(src)
        if r and not is_placeholder_image_response(r):
            return src
    return ""


def fetch_xcity_plot(client: HttpClient, number: str) -> str:
    """Fallback synopsis fetch from xcity.jp for Prestige (ABW/ABF) and titles lacking DMM plots."""
    q = urllib.parse.quote(number.upper())
    soup = client.get_soup(f"https://xcity.jp/avod/result/?q={q}&style=simple")
    if not soup:
        return ""
    norm_num = number.upper().replace("-", "")
    for a in soup.select('a[href*="/avod/detail/"]')[:3]:
        href = a.get("href") or ""
        if not href:
            continue
        detail_url = f"https://xcity.jp{href}" if href.startswith("/") else href
        ds = client.get_soup(detail_url)
        if not ds:
            continue
        page_txt = clean_text(ds.get_text(" ", strip=True)).upper().replace("-", "")
        if norm_num not in page_txt:
            continue
        lead = ds.select_one("p.lead")
        plot = clean_text(lead.get_text(" ", strip=True) if lead else "")
        if len(plot) > 15:
            return plot
    return ""


def _cid_candidates(number: str) -> List[str]:
    m = re.match(r"^([A-Za-z0-9]+)-(\d+)$", number.strip())
    if not m:
        return [number.lower().replace("-", "")]
    prefix = m.group(1).lower()
    digits = m.group(2)
    return list(
        dict.fromkeys(
            [
                f"{prefix}{digits.zfill(5)}",
                f"1{prefix}{digits.zfill(5)}",
                f"118{prefix}{digits.zfill(5)}",
                f"{prefix}00{digits}",
                f"{prefix}{digits.zfill(3)}",
                f"1{prefix}{digits.zfill(3)}",
                f"118{prefix}{digits.zfill(3)}",
                f"{prefix}{digits}",
            ]
        )
    )


def probe_dmm_cover(client: HttpClient, number: str) -> str:
    """Probe DMM CDN directly for official unwatermarked pl.jpg (>25KB filters out Now Printing)."""
    for cid in _cid_candidates(number):
        url = f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}pl.jpg"
        resp = client.get(url)
        if resp and not is_placeholder_image_response(resp):
            return url
    return ""


def search_amazon_jp_cover(client: HttpClient, number: str) -> str:
    """Fallback high-res cover search on Amazon JP (learned from MDC-NGi)."""
    q = urllib.parse.quote(number.upper())
    url = f"https://www.amazon.co.jp/s?k={q}&i=dvd"
    soup = client.get_soup(url, headers={"Accept-Language": "ja-JP,ja;q=0.9"})
    if not soup:
        return ""
    for img in soup.select("img.s-image"):
        src = img.get("src") or ""
        alt = (img.get("alt") or "").upper()
        if number.upper() in alt and "images-amazon.com" in src:
            # Upgrade Amazon image size modifier to high-res
            return re.sub(r"\._AC_[^.]+\.", "._AC_SL1500_.", src)
    return ""


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    gql_meta = _scrape_fanza_graphql(client, number)
    if gql_meta:
        return gql_meta

    cookies = {"age_check_done": "1"}
    soup = None
    hit_url = ""
    hit_cid = ""

    for cid in _cid_candidates(number):
        url = f"https://www.dmm.co.jp/digital/videoa/-/detail/=/cid={cid}/"
        s = client.get_soup(url, cookies=cookies)
        if s and s.select_one("#title"):
            soup = s
            hit_url = url
            hit_cid = cid
            break

    if not soup:
        return None

    title = clean_text(soup.select_one("#title").get_text() if soup.select_one("#title") else "")
    if not title:
        return None

    plot_el = soup.select_one("div.mg-b20.lh4 p.mg-b20") or soup.select_one("div.mg-b20.lh4")
    plot = clean_text(plot_el.get_text() if plot_el else "")

    cover_url = f"https://pics.dmm.co.jp/digital/video/{hit_cid}/{hit_cid}pl.jpg"
    sample_link = soup.select_one(f"a[name='package-image'] img, #{hit_cid}")
    if sample_link and sample_link.get("src"):
        src = sample_link.get("src")
        if src.startswith("//"):
            src = "https:" + src
        cover_url = src.replace("ps.jpg", "pl.jpg")

    release_date = ""
    runtime = 0
    director = ""
    studio = ""
    label = ""
    series = ""
    actors: List[ActorInfo] = []
    genres: List[str] = []

    for tr in soup.select("table.mg-b20 tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        k = clean_text(tds[0].get_text())
        v = clean_text(tds[1].get_text())
        if "発売日" in k or "配信開始日" in k:
            m = re.search(r"(\d{4})/(\d{2})/(\d{2})", v)
            if m:
                release_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        elif "収録時間" in k:
            m = re.search(r"(\d+)", v)
            if m:
                runtime = int(m.group(1))
        elif "出演者" in k:
            for a in tds[1].select("a"):
                aname = clean_text(a.get_text())
                if aname and "すべて表示" not in aname:
                    actors.append(ActorInfo(name=aname, role="女优"))
        elif "監督" in k and v != "----":
            director = v
        elif "シリーズ" in k and v != "----":
            series = v
        elif "メーカー" in k and v != "----":
            studio = v
        elif "レーベル" in k and v != "----":
            label = v
        elif "ジャンル" in k:
            for a in tds[1].select("a"):
                g = clean_text(a.get_text())
                if g and g not in genres:
                    genres.append(g)

    year = release_date[:4] if len(release_date) >= 4 else ""
    sample_images = []
    for img in soup.select("#sample-image-block img"):
        src = img.get("data-lazy") or img.get("src") or ""
        if src:
            if src.startswith("//"):
                src = "https:" + src
            sample_images.append(re.sub(r"-(\d+)\.jpg$", r"jp-\1.jpg", src))

    return JavMetadata(
        number=number.upper(),
        title=title,
        original_title=title,
        plot=plot,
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
        source="dmm",
        source_url=hit_url,
        sources_used=["dmm"],
    )
