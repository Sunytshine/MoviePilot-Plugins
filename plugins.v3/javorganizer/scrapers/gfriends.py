"""Gfriends actress avatar resolver with 7-day local JSON cache."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, Optional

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
                        if stem not in idx:
                            idx[stem] = url
                        simp = to_simplified(stem)
                        if simp and simp not in simp_idx:
                            simp_idx[simp] = url
        self._index = idx
        self._simp_index = simp_idx
        return idx

    def lookup(self, actor_name: str) -> str:
        if not actor_name:
            return ""
        idx = self._load_index()
        clean = actor_name.strip()
        if clean in idx:
            return idx[clean]
        simp = to_simplified(clean)
        return (self._simp_index or {}).get(simp, "")
