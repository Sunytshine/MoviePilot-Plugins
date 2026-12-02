"""Data models for JavOrganizer."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


@dataclass
class ParsedFile:
    """Parsed JAV file identity and feature flags."""

    raw_name: str
    number: str
    category: str = "censored"  # censored | uncensored | amateur | fc2 | domestic
    brand: str = ""  # domestic studio/brand name, e.g. 麻豆传媒
    suffix_tokens: List[str] = field(default_factory=list)
    part_suffix: str = ""  # e.g. -CD1, -CD2
    has_chinese_sub: bool = False
    is_uncensored: bool = False
    is_cracked: bool = False
    is_ltx: bool = False
    crack_model: str = ""
    is_leak: bool = False
    is_4k: bool = False
    is_8k: bool = False
    ext: str = ".mp4"

    @property
    def canonical_suffix(self) -> str:
        """Build preserved suffix string, e.g. '-UC', '-LTX', '-LTX-C', '-C', '-U', '-流出'."""
        if self.suffix_tokens:
            joined = "-".join(self.suffix_tokens)
            return f"-{joined}{self.part_suffix}"
        if self.is_leak and self.has_chinese_sub:
            return f"-流出-C{self.part_suffix}"
        if self.is_leak:
            return f"-流出{self.part_suffix}"
        if self.is_ltx and self.has_chinese_sub:
            return f"-LTX-C{self.part_suffix}"
        if self.is_ltx:
            return f"-LTX{self.part_suffix}"
        if self.is_cracked and self.has_chinese_sub:
            return f"-UC{self.part_suffix}"
        if self.is_cracked:
            return f"-U{self.part_suffix}"
        if self.has_chinese_sub:
            return f"-C{self.part_suffix}"
        return self.part_suffix

    @property
    def output_stem(self) -> str:
        """Final filename stem preserving feature suffixes, e.g. START-663-UC."""
        return f"{self.number}{self.canonical_suffix}"

    def get_watermark_badges(self, use_crack_model_badge: bool = True) -> List[str]:
        """Badges to render on artwork, optionally using specific crack model name (LTX/TECO/etc.)."""
        badges: List[str] = []
        if self.has_chinese_sub:
            badges.append("中字")
        if self.is_leak:
            badges.append("流出")
        elif self.is_cracked:
            model_name = (self.crack_model or ("LTX" if self.is_ltx else "")).strip()
            badges.append(model_name if (use_crack_model_badge and model_name) else "破解")
        elif self.is_uncensored:
            badges.append("无码")
        if self.is_8k:
            badges.append("8K")
        elif self.is_4k:
            badges.append("4K")
        return badges

    @property
    def watermark_badges(self) -> List[str]:
        """Badges to render on artwork."""
        return self.get_watermark_badges(use_crack_model_badge=True)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ActorInfo:
    name: str
    thumb: str = ""
    role: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class JavMetadata:
    """Aggregated metadata for a JAV release."""

    number: str
    title: str = ""
    original_title: str = ""
    title_zh: str = ""
    plot: str = ""
    plot_zh: str = ""
    release_date: str = ""  # YYYY-MM-DD
    year: str = ""
    runtime: int = 0  # minutes
    director: str = ""
    studio: str = ""
    maker: str = ""
    label: str = ""
    series: str = ""
    rating: float = 0.0  # normalized 0-10
    votes: int = 0
    actors: List[ActorInfo] = field(default_factory=list)
    genres: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    cover_url: str = ""  # landscape fanart
    poster_url: str = ""  # official vertical poster if available
    sample_images: List[str] = field(default_factory=list)
    source: str = ""
    source_url: str = ""
    sources_used: List[str] = field(default_factory=list)
    category: str = "censored"
    raw_snapshots: Dict[str, Any] = field(default_factory=dict)

    @property
    def display_title(self) -> str:
        return (self.title_zh or self.title or self.original_title or self.number).strip()

    @property
    def display_plot(self) -> str:
        return (self.plot_zh or self.plot or "").strip()

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["actors"] = [a.to_dict() if isinstance(a, ActorInfo) else a for a in self.actors]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "JavMetadata":
        actors_raw = data.get("actors") or []
        actors = [
            a if isinstance(a, ActorInfo) else ActorInfo(**a)
            for a in actors_raw
            if isinstance(a, (dict, ActorInfo))
        ]
        valid_fields = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in valid_fields and k != "actors"}
        return cls(actors=actors, **filtered)


@dataclass
class SubtitleResult:
    """Resolved subtitle file."""

    local_path: str
    ext: str = ".srt"
    language: str = "chs"
    source: str = ""
    translated: bool = False


@dataclass
class RoutingRule:
    """Feature-based 115 routing rule."""

    condition: str
    target_dir: str

