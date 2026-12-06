"""Standard eMule eD2k hashing, without invoking external programs."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

PART_SIZE = 9_728_000
VIDEO_EXTENSIONS = frozenset({
    ".3g2", ".3gp", ".asf", ".avi", ".divx", ".f4v", ".flv", ".m2t", ".m2ts",
    ".m4v", ".mkv", ".mov", ".mp4", ".mpe", ".mpeg", ".mpg", ".mts", ".ogv",
    ".rm", ".rmvb", ".tp", ".trp", ".ts", ".vob", ".webm", ".wmv",
})


def parse_extensions(raw):
    if not isinstance(raw, str) or not raw.strip():
        return VIDEO_EXTENSIONS
    parts = (part.strip().lower().removeprefix(".") for part in raw.split(","))
    return frozenset("." + part for part in parts if re.fullmatch(r"[a-z0-9][a-z0-9_+-]{0,31}", part))


def matches_extension(path, extensions=VIDEO_EXTENSIONS):
    return Path(path).suffix.lower() in extensions


def _md4():
    try:
        return hashlib.new("md4", usedforsecurity=False)
    except ValueError:
        from Crypto.Hash import MD4
        return MD4.new()


def _digest(data):
    digest = _md4()
    digest.update(data)
    return digest.digest()


def hash_stream(stream, size, cancelled=lambda: False, progress=lambda _: None):
    """Read fixed parts; an exact part multiple includes the empty final part."""
    remaining = size
    result = _md4()
    if size < PART_SIZE:
        data = stream.read(size)
        if len(data) != size:
            raise OSError("Incomplete file read")
        result.update(data)
        progress(size)
    else:
        while remaining >= PART_SIZE:
            if cancelled():
                raise InterruptedError("Cancelled")
            chunk = stream.read(PART_SIZE)
            if len(chunk) != PART_SIZE:
                raise OSError("Incomplete file read")
            result.update(_digest(chunk))
            remaining -= PART_SIZE
            progress(size - remaining)
        tail = stream.read(remaining)
        if len(tail) != remaining:
            raise OSError("Incomplete file read")
        result.update(_digest(tail))
        progress(size)
    if cancelled():
        raise InterruptedError("Cancelled")
    return result.hexdigest()


def absolute_path(raw):
    if not isinstance(raw, str) or not 0 < len(raw) <= 4096 or any(ord(c) < 32 for c in raw):
        raise ValueError("请提供有效的本地绝对路径。")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("请提供有效的本地绝对路径。")
    return path


def matching_root(path, roots):
    for root in roots:
        if path.is_relative_to(root):
            return root
    raise ValueError("文件不在允许读取的目录内。")


def checked_path(raw, roots=None, *, directory=False, extensions=VIDEO_EXTENSIONS):
    path = absolute_path(raw)
    if roots:
        matching_root(path, roots)
    resolved = path.resolve(strict=True)
    if resolved != path or path.is_symlink():
        raise ValueError("不支持符号链接或跳转目录。")
    if directory:
        if not path.is_dir():
            raise ValueError("不是本地目录。")
    elif not matches_extension(path, extensions) or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("只能为匹配扩展名的普通文件生成 eD2k。")
    return path


@contextmanager
def _open_regular(path):
    file_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(path.anchor, dir_flags)
        try:
            for part in path.parts[1:-1]:
                child = os.open(part, dir_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            descriptor = os.open(path.name, file_flags | os.O_NOFOLLOW, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        descriptor = os.open(path, file_flags)
    with os.fdopen(descriptor, "rb") as stream:
        yield stream


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def file_stamp(raw, roots=None, *, extensions=VIDEO_EXTENSIONS):
    path = checked_path(raw, roots, extensions=extensions)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Not a regular file")
    return f"{info.st_size}:{info.st_mtime_ns}"


def _same_file(left, right, *, cross_view=False):
    return _identity(left) == _identity(right) and (
        (cross_view and os.name == "nt") or left.st_ctime_ns == right.st_ctime_ns
    )


def file_link(raw, roots=None, cancelled=lambda: False, progress=lambda _: None, *, extensions=VIDEO_EXTENSIONS):
    path = checked_path(raw, roots, extensions=extensions)
    before = path.lstat()
    with _open_regular(path) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not _same_file(opened, before, cross_view=True):
            raise OSError("File changed before hashing")
        digest = hash_stream(stream, opened.st_size, cancelled, progress)
        if (not _same_file(os.fstat(stream.fileno()), opened) or
                not _same_file(checked_path(raw, roots, extensions=extensions).lstat(), before)):
            raise OSError("File changed during hashing")
    return path.name, f"ed2k://|file|{quote(path.name, safe='')}|{opened.st_size}|{digest}|/"
