"""Multi-source scraper engine with type routing, per-field aggregation, and SQLite cache."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Dict, List, Optional

from ..models import ActorInfo, JavMetadata, ParsedFile
from . import avbase, dmm, fc2, fc2_official, jav321, javbus, javdb, javgg, javmenu, madou, mgstage, r18dev, theporndb
from .base import HttpClient
from .gfriends import GfriendsResolver

_LOW_RES_COVER_RE = re.compile(
    r"(?:(?:p[st]|_s|js)\.jpg|/digital/amateur/[^/]+/[^/]+(?:jp|js)\.jpg)(?:\?|$)",
    re.IGNORECASE,
)


def _is_low_res_thumb(url: str) -> bool:
    return bool(url and _LOW_RES_COVER_RE.search(url))


def _is_preferred_hd_cover(url: str) -> bool:
    low = (url or "").lower()
    return bool(url and not _is_low_res_thumb(url) and "jdbstatic.com" not in low and "javdb" not in low)

DEFAULT_SOURCES = ["theporndb", "r18dev", "dmm", "javbus", "javdb", "avbase", "mgstage", "jav321", "javmenu", "javgg", "fc2", "madou"]

_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")


def _is_japanese_collision_for_domestic(meta: JavMetadata) -> bool:
    """Reject clearly Japanese metadata returned for a short domestic number."""
    if not meta:
        return False
    if meta.source in ("r18dev", "dmm", "mgstage", "jav321", "javbus", "fc2"):
        return True
    cover = (meta.cover_url or "").lower()
    if any(host in cover for host in ("pics.dmm.co.jp", "awsimgsrc.dmm.co.jp", "r18.dev", "mgstage.com")):
        return True
    titles = f"{meta.title or ''} {meta.original_title or ''} {meta.title_zh or ''}"
    if _KANA_RE.search(titles):
        return True
    if meta.source == "javmenu":
        clean_title = re.sub(r"\s+", "", meta.title or "")
        identity = f"{meta.studio or ''} {meta.maker or ''} {meta.series or ''} {clean_title}"
        domestic_words = ("麻豆", "果冻", "天美", "星空", "蜜桃", "精东", "皇家", "红斯", "糖心", "91")
        if len(clean_title) <= 4 and not any(word in identity for word in domestic_words):
            return True
    return False

# Filter out low-value promotional tags
NOISE_GENRES = {
    "ハイビジョン", "独占配信", "単体作品", "サンプル動画", "4時間以上作品",
    "DMM exclusive", "Featured Actress", "Hi-Def",
}


class ScraperEngine:
    def __init__(
        self,
        cache_dir: Path,
        proxy: Optional[str] = None,
        use_mp_proxy: bool = True,
        javdb_cookie: str = "",
        theporndb_api_key: str = "",
        theporndb_fallback: bool = True,
        fc2_official_fallback: bool = True,
        enabled_sources: Optional[List[str]] = None,
        cache_ttl_days: int = 30,
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cache_dir / "cache.db"
        self.client = HttpClient(proxy=proxy, use_mp_proxy=use_mp_proxy)
        self.javdb_cookie = javdb_cookie or ""
        self.theporndb_api_key = theporndb_api_key or ""
        self.theporndb_fallback = theporndb_fallback
        self.fc2_official_fallback = fc2_official_fallback
        self.enabled_sources = list(DEFAULT_SOURCES) if enabled_sources is None else list(enabled_sources)
        self.cache_ttl_sec = max(cache_ttl_days, 1) * 86400
        self.gfriends = GfriendsResolver(self.cache_dir, self.client)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS metadata_cache (
                    number TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def get_cached(self, number: str) -> Optional[JavMetadata]:
        key = number.upper().strip()
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT payload, updated_at FROM metadata_cache WHERE number = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        payload, ts = row
        if time.time() - ts > self.cache_ttl_sec:
            return None
        try:
            meta = JavMetadata.from_dict(json.loads(payload))
            if meta.source == "local":
                return None
            return meta
        except Exception:
            return None

    def save_cache(self, meta: JavMetadata) -> None:
        if not meta or meta.source == "local":
            return
        key = meta.number.upper().strip()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata_cache (number, payload, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(meta.to_dict(), ensure_ascii=False), int(time.time())),
            )
            conn.commit()

    def _route_sources(self, category: str) -> List[str]:
        if category == "domestic":
            order = ["madou", "javdb", "javmenu"]
        elif category == "fc2":
            order = ["fc2", "javdb", "javbus"]
        elif category == "amateur":
            order = ["jav321", "mgstage", "avbase", "javdb", "javmenu", "javbus", "dmm", "r18dev", "javgg"]
        elif category == "uncensored":
            order = ["javbus", "javdb", "avbase", "javmenu", "javgg"]
        else:
            order = ["r18dev", "dmm", "javbus", "javdb", "avbase", "jav321", "javmenu", "javgg"]
        return [s for s in order if s in self.enabled_sources]

    def _fallback_sources(self, category: str) -> List[str]:
        sources = []
        if category == "fc2" and self.fc2_official_fallback:
            sources.append("fc2_official")
        if self.theporndb_fallback and self.theporndb_api_key.strip():
            sources.append("theporndb")
        return sources

    def _call_source_once(self, source: str, number: str) -> Optional[JavMetadata]:
        try:
            if source == "theporndb":
                return theporndb.scrape(self.client, number, self.theporndb_api_key)
            if source == "madou":
                return madou.scrape(self.client, number)
            if source == "r18dev":
                return r18dev.scrape(self.client, number)
            if source == "dmm":
                return dmm.scrape(self.client, number)
            if source == "avbase":
                return avbase.scrape(self.client, number)
            if source == "javbus":
                return javbus.scrape(self.client, number)
            if source == "javdb":
                return javdb.scrape(self.client, number, cookie_str=self.javdb_cookie)
            if source == "mgstage":
                return mgstage.scrape(self.client, number)
            if source == "jav321":
                return jav321.scrape(self.client, number)
            if source == "javmenu":
                return javmenu.scrape(self.client, number)
            if source == "javgg":
                return javgg.scrape(self.client, number)
            if source == "fc2":
                return fc2.scrape(self.client, number)
            if source == "fc2_official":
                return fc2_official.scrape(self.client, number)
        except Exception:
            return None
        return None

    def _call_source(self, source: str, number: str) -> Optional[JavMetadata]:
        meta = self._call_source_once(source, number)
        if meta is not None:
            return meta
        if source == "javbus":
            stripped = re.sub(r"^\d{3,4}([A-Z]{2,6}-\d{2,5})$", r"\1", number.upper().strip())
            if stripped != number.upper().strip():
                meta = self._call_source_once(source, stripped)
                if meta is not None:
                    meta.number = number.upper()
                    return meta
        return None

    def _is_verified_hd_cover(self, url: str, check_cache: Dict[str, bool]) -> bool:
        if not _is_preferred_hd_cover(url):
            return False
        low = url.lower()
        if "dmm.co" in low or "dmm.com" in low:
            if url not in check_cache:
                check_cache[url] = not dmm.is_placeholder_image_response(self.client.get(url))
            return check_cache[url]
        return True

    def _aggregate(
        self,
        number: str,
        category: str,
        results: Dict[str, JavMetadata],
        cover_check_cache: Optional[Dict[str, bool]] = None,
    ) -> JavMetadata:
        """Per-field priority aggregation (learned from sqzw-x/amane & MDC-NGi)."""
        if cover_check_cache is None:
            cover_check_cache = {}
        merged = JavMetadata(number=number.upper(), category=category)
        merged.sources_used = list(results.keys())
        merged.source = merged.sources_used[0]

        def pick_first(prio: List[str], attr: str):
            for s in prio:
                if s in results:
                    val = getattr(results[s], attr, None)
                    if val:
                        return val
            for m in results.values():
                val = getattr(m, attr, None)
                if val:
                    return val
            return None

        merged.original_title = pick_first(["r18dev", "dmm", "mgstage", "jav321", "javbus", "avbase", "javmenu", "javgg", "fc2", "madou", "javdb", "theporndb"], "original_title") or ""
        merged.title = pick_first(["madou", "javdb", "javmenu", "r18dev", "dmm", "mgstage", "jav321", "javbus", "avbase", "javgg", "fc2"], "title") or merged.original_title
        merged.title_zh = pick_first(["madou", "javdb", "javmenu"], "title_zh") or ""
        merged.plot = pick_first(["r18dev", "dmm", "mgstage", "jav321", "avbase", "javdb", "javbus", "javmenu", "madou", "fc2_official"], "plot") or ""
        if not merged.plot and category in ("censored", "amateur"):
            merged.plot = dmm.fetch_xcity_plot(self.client, number) or dmm.fetch_jav321_plot(self.client, number) or ""
        merged.release_date = pick_first(["r18dev", "dmm", "javdb", "javbus", "mgstage", "jav321", "javmenu", "javgg", "fc2", "madou", "avbase"], "release_date") or ""
        merged.year = pick_first(["r18dev", "dmm", "javdb", "javbus", "mgstage", "jav321", "javmenu", "javgg", "fc2", "madou", "avbase"], "year") or ""
        merged.runtime = pick_first(["r18dev", "dmm", "javdb", "javbus", "mgstage", "jav321", "javmenu", "javgg", "avbase", "fc2_official"], "runtime") or 0
        merged.director = pick_first(["r18dev", "dmm", "javbus", "avbase", "javmenu", "javdb", "javgg"], "director") or ""
        merged.studio = pick_first(["madou", "r18dev", "dmm", "mgstage", "jav321", "avbase", "javbus", "javmenu", "javgg", "javdb", "fc2"], "studio") or ""
        merged.maker = pick_first(["madou", "r18dev", "dmm", "mgstage", "jav321", "avbase", "javbus", "javmenu", "javgg", "javdb", "fc2"], "maker") or merged.studio
        merged.label = pick_first(["r18dev", "dmm", "mgstage", "jav321", "avbase", "javbus", "javmenu", "javgg", "javdb"], "label") or ""
        merged.series = pick_first(["r18dev", "dmm", "mgstage", "jav321", "avbase", "javbus", "javmenu", "javdb"], "series") or ""
        merged.cover_url = ""
        rejected_covers = set()
        # Strictly prefer unwatermarked HD sources first (avoid ps.jpg low-res, DMM now_printing, & javdb watermarked covers)
        for s in ["theporndb", "r18dev", "dmm", "mgstage", "jav321", "avbase", "javbus", "madou", "fc2", "fc2_official"]:
            if s in results:
                cu = results[s].cover_url
                if _is_preferred_hd_cover(cu):
                    if not self._is_verified_hd_cover(cu, cover_check_cache):
                        rejected_covers.add(cu)
                        continue
                    merged.cover_url = cu
                    break
        if not merged.cover_url and category in ("censored", "amateur"):
            merged.cover_url = (
                dmm.probe_dmm_cover(self.client, number)
                or dmm.search_amazon_jp_cover(self.client, number)
                or dmm.fetch_jav321_cover(self.client, number)
            )
        if not merged.cover_url:
            for s in ["theporndb", "r18dev", "dmm", "mgstage", "jav321", "javbus", "avbase", "javmenu", "javgg", "madou", "fc2", "fc2_official", "javdb"]:
                if s in results and results[s].cover_url and results[s].cover_url not in rejected_covers:
                    merged.cover_url = results[s].cover_url
                    break

        merged.poster_url = ""
        for s in ["theporndb", "fc2_official", "r18dev", "dmm", "mgstage", "jav321"]:
            if s in results:
                pu = results[s].poster_url
                if pu and not _is_low_res_thumb(pu):
                    merged.poster_url = pu
                    break
        merged.source_url = pick_first(merged.sources_used, "source_url") or ""

        # Rating & votes (prefer JavDB)
        if "javdb" in results and results["javdb"].rating > 0:
            merged.rating = results["javdb"].rating
            merged.votes = results["javdb"].votes
        elif "jav321" in results and results["jav321"].rating > 0:
            merged.rating = results["jav321"].rating
        elif "theporndb" in results:
            merged.rating = results["theporndb"].rating
        elif "fc2_official" in results:
            merged.rating = results["fc2_official"].rating

        # Merge actors deduplicated (normalizing parenthesized aliases & whitespace), enrich with Gfriends avatar
        def _actor_keys(raw_name: str) -> List[str]:
            parts = [raw_name.strip()]
            base = re.sub(r"[（(].*?[）)]", "", raw_name).strip()
            if base:
                parts.append(base)
            for grp in re.findall(r"[（(]([^）)]+)[）)]", raw_name):
                for sub in re.split(r"[,，、/]", grp):
                    if sub.strip():
                        parts.append(sub.strip())
            return [re.sub(r"\s+", "", p) for p in parts if p]

        seen_actors: Dict[str, ActorInfo] = {}
        alias_map: Dict[str, str] = {}

        def _merge_actor(a: ActorInfo) -> None:
            name = a.name.strip()
            if not name:
                return
            keys = _actor_keys(name)
            canonical = next((alias_map[k] for k in keys if k in alias_map), None)
            if canonical is None:
                canonical = re.sub(r"[（(].*?[）)]", "", name).strip() or name
                seen_actors[canonical] = ActorInfo(name=canonical, thumb=a.thumb, role=a.role or "女优")
            elif not seen_actors[canonical].thumb and a.thumb:
                seen_actors[canonical].thumb = a.thumb
            for k in keys:
                alias_map.setdefault(k, canonical)

        for s in ["theporndb", "r18dev", "dmm", "mgstage", "jav321", "javbus", "avbase", "javmenu", "javgg", "fc2", "fc2_official"]:
            if s not in results:
                continue
            for a in results[s].actors:
                _merge_actor(a)

        if "javdb" in results:
            had_primary = bool(seen_actors)
            for a in results["javdb"].actors:
                name = a.name.strip()
                if not name:
                    continue
                keys = _actor_keys(name)
                if not had_primary or any(k in alias_map for k in keys) or self.gfriends.lookup(name):
                    _merge_actor(a)

        for actor in seen_actors.values():
            gf = self.gfriends.lookup(actor.name)
            if gf:
                actor.thumb = gf
        merged.actors = list(seen_actors.values())

        # Merge genres deduplicated
        genres: List[str] = []
        for s in ["theporndb", "javdb", "javmenu", "r18dev", "dmm", "javbus", "mgstage", "jav321", "avbase", "javgg", "fc2", "fc2_official"]:
            if s not in results:
                continue
            for g in results[s].genres:
                if g and g not in NOISE_GENRES and g not in genres:
                    genres.append(g)
        merged.genres = genres[:20]

        # Sample images
        for s in ["theporndb", "r18dev", "dmm", "mgstage", "jav321", "avbase", "javbus", "javdb", "fc2_official"]:
            if s in results and results[s].sample_images:
                merged.sample_images = results[s].sample_images
                break

        return merged

    def scrape(self, parsed: ParsedFile, force_refresh: bool = False) -> Optional[JavMetadata]:
        if not force_refresh:
            cached = self.get_cached(parsed.number)
            if cached:
                if parsed.category != "domestic" or not _is_japanese_collision_for_domestic(cached):
                    return cached

        sources = self._route_sources(parsed.category)
        results: Dict[str, JavMetadata] = {}
        cover_check_cache: Dict[str, bool] = {}
        for src in sources:
            has_plot = any(r.plot for r in results.values())
            has_hd_cover = any(self._is_verified_hd_cover(r.cover_url, cover_check_cache) for r in results.values())
            if src == "javgg" and results:
                continue
            if src == "javmenu" and results and ("javdb" in results or (has_hd_cover and has_plot)):
                continue
            meta = self._call_source(src, parsed.number)
            if meta:
                if parsed.category == "domestic" and _is_japanese_collision_for_domestic(meta):
                    continue
                results[src] = meta
                has_plot = any(r.plot for r in results.values())
                has_hd_cover = any(self._is_verified_hd_cover(r.cover_url, cover_check_cache) for r in results.values())
                # Amateur releases rarely exist on R18/DMM; stop once MGStage, AVBase, or JavDB yields title & verified HD cover
                if parsed.category == "amateur" and ("jav321" in results or "mgstage" in results or "avbase" in results or "javdb" in results) and any(
                    r.title and self._is_verified_hd_cover(r.cover_url, cover_check_cache) for r in results.values()
                ):
                    break
                # Stop early once we have rich sources AND a verified unwatermarked HD cover AND plot
                if "r18dev" in results and "javdb" in results and has_plot and has_hd_cover:
                    break
                if len(results) >= 2 and has_hd_cover and has_plot:
                    break

        if results and "avbase" in self.enabled_sources and "avbase" not in results and parsed.category in ("censored", "amateur", "uncensored"):
            has_plot = any(r.plot for r in results.values())
            has_hd_cover = any(self._is_verified_hd_cover(r.cover_url, cover_check_cache) for r in results.values())
            if not has_hd_cover or not has_plot:
                av_meta = self._call_source("avbase", parsed.number)
                if av_meta:
                    results["avbase"] = av_meta

        if not results:
            for src in self._fallback_sources(parsed.category):
                meta = self._call_source(src, parsed.number)
                if meta:
                    results[src] = meta

        if not results:
            return None

        aggregated = self._aggregate(parsed.number, parsed.category, results, cover_check_cache=cover_check_cache)
        self.save_cache(aggregated)
        return aggregated
