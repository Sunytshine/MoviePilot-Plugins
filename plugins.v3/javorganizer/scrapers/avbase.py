"""AVBase scraper supporting search fallback and multi-product __NEXT_DATA__ merging."""
from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from ..models import ActorInfo, JavMetadata
from .base import HttpClient, clean_text


def _parse_avbase_date(raw: Any) -> str:
    txt = clean_text(str(raw or ""))
    if not txt:
        return ""
    iso = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", txt)
    if iso:
        return f"{iso.group(1)}-{int(iso.group(2)):02d}-{int(iso.group(3)):02d}"
    js_m = re.search(r"[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})", txt)
    if js_m:
        try:
            dt = datetime.strptime(f"{js_m.group(1)} {int(js_m.group(2)):02d} {js_m.group(3)}", "%b %d %Y")
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def _named_field(val: Any) -> str:
    if isinstance(val, dict):
        return clean_text(str(val.get("name") or ""))
    return clean_text(str(val or ""))


def _extract_work(soup: BeautifulSoup) -> Dict[str, Any]:
    nd = soup.select_one("script#__NEXT_DATA__")
    if not nd or not nd.string:
        return {}
    try:
        data = json.loads(nd.string)
        candidate = ((data.get("props") or {}).get("pageProps") or {}).get("work")
        return candidate if isinstance(candidate, dict) else {}
    except Exception:
        return {}


def _is_valid_work_page(soup: Optional[BeautifulSoup], work: Dict[str, Any]) -> bool:
    if not soup:
        return False
    if work.get("title"):
        return True
    h1 = soup.select_one("h1")
    h1_txt = clean_text(h1.get_text() if h1 else "")
    return bool(h1_txt and "404" not in h1_txt)


AMATEUR_NUMERIC_PREFIXES: Dict[str, Tuple[str, ...]] = {
    "JAC": ("390",),
    "LUXU": ("259",),
    "MIUM": ("300",),
    "MAAN": ("300",),
    "NTK": ("300",),
    "GANA": ("200",),
    "ARA": ("261",),
    "ORE": ("230",),
    "OREC": ("230",),
    "POW": ("420",),
    "HOI": ("420",),
    "SIMM": ("345",),
    "DCV": ("277",),
    "KNB": ("336",),
    "KAGP": ("326",),
    "EVA": ("326",),
    "SCP": ("326",),
    "URF": ("326",),
    "MAG": ("326",),
}


def _amateur_number_candidates(upper_num: str) -> List[str]:
    m = re.match(r"^([A-Z]{2,6})-(\d{2,5})$", upper_num)
    if not m:
        return []
    prefixes = AMATEUR_NUMERIC_PREFIXES.get(m.group(1), ())
    return [f"{p}{upper_num}" for p in prefixes]


def _strip_leading_zero_number(upper_num: str) -> Optional[str]:
    m = re.match(r"^(\d{0,4}[A-Z]{2,6})-(\d{4,6})$", upper_num)
    if not m:
        return None
    prefix, digits = m.group(1), m.group(2)
    if not digits.startswith("0"):
        return None
    short_digits = (digits.lstrip("0") or "0").zfill(3)
    if short_digits == digits:
        return None
    return f"{prefix}-{short_digits}"


def _norm_avbase_tail(s: str) -> str:
    return re.sub(r"^([A-Z]+)0+(\d{3,})$", r"\1\2", s)


def _search_avbase_work(client: HttpClient, upper_num: str) -> Tuple[Optional[BeautifulSoup], Dict[str, Any], str]:
    target_norm = upper_num.replace("-", "")
    target_short = _norm_avbase_tail(target_norm)
    q = urllib.parse.quote(upper_num)
    search_soup = client.get_soup(f"https://www.avbase.net/works?q={q}")
    if not search_soup:
        return None, {}, ""

    candidates: List[str] = []
    for a in search_soup.select("a[href*='/works/']"):
        href = clean_text(a.get("href") or "")
        if not href:
            continue
        path = href.split("?", 1)[0]
        if not path.startswith("/works/"):
            continue
        slug = path[len("/works/"):].strip("/")
        if not slug or slug.startswith(("date", "recent", "rank")):
            continue
        tail = slug.split(":", 1)[-1].upper().replace("-", "")
        stripped_tail = re.sub(r"^\d{3,4}(?=[A-Z])", "", tail)
        if (
            tail == target_norm
            or stripped_tail == target_norm
            or _norm_avbase_tail(tail) == target_short
            or _norm_avbase_tail(stripped_tail) == target_short
        ) and path not in candidates:
            candidates.append(path)

    for path in candidates[:3]:
        detail_url = f"https://www.avbase.net{path}"
        dsoup = client.get_soup(detail_url)
        work = _extract_work(dsoup) if dsoup else {}
        if _is_valid_work_page(dsoup, work):
            return dsoup, work, detail_url
    return None, {}, ""


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    upper_num = number.upper().strip()
    matched_num = upper_num
    alt_num = _strip_leading_zero_number(upper_num)
    url = f"https://www.avbase.net/works/{upper_num}"
    soup = client.get_soup(url)
    work = _extract_work(soup) if soup else {}

    if not _is_valid_work_page(soup, work):
        soup, work, searched_url = _search_avbase_work(client, upper_num)
        if soup:
            url = searched_url
        else:
            soup = None
            work = {}
            direct_cands = _amateur_number_candidates(upper_num)
            if alt_num:
                soup_alt, work_alt, url_alt = _search_avbase_work(client, alt_num)
                if soup_alt:
                    soup, work, url = soup_alt, work_alt, url_alt
                    matched_num = alt_num
                else:
                    direct_cands.extend([alt_num] + _amateur_number_candidates(alt_num))
            if not soup:
                for cand_num in list(dict.fromkeys(direct_cands)):
                    cand_url = f"https://www.avbase.net/works/{cand_num}"
                    cand_soup = client.get_soup(cand_url)
                    cand_work = _extract_work(cand_soup) if cand_soup else {}
                    if _is_valid_work_page(cand_soup, cand_work):
                        soup = cand_soup
                        work = cand_work
                        url = cand_url
                        matched_num = cand_num
                        break
            if not soup:
                return None

    h1 = soup.select_one("h1")
    raw_title = clean_text(str(work.get("title") or "")) or clean_text(h1.get_text() if h1 else "")
    if not raw_title or "404" in raw_title:
        return None
    slug_tail = url.rstrip("/").rsplit("/", 1)[-1].split(":", 1)[-1].strip()
    title = re.sub(rf"^{re.escape(upper_num)}\s*", "", raw_title, flags=re.IGNORECASE).strip()
    for extra_num in (matched_num, alt_num, slug_tail):
        if extra_num and extra_num != upper_num:
            title = re.sub(rf"^{re.escape(extra_num)}\s*", "", title, flags=re.IGNORECASE).strip()
    title = title or raw_title

    products = [p for p in (work.get("products") or []) if isinstance(p, dict)]

    cover_url = ""
    studio = ""
    label = ""
    series = ""
    director = ""
    runtime = 0
    plot = ""
    release_date = ""
    sample_images: List[str] = []

    # Merge across all listed products (e.g. fanza may hold director/runtime while mgstage holds description/cover)
    for p in products:
        src = str(p.get("source") or "").lower()
        img = clean_text(str(p.get("image_url") or p.get("thumbnail_url") or ""))
        if img and (not cover_url or src == "mgstage" or "image.mgstage.com" in img.lower()):
            cover_url = img
        if not studio:
            studio = _named_field(p.get("maker"))
        if not label:
            label = _named_field(p.get("label"))
        if not series:
            series = _named_field(p.get("series"))
        if not release_date:
            release_date = _parse_avbase_date(p.get("date"))

        ii = p.get("iteminfo") if isinstance(p.get("iteminfo"), dict) else {}
        desc = clean_text(str(ii.get("description") or ""))
        if len(desc) > len(plot):
            plot = desc
        if not director:
            director = clean_text(str(ii.get("director") or ""))
        if not runtime and ii.get("volume"):
            vm = re.search(r"(\d+)", str(ii.get("volume")))
            if vm:
                runtime = int(vm.group(1))
        if not sample_images:
            for s in (p.get("sample_image_urls") or []):
                if isinstance(s, dict):
                    s_url = clean_text(str(s.get("l") or s.get("s") or ""))
                    if s_url and s_url not in sample_images:
                        sample_images.append(s_url)

    if not plot:
        plot = clean_text(str(work.get("note") or ""))

    if not cover_url:
        og_img = soup.select_one("meta[property='og:image']")
        if og_img and og_img.get("content"):
            cover_url = clean_text(og_img["content"])

    actors: List[ActorInfo] = []
    for cast in (work.get("casts") or []):
        if not isinstance(cast, dict):
            continue
        actor_obj = cast.get("actor") if isinstance(cast.get("actor"), dict) else {}
        aname = clean_text(str(actor_obj.get("name") or ""))
        if aname and not any(x.name == aname for x in actors):
            actors.append(ActorInfo(name=aname, role="女优"))
    if not actors:
        for a in soup.select("a[href^='/talents/']"):
            aname = clean_text(a.get_text())
            if aname and not any(x.name == aname for x in actors):
                actors.append(ActorInfo(name=aname, role="女优"))

    genres: List[str] = []
    for g_obj in (work.get("genres") or []):
        gname = _named_field(g_obj)
        if gname and gname not in genres:
            genres.append(gname)
    if not genres:
        for a in soup.select("a[href*='/works?genre=']"):
            gname = clean_text(a.get_text())
            if gname and gname not in genres:
                genres.append(gname)

    if not release_date:
        release_date = _parse_avbase_date(work.get("min_date"))
    if not release_date:
        text_all = soup.get_text(" ", strip=True)
        dm = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", text_all)
        if dm:
            release_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    return JavMetadata(
        number=upper_num,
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
        source="avbase",
        source_url=url,
        sources_used=["avbase"],
    )
