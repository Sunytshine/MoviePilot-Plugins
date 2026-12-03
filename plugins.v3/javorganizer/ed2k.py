"""Create ED2K links for qBittorrent videos and export the collected links."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .parser import is_video_file, parse_file

PART_SIZE = 9_728_000
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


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
    def __init__(self, path: Path):
        self.path = path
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
                CREATE TABLE IF NOT EXISTS collected_torrents (
                    downloader TEXT NOT NULL,
                    torrent_hash TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    PRIMARY KEY(downloader, torrent_hash, scope)
                );
                CREATE TABLE IF NOT EXISTS collected_files (
                    downloader TEXT NOT NULL,
                    torrent_hash TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    PRIMARY KEY(downloader, torrent_hash, filename)
                );
            """)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            yield conn

    def record(self, number: str, file: Path, filename: str, size: int, receipt: tuple = ()) -> bool:
        digest, link = ed2k_link(file, filename, size)
        with self._connect() as conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO links(number, size, digest, link) VALUES (?, ?, ?, ?)",
                (number, size, digest, link),
            )
            if receipt:
                conn.execute("INSERT OR IGNORE INTO collected_files VALUES (?, ?, ?)", receipt)
            return inserted.rowcount == 1

    def record_native_move(self, downloader, qb, torrent_hash, number, source, target, size) -> None:
        """Use MoviePilot's original source name after a native move removed the qB file."""
        source = source.resolve()
        entries = qb.get_files(torrent_hash) or []
        matching = []
        for entry in entries:
            filename = str(qb_value(entry, "name", "") or "").replace("\\", "/")
            relative = PurePosixPath(filename)
            if (relative.name == source.name and relative.parts and not relative.is_absolute()
                    and ".." not in relative.parts and Path(*relative.parts).parts == source.parts[-len(relative.parts):]
                    and float(qb_value(entry, "progress", 0) or 0) >= 1):
                matching.append((filename, int(qb_value(entry, "size"))))
        if len(matching) == 1:
            filename, expected = matching[0]
            self.record(number, target, source.name, expected, (downloader, torrent_hash, filename))
        elif not entries and size:
            # A native transfer event already identifies the qB task, even if qB no longer lists it.
            self.record(number, target, source.name, int(size))

    def collect(
        self, downloader: str, qb, torrent, watch_roots: tuple[Path, ...], only_file: Path | None = None
    ) -> tuple[int, list[str]]:
        """Collect completed videos from qB's own manifest. Missing files remain eligible for retry."""
        torrent_hash = qb_value(torrent, "hash")
        save_text = str(qb_value(torrent, "save_path", "") or "")
        content_text = str(qb_value(torrent, "content_path", "") or "")
        if not torrent_hash or not save_text or float(qb_value(torrent, "progress", 0) or 0) < 1:
            return 0, []
        save_dir = Path(save_text).resolve()
        content = Path(content_text).resolve() if content_text else None
        watch_roots = tuple(root.resolve() for root in watch_roots)
        if not any(within(content or save_dir, root) or within(save_dir, root) or within(root, save_dir) for root in watch_roots):
            return 0, []

        identity = (downloader, torrent_hash)
        scope = json.dumps([str(save_dir), str(content), sorted(map(str, watch_roots))])
        with self._lock:
            with self._connect() as conn:
                if conn.execute(
                    "SELECT 1 FROM collected_torrents WHERE downloader=? AND torrent_hash=? AND scope=?", (*identity, scope)
                ).fetchone():
                    return 0, []
                recorded = {
                    row[0] for row in conn.execute(
                        "SELECT filename FROM collected_files WHERE downloader=? AND torrent_hash=?", identity
                    )
                }
            entries = list(qb.get_files(torrent_hash) or [])
            if not entries:
                if only_file and only_file != content:
                    return 0, []
                return 0, [f"无法读取 qB 文件清单 ({downloader}, {torrent_hash[:12]})"]

            errors = []
            count = 0
            eligible = False
            all_complete = True
            for entry in entries:
                mapped = mapped_file(entry, save_dir, content, len(entries) == 1)
                if not mapped:
                    continue
                filename, file = mapped
                relative = PurePosixPath(filename)
                if not is_video_file(relative):
                    continue
                if only_file and file != only_file:
                    continue
                if not any(within(file, root) for root in watch_roots):
                    continue
                parsed = parse_file(relative.name, extra_context=str(qb_value(torrent, "name", "") or ""))
                if not parsed:
                    continue
                eligible = True
                if filename in recorded:
                    continue
                if float(qb_value(entry, "progress", 0) or 0) < 1:
                    all_complete = False
                    if only_file:
                        errors.append(f"{relative.name}: qB 文件尚未下载完成")
                    continue
                try:
                    size = int(qb_value(entry, "size"))
                    count += int(self.record(parsed.number, file, relative.name, size, (*identity, filename)))
                except (ImportError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
                    errors.append(f"{relative.name}: {exc}")

            if eligible and all_complete and not errors and not only_file:
                with self._connect() as conn:
                    conn.execute("INSERT OR IGNORE INTO collected_torrents VALUES (?, ?, ?)", (*identity, scope))
            return count, errors

    def export_xlsx(self) -> bytes:
        """Write a two-column XLSX without adding an Excel dependency to MoviePilot."""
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
                rows = conn.execute("SELECT number, link FROM links ORDER BY id")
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
