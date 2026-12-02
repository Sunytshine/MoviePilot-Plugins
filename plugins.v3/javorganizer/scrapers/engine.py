"""Multi-source scraper engine with type routing, per-field aggregation, and SQLite cache."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional

from ..models import ActorInfo, JavMetadata, ParsedFile
from . import avbase, dmm, fc2, javbus, javdb, madou, mgstage, r18dev, theporndb
from .base import HttpClient
from .gfriends import GfriendsResolver, actor_alias_keys

_LOW_RES_COVER_RE = re.compile(r"(?:p[st]|_s)\.jpg(?:\?|$)", re.IGNORECASE)


def _is_low_res_thumb(url: str) -> bool:
    return bool(url and _LOW_RES_COVER_RE.search(url))

DEFAULT_SOURCES = ["r18dev", "dmm", "javbus", "javdb", "avbase", "mgstage", "fc2", "madou"]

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
        enabled_sources: Optional[List[str]] = None,
        cache_ttl_days: int = 30,
        theporndb_api_key: str = "",
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cache_dir / "cache.db"
        self.client = HttpClient(proxy=proxy, use_mp_proxy=use_mp_proxy)
        self.javdb_cookie = javdb_cookie or ""
        self.theporndb_api_key = theporndb_api_key.strip()
        self.enabled_sources = enabled_sources or DEFAULT_SOURCES
        self.cache_ttl_sec = max(cache_ttl_days, 1) * 86400
        self.gfriends = GfriendsResolver(self.cache_dir, self.client)
        self._init_db()

    def _init_db(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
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
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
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
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata_cache (number, payload, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(meta.to_dict(), ensure_ascii=False), int(time.time())),
            )
            conn.commit()

    def _route_sources(self, category: str) -> List[str]:
        if category == "domestic":
            order = ["madou", "javdb"]
        elif category == "fc2":
            order = ["fc2", "javdb", "javbus"]
        elif category == "amateur":
            order = ["mgstage", "dmm", "javdb", "javbus", "r18dev"]
        elif category == "uncensored":
            order = ["javbus", "javdb", "avbase"]
        else:
            order = ["r18dev", "dmm", "javbus", "javdb", "avbase"]
        return [s for s in order if s in self.enabled_sources]

    def _call_source(self, source: str, number: str) -> Optional[JavMetadata]:
        try:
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
            if source == "fc2":
                return fc2.scrape(self.client, number)
            if source == "theporndb":
                return theporndb.scrape(self.client, number, self.theporndb_api_key)
        except Exception:
            return None
        return None

    def _aggregate(self, number: str, category: str, results: Dict[str, JavMetadata]) -> JavMetadata:
        """Per-field priority aggregation (learned from sqzw-x/amane & MDC-NGi)."""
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

        merged.original_title = pick_first(["r18dev", "dmm", "mgstage", "javbus", "avbase", "fc2", "madou", "javdb"], "original_title") or ""
        merged.title = pick_first(["madou", "javdb", "r18dev", "dmm", "mgstage", "javbus", "avbase", "fc2"], "title") or merged.original_title
        merged.title_zh = pick_first(["madou", "javdb"], "title_zh") or ""
        merged.plot = pick_first(["r18dev", "dmm", "mgstage", "javdb", "javbus", "madou"], "plot") or ""
        if not merged.plot and category in ("censored", "amateur"):
            merged.plot = dmm.fetch_xcity_plot(self.client, number) or dmm.fetch_jav321_plot(self.client, number) or ""
        merged.release_date = pick_first(["r18dev", "dmm", "javdb", "javbus", "mgstage", "fc2", "madou", "avbase"], "release_date") or ""
        merged.year = pick_first(["r18dev", "dmm", "javdb", "javbus", "mgstage", "fc2", "madou", "avbase"], "year") or ""
        merged.runtime = pick_first(["r18dev", "dmm", "javdb", "javbus", "mgstage"], "runtime") or 0
        merged.director = pick_first(["r18dev", "dmm", "javbus", "javdb"], "director") or ""
        merged.studio = pick_first(["madou", "r18dev", "dmm", "mgstage", "javbus", "javdb", "fc2"], "studio") or ""
        merged.maker = pick_first(["madou", "r18dev", "dmm", "mgstage", "javbus", "javdb", "fc2"], "maker") or merged.studio
        merged.label = pick_first(["r18dev", "dmm", "mgstage", "javbus", "javdb"], "label") or ""
        merged.series = pick_first(["r18dev", "dmm", "mgstage", "javbus", "javdb"], "series") or ""
        merged.cover_url = ""
        checked_covers = {}

        def valid_art(url):
            if not url or dmm.placeholder_url(url):
                return False
            if dmm.is_dmm_image(url):
                if url not in checked_covers:
                    checked_covers[url] = not dmm.is_placeholder_image(self.client.get(url))
                return checked_covers[url]
            return True

        # Prefer unwatermarked HD cover sources before the JavDB fallback.
        for s in ["r18dev", "dmm", "mgstage", "javbus", "avbase", "madou", "fc2", "theporndb"]:
            if s in results:
                cu = results[s].cover_url
                if cu and not _is_low_res_thumb(cu) and "jdbstatic.com" not in cu.lower() and "javdb" not in cu.lower() and valid_art(cu):
                    merged.cover_url = cu
                    break
        if not merged.cover_url and category in ("censored", "amateur"):
            merged.cover_url = dmm.probe_dmm_cover(self.client, number) or dmm.search_amazon_jp_cover(self.client, number)
        if not merged.cover_url:
            for s in ["javdb", "r18dev", "dmm", "mgstage", "javbus", "avbase", "madou", "fc2", "theporndb"]:
                if s in results and valid_art(results[s].cover_url):
                    merged.cover_url = results[s].cover_url
                    break

        for s in list(dict.fromkeys(["r18dev", "dmm", "mgstage", "theporndb", *results])):
            if s in results and valid_art(results[s].poster_url):
                merged.poster_url = results[s].poster_url
                break
        merged.source_url = pick_first(merged.sources_used, "source_url") or ""

        # Rating & votes (prefer JavDB)
        if "javdb" in results and results["javdb"].rating > 0:
            merged.rating = results["javdb"].rating
            merged.votes = results["javdb"].votes

        # Use exact/single unambiguous alias matches while preserving primary-source ordering.
        cast = []
        aliases: Dict[str, set[int]] = {}
        for s in ["r18dev", "dmm", "javbus", "mgstage", "avbase", "fc2", "madou", "javdb", "theporndb"]:
            if s not in results:
                continue
            for a in results[s].actors:
                name = a.name.strip()
                if not name:
                    continue
                keys = actor_alias_keys(name)
                matches = {entry for key in keys for entry in aliases.get(key, ())}
                if len(matches) == 1:
                    index = matches.pop()
                    if a.thumb and not cast[index].thumb:
                        cast[index].thumb = a.thumb
                else:
                    index = len(cast)
                    cast.append(ActorInfo(name=name, thumb=a.thumb, role=a.role or "演员"))
                for key in keys:
                    aliases.setdefault(key, set()).add(index)
        for actor in cast:
            gf = self.gfriends.lookup(actor.name)
            if gf:
                actor.thumb = gf
        merged.actors = cast

        # Merge genres deduplicated
        genres: List[str] = []
        for s in ["javdb", "r18dev", "dmm", "javbus", "mgstage", "avbase", "fc2", "madou", "theporndb"]:
            if s not in results:
                continue
            for g in results[s].genres:
                if g and g not in NOISE_GENRES and g not in genres:
                    genres.append(g)
        merged.genres = genres[:20]

        # Sample images
        for s in ["r18dev", "dmm", "mgstage", "javbus", "javdb"]:
            if s in results and results[s].sample_images:
                merged.sample_images = results[s].sample_images
                break

        return merged

    def scrape(self, parsed: ParsedFile, force_refresh: bool = False) -> Optional[JavMetadata]:
        if not force_refresh:
            cached = self.get_cached(parsed.number)
            if cached:
                return cached

        sources = self._route_sources(parsed.category)
        results: Dict[str, JavMetadata] = {}
        for src in sources:
            meta = self._call_source(src, parsed.number)
            if meta:
                results[src] = meta
                has_plot = any(r.plot for r in results.values())
                # If we already have R18.dev + JavDB + plot, we have plenty
                if "r18dev" in results and "javdb" in results and has_plot:
                    break
                # Or if we have 2 rich sources with cover, actors, and plot
                if len(results) >= 2 and any(r.cover_url for r in results.values()) and has_plot:
                    break
        if self.theporndb_api_key:
            supplemental = self._call_source("theporndb", parsed.number)
            if supplemental:
                results["theporndb"] = supplemental

        if not results:
            return None

        aggregated = self._aggregate(parsed.number, parsed.category, results)
        self.save_cache(aggregated)
        return aggregated
