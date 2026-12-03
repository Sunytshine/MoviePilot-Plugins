"""Configurable input filters used for discovery and filename recognition."""
from __future__ import annotations

import math
import re
from pathlib import PurePosixPath

DEFAULT_EXTENSIONS = ("mp4", "avi", "rmvb", "wmv", "mov", "mkv", "webm", "iso", "mpg", "m4v", "ts", "flv", "strm", "vob", "m2ts")
DEFAULT_NOISE = ("2048论坛@fun2048.com", "1080p", "720p", "22-sht.me", "-HD", "bbs2048.org@",
                 "hhd800.com@", "icao.me@", "hhb_000", "[456k.me]", "[ThZu.Cc]", "_U3C3", "-hhb")
MIB = 1024 * 1024

FILE_FILTER_DEFAULTS = {
    "file_min_size_mb": 100,
    "file_extensions": DEFAULT_EXTENSIONS,
    "file_name_blacklist": (),
    "file_name_noise": DEFAULT_NOISE,
    "file_crack_keywords": ("uncensored", "破解"),
    "file_ltx_keywords": ("LTX",),
}


def _entries(value):
    if isinstance(value, str):
        return tuple(x.strip() for x in value.splitlines() if x.strip())
    if isinstance(value, (list, tuple)):
        return tuple(x.strip() for x in value if isinstance(x, str) and x.strip())
    return ()


def _noise_patterns(entries):
    patterns = []
    for rule in entries:
        try:
            pat = rule[2:] if rule.startswith("r:") else re.escape(rule)
            if pat:
                patterns.append(re.compile(pat, re.IGNORECASE))
        except re.error:
            # A malformed rule should not disable the remaining filters.
            continue
    return tuple(patterns)


class FileFilter:
    def __init__(self, config=None):
        config = config or {}
        try:
            size = float(config.get("file_min_size_mb", FILE_FILTER_DEFAULTS["file_min_size_mb"]))
            self.min_bytes = int(size * MIB) if math.isfinite(size * MIB) and size > 0 else 0
        except (TypeError, ValueError, OverflowError):
            self.min_bytes = 0
        self.extensions = frozenset(
            "." + item.lower().lstrip(".") for item in self._items(config, "file_extensions")
            if re.fullmatch(r"\.?[a-zA-Z0-9]{1,12}", item)
        )
        self.blacklist = tuple(s.casefold() for s in self._items(config, "file_name_blacklist"))
        self.noise = _noise_patterns(self._items(config, "file_name_noise"))
        self.crack_keywords = tuple(s.casefold() for s in self._items(config, "file_crack_keywords"))
        self.ltx_keywords = tuple(s.casefold() for s in self._items(config, "file_ltx_keywords"))

    @staticmethod
    def _items(config, name):
        return _entries(config.get(name, FILE_FILTER_DEFAULTS[name]))

    @staticmethod
    def filename(path):
        return PurePosixPath(str(path).replace("\\", "/")).name

    def accepts_name(self, path):
        name = self.filename(path)
        return (PurePosixPath(name).suffix.lower() in self.extensions
                and not any(word in name.casefold() for word in self.blacklist))

    def accepts(self, path, size=None):
        if not self.accepts_name(path):
            return False
        if not self.min_bytes or size is None or PurePosixPath(self.filename(path)).suffix.lower() == ".strm":
            return True
        try:
            return int(size) >= self.min_bytes
        except (TypeError, ValueError, OverflowError):
            return True

    def denied_name(self, name):
        return any(word in self.filename(name).casefold() for word in self.blacklist)

    def clean(self, text):
        for pattern in self.noise:
            text = pattern.sub(" ", text)
        return text.strip()

    def is_ltx(self, text):
        lower = text.casefold()
        return any(word in lower for word in self.ltx_keywords)

    def is_cracked(self, text):
        lower = text.casefold()
        return any(word in lower for word in self.crack_keywords)
