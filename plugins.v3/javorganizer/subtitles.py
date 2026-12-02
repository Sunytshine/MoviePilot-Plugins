"""4-level JAV subtitle acquisition engine (Local Sibling -> Local SubLib -> Thunder -> SubtitleCat)."""
from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

from .models import ParsedFile, SubtitleResult
from .translator import Translator, to_simplified

SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub"}


def _decode_bytes_to_utf8(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5", "shift_jis", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _is_chinese_text(text: str) -> bool:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text[:4000]))
    kana = len(re.findall(r"[\u3040-\u30ff]", text[:4000]))
    return cjk >= 15 and cjk > kana


def compute_xunlei_cid(file_path: Path) -> str:
    """Compute Thunder/Xunlei CID hash for exact video stream matching."""
    try:
        size = file_path.stat().st_size
        if size <= 0:
            return ""
        h = hashlib.sha1()
        with open(file_path, "rb") as f:
            if size < 0xF000:
                h.update(f.read())
            else:
                h.update(f.read(0x5000))
                f.seek(size // 3)
                h.update(f.read(0x5000))
                f.seek(size - 0x5000)
                h.update(f.read(0x5000))
        return h.hexdigest().upper()
    except Exception:
        return ""


class SubtitleFinder:
    def __init__(
        self,
        local_sub_dir: str = "",
        enable_thunder: bool = True,
        enable_subtitlecat: bool = True,
        translate_foreign_sub: bool = False,
        translator: Optional[Translator] = None,
        proxy: Optional[str] = None,
        use_mp_proxy: bool = True,
    ):
        self.local_sub_dir = (local_sub_dir or "").strip()
        self.enable_thunder = enable_thunder
        self.enable_subtitlecat = enable_subtitlecat
        self.translate_foreign_sub = translate_foreign_sub
        self.translator = translator
        self.proxies = self._resolve_proxies(proxy, use_mp_proxy)

    @staticmethod
    def _resolve_proxies(proxy: Optional[str], use_mp_proxy: bool) -> Optional[Dict[str, str]]:
        p = (proxy or "").strip()
        if not p and use_mp_proxy:
            try:
                from app.core.config import settings  # type: ignore

                mp_proxy = getattr(settings, "PROXY_HOST", None) or getattr(settings, "PROXY", None)
                if isinstance(mp_proxy, dict):
                    return mp_proxy
                if isinstance(mp_proxy, str):
                    p = mp_proxy.strip()
            except Exception:
                pass
            if not p:
                p = os.environ.get("https_proxy") or os.environ.get("http_proxy") or ""
        if p:
            if not p.startswith("http"):
                p = f"http://{p}"
            return {"http": p, "https": p}
        return None

    @staticmethod
    def _score_sub_filename(name: str, number: str) -> int:
        low = name.lower()
        score = 0
        if number.lower() in low or number.lower().replace("-", "") in low:
            score += 50
        if any(k in low for k in (".chs", ".zh", "chi", "中字", "简体", "双语")):
            score += 30
        elif any(k in low for k in (".cht", "繁体")):
            score += 20
        if low.endswith(".ass"):
            score += 5
        elif low.endswith(".srt"):
            score += 4
        return score

    def _save_subtitle(self, out_dir: Path, stem: str, text: str, ext: str, lang: str, source: str, translated: bool = False) -> SubtitleResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{stem}.{lang}{ext}"
        out_path.write_text(text, encoding="utf-8")
        return SubtitleResult(
            local_path=str(out_path),
            ext=ext,
            language=lang,
            source=source,
            translated=translated,
        )

    def _from_local_sibling(self, source_video: Path, out_dir: Path, stem: str, number: str) -> Optional[SubtitleResult]:
        if not source_video.parent.exists():
            return None
        candidates: List[Tuple[int, Path]] = []
        for item in source_video.parent.iterdir():
            if item.is_file() and item.suffix.lower() in SUB_EXTS:
                candidates.append((self._score_sub_filename(item.name, number), item))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        best = candidates[0][1]
        text = _decode_bytes_to_utf8(best.read_bytes())
        lang = "chs" if _is_chinese_text(text) else "und"
        return self._save_subtitle(out_dir, stem, text, best.suffix.lower(), lang, "local_sibling")

    def _from_local_library(self, out_dir: Path, stem: str, number: str) -> Optional[SubtitleResult]:
        if not self.local_sub_dir or not os.path.isdir(self.local_sub_dir):
            return None
        num_compact = number.lower().replace("-", "")
        num_lower = number.lower()
        candidates: List[Tuple[int, Path]] = []
        for root, _, files in os.walk(self.local_sub_dir):
            for fn in files:
                ext = Path(fn).suffix.lower()
                if ext not in SUB_EXTS:
                    continue
                low = fn.lower()
                if num_lower in low or num_compact in low:
                    p = Path(root) / fn
                    candidates.append((self._score_sub_filename(fn, number), p))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        best = candidates[0][1]
        text = _decode_bytes_to_utf8(best.read_bytes())
        lang = "chs" if _is_chinese_text(text) else "und"
        return self._save_subtitle(out_dir, stem, text, best.suffix.lower(), lang, "local_library")

    def _from_thunder(self, source_video: Optional[Path], out_dir: Path, stem: str, number: str) -> Optional[SubtitleResult]:
        if not self.enable_thunder:
            return None
        queries: List[str] = []
        if source_video and source_video.exists() and source_video.is_file():
            cid = compute_xunlei_cid(source_video)
            if cid:
                queries.append(f"https://api-shoulei-ssl.xunlei.com/oracle/subtitle?cid={cid}")
        queries.append(f"https://api-shoulei-ssl.xunlei.com/oracle/subtitle?name={urllib.parse.quote(number)}")

        for qurl in queries:
            try:
                r = requests.get(qurl, proxies=self.proxies, timeout=12)
                if r.status_code != 200:
                    continue
                data = r.json()
                items = data.get("data") if isinstance(data, dict) else None
                if not isinstance(items, list) or not items:
                    continue
                # Prefer Chinese language items with highest vote/score
                def rank(it: dict) -> tuple:
                    langs = " ".join(it.get("languages") or []).lower()
                    sname = (it.get("name") or "").lower()
                    is_zh = int(any(k in langs or k in sname for k in ("zh", "cn", "chs", "cht", "中")))
                    return (is_zh, int(it.get("duration") or 0) > 0, float(it.get("score") or 0))

                items_sorted = sorted([x for x in items if isinstance(x, dict) and x.get("url")], key=rank, reverse=True)
                for it in items_sorted[:3]:
                    surl = it["url"]
                    sr = requests.get(surl, proxies=self.proxies, timeout=15)
                    if sr.status_code != 200 or len(sr.content) < 200:
                        continue
                    text = _decode_bytes_to_utf8(sr.content)
                    if "-->" not in text and "[Script Info]" not in text:
                        continue
                    ext = "." + (it.get("ext") or "srt").lower().lstrip(".")
                    if ext not in SUB_EXTS:
                        ext = ".ass" if "[Script Info]" in text else ".srt"
                    is_zh = _is_chinese_text(text)
                    if is_zh:
                        return self._save_subtitle(out_dir, stem, to_simplified(text), ext, "chs", "thunder")
                    if self.translate_foreign_sub and self.translator and ext == ".srt":
                        zh_text = self.translator.translate_srt_blocks(text)
                        return self._save_subtitle(out_dir, stem, zh_text, ".srt", "chs", "thunder_translated", translated=True)
            except Exception:
                continue
        return None

    def _from_subtitlecat(self, out_dir: Path, stem: str, number: str) -> Optional[SubtitleResult]:
        if not self.enable_subtitlecat:
            return None
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        search_url = f"https://www.subtitlecat.com/index.php?search={urllib.parse.quote(number)}"
        try:
            r = requests.get(search_url, headers=headers, proxies=self.proxies, timeout=15)
            if r.status_code != 200:
                return None
            soup = BeautifulSoup(r.text, "lxml")
            detail_href = ""
            for a in soup.select("table.sub-table tbody tr td a"):
                txt = a.get_text(" ", strip=True).upper()
                if number.upper() in txt or number.upper().replace("-", "") in txt:
                    detail_href = a.get("href") or ""
                    break
            if not detail_href:
                return None
            detail_url = urllib.parse.urljoin("https://www.subtitlecat.com/", detail_href)
            dr = requests.get(detail_url, headers=headers, proxies=self.proxies, timeout=15)
            if dr.status_code != 200:
                return None
            dsoup = BeautifulSoup(dr.text, "lxml")
            zh_link = ""
            fallback_link = ""
            for a in dsoup.select("a.green-link[href*='.srt'], a[href*='/subs/']"):
                href = a.get("href") or ""
                if not href.endswith(".srt"):
                    continue
                low = href.lower()
                if "-zh-cn." in low or "-zh." in low:
                    zh_link = href
                    break
                if "-zh-tw." in low and not zh_link:
                    zh_link = href
                if not fallback_link:
                    fallback_link = href

            target_href = zh_link or (fallback_link if self.translate_foreign_sub else "")
            if not target_href:
                return None
            sub_url = urllib.parse.urljoin("https://www.subtitlecat.com/", target_href)
            sr = requests.get(sub_url, headers=headers, proxies=self.proxies, timeout=15)
            if sr.status_code != 200 or len(sr.content) < 200:
                return None
            text = _decode_bytes_to_utf8(sr.content)
            if zh_link or _is_chinese_text(text):
                return self._save_subtitle(out_dir, stem, to_simplified(text), ".srt", "chs", "subtitlecat")
            if self.translate_foreign_sub and self.translator:
                zh_text = self.translator.translate_srt_blocks(text)
                return self._save_subtitle(out_dir, stem, zh_text, ".srt", "chs", "subtitlecat_translated", translated=True)
        except Exception:
            return None
        return None

    def find_and_prepare(
        self,
        parsed: ParsedFile,
        out_dir: Path,
        stem: str,
        source_video: Optional[Path] = None,
    ) -> Optional[SubtitleResult]:
        if source_video:
            res = self._from_local_sibling(source_video, out_dir, stem, parsed.number)
            if res:
                return res
        res = self._from_local_library(out_dir, stem, parsed.number)
        if res:
            return res
        res = self._from_thunder(source_video, out_dir, stem, parsed.number)
        if res:
            return res
        return self._from_subtitlecat(out_dir, stem, parsed.number)

