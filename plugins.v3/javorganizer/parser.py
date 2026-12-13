"""JAV number extraction, normalization, and feature suffix parsing."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple

from .models import ParsedFile
from .file_filter import DEFAULT_EXTENSIONS, FileFilter

VIDEO_EXTS = frozenset("." + ext for ext in DEFAULT_EXTENSIONS)

# Patterns that strongly indicate non-JAV regular TV/movies
NON_JAV_RE = re.compile(
    r"(?:^|[.\s_\-\[])(S\d{1,2}E\d{1,4}|Season\s*\d+|EP\d{2,4}|WEB-DL|HDR10|DV\.H265|"
    r"HDTV|1080i|720i|FIFA|World\.?Cup|Championship|Super\.?League)(?:[.\s_\-\]]|$)",
    re.IGNORECASE,
)

BLURAY_RE = re.compile(r"(?:^|[.\s_\-\[])(BluRay|BDRip|REMUX)(?:[.\s_\-\]]|$)", re.IGNORECASE)

# Common noise words & domain prefixes to strip before parsing
NOISE_RE = re.compile(
    r"(?:[a-z0-9.-]+\.(?:com|net|org|la|me|tv|cc|io|xyz|club|info)[@\-_\s]*|"
    r"hhd800\.com@|javdb\.com@|www\.98t\.la@|98t\.la@|sis001@|18p2p@|\[Thz\.la\]|\[98t\.la\]|\[44x\.me\]|"
    r"zigou(?=[a-z]{2,6}-\d{2,5})|(?<![A-Z0-9])REMUX(?![A-Z0-9])|"
    r"1080p|2160p|720p|480p|x264|x265|h\.?264|h\.?265|hevc|aac|flac|BluRay|BDRip|restored_wm|restored|(?<![A-Z0-9])wm(?![A-Z0-9])|uncensored_leaked)",
    re.IGNORECASE,
)

# Uncensored studio prefixes / formats
FC2_RE = re.compile(r"(?:^|[^A-Z0-9])FC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})(?:[^0-9]|$)", re.IGNORECASE)
PONDO_CARIB_RE = re.compile(r"(?:^|[^A-Z0-9])(\d{6}[-_]\d{2,3})(?:[^0-9]|$)")
HEYZO_RE = re.compile(r"(?:^|[^A-Z0-9])HEYZO[-_\s]*(\d{4})(?:[^0-9]|$)", re.IGNORECASE)
TOKYOHOT_RE = re.compile(r"(?:^|[^A-Z0-9])(n\d{4}|k\d{4})(?:[^0-9]|$)", re.IGNORECASE)
AMATEUR_NUM_RE = re.compile(
    r"(?:^|[^A-Z0-9])(\d{3,4}[A-Z]{2,6})[-_\s]?(\d{2,5})(?:[^0-9]|$)",
    re.IGNORECASE,
)
# Standard JAV: 2-6 letters + optional hyphen/space + 2-5 digits (+ optional trailing letter like A/B)
# Exclude common false positives like H264, H265, MP4, MKV, X264, X265, AV1, AAC, DTS, ISO, AC3
STANDARD_RE = re.compile(
    r"(?:^|[^A-Z0-9])([A-Z]{2,6})[-_\s]?(\d{2,5})(?=[^0-9]|$)",
    re.IGNORECASE,
)
T28_RE = re.compile(r"(?:^|[^A-Z0-9])(T28|S2M|T38|3DSVR)[-_]?(\d{3,4})(?:[^0-9]|$)", re.IGNORECASE)
DMM_CID_RE = re.compile(r"(?:^|[^A-Z0-9])(?:\d{1,2})?([a-z]{2,6})00(\d{3,4})(?:hhb|hmb|e)?(?=$|[^A-Z0-9])", re.IGNORECASE)

FALSE_PREFIXES = {
    "H264", "H265", "X264", "X265", "MPEG", "HEVC", "XVID", "DIVX", "FLAC", "AC3",
    "DTS", "AAC", "MP3", "MP4", "MKV", "AVI", "WMV", "MOV", "ISO", "DVD", "BD",
    "WEB", "UHD", "HDR", "SDR", "FPS", "BIT", "CH", "EP", "SP", "CD", "DISC",
    "PART", "VER", "WIN", "MAC", "IOS", "RGB", "YUV", "AVC", "AV", "HD", "SD", "FHD",
    "CCTV", "HDTV", "UHDTV", "FIFA", "UEFA", "NBA", "NFL", "BTV",
}

UNCENSORED_BRANDS = ("1PONDO", "CARIB", "HEYZO", "10MUSUME", "PACO", "TOKYOHOT", "TOKYO-HOT", "KIN8", "MESUBUTA")

DOMESTIC_PREFIX_BRANDS = {
    # 麻豆传媒 / 爱神 / 蜜桃等
    **{k: "麻豆传媒" for k in ("MD", "MDX", "MDXS", "MKY", "MSD", "MCY", "MDSR", "MHG", "MDHG", "MDWP", "MDAG", "MDCM", "MPG", "MMZ", "MDCN", "MDL", "MSM", "MTVQ", "BLX", "EMX", "SZL")},
    "RS": "红斯传媒",
    "HPP": "麻豆传媒",
    # 天美传媒
    **{k: "天美传媒" for k in ("TM", "TMW", "TMG", "TMY", "TMQ", "TMBC", "TMP", "TMTC", "TMXL")},
    # 91制片厂
    **{k: "91制片厂" for k in ("91CM", "91KCM", "91BCM", "91YCM", "91MS", "91FHT")},
    # 果冻传媒
    "GDCM": "果冻传媒",
    # 星空无限传媒
    **{k: "星空无限传媒" for k in ("XK", "XKTC", "XKQP", "XKG", "XKCY", "XKTV", "XKVP", "XKTY", "XKCC", "XKK9")},
    # 蜜桃传媒
    **{k: "蜜桃传媒" for k in ("PM", "PMC", "PMX", "PME", "PMTC", "PMFC")},
    # 精东影业
    **{k: "精东影业" for k in ("JD", "JDXYX", "JDSY", "JDYA", "JDYG", "JDTY", "JDKR", "JDMY", "JDSYN")},
    # 皇家华人
    **{k: "皇家华人" for k in ("RAS", "HJ", "RASS", "RATW")},
    # 糖心Vlog / 爱豆 / 大象 / 葫芦 / 香蕉 / 兔子 / 扣扣 / 杏吧
    "TX": "糖心Vlog",
    "LY": "乐播传媒",
    "QX": "千禧传媒",
    **{k: "爱豆传媒" for k in ("ID", "IDG", "ID5")},
    **{k: "大象传媒" for k in ("DA", "DX", "DY")},
    "HLW": "葫芦影业",
    "XJX": "香蕉视频",
    "TZ": "兔子先生",
    "QQCM": "扣扣传媒",
    **{k: "杏吧传媒" for k in ("XB", "SXY")},
}

_DOMESTIC_PREFIX_ALT = "|".join(sorted(DOMESTIC_PREFIX_BRANDS.keys(), key=len, reverse=True))
DOMESTIC_RE = re.compile(
    rf"(?:^|[^A-Z0-9])({_DOMESTIC_PREFIX_ALT})[-_\s]?(\d{{2,5}}(?:[-_\s]?(?:EP|AV)\d{{1,3}}|-\d{{1,2}})?|\d{{1,2}}-EP\d{{1,3}})(?:[^0-9A-Z]|$)",
    re.IGNORECASE,
)


def lookup_domestic_brand(number: str) -> str:
    prefix = number.upper().split("-", 1)[0]
    return DOMESTIC_PREFIX_BRANDS.get(prefix, "其他国产")


def is_video_file(path: str | Path, extensions=VIDEO_EXTS) -> bool:
    return PurePosixPath(str(path).replace("\\", "/")).suffix.lower() in extensions


def detect_crack_model(text: str) -> str:
    """Detect AI decensor/crack model tag from filename or torrent metadata."""
    if not text:
        return ""
    upper = text.upper()
    patterns = (
        ("LTX", r"(?:^|[-_.\s\[\(【·•/])(?:LTX|JASNA)(?:[-_.\s\]\)】·•/]|模型|破解|$)"),
        ("TECO", r"(?:^|[-_.\s\[\(【·•/])TECO(?:GAN)?(?:[-_.\s\]\)】·•/]|模型|破解|$)"),
        ("TGP", r"(?:^|[-_.\s\[\(【·•/])(?:TGP|TG[-_]?PLUS)(?:[-_.\s\]\)】·•/]|模型|破解|$)"),
        ("LADEN", r"(?:^|[-_.\s\[\(【·•/])LADE[N]?(?:[-_.\s\]\)】·•/]|模型|破解|$)"),
        ("DCP", r"(?:^|[-_.\s\[\(【·•/])(?:DEEPCREAM|DCP)(?:[-_.\s\]\)】·•/]|模型|破解|$)"),
        ("JP", r"(?:^|[-_.\s\[\(【·•/])JAVPLAYER(?:[-_.\s\]\)】·•/]|模型|破解|$)"),
    )
    for name, pat in patterns:
        if re.search(pat, upper):
            return name
    if any(k in upper for k in ("AI破解", "AI去码", "AI去馬", "AI解码", "AI解碼", "AI无码", "AI無碼")):
        return "AI"
    return ""


def _extract_features(text: str, category: str, number: str = "", stem: str = "", *,
                      file_filter: Optional[FileFilter] = None, keyword_text: str = "") -> Tuple[List[str], str, bool, bool, bool, bool, str, bool, bool, bool]:
    upper = text.upper()
    has_sub = False
    is_cracked = False
    crack_model = detect_crack_model(upper)
    if file_filter and file_filter.is_ltx(keyword_text):
        crack_model = "LTX"
    is_ltx = crack_model == "LTX"
    is_uncensored = category in ("uncensored", "fc2")
    is_leak = False
    is_4k = False
    is_8k = False
    tokens: List[str] = []

    # 1. Leak (无码流出)
    if any(k in upper for k in ("流出", "LEAK", "LEAKED")):
        is_leak = True
        is_uncensored = False

    # 2. AI Crack model (LTX, TECO, TGP, LADEN, DCP, JP, AI)
    if crack_model:
        is_cracked = True
        is_uncensored = False

    # 3. Cracked (无码破解: -UC / -U / 破解 / CRACKED)
    if re.search(r"[-_.\s\[]UC(?:[-_.\s\]]|$)", upper):
        has_sub = True
        is_cracked = True
        is_uncensored = False
        if not is_ltx:
            tokens.append("UC")
    else:
        if (file_filter and file_filter.is_cracked(keyword_text)) or re.search(r"[-_.\s\[]U(?:[-_.\s\]]|$)", upper) or any(
            k in upper for k in ("破解", "CRACKED")
        ):
            is_cracked = True
            is_uncensored = False
        elif any(k in upper for k in ("UNCENSORED", "无码", "無碼")) and not is_leak and not crack_model:
            is_uncensored = True

        if re.search(r"[-_.\s\[]C(?:[-_.\s\]]|$)", upper) or any(
            k in upper for k in ("CHINESE", "CHS", "CHT", "中字", "中文", "SUB")
        ):
            has_sub = True

    if any(k in upper for k in ("8K", "4320P")):
        is_8k = True
    elif any(k in upper for k in ("4K", "2160P")):
        is_4k = True

    # Build canonical tokens if not already -UC
    if not tokens:
        if is_leak:
            tokens.append("流出")
        elif is_ltx:
            tokens.append("LTX")
        elif is_cracked and has_sub:
            tokens.append("UC")
        elif is_cracked:
            tokens.append("U")
        if has_sub and "UC" not in tokens:
            tokens.append("C")
        if is_8k:
            tokens.append("8K")
        elif is_4k:
            tokens.append("4K")
    else:
        if is_leak:
            tokens.append("流出")
        if is_8k:
            tokens.append("8K")
        elif is_4k:
            tokens.append("4K")

    # Part suffix (-CD1, -CD2, -part1)
    part_suffix = ""
    pm = re.search(r"[-_.\s]?(?:CD|PART|DISC)[-_.\s]?(\d{1,2})(?:[^0-9]|$)", upper)
    if pm:
        part_suffix = f"-CD{int(pm.group(1))}"
    elif number and stem:
        number_pattern = r"[-_\s]*".join(re.escape(part) for part in re.split(r"[-_\s]+", number))
        m_num = re.search(r"(?:^|[^A-Z0-9])" + number_pattern, stem, re.IGNORECASE)
        if m_num:
            pm = re.match(
                r"^[-_.\s]+([1-9])(?=$|[-_.\s]+(?:$|(?:4K|8K|UHD|FHD|HD|VR|C|U|UC|LTX|JASNA|CH[ST]?|SUB|1080P|2160P|4320P|X26[45]|HEVC|H26[45]|RESTORED|UNCENSORED|LEAK)\b))",
                stem[m_num.end():], re.IGNORECASE,
            )
            if pm:
                part_suffix = f"-CD{pm.group(1)}"

    return tokens, part_suffix, has_sub, is_uncensored, is_cracked, is_ltx, crack_model, is_leak, is_4k, is_8k


def extract_number(text: str) -> Optional[Tuple[str, str]]:
    """
    Extract (normalized_number, category) from a filename or title.
    Returns None if it looks like a regular movie/TV show or has no valid JAV ID.
    """
    if not text:
        return None
    if NON_JAV_RE.search(text):
        return None

    cleaned = NOISE_RE.sub(" ", text)
    cleaned = re.sub(
        r"(?:^|[^0-9])(?:19|20)\d{2}[-./]\d{2}[-./]\d{2}(?=[A-Z]{2,6}-\d{2,5})",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?<![A-Z0-9])\d(?!DSVR[-_\s])(?=[A-Z]{2,6}-\d{2,5}(?:[^0-9]|$))",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    if BLURAY_RE.search(text):
        # Allow BluRay/BDRip/REMUX JAV releases only when an explicit hyphenated JAV ID is present
        m_br = re.search(r"(?:^|[^A-Z0-9])(?:\d{3,4})?([A-Z]{2,6})-\d{2,5}(?:[^0-9]|$)", cleaned, re.IGNORECASE)
        if not m_br or m_br.group(1).upper() in FALSE_PREFIXES:
            return None

    # 0. Domestic / Chinese AV (Madou, Tianmei, 91CM, Xingkong, etc.)
    m = DOMESTIC_RE.search(cleaned)
    if m:
        prefix = m.group(1).upper()
        digits = re.sub(r"[-_\s]+", "-", m.group(2).upper()).strip("-")
        if not (prefix == "ID" and detect_crack_model(text)):
            return f"{prefix}-{digits}", "domestic"

    # 1. FC2
    m = FC2_RE.search(cleaned)
    if m:
        return f"FC2-PPV-{m.group(1)}", "fc2"

    # 2. HEYZO
    m = HEYZO_RE.search(cleaned)
    if m:
        return f"HEYZO-{m.group(1)}", "uncensored"

    # 3. 1pondo / Caribbeancom / 10musume / Pacopacomama (6 digits + _/- + 2-3 digits)
    m = PONDO_CARIB_RE.search(cleaned)
    if m:
        num = m.group(1)
        return num, "uncensored"

    # 4. T28 / S2M / T38
    m = T28_RE.search(cleaned)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}", "censored"

    # 5. Amateur numeric-prefix (e.g. 259LUXU-1234, 300MIUM-888, 200GANA-2500)
    m = AMATEUR_NUM_RE.search(cleaned)
    if m:
        prefix = m.group(1).upper()
        digits = m.group(2)
        return f"{prefix}-{digits}", "amateur"

    # 6. Standard JAV
    for m in STANDARD_RE.finditer(cleaned):
        prefix = m.group(1).upper()
        digits = m.group(2)
        if prefix in FALSE_PREFIXES:
            continue
        if f"{prefix}{digits}" in FALSE_PREFIXES:
            continue
        # Avoid matching pure year-like or resolution fragments like 1080p
        if len(prefix) == 2 and prefix in {"HD", "SD", "TV", "CD", "PC"}:
            continue
        if len(digits) == 4 and digits.startswith(("19", "20")) and prefix in {"IN", "ON", "AT", "OF", "TO", "BY"}:
            continue
        cat = "uncensored" if any(b in text.upper() for b in UNCENSORED_BRANDS) else "censored"
        if prefix in {"SIRO", "LUXU", "MIUM", "MAAN", "NTK", "GANA", "ARA", "ORE", "JAC", "SHN"}:
            cat = "amateur"
        return f"{prefix}-{digits}", cat

    # 7. DMM CID format (e.g. 1start00477hhb -> START-477, 41bndv00388 -> BNDV-388)
    for m in DMM_CID_RE.finditer(cleaned):
        prefix = m.group(1).upper()
        digits = m.group(2)
        if prefix in FALSE_PREFIXES:
            continue
        return f"{prefix}-{digits}", "censored"

    # 8. Tokyo-Hot
    if "TOKYO" in text.upper() or "TOKYOHOT" in text.upper():
        m = TOKYOHOT_RE.search(cleaned)
        if m:
            return m.group(1).lower(), "uncensored"

    return None


def parse_file(file_path: str | Path, extra_context: str = "", *, file_filter: Optional[FileFilter] = None) -> Optional[ParsedFile]:
    """Parse a file path (and optional parent folder / title context) into ParsedFile."""
    path = str(file_path).replace("\\", "/")
    p = PurePosixPath(path)
    stem = p.stem
    ext = p.suffix or ".mp4"

    # Try filename stem first, then parent folder name, then extra_context
    clean = file_filter.clean if file_filter else lambda text: text
    parent, extra = clean(p.parent.name), clean(extra_context)
    cleaned_stem = clean(stem)
    found = extract_number(cleaned_stem) or extract_number(parent) or extract_number(extra)
    if not found:
        return None

    number, category = found
    brand = lookup_domestic_brand(number) if category == "domestic" else ""
    (
        tokens,
        part_suffix,
        has_sub,
        is_uncensored,
        is_cracked,
        is_ltx,
        crack_model,
        is_leak,
        is_4k,
        is_8k,
    ) = _extract_features(f"{cleaned_stem} {parent} {extra}", category, number, stem,
                          file_filter=file_filter, keyword_text=f"{path} {extra_context}")

    return ParsedFile(
        raw_name=p.name,
        number=number,
        category=category,
        brand=brand,
        suffix_tokens=tokens,
        part_suffix=part_suffix,
        has_chinese_sub=has_sub,
        is_uncensored=is_uncensored,
        is_cracked=is_cracked,
        is_ltx=is_ltx,
        crack_model=crack_model,
        is_leak=is_leak,
        is_4k=is_4k,
        is_8k=is_8k,
        ext=ext,
    )
