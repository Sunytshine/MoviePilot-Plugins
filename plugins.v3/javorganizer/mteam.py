"""M-Team adult LTX batch searcher, SQLite push/feature store, and qB cleanup queue."""
from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .parser import detect_crack_model

_LTX_TOKEN_RE = re.compile(r"(?:^|[-_.\s\[\(【])LTX(?:[-_.\s\]\)】]|模型|破解|$)", re.IGNORECASE)


class MTeamRateLimitError(RuntimeError):
    """Raised when M-Team API rejects requests due to frequency/rate limits."""


def is_torrent_free(item: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Return True if torrent is FREE/_2X_FREE either directly or via active site-wide promotionRule."""
    status = item.get("status") or {}
    discount = str(status.get("discount") or "").upper()
    if discount in ("FREE", "_2X_FREE"):
        return True

    promo = status.get("promotionRule") or {}
    if isinstance(promo, dict):
        p_disc = str(promo.get("discount") or "").upper()
        if p_disc in ("FREE", "_2X_FREE"):
            cur = now or datetime.now()
            start_s = promo.get("startTime")
            end_s = promo.get("endTime")
            try:
                if start_s and cur < datetime.strptime(str(start_s), "%Y-%m-%d %H:%M:%S"):
                    return False
                if end_s and cur > datetime.strptime(str(end_s), "%Y-%m-%d %H:%M:%S"):
                    return False
            except ValueError:
                pass
            return True

    return False


def detect_mteam_features(item: Dict[str, Any]) -> Dict[str, bool]:
    """Extract LTX / cracked / Chinese subtitle flags from M-Team torrent metadata."""
    name = str(item.get("name") or "")
    descr = str(item.get("smallDescr") or "")
    labels = [str(x) for x in (item.get("labelsNew") or []) if x]
    combined = f"{name} {descr} {' '.join(labels)}"
    upper = combined.upper()

    crack_model = detect_crack_model(combined)
    is_ltx = crack_model == "LTX" or bool(_LTX_TOKEN_RE.search(upper)) or any("LTX" in lb.upper() for lb in labels)
    if is_ltx and not crack_model:
        crack_model = "LTX"
    is_cracked = (
        bool(crack_model)
        or is_ltx
        or any("破解" in lb for lb in labels)
        or any(k in upper for k in ("破解", "CRACKED", "-UC", "-U"))
    )
    has_chinese_sub = (
        any("中字" in lb or "中文" in lb for lb in labels)
        or bool(re.search(r"[-_.\s\[]U?C(?:[-_.\s\]]|$)", upper))
        or any(k in upper for k in ("中字", "中文", "CHINESE", "CHS", "CHT"))
    )
    return {
        "is_ltx": is_ltx,
        "crack_model": crack_model,
        "is_cracked": is_cracked,
        "has_chinese_sub": has_chinese_sub,
    }


class MTeamStore:
    """Persistent SQLite store for pushed M-Team torrents and delayed qB cleanup queue."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mteam_pushed (
                    torrent_id TEXT PRIMARY KEY,
                    number TEXT NOT NULL,
                    name TEXT,
                    small_descr TEXT,
                    labels TEXT,
                    size_bytes INTEGER DEFAULT 0,
                    is_ltx INTEGER DEFAULT 0,
                    crack_model TEXT DEFAULT '',
                    is_cracked INTEGER DEFAULT 0,
                    has_chinese_sub INTEGER DEFAULT 0,
                    status TEXT NOT NULL,
                    pushed_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mteam_number ON mteam_pushed(number)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS qb_cleanup_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    number TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    torrent_hash TEXT,
                    delete_after REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    deleted_at TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_qb_cleanup_status ON qb_cleanup_queue(status, delete_after)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mteam_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            try:
                conn.execute("ALTER TABLE mteam_pushed ADD COLUMN crack_model TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            conn.commit()

    def record_pushed(
        self,
        torrent_id: str,
        number: str,
        name: str = "",
        small_descr: str = "",
        labels: Optional[List[str]] = None,
        size_bytes: int = 0,
        is_ltx: bool = False,
        crack_model: str = "",
        is_cracked: bool = False,
        has_chinese_sub: bool = False,
        status: str = "pushed",
    ) -> None:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO mteam_pushed
                (torrent_id, number, name, small_descr, labels, size_bytes, is_ltx, crack_model, is_cracked, has_chinese_sub, status, pushed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(torrent_id),
                    number.upper(),
                    name,
                    small_descr,
                    ",".join(labels or []),
                    int(size_bytes or 0),
                    int(bool(is_ltx)),
                    str(crack_model or ""),
                    int(bool(is_cracked)),
                    int(bool(has_chinese_sub)),
                    status,
                    now_str,
                ),
            )
            conn.commit()

    def is_already_pushed(self, torrent_id: str, number: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM mteam_pushed
                WHERE (torrent_id = ? OR number = ?) AND status IN ('pushed', 'done')
                LIMIT 1
                """,
                (str(torrent_id), number.upper()),
            ).fetchone()
            return row is not None

    def get_feature_hint_by_number(self, number: str) -> Optional[Dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT torrent_id, number, is_ltx, crack_model, is_cracked, has_chinese_sub, labels
                FROM mteam_pushed
                WHERE number = ?
                ORDER BY pushed_at DESC
                LIMIT 1
                """,
                (number.upper(),),
            ).fetchone()
            return dict(row) if row else None

    def mark_number_done(self, number: str) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE mteam_pushed SET status = 'done' WHERE number = ? AND status = 'pushed'",
                (number.upper(),),
            )
            conn.commit()

    def enqueue_cleanup(
        self,
        number: str,
        source_path: str,
        delay_minutes: float = 5.0,
        torrent_hash: str = "",
    ) -> None:
        now_ts = time.time()
        delete_after = now_ts + max(0.5, float(delay_minutes)) * 60.0
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with sqlite3.connect(self.db_path) as conn:
            existing = conn.execute(
                "SELECT id FROM qb_cleanup_queue WHERE source_path = ? AND status = 'pending' LIMIT 1",
                (source_path,),
            ).fetchone()
            if existing:
                return
            conn.execute(
                """
                INSERT INTO qb_cleanup_queue (number, source_path, torrent_hash, delete_after, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (number.upper(), source_path, torrent_hash, delete_after, now_str),
            )
            conn.commit()

    def list_due_cleanups(self, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
        cutoff = time.time() if now_ts is None else now_ts
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM qb_cleanup_queue WHERE status = 'pending' AND delete_after <= ? ORDER BY id ASC",
                (cutoff,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_pending_cleanups(self) -> List[Dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM qb_cleanup_queue WHERE status = 'pending' ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_cleanup(self, row_id: int, status: str) -> None:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE qb_cleanup_queue SET status = ?, deleted_at = ? WHERE id = ?",
                (status, now_str, int(row_id)),
            )
            conn.commit()

    def stats(self) -> Dict[str, int]:
        with sqlite3.connect(self.db_path) as conn:
            pushed = conn.execute("SELECT COUNT(*) FROM mteam_pushed WHERE status = 'pushed'").fetchone()[0]
            done = conn.execute("SELECT COUNT(*) FROM mteam_pushed WHERE status = 'done'").fetchone()[0]
            pending_del = conn.execute("SELECT COUNT(*) FROM qb_cleanup_queue WHERE status = 'pending'").fetchone()[0]
            deleted = conn.execute("SELECT COUNT(*) FROM qb_cleanup_queue WHERE status = 'deleted'").fetchone()[0]
        return {
            "pushed": pushed,
            "done": done,
            "pending_cleanup": pending_del,
            "deleted": deleted,
        }

    def get_state(self, key: str, default: str = "") -> str:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT value FROM mteam_state WHERE key = ?", (str(key),)).fetchone()
        return str(row[0]) if row and row[0] is not None else default

    def set_state(self, key: str, value: str) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO mteam_state (key, value, updated_at) VALUES (?, ?, ?)",
                (str(key), str(value), time.time()),
            )
            conn.commit()


class MTeamClient:
    """Lightweight M-Team REST API client for adult torrent search and .torrent download."""

    @staticmethod
    def _api_hosts(domain: str) -> List[str]:
        clean = (domain or "m-team.cc").strip().lower().replace("https://", "").replace("http://", "").strip("/")
        if clean.startswith("api."):
            hosts = [f"https://{clean}"]
        else:
            hosts = [f"https://api.{clean}"]
        if "https://api.m-team.cc" not in hosts:
            hosts.append("https://api.m-team.cc")
        return hosts

    @classmethod
    def search_adult(
        cls,
        apikey: str,
        domain: str = "m-team.cc",
        keyword: str = "LTX",
        page_number: int = 1,
        page_size: int = 100,
        proxies: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        headers = {
            "x-api-key": apikey,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        payload: Dict[str, Any] = {
            "pageNumber": int(page_number),
            "pageSize": int(page_size),
            "mode": "adult",
        }
        if keyword:
            payload["keyword"] = keyword

        last_err: Optional[Exception] = None
        for host in cls._api_hosts(domain):
            try:
                r = requests.post(
                    f"{host}/api/torrent/search",
                    json=payload,
                    headers=headers,
                    proxies=proxies,
                    timeout=20,
                )
                if r.status_code == 429:
                    raise MTeamRateLimitError("HTTP 429 Too Many Requests")
                if r.status_code != 200:
                    continue
                body = r.json()
                code_str = str(body.get("code"))
                if code_str != "0":
                    msg = str(body.get("message") or "")
                    low_msg = msg.lower()
                    if code_str == "4" or any(k in low_msg for k in ("頻繁", "频繁", "too many", "rate", "limit")):
                        raise MTeamRateLimitError(f"code={code_str} {msg}".strip())
                    continue
                data = body.get("data") or {}
                return list(data.get("data") or []), int(data.get("totalPages") or 1)
            except MTeamRateLimitError:
                raise
            except Exception as e:
                last_err = e
                continue
        if last_err:
            raise last_err
        return [], 0

    @classmethod
    def fetch_torrent_bytes(
        cls,
        apikey: str,
        domain: str,
        torrent_id: str,
        proxies: Optional[Dict[str, str]] = None,
    ) -> Optional[bytes]:
        headers = {
            "x-api-key": apikey,
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        for host in cls._api_hosts(domain):
            try:
                r = requests.post(
                    f"{host}/api/torrent/genDlToken",
                    params={"id": str(torrent_id)},
                    headers=headers,
                    proxies=proxies,
                    timeout=20,
                )
                if r.status_code != 200:
                    continue
                dl_url = (r.json() or {}).get("data")
                if not dl_url or not isinstance(dl_url, str):
                    continue
                tr = requests.get(
                    dl_url,
                    headers={"User-Agent": headers["User-Agent"]},
                    proxies=proxies,
                    timeout=30,
                )
                if tr.status_code == 200 and tr.content.startswith(b"d"):
                    return tr.content
            except Exception:
                continue
        return None
