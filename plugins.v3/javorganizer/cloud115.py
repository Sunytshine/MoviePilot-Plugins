"""115 Cloud transfer monitor (115 Life Events + MP u115 OpenAPI incremental snapshot) & cloud organizer."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .parser import is_video_file, parse_file
from .subtitles import SUB_EXTS
from .verified_transfer import Cloud115Unavailable, match_subtitle, safe_cloud_path

LIFE_HISTORY_URL = "https://life.115.com/api/1.0/web/1.0/life/life_list"


class Cloud115Watcher:
    """Monitors custom 115 directories for newly saved/transferred JAV files."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cloud115_processed (
                    file_key TEXT PRIMARY KEY,
                    src_path TEXT NOT NULL,
                    dest_path TEXT,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cloud115_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS cloud115_plans (
                    file_key TEXT PRIMARY KEY,
                    plan TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )"""
            )
            conn.commit()

    def is_processed(self, file_key: str) -> bool:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            row = conn.execute(
                "SELECT 1 FROM cloud115_processed WHERE file_key = ?", (file_key,)
            ).fetchone()
        return row is not None

    def mark_processed(self, file_key: str, src_path: str, dest_path: str, status: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO cloud115_processed (file_key, src_path, dest_path, status, created_at) VALUES (?, ?, ?, ?, ?)",
                (file_key, src_path, dest_path, status, int(time.time())),
            )
            conn.commit()

    def save_plan(self, plan: Dict[str, Any]) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO cloud115_plans (file_key, plan, updated_at) VALUES (?, ?, ?)",
                (plan["key"], json.dumps(plan, ensure_ascii=False), int(time.time())),
            )

    def pending_plans(self) -> List[Dict[str, Any]]:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            rows = conn.execute("SELECT plan FROM cloud115_plans ORDER BY updated_at, file_key").fetchall()
        return [json.loads(row[0]) for row in rows]

    def finish_plan(self, plan: Dict[str, Any]) -> None:
        video = plan["steps"][0]
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO cloud115_processed VALUES (?, ?, ?, 'done', ?)",
                (plan["key"], video["source"]["path"], video["target"], int(time.time())),
            )
            conn.execute("DELETE FROM cloud115_plans WHERE file_key = ?", (plan["key"],))

    def _get_state(self, key: str, default: str = "") -> str:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            row = conn.execute("SELECT value FROM cloud115_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def _set_state(self, key: str, value: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO cloud115_state (key, value) VALUES (?, ?)", (key, value))
            conn.commit()

    def has_life_baseline(self) -> bool:
        return bool(self._get_state("last_life_ts", ""))

    def query_retry_remaining(self) -> int:
        try:
            return max(0, int(float(self._get_state("query_retry_after", "0")) - time.time() + 1))
        except ValueError:
            return 0

    @staticmethod
    def mp_cooldown_remaining(operator: Any) -> int:
        # Best-effort read of the shared MP backend's deadline, never writes or resets it.
        deadline = getattr(operator, "_limit_until", None)
        if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
            return 0
        return max(0, math.ceil(deadline - time.time()))

    def defer_queries(self, operator: Any = None) -> None:
        seconds = max(600, self.query_retry_remaining(), self.mp_cooldown_remaining(operator))
        self._set_state("query_retry_after", str(time.time() + seconds))

    @staticmethod
    def list_directory(storagechain: Any, item: Any) -> List[Any]:
        children = storagechain.list_files(item, recursion=False)
        if children is None:
            raise Cloud115Unavailable("115 未返回目录列表")
        return children

    @staticmethod
    def _parse_cookie(cookie_str: str) -> Dict[str, str]:
        cookies: Dict[str, str] = {}
        for part in (cookie_str or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip():
                    cookies[k.strip()] = v.strip()
        return cookies

    def poll_life_events(self, cookie_str: str) -> List[Dict[str, Any]]:
        """Poll 115 Life Events API when cookie is configured. Returns raw event items."""
        if not cookie_str or not cookie_str.strip():
            return []
        cookies = self._parse_cookie(cookie_str)
        if not cookies:
            return []
        last_ts = int(self._get_state("last_life_ts", "0") or "0")
        if last_ts == 0:
            # First run: set baseline to 10 minutes ago to avoid scanning ancient history
            last_ts = int(time.time()) - 600
        try:
            r = requests.get(
                LIFE_HISTORY_URL,
                params={"limit": 50},
                cookies=cookies,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://115.com/"},
                timeout=12,
            )
            if r.status_code != 200:
                return []
            data = r.json()
            if not isinstance(data, dict) or not data.get("state"):
                return []
            items = (data.get("data") or {}).get("list") or []
            new_events: List[Dict[str, Any]] = []
            max_ts = last_ts
            for it in items:
                if not isinstance(it, dict):
                    continue
                ev_time = int(it.get("update_time") or it.get("create_time") or 0)
                if ev_time <= last_ts:
                    continue
                max_ts = max(max_ts, ev_time)
                new_events.append(it)
            if max_ts > last_ts:
                self._set_state("last_life_ts", str(max_ts))
            return new_events
        except Exception:
            return []

    @staticmethod
    def ensure_u115_folder(storagechain: Any, folder_path: str) -> Optional[Any]:
        """Use MoviePilot's directory provider; do not turn query errors into mkdir."""
        clean = str(safe_cloud_path("/" + folder_path.strip().strip("/")))
        found = storagechain.get_folder("u115", Path(clean))
        return found if found and found.type == "dir" else None

    @staticmethod
    def get_u115_oper(storagechain: Any) -> Optional[Any]:
        """Get underlying U115Pan storage instance from StorageChain."""
        try:
            oper = storagechain.run_module("storage_oper", storage="u115")
            if oper:
                return oper
        except Exception:
            pass
        try:
            from app.modules.filemanager.storages.u115 import U115Pan  # type: ignore
            from app.helper.storage import StorageHelper  # type: ignore

            conf = StorageHelper().get_storage("u115")
            if conf:
                pan = U115Pan()
                pan.init_storage()
                return pan
        except Exception:
            pass
        return None

    def scan_watch_dirs(
        self,
        storagechain: Any,
        watch_dirs: List[str],
        exclude_dirs: List[str],
    ) -> List[Tuple[Any, List[Any], Optional[Any]]]:
        """
        Scan custom 115 watch directories (top-level + 1 sub-level) for unprocessed JAV videos.
        Returns list of (video_fileitem, sibling_sub_items, parent_dir_item_if_sub).
        """
        from app.schemas import FileItem  # type: ignore

        exclude_set = {e.strip().lower() for e in exclude_dirs if e.strip()}
        candidates: List[Tuple[Any, List[Any], Optional[Any]]] = []
        current_plans = {plan["key"] for plan in self.pending_plans()}
        seen = set(current_plans)

        def add_video(video, subs, parent):
            fkey = f"u115:{video.fileid or video.path}"
            if fkey in seen or self.is_processed(fkey):
                return
            if not parse_file(video.path, extra_context=parent.name if parent else ""):
                return
            seen.add(fkey)
            matches = []
            for sub in subs:
                try:
                    if match_subtitle(video.path, sub.path) is not None:
                        matches.append(sub)
                except ValueError:
                    continue
            candidates.append((video, matches, parent))

        for raw_dir in watch_dirs:
            wdir = "/" + raw_dir.strip().strip("/")
            if wdir == "/":
                continue
            strict = getattr(storagechain, "get_file_item_strict", None)
            root_item = strict("u115", Path(wdir)) if callable(strict) else storagechain.get_item(
                FileItem(storage="u115", path=wdir)
            )
            if not root_item:
                continue
            if root_item.type != "dir" or not root_item.fileid:
                raise Cloud115Unavailable("115 监控目录未返回有效目录标识")
            entries = self.list_directory(storagechain, root_item)

            top_subs = [e for e in entries if e.type == "file" and Path(e.name).suffix.lower() in SUB_EXTS]

            for entry in entries:
                if entry.type == "file":
                    if not is_video_file(entry.name):
                        continue
                    add_video(entry, top_subs, None)
                elif entry.type == "dir":
                    dname = (entry.name or "").strip().lower()
                    if dname in exclude_set or dname.startswith("."):
                        continue
                    # Only inspect subfolder if folder name looks like a JAV ID or has no obvious non-AV marker
                    time.sleep(0.5)
                    sub_entries = self.list_directory(storagechain, entry)
                    sub_subs = [s for s in sub_entries if s.type == "file" and Path(s.name).suffix.lower() in SUB_EXTS]
                    for sf in sub_entries:
                        if sf.type != "file" or not is_video_file(sf.name):
                            continue
                        add_video(sf, sub_subs, entry)
        return candidates
