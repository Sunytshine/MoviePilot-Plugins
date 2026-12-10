"""115 Cloud transfer monitor (115 Life Events + MP u115 OpenAPI incremental snapshot) & cloud organizer."""
from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from .file_filter import FileFilter
from .parser import extract_number, is_video_file, parse_file
from .subtitles import SUB_EXTS

LIFE_HISTORY_URL = "https://life.115.com/api/1.0/web/1.0/life/life_list"
MIN_VIDEO_SIZE_BYTES = 50 * 1024 * 1024

SYSTEM_JUNK_DIRS = {"@eadir", ".@__thumb", "#recycle", "__macosx"}
SYSTEM_JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}
PROTECTED_WATCH_DIRS = {"115bot", "download", "downloads", "temp", "tmp"}

JUNK_EXTS = {
    ".mht", ".mhtml", ".chm", ".apk", ".url", ".lnk", ".html", ".htm",
    ".torrent", ".exe", ".bat", ".cmd", ".scr", ".vbs", ".rtf", ".doc", ".docx",
}
JUNK_TEXT_EXTS = {".txt", ".nfo", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}
_ARTWORK_PROTECTED_NAMES = {
    "poster.jpg", "fanart.jpg", "thumb.jpg", "folder.jpg",
    "banner.jpg", "landscape.jpg", "clearart.png", "disc.png",
}
_ARTWORK_PROTECTED_SUFFIXES = (
    "-poster.jpg", "-fanart.jpg", "-thumb.jpg", "-landscape.jpg", "-clearart.png", "-disc.png",
)
_MANUAL_CLEANABLE_META_EXTS = {".nfo", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".strm"}
JUNK_NAME_RE = re.compile(
    r"(?:1024|社区|最新地址|免翻墙|发布器|bt合集|合集发布|98t|98堂|草榴|核基地|2048|"
    r"宣传|推广|扫码|网址|地址发布|回家|防走失|av解说|美女荷官|澳门|葡京|威尼斯|"
    r"彩票|棋牌|直播app|下载app|www\.[a-z0-9-]+\.[a-z]{2,})",
    re.IGNORECASE,
)


def is_junk_ad_file(name: str, size: Optional[int] = None) -> bool:
    """Return True if filename/size looks like a bundled forum ad or tiny promo clip."""
    raw = str(name or "").strip()
    if not raw:
        return False
    low = PurePosixPath(raw).name.lower()
    ext = Path(low).suffix
    if ext in SUB_EXTS:
        return False
    if low in _ARTWORK_PROTECTED_NAMES or low.endswith(_ARTWORK_PROTECTED_SUFFIXES):
        return False
    if ext in JUNK_EXTS:
        return True
    if ext in JUNK_TEXT_EXTS and JUNK_NAME_RE.search(low):
        return True
    if is_video_file(low):
        if size is not None and 0 < int(size) < MIN_VIDEO_SIZE_BYTES and JUNK_NAME_RE.search(low):
            return True
        return False
    return False


def is_disposable_cloud_entry(item: Any, allow_subtitles: bool = False) -> bool:
    """Return True if a 115 directory entry is system/ad junk (and optionally a leftover subtitle)."""
    itype = str(getattr(item, "type", "") or "").lower()
    name = str(getattr(item, "name", "") or "").strip()
    low = PurePosixPath(name).name.lower() if name else ""
    if not low:
        return False
    if itype == "dir":
        return low in SYSTEM_JUNK_DIRS
    if itype == "file":
        if low in SYSTEM_JUNK_FILES or is_junk_ad_file(name, getattr(item, "size", None)):
            return True
        if allow_subtitles and Path(low).suffix in SUB_EXTS:
            return True
    return False


def is_cleanable_watch_subfolder(dir_name: str, sub_entries: List[Any], clean_junk: bool = True) -> bool:
    """
    Return True when a 115 watch subfolder should be auto-removed:
    - completely empty, OR only Synology/macOS/Windows metadata (@eaDir/.DS_Store),
    - OR (when clean_junk=True) only ad junk and/or leftover subtitles of a JAV release.
    """
    dname = str(dir_name or "").strip()
    if not dname or dname.startswith(".") or dname.lower() in PROTECTED_WATCH_DIRS:
        return False

    for entry in sub_entries:
        etype = str(getattr(entry, "type", "") or "").lower()
        ename = str(getattr(entry, "name", "") or "").strip()
        elow = PurePosixPath(ename).name.lower() if ename else ""
        if etype == "dir":
            if elow not in SYSTEM_JUNK_DIRS:
                return False
        elif etype == "file":
            if is_video_file(ename) and not is_junk_ad_file(ename, getattr(entry, "size", None)):
                return False

    if not sub_entries:
        return True

    if all(
        (str(getattr(x, "type", "") or "").lower() == "dir" and str(getattr(x, "name", "") or "").strip().lower() in SYSTEM_JUNK_DIRS)
        or (str(getattr(x, "type", "") or "").lower() == "file" and str(getattr(x, "name", "") or "").strip().lower() in SYSTEM_JUNK_FILES)
        for x in sub_entries
    ):
        return True

    if not clean_junk:
        return False

    if not all(is_disposable_cloud_entry(x, allow_subtitles=True) for x in sub_entries):
        return False

    file_entries = [x for x in sub_entries if str(getattr(x, "type", "") or "").lower() == "file"]
    if not file_entries:
        return True
    if extract_number(dname) is not None:
        return True
    if any(extract_number(str(getattr(f, "name", "") or "")) is not None for f in file_entries):
        return True
    return all(
        str(getattr(f, "name", "") or "").strip().lower() in SYSTEM_JUNK_FILES
        or is_junk_ad_file(str(getattr(f, "name", "") or ""), getattr(f, "size", None))
        for f in file_entries
    )


def is_cleanable_manual_source_dir(dir_name: str, sub_entries: List[Any]) -> bool:
    """
    Return True when a source folder after manual organization can be safely deleted:
    - no real subdirs (only optional system dirs like @eaDir)
    - no remaining real video files (ad promo clips <50MB ignored)
    - only disposable system/ad/subtitle files or old artwork/NFO/STRM metadata remain.
    """
    dname = str(dir_name or "").strip()
    if not dname or dname.startswith(".") or dname.lower() in PROTECTED_WATCH_DIRS:
        return False

    for entry in sub_entries:
        etype = str(getattr(entry, "type", "") or "").lower()
        ename = str(getattr(entry, "name", "") or "").strip()
        elow = PurePosixPath(ename).name.lower() if ename else ""
        if etype == "dir":
            if elow not in SYSTEM_JUNK_DIRS:
                return False
        elif etype == "file":
            if is_video_file(ename) and not is_junk_ad_file(ename, getattr(entry, "size", None)):
                return False
            ext = Path(elow).suffix
            if not is_disposable_cloud_entry(entry, allow_subtitles=True) and ext not in _MANUAL_CLEANABLE_META_EXTS:
                return False
    return True


class Cloud115Watcher:
    """Monitors custom 115 directories for newly saved/transferred JAV files."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.last_cleanable_dirs: List[Tuple[Any, List[Any]]] = []
        self.last_cookie_error: str = ""
        self._init_db()

    def _init_db(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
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
            conn.commit()

    def is_processed(self, file_key: str) -> bool:
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT 1 FROM cloud115_processed WHERE file_key = ?", (file_key,)
            ).fetchone()
        return row is not None

    def mark_processed(self, file_key: str, src_path: str, dest_path: str, status: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cloud115_processed (file_key, src_path, dest_path, status, created_at) VALUES (?, ?, ?, ?, ?)",
                (file_key, src_path, dest_path, status, int(time.time())),
            )
            conn.commit()

    def _get_state(self, key: str, default: str = "") -> str:
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute("SELECT value FROM cloud115_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def _set_state(self, key: str, value: str) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("INSERT OR REPLACE INTO cloud115_state (key, value) VALUES (?, ?)", (key, value))
            conn.commit()

    def has_life_baseline(self) -> bool:
        return bool(self._get_state("last_life_ts", ""))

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
        self.last_cookie_error = ""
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
            if r.status_code in (401, 403):
                self.last_cookie_error = f"115 生活事件接口返回 HTTP {r.status_code}"
                return []
            if r.status_code != 200:
                return []
            data = r.json()
            if not isinstance(data, dict) or not data.get("state"):
                ec = data.get("errno") or data.get("errNo") or data.get("errcode") if isinstance(data, dict) else None
                emsg = str((data.get("error") or data.get("error_msg") or "") if isinstance(data, dict) else "")
                if ec in (99, 990001) or "登录" in emsg:
                    self.last_cookie_error = f"115 Cookie 已失效或登录超时 (err={ec} {emsg})".strip()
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
        """Recursively resolve or create a directory on u115 via StorageChain."""
        from app.schemas import FileItem  # type: ignore

        clean = "/" + folder_path.strip().strip("/")
        existing = storagechain.get_item(FileItem(storage="u115", path=clean + "/"))
        if existing:
            return existing
        existing = storagechain.get_item(FileItem(storage="u115", path=clean))
        if existing:
            return existing

        parts = [p for p in clean.split("/") if p]
        cur_path = "/"
        cur_item = FileItem(storage="u115", path="/", fileid="0", type="dir")
        for part in parts:
            next_path = f"{cur_path.rstrip('/')}/{part}"
            found = storagechain.get_item(FileItem(storage="u115", path=next_path + "/")) or storagechain.get_item(
                FileItem(storage="u115", path=next_path)
            )
            if found:
                cur_item = found
                cur_path = next_path
            else:
                if not cur_item:
                    return None
                created = storagechain.create_folder(cur_item, part)
                if not created:
                    return None
                cur_item = created
                cur_path = next_path
        return cur_item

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
        file_filter: Optional[FileFilter] = None,
    ) -> List[Tuple[Any, List[Any], Optional[Any]]]:
        """
        Scan custom 115 watch directories (top-level + 1 sub-level) for unprocessed JAV videos.
        Returns list of (video_fileitem, sibling_sub_items, parent_dir_item_if_sub).
        """
        from app.schemas import FileItem  # type: ignore

        rules = file_filter or FileFilter()
        exclude_set = {e.strip().lower() for e in exclude_dirs if e.strip()}
        candidates: List[Tuple[Any, List[Any], Optional[Any]]] = []
        self.last_cleanable_dirs = []

        def _should_skip_video(item: Any) -> bool:
            sz = getattr(item, "size", None)
            sz_int = int(sz) if isinstance(sz, (int, float)) and sz is not None else None
            if is_junk_ad_file(getattr(item, "name", ""), sz_int):
                return True
            if not rules.accepts(getattr(item, "name", ""), sz_int):
                return True
            return False

        for raw_dir in watch_dirs:
            wdir = "/" + raw_dir.strip().strip("/")
            if wdir == "/":
                continue
            root_item = storagechain.get_item(FileItem(storage="u115", path=wdir + "/")) or storagechain.get_item(
                FileItem(storage="u115", path=wdir)
            )
            if not root_item:
                continue
            entries = storagechain.list_files(root_item, recursion=False) or []

            top_subs = [e for e in entries if e.type == "file" and Path(e.name).suffix.lower() in SUB_EXTS]

            for entry in entries:
                if entry.type == "file":
                    if not is_video_file(entry.name) or _should_skip_video(entry):
                        continue
                    fkey = f"u115:{entry.fileid or entry.path}"
                    if self.is_processed(fkey):
                        continue
                    if parse_file(entry.path, file_filter=rules):
                        candidates.append((entry, top_subs, None))
                elif entry.type == "dir":
                    dname = (entry.name or "").strip().lower()
                    if dname in exclude_set or dname.startswith("."):
                        continue
                    # Only inspect subfolder if folder name looks like a JAV ID or has no obvious non-AV marker
                    time.sleep(0.5)
                    sub_entries = storagechain.list_files(entry, recursion=False) or []
                    sub_subs = [s for s in sub_entries if s.type == "file" and Path(s.name).suffix.lower() in SUB_EXTS]
                    found_in_sub = False
                    for sf in sub_entries:
                        if sf.type != "file" or not is_video_file(sf.name) or _should_skip_video(sf):
                            continue
                        fkey = f"u115:{sf.fileid or sf.path}"
                        if self.is_processed(fkey):
                            continue
                        if parse_file(sf.path, extra_context=entry.name, file_filter=rules):
                            candidates.append((sf, sub_subs, entry))
                            found_in_sub = True
                    if not found_in_sub and is_cleanable_watch_subfolder(entry.name, sub_entries, clean_junk=True):
                        self.last_cleanable_dirs.append((entry, sub_entries))
        return candidates
