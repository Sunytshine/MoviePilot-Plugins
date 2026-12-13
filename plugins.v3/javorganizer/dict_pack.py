"""Optional offline translation dictionary pack with streaming SQLite index."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .models import JavMetadata
from .translator import Translator, to_simplified

DEFAULT_DICT_PACK_BASE_URL = "https://raw.githubusercontent.com/Kongmei-ovo/JavHub-Release/translations"
PACK_SECTIONS = ("actresses", "categories", "makers", "labels", "titles")
_DICT_SECTIONS = ("actresses", "categories", "makers", "labels")
_DEFAULT_FILES = {
    "actresses": "actresses.json.gz",
    "categories": "categories.json.gz",
    "makers": "makers.json.gz",
    "labels": "labels.json.gz",
    "titles": "titles.jsonl.gz",
}
_BATCH_SIZE = 10000
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"


def sha256_key(text: str) -> str:
    """Return SHA-256 hex digest of stripped UTF-8 text (matching JavHub pack keys)."""
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


def _normalize_base_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    return cleaned or DEFAULT_DICT_PACK_BASE_URL


def _table_name(section: str) -> str:
    if section not in PACK_SECTIONS:
        raise ValueError(f"Unsupported dict_pack section: {section}")
    return f"sec_{section}"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(262144)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


class TranslationDictPack:
    """Downloads, verifies, indexes in SQLite, and queries offline JAV translation packs."""

    def __init__(
        self,
        cache_dir: Path,
        enabled: bool = False,
        base_url: str = "",
        proxy: Optional[str] = None,
        use_mp_proxy: bool = True,
    ):
        self.cache_dir = Path(cache_dir)
        self.db_path = self.cache_dir / "dict_pack.db"
        self.enabled = bool(enabled)
        self.base_url = _normalize_base_url(base_url)
        self.proxy = Translator._resolve_proxy(proxy, use_mp_proxy)
        self._lock = threading.RLock()
        self._overrides: Dict[str, Dict[str, str]] = {}
        self._overrides_mtime_ns: int = -1

    def _proxies(self) -> Optional[Dict[str, str]]:
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    @staticmethod
    def _parse_manifest_entries(manifest: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        entries: Dict[str, Dict[str, Any]] = {}
        if not isinstance(manifest, dict):
            return entries
        for sec in _DICT_SECTIONS:
            item = manifest.get(sec)
            if isinstance(item, dict) and item.get("file"):
                entries[sec] = {
                    "file": Path(str(item["file"])).name,
                    "sha256": str(item.get("sha256") or "").strip().lower(),
                    "count": int(item.get("count") or 0),
                }
        titles_item = manifest.get("titles")
        if isinstance(titles_item, dict) and titles_item.get("file"):
            entries["titles"] = {
                "file": Path(str(titles_item["file"])).name,
                "sha256": str(titles_item.get("sha256") or "").strip().lower(),
                "count": int(titles_item.get("count") or 0),
            }
        elif manifest.get("file"):
            entries["titles"] = {
                "file": Path(str(manifest["file"])).name,
                "sha256": str(manifest.get("sha256") or "").strip().lower(),
                "count": int(manifest.get("count") or 0),
            }
        return entries

    def _read_manifest_file(self) -> Dict[str, Any]:
        mf = self.cache_dir / "manifest.json"
        if not mf.exists():
            return {}
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _read_status_file(self) -> Dict[str, Any]:
        sf = self.cache_dir / "status.json"
        if not sf.exists():
            return {}
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _read_version_file(self) -> str:
        vf = self.cache_dir / "version.txt"
        if not vf.exists():
            return ""
        try:
            return vf.read_text(encoding="utf-8").strip()
        except Exception:
            return ""

    def _open_rw_db(self) -> sqlite3.Connection:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        try:
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
            except sqlite3.OperationalError:
                conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("CREATE TABLE IF NOT EXISTS meta_state (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            for sec in PACK_SECTIONS:
                tbl = _table_name(sec)
                conn.execute(f"CREATE TABLE IF NOT EXISTS {tbl} (k TEXT PRIMARY KEY, v TEXT NOT NULL) WITHOUT ROWID")
            return conn
        except Exception:
            conn.close()
            raise

    def _open_ro_db(self) -> Optional[sqlite3.Connection]:
        if not self.db_path.exists():
            return None
        try:
            return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0)
        except Exception:
            return None

    def _read_db_meta(self) -> Tuple[Dict[str, str], Dict[str, int]]:
        """Return (sha_by_section, count_by_section) from dict_pack.db."""
        shas: Dict[str, str] = {}
        counts: Dict[str, int] = {}
        conn = self._open_ro_db()
        if conn is None:
            return shas, counts
        try:
            rows = conn.execute("SELECT k, v FROM meta_state").fetchall()
            for k, v in rows:
                if isinstance(k, str) and k.startswith("sha256:"):
                    shas[k[7:]] = str(v)
                elif isinstance(k, str) and k.startswith("count:"):
                    try:
                        counts[k[6:]] = int(v)
                    except ValueError:
                        pass
        except Exception:
            pass
        finally:
            conn.close()
        return shas, counts

    def _has_legacy_gz_files(self) -> bool:
        return any((self.cache_dir / fname).exists() for fname in _DEFAULT_FILES.values())

    def is_ready(self) -> bool:
        _, db_counts = self._read_db_meta()
        if any(c > 0 for c in db_counts.values()):
            return True
        if self._has_legacy_gz_files():
            return True
        return False

    def _db_matches_entries(self, entries: Dict[str, Dict[str, Any]]) -> bool:
        if not entries or not self.db_path.exists():
            return False
        db_shas, db_counts = self._read_db_meta()
        for sec, info in entries.items():
            if sec not in db_counts:
                return False
            exp_sha = info.get("sha256") or ""
            if exp_sha and db_shas.get(sec, "") != exp_sha:
                return False
        return True

    def _http_get_bytes(self, url: str, timeout: int = 30) -> bytes:
        r = requests.get(
            url,
            headers={"User-Agent": _UA},
            proxies=self._proxies(),
            timeout=timeout,
        )
        try:
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} fetching {url}")
            return r.content
        finally:
            close_fn = getattr(r, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _download_to_temp(self, url: str, tmp_path: Path, timeout: int = 300) -> Tuple[str, int]:
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        r = requests.get(
            url,
            headers={"User-Agent": _UA},
            proxies=self._proxies(),
            timeout=(15, max(timeout, 300)),
            stream=True,
        )
        try:
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} fetching {url}")
            h = hashlib.sha256()
            total = 0
            iter_fn = getattr(r, "iter_content", None)
            with open(tmp_path, "wb") as f:
                if callable(iter_fn):
                    for chunk in iter_fn(chunk_size=262144):
                        if not chunk:
                            continue
                        h.update(chunk)
                        f.write(chunk)
                        total += len(chunk)
                else:
                    data = r.content
                    h.update(data)
                    f.write(data)
                    total += len(data)
            return h.hexdigest().lower(), total
        finally:
            close_fn = getattr(r, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    @staticmethod
    def _import_gz_file_to_sqlite(conn: sqlite3.Connection, section: str, gz_path: Path, sha256_hex: str) -> int:
        tbl = _table_name(section)
        tmp_tbl = f"{tbl}_tmp"
        sql_ins = f"INSERT OR REPLACE INTO {tmp_tbl} (k, v) VALUES (?, ?)"
        is_jsonl = (section == "titles") or gz_path.name.endswith(".jsonl.gz")

        conn.execute(f"DROP TABLE IF EXISTS {tmp_tbl}")
        conn.execute(f"CREATE TABLE {tmp_tbl} (k TEXT PRIMARY KEY, v TEXT NOT NULL) WITHOUT ROWID")
        conn.execute("BEGIN")
        try:
            count = 0
            batch: List[Tuple[str, str]] = []
            with gzip.open(gz_path, "rt", encoding="utf-8") as gf:
                if is_jsonl:
                    for line in gf:
                        s = line.strip()
                        if not s:
                            continue
                        row = json.loads(s)
                        if not isinstance(row, list) or len(row) < 2:
                            raise ValueError(f"Invalid JSONL row in {gz_path.name}")
                        k, v = row[0], row[1]
                        if not isinstance(k, str) or not isinstance(v, str):
                            raise ValueError(f"Invalid JSONL types in {gz_path.name}")
                        batch.append((k, v))
                        count += 1
                        if len(batch) >= _BATCH_SIZE:
                            conn.executemany(sql_ins, batch)
                            batch.clear()
                else:
                    obj = json.load(gf)
                    if not isinstance(obj, dict):
                        raise ValueError(f"Expected JSON object in {gz_path.name}")
                    for k, v in obj.items():
                        batch.append((str(k), str(v)))
                        count += 1
                        if len(batch) >= _BATCH_SIZE:
                            conn.executemany(sql_ins, batch)
                            batch.clear()
                    del obj

            if batch:
                conn.executemany(sql_ins, batch)
                batch.clear()

            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.execute(f"ALTER TABLE {tmp_tbl} RENAME TO {tbl}")
            conn.execute("INSERT OR REPLACE INTO meta_state (k, v) VALUES (?, ?)", (f"sha256:{section}", sha256_hex))
            conn.execute("INSERT OR REPLACE INTO meta_state (k, v) VALUES (?, ?)", (f"count:{section}", str(count)))
            conn.execute("COMMIT")
            return count
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            try:
                conn.execute(f"DROP TABLE IF EXISTS {tmp_tbl}")
            except Exception:
                pass
            raise

    def _migrate_legacy_gz_locked(self, remove_imported_gz: bool = True) -> bool:
        """Import any local .gz files into dict_pack.db if not already indexed at matching SHA-256."""
        manifest = self._read_manifest_file()
        entries = self._parse_manifest_entries(manifest)
        candidates: List[Tuple[str, Path]] = []
        for sec in PACK_SECTIONS:
            fname = (entries.get(sec) or {}).get("file") or _DEFAULT_FILES[sec]
            fp = self.cache_dir / fname
            if fp.exists():
                candidates.append((sec, fp))
        if not candidates:
            return False

        db_shas, _ = self._read_db_meta()
        pending: List[Tuple[str, Path, str]] = []
        for sec, fp in candidates:
            fsha = _file_sha256(fp)
            if db_shas.get(sec, "") != fsha:
                pending.append((sec, fp, fsha))
            elif remove_imported_gz:
                try:
                    fp.unlink(missing_ok=True)
                except Exception:
                    pass

        if not pending:
            return False

        conn = self._open_rw_db()
        migrated = False
        try:
            for sec, fp, fsha in pending:
                self._import_gz_file_to_sqlite(conn, sec, fp, fsha)
                migrated = True
                if remove_imported_gz:
                    try:
                        fp.unlink(missing_ok=True)
                    except Exception:
                        pass
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
        finally:
            conn.close()
        return migrated

    def _ensure_db_ready(self) -> None:
        if not self.enabled:
            return
        if self.db_path.exists() and not self._has_legacy_gz_files():
            return
        with self._lock:
            self._migrate_legacy_gz_locked(remove_imported_gz=True)

    def sync(self, force: bool = False, timeout: int = 300) -> Dict[str, Any]:
        """Fetch latest dictionary pack from remote branch, verifying SHA-256 and indexing into SQLite."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            prev_status = self._read_status_file()
            try:
                # Migrate any legacy .gz files first so unchanged sections don't re-download
                self._migrate_legacy_gz_locked(remove_imported_gz=True)

                remote_ver = self._http_get_bytes(
                    f"{self.base_url}/version.txt", timeout=min(timeout, 20)
                ).decode("utf-8").strip()
                local_ver = self._read_version_file()
                local_manifest = self._read_manifest_file()
                local_entries = self._parse_manifest_entries(local_manifest)

                if not force and remote_ver and local_ver == remote_ver and self._db_matches_entries(local_entries):
                    _, db_counts = self._read_db_meta()
                    counts = {
                        sec: int(db_counts.get(sec) or info.get("count") or 0)
                        for sec, info in local_entries.items()
                    }
                    st = {
                        **prev_status,
                        "backend": "sqlite",
                        "version": local_ver,
                        "checked_at": now_str,
                        "synced_at": prev_status.get("synced_at") or now_str,
                        "base_url": self.base_url,
                        "model": str(local_manifest.get("model") or prev_status.get("model") or ""),
                        "language": str(local_manifest.get("language") or prev_status.get("language") or "zh-CN"),
                        "counts": counts,
                        "last_error": "",
                    }
                    _atomic_write_text(self.cache_dir / "status.json", json.dumps(st, ensure_ascii=False, indent=2))
                    return {
                        "ok": True,
                        "updated": False,
                        "version": local_ver,
                        "counts": counts,
                        "downloaded": [],
                        "status": self.get_status(),
                    }

                manifest_bytes = self._http_get_bytes(f"{self.base_url}/manifest.json", timeout=min(timeout, 20))
                manifest = json.loads(manifest_bytes.decode("utf-8"))
                entries = self._parse_manifest_entries(manifest)
                if not entries:
                    raise RuntimeError("Remote manifest.json contains no dictionary entries")

                db_shas, db_counts = self._read_db_meta()
                downloaded: List[str] = []
                counts: Dict[str, int] = {}

                conn = self._open_rw_db()
                try:
                    for sec, info in entries.items():
                        fname = info["file"]
                        exp_sha = info.get("sha256") or ""

                        if not force and exp_sha and db_shas.get(sec, "") == exp_sha and sec in db_counts:
                            counts[sec] = int(db_counts.get(sec) or info.get("count") or 0)
                            continue

                        dl_tmp = self.cache_dir / f"{fname}.{os.getpid()}.dl.tmp"
                        try:
                            actual_sha, _ = self._download_to_temp(
                                f"{self.base_url}/{fname}", dl_tmp, timeout=max(timeout, 300)
                            )
                            if exp_sha and actual_sha != exp_sha:
                                raise RuntimeError(
                                    f"SHA-256 mismatch for {fname}: expected {exp_sha}, got {actual_sha}"
                                )
                            parsed_count = self._import_gz_file_to_sqlite(conn, sec, dl_tmp, actual_sha)
                            downloaded.append(fname)
                            counts[sec] = int(info.get("count") or parsed_count)
                            legacy_gz = self.cache_dir / fname
                            if legacy_gz.exists():
                                legacy_gz.unlink(missing_ok=True)
                        finally:
                            if dl_tmp.exists():
                                try:
                                    dl_tmp.unlink()
                                except Exception:
                                    pass
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    except Exception:
                        pass
                finally:
                    conn.close()

                _atomic_write_bytes(self.cache_dir / "manifest.json", manifest_bytes)
                _atomic_write_text(self.cache_dir / "version.txt", (remote_ver or now_str) + "\n")

                st = {
                    "backend": "sqlite",
                    "version": remote_ver or local_ver,
                    "synced_at": now_str,
                    "checked_at": now_str,
                    "base_url": self.base_url,
                    "model": str(manifest.get("model") or ""),
                    "language": str(manifest.get("language") or "zh-CN"),
                    "counts": counts,
                    "last_error": "",
                }
                _atomic_write_text(self.cache_dir / "status.json", json.dumps(st, ensure_ascii=False, indent=2))

                return {
                    "ok": True,
                    "updated": True,
                    "version": st["version"],
                    "counts": counts,
                    "downloaded": downloaded,
                    "status": self.get_status(),
                }
            except Exception as exc:
                err_st = {
                    **prev_status,
                    "backend": "sqlite",
                    "checked_at": now_str,
                    "base_url": self.base_url,
                    "last_error": str(exc),
                }
                try:
                    _atomic_write_text(self.cache_dir / "status.json", json.dumps(err_st, ensure_ascii=False, indent=2))
                except Exception:
                    pass
                return {
                    "ok": False,
                    "updated": False,
                    "error": str(exc),
                    "status": self.get_status(),
                }

    def _get_overrides(self) -> Dict[str, Dict[str, str]]:
        ov_path = self.cache_dir / "overrides.json"
        try:
            st = ov_path.stat()
        except FileNotFoundError:
            self._overrides = {}
            self._overrides_mtime_ns = -1
            return {}
        except Exception:
            return self._overrides

        if st.st_mtime_ns == self._overrides_mtime_ns:
            return self._overrides

        with self._lock:
            try:
                st2 = ov_path.stat()
                if st2.st_mtime_ns == self._overrides_mtime_ns:
                    return self._overrides
                raw = json.loads(ov_path.read_text(encoding="utf-8"))
                out: Dict[str, Dict[str, str]] = {}
                if isinstance(raw, dict):
                    for sec in PACK_SECTIONS:
                        sub = raw.get(sec)
                        if isinstance(sub, dict):
                            out[sec] = {str(k).strip(): str(v).strip() for k, v in sub.items() if str(k).strip()}
                self._overrides = out
                self._overrides_mtime_ns = st2.st_mtime_ns
            except Exception:
                return self._overrides
        return self._overrides

    def _query_with_conn(self, conn: Optional[sqlite3.Connection], section: str, text: str) -> Optional[str]:
        key_text = (text or "").strip()
        if not key_text:
            return None

        overrides = self._get_overrides()
        ov_map = overrides.get(section)
        if ov_map and key_text in ov_map:
            ov_val = ov_map[key_text]
            return to_simplified(ov_val) if ov_val else None

        if conn is None:
            return None
        tbl = _table_name(section)
        try:
            row = conn.execute(f"SELECT v FROM {tbl} WHERE k = ?", (sha256_key(key_text),)).fetchone()
        except Exception:
            return None
        if not row or not row[0]:
            return None
        return to_simplified(str(row[0])).strip() or None

    def _lookup(self, section: str, text: str) -> Optional[str]:
        if not self.enabled:
            return None
        key_text = (text or "").strip()
        if not key_text:
            return None
        self._ensure_db_ready()
        conn = self._open_ro_db()
        try:
            return self._query_with_conn(conn, section, key_text)
        finally:
            if conn is not None:
                conn.close()

    def lookup_actress(self, name: str) -> Optional[str]:
        return self._lookup("actresses", name)

    def lookup_category(self, name: str) -> Optional[str]:
        return self._lookup("categories", name)

    def lookup_maker(self, name: str) -> Optional[str]:
        return self._lookup("makers", name)

    def lookup_label(self, name: str) -> Optional[str]:
        return self._lookup("labels", name)

    def lookup_title(self, title: str) -> Optional[str]:
        return self._lookup("titles", title)

    @staticmethod
    def _translate_unique_list(items: List[str], lookup_fn) -> Tuple[List[str], bool]:
        out: List[str] = []
        seen: set[str] = set()
        changed = False
        for raw in items:
            orig = (raw or "").strip()
            if not orig:
                continue
            mapped = lookup_fn(orig)
            val = mapped or orig
            if mapped and mapped != orig:
                changed = True
            if val not in seen:
                seen.add(val)
                out.append(val)
        return out, (changed or len(out) != len(items))

    def apply_to_metadata(self, meta: JavMetadata) -> bool:
        """Translate Japanese actresses, genres, tags, studio, maker, and label in-place."""
        if not self.enabled or not meta or meta.category == "domestic":
            return False
        self._ensure_db_ready()
        conn = self._open_ro_db()
        try:
            changed = False
            for actor in meta.actors or []:
                orig_name = (getattr(actor, "name", "") or "").strip()
                if not orig_name:
                    continue
                zh_name = self._query_with_conn(conn, "actresses", orig_name)
                if zh_name and zh_name != orig_name:
                    actor.name = zh_name
                    changed = True

            if meta.genres:
                new_genres, g_changed = self._translate_unique_list(
                    meta.genres, lambda s: self._query_with_conn(conn, "categories", s)
                )
                if g_changed:
                    meta.genres = new_genres
                    changed = True

            if meta.tags:
                new_tags, t_changed = self._translate_unique_list(
                    meta.tags, lambda s: self._query_with_conn(conn, "categories", s)
                )
                if t_changed:
                    meta.tags = new_tags
                    changed = True

            if meta.studio:
                zh_studio = (
                    self._query_with_conn(conn, "makers", meta.studio)
                    or self._query_with_conn(conn, "labels", meta.studio)
                )
                if zh_studio and zh_studio != meta.studio:
                    meta.studio = zh_studio
                    changed = True

            if meta.maker:
                zh_maker = self._query_with_conn(conn, "makers", meta.maker)
                if zh_maker and zh_maker != meta.maker:
                    meta.maker = zh_maker
                    changed = True

            if meta.label:
                zh_label = (
                    self._query_with_conn(conn, "labels", meta.label)
                    or self._query_with_conn(conn, "makers", meta.label)
                )
                if zh_label and zh_label != meta.label:
                    meta.label = zh_label
                    changed = True

            return changed
        finally:
            if conn is not None:
                conn.close()

    def get_status(self) -> Dict[str, Any]:
        st = self._read_status_file()
        manifest = self._read_manifest_file()
        entries = self._parse_manifest_entries(manifest)
        _, db_counts = self._read_db_meta()

        counts = dict(db_counts) if db_counts else dict(st.get("counts") or {})
        if not counts and entries:
            counts = {sec: int(info.get("count") or 0) for sec, info in entries.items()}

        db_size_bytes = 0
        for p in (self.db_path, self.cache_dir / "dict_pack.db-wal"):
            if p.exists():
                try:
                    db_size_bytes += p.stat().st_size
                except Exception:
                    pass

        ready = any(c > 0 for c in db_counts.values()) or self._has_legacy_gz_files()
        version = str(st.get("version") or self._read_version_file() or "")
        return {
            "enabled": self.enabled,
            "ready": ready,
            "loaded": any(c > 0 for c in db_counts.values()),
            "backend": "sqlite",
            "db_size_mb": round(db_size_bytes / (1024 * 1024), 2),
            "version": version,
            "synced_at": str(st.get("synced_at") or ""),
            "checked_at": str(st.get("checked_at") or ""),
            "base_url": self.base_url,
            "model": str(st.get("model") or manifest.get("model") or ""),
            "language": str(st.get("language") or manifest.get("language") or "zh-CN"),
            "counts": counts,
            "last_error": str(st.get("last_error") or ""),
        }
