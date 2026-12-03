"""Resolve the configured media library and render its relative naming rules."""
from __future__ import annotations

import posixpath
import re
from typing import Optional

from .models import JavMetadata, ParsedFile
from .naming import build_named_paths

DEFAULT_TARGET_ROOT = "/云下载"


def normalize_library_root(root: str) -> str:
    value = (root or DEFAULT_TARGET_ROOT).strip().replace("\\", "/")
    if re.match(r"^[a-zA-Z]:/", value):
        return value[:2] + posixpath.normpath("/" + value[2:].lstrip("/"))
    if value.startswith("//") and not value.startswith("///"):
        return posixpath.normpath(value)
    return posixpath.normpath("/" + value.lstrip("/"))


def build_target_paths(
    parsed: ParsedFile,
    default_root: str = DEFAULT_TARGET_ROOT,
    meta: Optional[JavMetadata] = None,
    library_root: Optional[str] = None,
    naming: Optional[dict] = None,
) -> tuple[str, str, str]:
    """Return the folder, file and rename path (relative when inside MoviePilot's library root)."""
    root = normalize_library_root(default_root)
    folder, file = build_named_paths(parsed, meta, naming or {}, root)
    prefix = normalize_library_root(library_root).rstrip("/") + "/" if library_root else ""
    return folder, file, file[len(prefix):] if prefix and file.startswith(prefix) else file
