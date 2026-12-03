"""Read-only reconciliation of completed qB videos with JavOrganizer history."""
from __future__ import annotations

import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .ed2k import mapped_file, qb_value, within
from .parser import VIDEO_EXTS, is_video_file, parse_file


def _in_scope(path, roots):
    return any(within(path, root) for root in roots)


@dataclass(frozen=True)
class CompletedVideo:
    downloader: str
    torrent_hash: str
    filename: str
    path: Path
    size: int | None
    completed_at: int


def _torrent_location(torrent):
    save = Path(str(qb_value(torrent, "save_path", "") or ""))
    content = Path(str(qb_value(torrent, "content_path", "") or ""))
    return (save.resolve() if save.is_absolute() else None,
            content.resolve() if content.is_absolute() else None)


def scan_completed_videos(services, roots, file_filter, *, include_tagged_outside=False):
    """Read qB's completion state and file list; do not infer completion from disk timestamps."""
    videos = []
    warnings = []
    if not services:
        warnings.append("没有可读取的 qB 下载器，请检查插件设置")
    for downloader, qb in services:
        try:
            torrents = qb.get_completed_torrents()
            if torrents is None:
                raise OSError
        except Exception:
            warnings.append(f"无法读取 {downloader} 的已完成任务")
            continue
        unreadable = 0
        for torrent in torrents:
            try:
                state = str(qb_value(torrent, "state", "") or "").lower()
                if (float(qb_value(torrent, "progress", 0) or 0) < 1
                        or int(qb_value(torrent, "amount_left", 0) or 0) != 0
                        or state.startswith("checking")
                        or state in {"moving", "missingfiles", "error", "unknown", "allocating", "metadl"}):
                    continue
                torrent_hash = str(qb_value(torrent, "hash", "") or "")
                save_dir, content = _torrent_location(torrent)
                tags = {t.strip() for t in str(qb_value(torrent, "tags", "") or "").split(",")}
                tagged = include_tagged_outside and "JavOrganizer" in tags
                if not torrent_hash or not save_dir:
                    if tagged:
                        unreadable += 1
                    continue
                if not tagged and not any(
                    within(content or save_dir, root) or within(root, content or save_dir) for root in roots
                ):
                    continue
                entries = list(qb.get_files(torrent_hash) or [])
                if not entries:
                    unreadable += 1
                for entry in entries:
                    if float(qb_value(entry, "progress", 0) or 0) < 1:
                        continue
                    mapped = mapped_file(entry, save_dir, content, len(entries) == 1)
                    if not mapped:
                        continue
                    filename, path = mapped
                    if not is_video_file(filename, VIDEO_EXTS | file_filter.extensions):
                        continue
                    if not tagged and not _in_scope(path, roots):
                        continue
                    size = qb_value(entry, "size")
                    completed = int(qb_value(torrent, "completion_on", 0) or 0)
                    videos.append(CompletedVideo(downloader, torrent_hash, filename, path,
                                                 int(size) if size is not None else None,
                                                 completed if 0 < completed <= time.time() + 86400 else 0))
            except Exception:
                unreadable += 1  # A failed downloader request must not discard other torrents.
        if unreadable:
            warnings.append(f"{downloader} 有 {unreadable} 个种子的文件清单无法完整读取")
    return videos, warnings


def qb_owned_paths(services, roots):
    """Reserve all known qB paths so the plain local watcher cannot pick up partial files."""
    paths = set()
    warnings = []
    for downloader, qb in services:
        try:
            torrents, error = qb.get_torrents()
            if error or torrents is None:
                raise OSError
            for torrent in torrents:
                save_dir, content = _torrent_location(torrent)
                if not save_dir and not content:
                    raise ValueError("qB path unavailable")
                location = content or save_dir
                paths.add(location)
                tags = {t.strip() for t in str(qb_value(torrent, "tags", "") or "").split(",")}
                if ("JavOrganizer" in tags and roots and
                        not any(within(location, root) or within(root, location) for root in roots)):
                    raise ValueError("qB managed path outside watch directories")
                temp_dir = Path(str(qb_value(torrent, "download_path", "") or ""))
                if temp_dir.is_absolute() and temp_dir.resolve() != save_dir:
                    paths.add(temp_dir.resolve())
        except Exception:
            warnings.append(f"无法核对 {downloader} 的本地文件归属，暂缓普通本地目录扫描")
    return paths, warnings


def verified_size(path: Path, size: int | None) -> bool:
    try:
        return size is not None and size > 0 and path.is_file() and path.stat().st_size == size
    except OSError:
        return False


def _read_records(db, sql):
    if not db.is_file():
        return []
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql).fetchall()


def _file_state(path, name, size, roots, file_filter):
    if not _in_scope(path, roots):
        return "not_visible", "qB 路径不在待整理目录内；检查两个容器的路径映射"
    try:
        if not path.is_file():
            return "not_visible", "MoviePilot 看不到这个文件"
        if size is None or size <= 0:
            return "not_visible", "qB 未报告可核对的视频大小"
        if path.stat().st_size != size:
            return "not_visible", "本地文件大小与 qB 记录不一致"
    except OSError:
        return "not_visible", "MoviePilot 无法读取本地文件"
    if not file_filter.accepts(name, size):
        return "filtered", "文件扩展名、大小或文件名命中筛选规则"
    if not parse_file(name, file_filter=file_filter):
        return "unrecognized", "无法从视频文件名识别番号"
    return "pending", "没有这一个源文件的成功整理记录"


def collect_download_status(services, roots, history_db, ed2k_db, file_filter, active):
    """Only report qB-confirmed files; never infer completion from mtime or torrent size."""
    warnings = []
    history = {}
    done_parts = set()
    receipts = set()
    try:
        for row in _read_records(history_db, """SELECT number, src_path, dest_path, status, message, created_at
                                 FROM organize_history WHERE entry_type IN ('qB整理','本地整理') ORDER BY id DESC"""):
            history.setdefault(row["src_path"], row)
            if row["status"] == "成功":
                parsed_dest = parse_file(row["dest_path"])
                if parsed_dest:
                    done_parts.add((row["number"].upper(), parsed_dest.part_suffix.upper()))
    except sqlite3.Error:
        warnings.append("无法读取插件的整理历史")
    try:
        receipts = {tuple(row) for row in _read_records(
            ed2k_db, "SELECT downloader, torrent_hash, filename, source, size FROM organized_qb_files")}
    except sqlite3.Error:
        warnings.append("无法读取 ED2K 收集记录")
    if not any(root.is_dir() for root in roots):
        warnings.append("MoviePilot 看不到配置的待整理目录")

    rows = []
    videos, scan_warnings = scan_completed_videos(services, roots, file_filter, include_tagged_outside=True)
    warnings.extend(scan_warnings)
    for video in videos:
        path, filename, size = video.path, video.filename, video.size
        parsed = parse_file(filename)
        record = history.get(str(path))
        status, detail = _file_state(path, filename, size, roots, file_filter)
        dest = ""
        if record and record["status"] == "成功":
            status, detail = "organized", "插件历史记录为整理成功"
            dest = record["dest_path"]
        elif str(path) in active:
            status, detail = active[str(path)]
        elif record:
            status = "failed" if record["status"] == "失败" else "filtered"
            detail = record["message"] or record["status"]
            dest = record["dest_path"]
        elif (status == "pending" and parsed
              and (parsed.number.upper(), parsed.part_suffix.upper()) in done_parts):
            status, detail = "duplicate", "同番号及分集已有整理记录，当前源文件没有成功记录"
        rows.append({
            "name": filename, "number": record["number"] if record else (parsed.number if parsed else ""),
            "source": str(path), "downloader": video.downloader, "status": status, "detail": detail,
            "dest": dest, "created_at": record["created_at"] if record else "",
            "completed_at": video.completed_at,
            "ed2k": (video.downloader, video.torrent_hash, filename, str(path), size) in receipts,
        })
    rows.sort(key=lambda row: (row["status"] == "organized", row["name"].casefold(), row["downloader"]))
    return {"rows": rows[:100], "counts": dict(Counter(r["status"] for r in rows)),
            "warnings": warnings, "total": len(rows)}
