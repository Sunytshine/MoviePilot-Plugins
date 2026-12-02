"""Gfriends actress avatar resolver with 7-day local JSON cache."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

from ..translator import to_simplified
from .base import HttpClient

GFRIENDS_TREE_URL = "https://raw.githubusercontent.com/gfriends/gfriends/master/Filetree.json"
GFRIENDS_CDN = "https://raw.githubusercontent.com/gfriends/gfriends/master/Content"


class GfriendsResolver:
    def __init__(self, cache_dir: Path, client: HttpClient):
        self.cache_file = cache_dir / "gfriends_tree.json"
        self.client = client
        self._index: Optional[Dict[str, str]] = None
        self._simp_index: Optional[Dict[str, str]] = None

    def _load_index(self) -> Dict[str, str]:
        if self._index is not None:
            return self._index
        data = None
        if self.cache_file.exists():
            try:
                age = time.time() - self.cache_file.stat().st_mtime
                if age < 7 * 86400:
                    data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            except Exception:
                data = None
        if data is None:
            data = self.client.get_json(GFRIENDS_TREE_URL)
            if isinstance(data, dict):
                try:
                    self.cache_file.parent.mkdir(parents=True, exist_ok=True)
                    self.cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
        idx: Dict[str, str] = {}
        simp_idx: Dict[str, str] = {}
        content = data.get("Content") if isinstance(data, dict) else None
        if isinstance(content, dict):
            for folder, files in content.items():
                if not isinstance(files, dict):
                    continue
                for fname, rel_url in files.items():
                    stem = Path(fname).stem.strip()
                    if stem:
                        url = f"{GFRIENDS_CDN}/{folder}/{rel_url}"
                        nospace = re.sub(r"\s+", "", stem)
                        for key in (stem, nospace):
                            if key and key not in idx:
                                idx[key] = url
                        simp = to_simplified(stem)
                        simp_nospace = re.sub(r"\s+", "", simp) if simp else ""
                        for key in (simp, simp_nospace):
                            if key and key not in simp_idx:
                                simp_idx[key] = url
        self._index = idx
        self._simp_index = simp_idx
        return idx

    @staticmethod
    def _candidate_names(actor_name: str) -> List[str]:
        clean = re.sub(r"\s+", " ", (actor_name or "")).strip()
        if not clean:
            return []
        raw_parts = [clean]
        base = re.sub(r"[（(].*?[）)]", "", clean).strip()
        if base:
            raw_parts.append(base)
        for grp in re.findall(r"[（(]([^）)]+)[）)]", clean):
            for sub in re.split(r"[,，、/]", grp):
                s = sub.strip()
                if s:
                    raw_parts.append(s)
        cands: List[str] = []
        for p in raw_parts:
            for v in (p, re.sub(r"\s+", "", p), to_simplified(p), re.sub(r"\s+", "", to_simplified(p))):
                if v and v not in cands:
                    cands.append(v)
        return cands

    def lookup(self, actor_name: str) -> str:
        if not actor_name:
            return ""
        idx = self._load_index()
        simp_idx = self._simp_index or {}
        for cand in self._candidate_names(actor_name):
            if cand in idx:
                return idx[cand]
            if cand in simp_idx:
                return simp_idx[cand]
        return ""

