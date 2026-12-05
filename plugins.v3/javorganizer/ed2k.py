"""Create ED2K links for qBittorrent videos and export the collected links."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import tempfile
from collections.abc import Mapping
from contextlib import closing, contextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .file_filter import FileFilter
from .parser import VIDEO_EXTS, is_video_file, parse_file

PART_SIZE = 9_728_000
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
RETRY_PERIOD = 3600
JOB_LIFETIME = 7 * 86400


def ed2k_link(path: Path, filename: str, expected_size: int) -> tuple[str, str]:
    from Crypto.Hash import MD4

    with path.open("rb") as file:
        before = os.fstat(file.fileno())
        if before.st_size != expected_size:
            raise OSError(f"文件大小与 qB 记录不符: {path}")

        part = MD4.new()
        combined = MD4.new()
        remaining = before.st_size
        while remaining >= PART_SIZE:
            data = file.read(PART_SIZE)
            if len(data) != PART_SIZE:
                raise OSError(f"读取过程中大小改变: {path}")
            combined.update(MD4.new(data).digest())
            remaining -= PART_SIZE
        tail = file.read(remaining)
        after = os.fstat(file.fileno())
        if len(tail) != remaining or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError(f"计算过程中源文件改变: {path}")
        part.update(tail)
        if before.st_size >= PART_SIZE:
            # eMule/aMule includes MD4(empty) when a file ends exactly at a part boundary.
            combined.update(part.digest())
            part = combined

    digest = part.hexdigest().upper()
    return digest, f"ed2k://|file|{quote(filename, safe='')}|{before.st_size}|{digest}|/"


def qb_value(item, key: str, default=None):
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def within(path: Path, root: Path) -> bool:
    return path.is_relative_to(root)


def mapped_file(entry, save_dir: Path, content: Path | None, single: bool):
    name = str(qb_value(entry, "name", "") or "").replace("\\", "/")
    relative = PurePosixPath(name)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts or any(":" in p for p in relative.parts):
        return None
    primary = (save_dir / Path(*relative.parts)).resolve()
    if not within(primary, save_dir):
        return None
    if content is not None and within(content, save_dir):
        if single and content.name == relative.name and (content.is_file() or not primary.is_file()):
            return name, content
        if content.is_dir() and not primary.is_file():
            # Some qB layouts report filenames relative to the content folder.
            parts = relative.parts[1:] if relative.parts[0] == content.name else relative.parts
            fallback = (content / Path(*parts)).resolve()
            if within(fallback, content) and fallback.is_file():
                return name, fallback
    return name, primary


class Ed2kLibrary:
    def __init__(self, path: Path, file_filter: FileFilter | None = None):
        self.path = path
        self._file_filter = file_filter
        self._video_extensions = VIDEO_EXTS | (file_filter.extensions if file_filter else frozenset())
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS links (
                    id INTEGER PRIMARY KEY,
                    number TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    link TEXT NOT NULL,
                    UNIQUE(number, size, digest)
                );
                CREATE TABLE IF NOT EXISTS monthly_links (
                    id INTEGER PRIMARY KEY,
                    month TEXT NOT NULL,
                    number TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    link TEXT NOT NULL,
                    UNIQUE(month, number, size, digest)
                );
                CREATE TABLE IF NOT EXISTS organized_jobs (
                    id INTEGER PRIMARY KEY,
                    month TEXT NOT NULL,
                    number TEXT NOT NULL,
                    source TEXT NOT NULL,
                    moved_to TEXT NOT NULL,
                    downloader TEXT NOT NULL,
                    torrent_hash TEXT NOT NULL,
                    queued_at REAL NOT NULL,
                    retry_at REAL NOT NULL DEFAULT 0,
                    verified TEXT NOT NULL DEFAULT '',
                    seen INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(month, number, source, moved_to, downloader, torrent_hash)
                );
                CREATE INDEX IF NOT EXISTS organized_jobs_due ON organized_jobs(retry_at);
                CREATE TABLE IF NOT EXISTS collected_files (
                    downloader TEXT NOT NULL,
                    torrent_hash TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    PRIMARY KEY(downloader, torrent_hash, filename)
                );
                CREATE TABLE IF NOT EXISTS organized_qb_files (
                    downloader TEXT NOT NULL,
                    torrent_hash TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    source TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    PRIMARY KEY(downloader, torrent_hash, filename, source, size)
                );
            """)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            yield conn

    def enqueue(self, month: str, number: str, source: str = "", moved_to: str = "",
                downloader: str = "", torrent_hash: str = "", verified: tuple | None = None) -> None:
        self.report_name(month)
        with self._connect() as conn:
            conn.execute("""
                INSERT OR IGNORE INTO organized_jobs(month, number, source, moved_to, downloader, torrent_hash, queued_at, verified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (month, number.upper(), source, moved_to, downloader, torrent_hash, time.time(),
                  json.dumps(verified) if verified else ""))

    def _record(self, month: str, number: str, file: Path, filename: str, size: int, receipt: tuple) -> bool:
        digest, link = ed2k_link(file, filename, size)
        with self._connect() as conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO monthly_links(month, number, size, digest, link) VALUES (?, ?, ?, ?, ?)",
                (month, number, size, digest, link),
            )
            conn.execute("INSERT OR IGNORE INTO organized_qb_files VALUES (?, ?, ?, ?, ?)", receipt)
            return inserted.rowcount == 1

    @staticmethod
    def _torrent_paths(torrent):
        torrent_hash = qb_value(torrent, "hash")
        save_text = str(qb_value(torrent, "save_path", "") or "")
        content_text = str(qb_value(torrent, "content_path", "") or "")
        if not torrent_hash or not save_text:
            return None
        return str(torrent_hash), Path(save_text).resolve(), Path(content_text).resolve() if content_text else None

    def _videos(self, entries, save_dir, content, watch_roots):
        for entry in entries:
            mapped = mapped_file(entry, save_dir, content, len(entries) == 1)
            if mapped and is_video_file(mapped[0], self._video_extensions) and any(within(mapped[1], root) for root in watch_roots):
                yield entry, *mapped

    def verify_before_move(self, services, source: Path, roots: tuple[Path, ...]):
        """Remember qB's completed file entry before moving it. The file is hashed after organizing."""
        source = source.resolve()
        if not any(within(source, root) for root in roots):
            return None
        for downloader, qb in services:
            for torrent in qb.get_completed_torrents() or []:
                paths = self._torrent_paths(torrent)
                if not paths or float(qb_value(torrent, "progress", 0) or 0) < 1:
                    continue
                torrent_hash, save_dir, content = paths
                if not within(source, content or save_dir):
                    continue
                entries = list(qb.get_files(torrent_hash) or [])
                for entry, filename, file in self._videos(entries, save_dir, content, roots):
                    if file == source and float(qb_value(entry, "progress", 0) or 0) >= 1:
                        return downloader, torrent_hash, filename, str(source), int(qb_value(entry, "size"))
        return None

    def collect_organized(self, services, watch_roots: tuple[Path, ...], *, force: bool = False):
        """Match qB files to queued, successful organize events and retain unreadable jobs for retry."""
        now = time.time()
        roots = tuple(root.resolve() for root in watch_roots)
        errors = []
        added = 0
        with self._lock:
            with self._connect() as conn:
                conn.execute("DELETE FROM organized_jobs WHERE queued_at < ? AND seen = 0 AND verified = ''", (now - JOB_LIFETIME,))
                conn.row_factory = sqlite3.Row
                jobs = list(conn.execute("SELECT * FROM organized_jobs WHERE retry_at <= ?", (now if not force else float("inf"),)))
            if not jobs:
                return 0, errors
            local_jobs = {}
            cloud_jobs = {}
            matched = set()
            failed = set()
            reports = set()
            for job in jobs:
                if job["verified"] and job["moved_to"]:
                    receipt = tuple(json.loads(job["verified"]))
                    try:
                        name = PurePosixPath(receipt[2]).name
                        added += int(self._record(job["month"], job["number"], Path(job["moved_to"]), name, receipt[-1], receipt))
                        matched.add(job["id"])
                        reports.add(job["month"])
                    except (ImportError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
                        errors.append(f"{job['number']}: {exc}")
                        failed.add(job["id"])
                    continue
                if job["source"]:
                    local_jobs.setdefault(Path(job["source"]), []).append(job)
                else:
                    cloud_jobs.setdefault(job["number"], []).append(job)
            for downloader, qb in services:
                if not roots or not (cloud_jobs or local_jobs):
                    break
                try:
                    torrents = qb.get_completed_torrents()
                    if torrents is None:
                        raise OSError("无法读取已完成种子")
                except Exception as exc:
                    errors.append(f"qB [{downloader}]: {exc}")
                    continue
                torrents = list(torrents)
                completed = {str(qb_value(torrent, "hash")) for torrent in torrents}
                # qB's completed filter can hide missing-file tasks after a native move.
                moved_jobs = [job for source_jobs in local_jobs.values() for job in source_jobs
                              if job["moved_to"] and (not job["downloader"] or job["downloader"] == downloader)]
                if moved_jobs:
                    wanted = list({job["torrent_hash"] for job in moved_jobs if job["torrent_hash"]} - completed)
                    if wanted or any(not job["torrent_hash"] for job in moved_jobs):
                        try:
                            extra, _ = qb.get_torrents(ids=None if any(not job["torrent_hash"] for job in moved_jobs) else wanted)
                            torrents.extend(torrent for torrent in extra or [] if str(qb_value(torrent, "hash")) not in completed)
                        except Exception as exc:
                            errors.append(f"qB [{downloader}] 本地移动查询: {exc}")
                for torrent in torrents:
                    try:
                        paths = self._torrent_paths(torrent)
                        if not paths or float(qb_value(torrent, "progress", 0) or 0) < 1:
                            continue
                        torrent_hash, save_dir, content = paths
                        moved_only = torrent_hash not in completed
                        if moved_only and int(qb_value(torrent, "amount_left", -1)) != 0:
                            continue
                        if not any(within(content or save_dir, root) or within(root, content or save_dir) for root in roots):
                            continue
                        scope = content or save_dir
                        scope_jobs = [
                            job for source, source_jobs in local_jobs.items() if within(source, scope)
                            for job in source_jobs
                            if (not job["downloader"] or job["downloader"] == downloader)
                            and (not job["torrent_hash"] or job["torrent_hash"] == torrent_hash)
                            and (not moved_only or job["moved_to"])
                        ]
                        known = parse_file(content.name, file_filter=self._file_filter) if content and is_video_file(content, self._video_extensions) else None
                        cloud_possible = not moved_only and cloud_jobs and (not known or known.number.upper() in cloud_jobs)
                        if not scope_jobs and not cloud_possible:
                            continue
                        entries = list(qb.get_files(torrent_hash) or [])
                        if not entries and scope_jobs:
                            failed.update(job["id"] for job in scope_jobs)
                            raise OSError(f"无法读取文件清单 ({torrent_hash[:12]})")
                        for entry, filename, source in self._videos(entries, save_dir, content, roots):
                            if float(qb_value(entry, "progress", 0) or 0) < 1:
                                continue
                            display_name = PurePosixPath(filename).name
                            parsed = parse_file(display_name, extra_context=str(qb_value(torrent, "name", "") or ""),
                                                file_filter=self._file_filter)
                            candidates = [job for job in local_jobs.get(source, ()) if job in scope_jobs]
                            same_number = cloud_jobs.get(parsed.number.upper(), []) if parsed and cloud_possible else []
                            if same_number and self._file_filter and not self._file_filter.accepts(display_name, qb_value(entry, "size")):
                                same_number = []
                            for job in [*candidates, *same_number]:
                                try:
                                    size = int(qb_value(entry, "size"))
                                    file = source
                                    if not source.is_file() and job["moved_to"]:
                                        file = Path(job["moved_to"])
                                    receipt = (downloader, torrent_hash, filename, str(source), size)
                                    added += int(self._record(job["month"], job["number"], file, display_name, size, receipt))
                                    matched.add(job["id"])
                                    reports.add(job["month"])
                                except (ImportError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
                                    errors.append(f"{display_name}: {exc}")
                                    failed.add(job["id"])
                    except (OSError, ValueError, RuntimeError, TypeError) as exc:
                        errors.append(f"qB [{downloader}]: {exc}")
            # Write the monthly files before retiring jobs, so transient I/O failures retry.
            for month in reports:
                try:
                    self.save_report(month)
                except OSError as exc:
                    errors.append(f"{month} Excel: {exc}")
                    failed.update(job["id"] for job in jobs if job["month"] == month)
            with self._connect() as conn:
                conn.executemany("DELETE FROM organized_jobs WHERE id = ?", [(i,) for i in matched - failed])
                conn.executemany("UPDATE organized_jobs SET seen = 1 WHERE id = ?", [(i,) for i in failed])
                conn.executemany("UPDATE organized_jobs SET retry_at = ? WHERE id = ?", [
                    (now + (RETRY_PERIOD if not job["source"] and job["id"] not in failed else 120), job["id"])
                    for job in jobs if job["id"] not in matched - failed
                ])
        return added, errors

    def can_clean(self, downloader, qb, torrent, source: Path, watch_roots: tuple[Path, ...]) -> bool:
        paths = self._torrent_paths(torrent)
        if not paths:
            return False
        torrent_hash, save_dir, content = paths
        entries = list(qb.get_files(torrent_hash) or [])
        found_source = False
        with self._connect() as conn:
            for entry, filename, file in self._videos(entries, save_dir, content, watch_roots):
                if file != source and not parse_file(PurePosixPath(filename).name, extra_context=str(qb_value(torrent, "name", "") or ""),
                                                     file_filter=self._file_filter):
                    continue
                found_source |= file == source
                saved = conn.execute("""
                    SELECT 1 FROM organized_qb_files
                    WHERE downloader = ? AND torrent_hash = ? AND filename = ? AND source = ? AND size = ?
                """, (downloader, torrent_hash, filename, str(file), int(qb_value(entry, "size")))).fetchone()
                legacy = conn.execute("""
                    SELECT 1 FROM collected_files WHERE downloader = ? AND torrent_hash = ? AND filename = ?
                """, (downloader, torrent_hash, filename)).fetchone()
                if not (saved or legacy):
                    return False
        return found_source

    @staticmethod
    def report_name(month: str) -> str:
        if month != "legacy" and not MONTH_RE.fullmatch(month):
            raise ValueError("请选择有效的月份（YYYY-MM）")
        return f"javorganizer-ed2k-{month}.xlsx"

    @staticmethod
    def saved_report_months(folder: Path) -> set[str]:
        prefix, suffix = "javorganizer-ed2k-", ".xlsx"
        try:
            return {
                month for file in folder.glob(f"{prefix}*{suffix}")
                if not file.is_symlink() and file.is_file()
                and ((month := file.name[len(prefix):-len(suffix)]) == "legacy" or MONTH_RE.fullmatch(month))
            }
        except OSError:
            return set()

    def report_months(self) -> list[str]:
        with self._connect() as conn:
            months = [row[0] for row in conn.execute("SELECT DISTINCT month FROM monthly_links ORDER BY month DESC")
                      if MONTH_RE.fullmatch(row[0])]
            if conn.execute("SELECT 1 FROM links LIMIT 1").fetchone():
                months.append("legacy")
        return months

    def save_report(self, month: str) -> None:
        folder = self.path.parent / "ed2k"
        folder.mkdir(parents=True, exist_ok=True)
        report = folder / self.report_name(month)
        with tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as staged:
            temp_path = Path(staged.name)
            try:
                staged.write(self.export_xlsx(month))
                staged.close()
                temp_path.replace(report)
            finally:
                staged.close()
                temp_path.unlink(missing_ok=True)

    def export_xlsx(self, month: str | None = None) -> bytes:
        """Write a two-column XLSX without adding an Excel dependency to MoviePilot."""
        month = month or datetime.now().strftime("%Y-%m")
        self.report_name(month)
        output = BytesIO()
        parts = {
            "[Content_Types].xml":
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                '</Types>',
            "_rels/.rels":
                f'<Relationships xmlns="{PACKAGE_REL_NS}">'
                f'<Relationship Id="rId1" Type="{REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
                '</Relationships>',
            "xl/workbook.xml":
                f'<workbook xmlns="{SHEET_NS}" xmlns:r="{REL_NS}"><bookViews><workbookView/></bookViews><sheets>'
                '<sheet name="ED2K" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels":
                f'<Relationships xmlns="{PACKAGE_REL_NS}">'
                f'<Relationship Id="rId1" Type="{REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>'
                '</Relationships>',
        }
        with ZipFile(output, "w", ZIP_DEFLATED) as workbook:
            for filename, data in parts.items():
                workbook.writestr(filename, data)
            with workbook.open("xl/worksheets/sheet1.xml", "w") as sheet, self._connect() as conn:
                sheet.write((
                    f'<worksheet xmlns="{SHEET_NS}"><sheetViews><sheetView workbookViewId="0">'
                    '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                    '</sheetView></sheetViews><cols>'
                    '<col min="1" max="1" width="24" customWidth="1"/>'
                    '<col min="2" max="2" width="105" customWidth="1"/>'
                    '</cols><sheetData>'
                ).encode())
                rows = (
                    conn.execute("SELECT number, link FROM links ORDER BY id") if month == "legacy"
                    else conn.execute("SELECT number, link FROM monthly_links WHERE month = ? ORDER BY id", (month,))
                )
                sheet.write(self._xlsx_row(1, "番号", "ED2K"))
                row_number = 1
                for row_number, (number, link) in enumerate(rows, 2):
                    sheet.write(self._xlsx_row(row_number, number, link))
                sheet.write(f'</sheetData><autoFilter ref="A1:B{row_number}"/></worksheet>'.encode())
        return output.getvalue()

    @staticmethod
    def _xlsx_row(row: int, number: str, link: str) -> bytes:
        cells = [
            f'<c r="{column}{row}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            for column, value in (("A", number), ("B", link))
        ]
        return (f'<row r="{row}">' + "".join(cells) + '</row>').encode("utf-8")
