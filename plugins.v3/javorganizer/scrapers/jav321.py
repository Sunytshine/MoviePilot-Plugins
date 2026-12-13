"""Jav321 scraper for MGS amateur releases (LUXU, SIRO, GANA, MAAN, MIUM, etc.) and censored titles."""
from __future__ import annotations

import re
from datetime import datetime
from typing import List, Optional

from bs4 import BeautifulSoup, NavigableString, Tag

from ..models import ActorInfo, JavMetadata
from .avbase import _amateur_number_candidates, _strip_leading_zero_number
from .base import HttpClient, clean_text


def _fix_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    return re.sub(r"(?<!:)//+", "/", u)


def _norm_alnum(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _compact_code(s: str) -> str:
    n = _norm_alnum(s)
    n = re.sub(r"^\d{3,4}(?=[A-Z])", "", n)
    return re.sub(r"([A-Z]+)0+(\d+)", r"\1\2", n)


def _code_matches(target: str, candidate: str) -> bool:
    if not target or not candidate:
        return False
    nt = _norm_alnum(target)
    nc = _norm_alnum(candidate)
    if nt == nc:
        return True
    if _compact_code(nt) == _compact_code(nc):
        return True
    t_no_prefix = re.sub(r"^\d{3,4}(?=[A-Z])", "", nt)
    c_no_prefix = re.sub(r"^\d{3,4}(?=[A-Z])", "", nc)
    return bool(t_no_prefix and t_no_prefix == c_no_prefix)


def _extract_h3_title(h3: Optional[Tag], number: str) -> str:
    if not h3:
        return ""
    parts: List[str] = []
    for child in h3.children:
        if isinstance(child, Tag) and child.name == "small":
            continue
        txt = child.get_text(" ", strip=True) if isinstance(child, Tag) else str(child)
        if txt:
            parts.append(txt)
    title = clean_text(" ".join(parts))
    stripped = re.sub(r"^\d{3,4}(?=[A-Z])", "", number.upper().strip())
    pat = "|".join(re.escape(x) for x in dict.fromkeys([number.upper().strip(), stripped]) if x)
    if pat:
        title = re.sub(rf"\s+(?:{pat})(?:\s+|$)", " ", title, flags=re.IGNORECASE)
        title = re.sub(rf"^(?:{pat})\s*", "", title, flags=re.IGNORECASE)
    return clean_text(title)


def _clean_actor_name(raw: str) -> str:
    name = clean_text(raw)
    name = re.sub(r"\s+\d{2}歳.*$", "", name)
    name = re.sub(r"\s+\d{2}歲.*$", "", name)
    return name.strip()


def scrape(client: HttpClient, number: str) -> Optional[JavMetadata]:
    upper_num = number.upper().strip()
    raw_cands = [upper_num] + _amateur_number_candidates(upper_num)
    alt = _strip_leading_zero_number(upper_num)
    if alt:
        raw_cands.extend([alt] + _amateur_number_candidates(alt))
    candidates = list(dict.fromkeys(raw_cands))

    resp = None
    for cand in candidates:
        try:
            r = client.session.post(
                "https://www.jav321.com/search",
                data={"sn": cand},
                timeout=client.timeout,
                allow_redirects=True,
            )
            if r.status_code == 200 and "/video/" in str(getattr(r, "url", "")):
                r.encoding = "utf-8" if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
                resp = r
                break
        except Exception:
            continue

    if not resp:
        return None

    soup = BeautifulSoup(resp.text, "lxml")
    panel = soup.select_one("div.panel.panel-info")
    h3 = soup.select_one("h3")
    if not panel or not h3:
        return None

    info_col = panel.select_one("div.col-md-9")
    page_code = ""
    studio = ""
    label = ""
    series = ""
    release_date = ""
    runtime = 0
    rating = 0.0
    actors: List[ActorInfo] = []
    genres: List[str] = []

    if info_col:
        for b_tag in info_col.find_all("b"):
            field = clean_text(b_tag.get_text()).rstrip(":：")
            links: List[str] = []
            text_chunks: List[str] = []
            sib = b_tag.next_sibling
            while sib is not None:
                if isinstance(sib, Tag):
                    if sib.name in ("br", "b"):
                        break
                    if sib.name == "a":
                        t = clean_text(sib.get_text())
                        if t:
                            links.append(t)
                    else:
                        t = clean_text(sib.get_text())
                        if t:
                            text_chunks.append(t)
                elif isinstance(sib, NavigableString):
                    t = clean_text(str(sib))
                    if t:
                        text_chunks.append(t)
                sib = sib.next_sibling

            raw_val = clean_text(" ".join(links + text_chunks)).lstrip(":：").strip()
            if field == "品番":
                page_code = raw_val
            elif field == "メーカー":
                studio = clean_text(links[0] if links else raw_val)
            elif field == "レーベル":
                label = clean_text(links[0] if links else raw_val)
            elif field == "シリーズ":
                series = clean_text(links[0] if links else raw_val)
            elif field == "ジャンル":
                for g in links:
                    if g and g not in genres:
                        genres.append(g)
            elif field == "出演者":
                if links:
                    for a_name in links:
                        cleaned = _clean_actor_name(a_name)
                        if cleaned and not any(x.name == cleaned for x in actors):
                            actors.append(ActorInfo(name=cleaned, role="女优"))
                elif raw_val:
                    for part in re.split(r"[,，、/]+", raw_val):
                        cleaned = _clean_actor_name(part)
                        if cleaned and not any(x.name == cleaned for x in actors):
                            actors.append(ActorInfo(name=cleaned, role="女优"))
            elif field in ("配信開始日", "発売日"):
                m = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", raw_val)
                if m:
                    release_date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            elif field == "収録時間":
                m = re.search(r"(\d+)", raw_val)
                if m:
                    runtime = int(m.group(1))
            elif field == "平均評価":
                m = re.search(r"([0-9.]+)", raw_val)
                if m:
                    try:
                        rating = round(float(m.group(1)) * 2.0, 2)
                    except ValueError:
                        pass

    slug = str(resp.url).rstrip("/").split("/video/")[-1].split("?")[0]
    if not (_code_matches(upper_num, page_code) or _code_matches(upper_num, slug)):
        return None

    title = _extract_h3_title(h3, upper_num)
    if not title:
        return None

    poster_el = panel.select_one("div.col-md-3 img.img-responsive")
    poster_url = _fix_url(poster_el.get("src") or "") if poster_el else ""
    if any(k in poster_url.lower() for k in ("now_printing", "noimage", "ps.jpg", "pt.jpg")):
        poster_url = ""

    cover_url = ""
    video_el = panel.select_one("video#vjs_sample_player")
    if video_el and video_el.get("poster"):
        cand_cov = _fix_url(video_el.get("poster") or "")
        if "now_printing" not in cand_cov.lower() and "noimage" not in cand_cov.lower():
            cover_url = cand_cov

    if not cover_url:
        for img in soup.select("div.panel-body img.img-responsive"):
            src = _fix_url(img.get("src") or "")
            low = src.lower()
            if "now_printing" in low or "noimage" in low:
                continue
            if any(k in low for k in ("pl.jpg", "pb_e_", "pb_o_")):
                cover_url = src
                break

    if not cover_url and poster_url:
        cover_url = poster_url

    sample_images: List[str] = []
    for img in soup.select("div.col-xs-12.col-md-12 img.img-responsive, div.panel-body > div.row img.img-responsive"):
        src = _fix_url(img.get("src") or "")
        low = src.lower()
        if not src or src in (cover_url, poster_url) or "now_printing" in low or "noimage" in low:
            continue
        if src not in sample_images:
            sample_images.append(src)

    plot = ""
    for row in panel.select("div.panel-body > div.row"):
        if row.select_one("video") or row.select_one("b") or row.select_one("img"):
            continue
        txt = clean_text(row.get_text(" ", strip=True))
        if len(txt) > 15:
            plot = txt
            break

    year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""

    return JavMetadata(
        number=upper_num,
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
        rating=rating,
        actors=actors,
        genres=genres,
        cover_url=cover_url,
        poster_url=poster_url,
        sample_images=sample_images[:12],
        source="jav321",
        source_url=str(resp.url),
        sources_used=["jav321"],
    )
