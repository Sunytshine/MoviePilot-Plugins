"""Multi-source JAV subtitle acquisition engine with precision scoring, new providers, and optional ffsubsync."""
from __future__ import annotations

import array
import hashlib
import io
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

try:
    from app.log import logger  # type: ignore
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("JavOrganizer")

from .models import ParsedFile, SubtitleResult
from .translator import Translator, to_simplified

SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub"}

_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_ASS_DIALOGUE_RE = re.compile(
    r"^Dialogue:\s*\d+\s*,\s*(\d+):(\d{2}):(\d{2})\.(\d{1,3})\s*,\s*(\d+):(\d{2}):(\d{2})\.(\d{1,3})\s*,",
    re.MULTILINE | re.IGNORECASE,
)


def _decode_bytes_to_utf8(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5", "shift_jis", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _is_chinese_text(text: str) -> bool:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text[:4000]))
    kana = len(re.findall(r"[\u3040-\u30ff]", text[:4000]))
    return cjk >= 15 and cjk > kana


def _number_matches_text(number: str, text: str) -> bool:
    """Strict boundary match so IPX-81 never falsely matches IPX-811."""
    if not number or not text:
        return False
    num = number.upper().strip()
    hay = text.upper()
    m = re.match(r"^([A-Z0-9-]+?)-(\d{2,7})$", num)
    if m and not num.startswith("FC2-"):
        prefix, digits = m.group(1), m.group(2)
        digits_unpadded = digits.lstrip("0") or digits
        pat = rf"(?<![A-Z0-9]){re.escape(prefix)}[-_\s]?0*{re.escape(digits_unpadded)}(?![0-9])"
        return bool(re.search(pat, hay))
    esc = re.escape(num).replace("-", r"[-_\s]?")
    pat = rf"(?<![A-Z0-9]){esc}(?![0-9])"
    return bool(re.search(pat, hay))


def _hms_to_sec(h: str, m: str, s: str, ms: str, centi: bool = False) -> float:
    frac = int(ms) / (100.0 if centi and len(ms) <= 2 else 1000.0)
    return int(h) * 3600 + int(m) * 60 + int(s) + frac


def _extract_sub_metrics(text: str, ext: str = ".srt") -> Dict[str, Any]:
    """Parse cue count, start/end timestamps, and Chinese presence."""
    starts: List[float] = []
    ends: List[float] = []
    if ext.lower() in (".ass", ".ssa") or "[Script Info]" in text[:800]:
        for m in _ASS_DIALOGUE_RE.finditer(text):
            starts.append(_hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4), centi=True))
            ends.append(_hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8), centi=True))
    if not ends:
        for m in _SRT_TIME_RE.finditer(text):
            starts.append(_hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4)))
            ends.append(_hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8)))
    cue_count = len(ends)
    first_sec = min(starts) if starts else 0.0
    last_sec = max(ends) if ends else 0.0
    return {
        "cue_count": cue_count,
        "first_sec": first_sec,
        "last_sec": last_sec,
        "is_chinese": _is_chinese_text(text),
        "is_valid": cue_count >= 15,
    }


def probe_video_duration_sec(video_path: Optional[Path]) -> Optional[float]:
    """Probe local video duration in seconds via ffprobe if available."""
    if not video_path or not isinstance(video_path, Path) or not video_path.exists() or not video_path.is_file():
        return None
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if res.returncode == 0 and res.stdout.strip():
            val = float(res.stdout.strip())
            return val if val > 0 else None
    except Exception:
        return None
    return None


def _score_candidate(
    parsed: Optional[ParsedFile],
    metrics: Dict[str, Any],
    candidate_name: str,
    expected_duration_sec: Optional[float] = None,
    source_bonus: float = 0.0,
) -> Optional[float]:
    """Score a decoded subtitle candidate; return None to hard-reject."""
    if not metrics.get("is_valid"):
        return None

    last_sec = float(metrics.get("last_sec") or 0.0)
    cue_count = int(metrics.get("cue_count") or 0)

    # Hard-reject severe duration mismatch (e.g., CD1 split-disc or trailer sub on a full movie)
    if expected_duration_sec and expected_duration_sec >= 1800 and last_sec > 0:
        ratio = last_sec / expected_duration_sec
        if ratio < 0.45 or ratio > 1.45:
            return None

    score = float(source_bonus)
    if metrics.get("is_chinese"):
        score += 30.0
    if cue_count >= 40:
        score += 10.0

    low_name = (candidate_name or "").lower()
    if parsed:
        if _number_matches_text(parsed.number, candidate_name):
            score += 25.0
        # Match release / crack version markers when present in candidate name
        if parsed.is_ltx and ("ltx" in low_name or "restored" in low_name):
            score += 15.0
        elif parsed.is_cracked and any(k in low_name for k in ("-uc", "-u", "cracked", "破解")):
            score += 10.0
        elif parsed.is_leak and any(k in low_name for k in ("leak", "流出")):
            score += 10.0

        # Split-disc consistency check
        disc_m = re.search(r"[-_.\s](cd|part|disc)[-_.\s]?(\d)", low_name)
        if parsed.part_suffix:
            want = re.search(r"(\d+)$", parsed.part_suffix)
            if want and disc_m:
                if disc_m.group(2) == want.group(1):
                    score += 15.0
                else:
                    score -= 50.0
            elif disc_m and not want:
                score -= 30.0
        elif disc_m:
            # Candidate is a single CD1/CD2 subtitle while movie appears unsplit
            score -= 25.0

    # Duration closeness up to +40 points
    if expected_duration_sec and expected_duration_sec >= 600 and last_sec > 0:
        diff_ratio = abs(expected_duration_sec - last_sec) / expected_duration_sec
        score += max(0.0, 40.0 * (1.0 - min(diff_ratio / 0.5, 1.0)))

    return score


def compute_xunlei_cid(file_path: Path) -> str:
    """Compute Thunder/Xunlei CID hash for exact video stream matching."""
    try:
        size = file_path.stat().st_size
        if size <= 0:
            return ""
        h = hashlib.sha1()
        with open(file_path, "rb") as f:
            if size < 0xF000:
                h.update(f.read())
            else:
                h.update(f.read(0x5000))
                f.seek(size // 3)
                h.update(f.read(0x5000))
                f.seek(size - 0x5000)
                h.update(f.read(0x5000))
        return h.hexdigest().upper()
    except Exception:
        return ""


def _extract_cue_intervals(text: str, ext: str = ".srt") -> List[Tuple[float, float]]:
    """Extract valid (start_sec, end_sec) cue intervals from SRT or ASS text."""
    intervals: List[Tuple[float, float]] = []
    if ext.lower() in (".ass", ".ssa") or "[Script Info]" in text[:800]:
        for m in _ASS_DIALOGUE_RE.finditer(text):
            st = _hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4), centi=True)
            ed = _hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8), centi=True)
            if 0.05 <= (ed - st) <= 30.0:
                intervals.append((st, ed))
    if not intervals:
        for m in _SRT_TIME_RE.finditer(text):
            st = _hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
            ed = _hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
            if 0.05 <= (ed - st) <= 30.0:
                intervals.append((st, ed))
    return intervals


def _format_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000.0)))
    h, rem = divmod(ms_total, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _format_ass_time(sec: float) -> str:
    cs_total = max(0, int(round(sec * 100.0)))
    h, rem = divmod(cs_total, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _shift_subtitle_text(text: str, ext: str, offset_sec: float) -> str:
    """Shift SRT or ASS dialogue timestamps by +offset_sec (clamped >= 0)."""
    if abs(offset_sec) < 1e-3:
        return text

    def _shift_pair(st: float, ed: float) -> Tuple[float, float]:
        dur = max(0.2, ed - st)
        nst = max(0.0, st + offset_sec)
        ned = max(nst + dur, ed + offset_sec)
        return nst, ned

    if ext.lower() in (".ass", ".ssa") or "[Script Info]" in text[:800]:
        ass_full = re.compile(
            r"^(Dialogue:\s*\d+\s*,\s*)(\d+):(\d{2}):(\d{2})\.(\d{1,3})(\s*,\s*)(\d+):(\d{2}):(\d{2})\.(\d{1,3})(\s*,)",
            re.MULTILINE | re.IGNORECASE,
        )

        def _rep_ass(m: re.Match) -> str:
            st = _hms_to_sec(m.group(2), m.group(3), m.group(4), m.group(5), centi=True)
            ed = _hms_to_sec(m.group(7), m.group(8), m.group(9), m.group(10), centi=True)
            nst, ned = _shift_pair(st, ed)
            return f"{m.group(1)}{_format_ass_time(nst)}{m.group(6)}{_format_ass_time(ned)}{m.group(11)}"

        return ass_full.sub(_rep_ass, text)

    def _rep_srt(m: re.Match) -> str:
        st = _hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        ed = _hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        nst, ned = _shift_pair(st, ed)
        return f"{_format_srt_time(nst)} --> {_format_srt_time(ned)}"

    return _SRT_TIME_RE.sub(_rep_srt, text)


def _extract_audio_speech_envelope(
    video_path: Path,
    frame_hz: int = 10,
    timeout: int = 120,
) -> Optional[List[float]]:
    """Stream bandpass-filtered speech envelope from local video via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("[JavOrganizer] 未检测到 ffmpeg，跳过音轨校轴")
        return None

    sample_rate = 8000
    samples_per_frame = sample_rate // frame_hz  # 800 samples = 100ms
    bytes_per_frame = samples_per_frame * 2      # s16le = 2 bytes
    chunk_bytes = bytes_per_frame * frame_hz * 10  # 10s chunks = 160KB

    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-af",
        "highpass=f=300,lowpass=f=3000",
        "-f",
        "s16le",
        "pipe:1",
    ]

    try:
        import numpy as np  # type: ignore
    except Exception:
        np = None

    env: List[float] = []
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        buf = b""
        while True:
            assert proc.stdout is not None
            chunk = proc.stdout.read(chunk_bytes)
            if not chunk:
                break
            buf += chunk
            usable = (len(buf) // bytes_per_frame) * bytes_per_frame
            if usable <= 0:
                continue
            block = buf[:usable]
            buf = buf[usable:]
            if np is not None:
                arr = np.frombuffer(block, dtype="<i2").astype(np.float32)
                frames = arr.reshape(-1, samples_per_frame)
                rms = np.sqrt(np.mean(frames * frames, axis=1))
                env.extend(np.log1p(rms).tolist())
            else:
                pcm = array.array("h")
                pcm.frombytes(block)
                for i in range(0, len(pcm), samples_per_frame):
                    seg = pcm[i : i + samples_per_frame]
                    rms = math.sqrt(sum(v * v for v in seg) / len(seg))
                    env.append(math.log1p(rms))
        proc.wait(timeout=timeout)
    except Exception as e:
        logger.warning(f"[JavOrganizer] 提取音轨包络失败 ({video_path.name}): {e}")
        if proc:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        return None
    return env if env else None


def _estimate_offset_sec(
    audio_env: List[float],
    cues: List[Tuple[float, float]],
    frame_hz: int = 10,
    max_offset_sec: int = 120,
) -> Optional[Tuple[float, float]]:
    """Estimate subtitle shift (seconds) to add to subtitle timestamps via cross-correlation."""
    n_audio = len(audio_env)
    if n_audio < 30 * frame_hz or len(cues) < 10:
        return None

    max_end_sec = max(ed for _, ed in cues)
    n_len = max(n_audio, int(math.ceil(max_end_sec * frame_hz)) + 1)
    max_lag = min(max_offset_sec * frame_hz, max(10, n_len // 2))

    try:
        import numpy as np  # type: ignore
    except Exception:
        np = None

    if np is not None:
        a_raw = np.zeros(n_len, dtype=np.float32)
        a_raw[:n_audio] = np.asarray(audio_env, dtype=np.float32)
        a_active = a_raw[:n_audio]
        med = float(np.median(a_active))
        mad = float(np.median(np.abs(a_active - med))) + 1e-6
        a_norm = np.zeros(n_len, dtype=np.float32)
        a_norm[:n_audio] = np.clip((a_active - med) / mad, 0.0, 5.0)
        a_norm[:n_audio] -= float(np.mean(a_norm[:n_audio]))

        s_arr = np.zeros(n_len, dtype=np.float32)
        for st, ed in cues:
            i0 = max(0, int(round(st * frame_hz)))
            i1 = min(n_len, int(math.ceil(ed * frame_hz)))
            if i1 > i0:
                s_arr[i0:i1] = 1.0
        s_nz = int(np.count_nonzero(s_arr))
        if s_nz < 10:
            return None
        s_end = min(n_len, max(n_audio, int(math.ceil(max_end_sec * frame_hz)) + 1))
        s_arr[:s_end] -= float(np.mean(s_arr[:s_end]))

        fft_len = 1 << ((2 * n_len + max_lag).bit_length())
        corr_full = np.fft.irfft(np.fft.rfft(a_norm, n=fft_len) * np.conj(np.fft.rfft(s_arr, n=fft_len)), n=fft_len)

        lags = np.arange(-max_lag, max_lag + 1)
        idx = np.where(lags >= 0, lags, fft_len + lags)
        vals = corr_full[idx]
        best_pos = int(np.argmax(vals))
        best_lag = int(lags[best_pos])
        best_corr = float(vals[best_pos])
        corr_zero = float(vals[max_lag])
        mean_v = float(np.mean(vals))
        std_v = float(np.std(vals)) + 1e-9
    else:
        # Pure-Python fallback (coarse-to-fine dot-product)
        s_raw = sorted(audio_env)
        med = s_raw[len(s_raw) // 2]
        devs = sorted(abs(x - med) for x in audio_env)
        mad = devs[len(devs) // 2] + 1e-6
        a_norm = [min(5.0, max(0.0, (x - med) / mad)) for x in audio_env]
        a_mean = sum(a_norm) / len(a_norm)
        a_norm = [x - a_mean for x in a_norm] + [0.0] * max(0, n_len - n_audio)

        s_arr = [0.0] * n_len
        for st, ed in cues:
            i0 = max(0, int(round(st * frame_hz)))
            i1 = min(n_len, int(math.ceil(ed * frame_hz)))
            for j in range(i0, i1):
                s_arr[j] = 1.0
        s_active = [i for i, v in enumerate(s_arr) if v > 0.0]
        if len(s_active) < 10:
            return None
        s_mean = len(s_active) / n_len
        s_arr = [v - s_mean for v in s_arr]

        def _dot(lag: int) -> float:
            if lag >= 0:
                limit = n_len - lag
                return sum(a_norm[t + lag] * s_arr[t] for t in range(limit))
            off = -lag
            limit = n_len - off
            return sum(a_norm[t] * s_arr[t + off] for t in range(limit))

        coarse = [(lag, _dot(lag)) for lag in range(-max_lag, max_lag + 1, frame_hz)]
        coarse.sort(key=lambda x: x[1], reverse=True)
        cand_vals: Dict[int, float] = {k: v for k, v in coarse}
        for top_lag, _ in coarse[:3]:
            for lag in range(max(-max_lag, top_lag - frame_hz), min(max_lag, top_lag + frame_hz) + 1):
                if lag not in cand_vals:
                    cand_vals[lag] = _dot(lag)
        best_lag, best_corr = max(cand_vals.items(), key=lambda x: x[1])
        corr_zero = cand_vals.get(0) or _dot(0)
        all_v = list(cand_vals.values())
        mean_v = sum(all_v) / len(all_v)
        std_v = math.sqrt(sum((v - mean_v) ** 2 for v in all_v) / len(all_v)) + 1e-9

    z_score = (best_corr - mean_v) / std_v
    offset_sec = best_lag / float(frame_hz)
    if z_score < 3.2 or abs(offset_sec) < 0.5:
        return None
    if corr_zero > 0 and best_corr <= corr_zero * 1.05:
        return None
    return round(offset_sec, 2), round(z_score, 2)


def sync_subtitle_with_ffsubsync(video_path: Path, sub_path: Path, timeout: int = 180) -> bool:
    """Align a local subtitle's timestamps to video speech via external ffsubsync or built-in ffmpeg+FFT aligner."""
    if not video_path or not video_path.exists() or not sub_path.exists():
        return False

    # 1. Prefer external ffsubsync binary if user happened to install it
    exe = shutil.which("ffsubsync") or shutil.which("ffs")
    cmd = [exe] if exe else []
    if not cmd:
        try:
            import importlib.util

            if importlib.util.find_spec("ffsubsync") is not None:
                cmd = [sys.executable, "-m", "ffsubsync"]
        except Exception:
            cmd = []

    if cmd:
        tmp_out = sub_path.with_name(f"{sub_path.stem}.synced{sub_path.suffix}")
        try:
            full_cmd = cmd + [
                str(video_path),
                "-i",
                str(sub_path),
                "-o",
                str(tmp_out),
                "--max-offset-seconds",
                "120",
            ]
            res = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 200:
                synced_text = _decode_bytes_to_utf8(tmp_out.read_bytes())
                if _extract_sub_metrics(synced_text, sub_path.suffix.lower()).get("is_valid"):
                    tmp_out.replace(sub_path)
                    logger.info(f"[JavOrganizer] 外部 ffsubsync 校轴完成: {sub_path.name}")
                    return True
        except Exception as e:
            logger.warning(f"[JavOrganizer] 外部 ffsubsync 异常 ({sub_path.name})，回退内置校轴: {e}")
        finally:
            if tmp_out.exists():
                try:
                    tmp_out.unlink()
                except Exception:
                    pass

    # 2. Zero-install built-in ffmpeg speech envelope + cross-correlation aligner
    ext = sub_path.suffix.lower()
    raw_text = _decode_bytes_to_utf8(sub_path.read_bytes())
    cues = _extract_cue_intervals(raw_text, ext)
    if len(cues) < 10:
        return False

    audio_env = _extract_audio_speech_envelope(video_path, frame_hz=10, timeout=min(timeout, 150))
    if not audio_env:
        return False

    est = _estimate_offset_sec(audio_env, cues, frame_hz=10, max_offset_sec=120)
    if not est:
        logger.info(f"[JavOrganizer] 内置音轨检测无需显著平移或置信度不足，保持原时间轴: {sub_path.name}")
        return False

    offset_sec, z_score = est
    shifted = _shift_subtitle_text(raw_text, ext, offset_sec)
    if shifted != raw_text:
        tmp_out = sub_path.with_name(f"{sub_path.stem}.builtin_sync{ext}")
        tmp_out.write_text(shifted, encoding="utf-8")
        tmp_out.replace(sub_path)
        logger.info(f"[JavOrganizer] 内置音轨校轴完成 ({sub_path.name}): 偏移 {offset_sec:+.2f}s (置信度 z={z_score:.2f})")
        return True
    return False


sync_subtitle_with_audio = sync_subtitle_with_ffsubsync


class SubtitleFinder:
    def __init__(
        self,
        local_sub_dir: str = "",
        enable_thunder: bool = True,
        enable_subtitlecat: bool = True,
        enable_opensubtitles: bool = False,
        opensubtitles_api_key: str = "",
        enable_subdl: bool = False,
        subdl_api_key: str = "",
        translate_foreign_sub: bool = False,
        skip_online_if_subbed: bool = True,
        enable_ffsubsync: bool = False,
        translator: Optional[Translator] = None,
        proxy: Optional[str] = None,
        use_mp_proxy: bool = True,
    ):
        self.local_sub_dir = (local_sub_dir or "").strip()
        self.enable_thunder = enable_thunder
        self.enable_subtitlecat = enable_subtitlecat
        self.enable_opensubtitles = enable_opensubtitles
        self.opensubtitles_api_key = (opensubtitles_api_key or "").strip()
        self.enable_subdl = enable_subdl
        self.subdl_api_key = (subdl_api_key or "").strip()
        self.translate_foreign_sub = translate_foreign_sub
        self.skip_online_if_subbed = skip_online_if_subbed
        self.enable_ffsubsync = enable_ffsubsync
        self.translator = translator
        self.proxies = self._resolve_proxies(proxy, use_mp_proxy)
        self._local_lib_index: Optional[Tuple[str, float, List[Path]]] = None

    @staticmethod
    def _resolve_proxies(proxy: Optional[str], use_mp_proxy: bool) -> Optional[Dict[str, str]]:
        p = (proxy or "").strip()
        if not p and use_mp_proxy:
            try:
                from app.core.config import settings  # type: ignore

                mp_proxy = getattr(settings, "PROXY_HOST", None) or getattr(settings, "PROXY", None)
                if isinstance(mp_proxy, dict):
                    return mp_proxy
                if isinstance(mp_proxy, str):
                    p = mp_proxy.strip()
            except Exception:
                pass
            if not p:
                p = os.environ.get("https_proxy") or os.environ.get("http_proxy") or ""
        if p:
            if not p.startswith("http"):
                p = f"http://{p}"
            return {"http": p, "https": p}
        return None

    @staticmethod
    def _score_sub_filename(name: str, number: str) -> int:
        low = name.lower()
        score = 0
        if _number_matches_text(number, name):
            score += 60
        elif number.lower() in low or number.lower().replace("-", "") in low:
            score += 30
        if any(k in low for k in (".chs", ".zh", "chi", "中字", "简体", "双语")):
            score += 30
        elif any(k in low for k in (".cht", "繁体")):
            score += 20
        if any(k in low for k in ("ltx", "restored")):
            score += 10
        if low.endswith(".ass"):
            score += 5
        elif low.endswith(".srt"):
            score += 4
        return score

    def _save_subtitle(
        self,
        out_dir: Path,
        stem: str,
        text: str,
        ext: str,
        lang: str,
        source: str,
        translated: bool = False,
        synced: bool = False,
    ) -> SubtitleResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{stem}.{lang}{ext}"
        out_path.write_text(text, encoding="utf-8")
        return SubtitleResult(
            local_path=str(out_path),
            ext=ext,
            language=lang,
            source=source,
            translated=translated,
            synced=synced,
        )

    def _get_local_lib_files(self) -> List[Path]:
        if not self.local_sub_dir or not os.path.isdir(self.local_sub_dir):
            return []
        try:
            mtime = os.path.getmtime(self.local_sub_dir)
        except Exception:
            mtime = 0.0
        if self._local_lib_index and self._local_lib_index[0] == self.local_sub_dir and self._local_lib_index[1] == mtime:
            return self._local_lib_index[2]
        files_found: List[Path] = []
        for root, _, files in os.walk(self.local_sub_dir):
            for fn in files:
                if Path(fn).suffix.lower() in SUB_EXTS:
                    files_found.append(Path(root) / fn)
        self._local_lib_index = (self.local_sub_dir, mtime, files_found)
        return files_found

    def _from_local_sibling(self, source_video: Path, out_dir: Path, stem: str, number: str) -> Optional[SubtitleResult]:
        if not source_video.parent.exists():
            return None
        candidates: List[Tuple[int, Path]] = []
        for item in source_video.parent.iterdir():
            if item.is_file() and item.suffix.lower() in SUB_EXTS:
                candidates.append((self._score_sub_filename(item.name, number), item))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        best = candidates[0][1]
        text = _decode_bytes_to_utf8(best.read_bytes())
        lang = "chs" if _is_chinese_text(text) else "und"
        return self._save_subtitle(out_dir, stem, text, best.suffix.lower(), lang, "local_sibling")

    def _from_local_library(
        self,
        out_dir: Path,
        stem: str,
        number: str,
        parsed: Optional[ParsedFile] = None,
        expected_duration_sec: Optional[float] = None,
    ) -> Optional[SubtitleResult]:
        lib_files = self._get_local_lib_files()
        if not lib_files:
            return None
        matches: List[Tuple[int, Path]] = []
        for p in lib_files:
            if _number_matches_text(number, p.name) or _number_matches_text(number, p.parent.name):
                matches.append((self._score_sub_filename(p.name, number), p))
        if not matches:
            return None
        matches.sort(key=lambda x: x[0], reverse=True)

        best_scored: Optional[Tuple[float, str, str, bool]] = None
        for _, p in matches[:5]:
            try:
                text = _decode_bytes_to_utf8(p.read_bytes())
            except Exception:
                continue
            ext = p.suffix.lower()
            metrics = _extract_sub_metrics(text, ext)
            if not metrics.get("is_valid") and len(matches) > 1:
                continue
            sc = _score_candidate(parsed, metrics, p.name, expected_duration_sec, source_bonus=20.0)
            if sc is None:
                # Single local library match can still pass if Chinese text exists
                if len(matches) == 1 and metrics.get("is_chinese"):
                    sc = 10.0
                else:
                    continue
            is_zh = bool(metrics.get("is_chinese"))
            if best_scored is None or sc > best_scored[0]:
                best_scored = (sc, to_simplified(text) if is_zh else text, ext, is_zh)

        if best_scored:
            _, text, ext, is_zh = best_scored
            return self._save_subtitle(out_dir, stem, text, ext, "chs" if is_zh else "und", "local_library")

        # Legacy fallback when metrics had unusual format
        best = matches[0][1]
        text = _decode_bytes_to_utf8(best.read_bytes())
        lang = "chs" if _is_chinese_text(text) else "und"
        return self._save_subtitle(out_dir, stem, text, best.suffix.lower(), lang, "local_library")

    def _from_thunder(
        self,
        source_video: Optional[Path],
        out_dir: Path,
        stem: str,
        number: str,
        parsed: Optional[ParsedFile] = None,
        expected_duration_sec: Optional[float] = None,
    ) -> Optional[Tuple[float, SubtitleResult]]:
        if not self.enable_thunder:
            return None

        # 1. Exact CID hash match when local source video is available
        if source_video and source_video.exists() and source_video.is_file():
            cid = compute_xunlei_cid(source_video)
            if cid:
                cid_url = f"https://api-shoulei-ssl.xunlei.com/oracle/subtitle?cid={cid}"
                try:
                    r = requests.get(cid_url, proxies=self.proxies, timeout=12)
                    if r.status_code == 200:
                        items = (r.json() or {}).get("data") or []
                        for it in sorted(
                            [x for x in items if isinstance(x, dict) and x.get("url")],
                            key=lambda x: float(x.get("score") or 0),
                            reverse=True,
                        )[:3]:
                            sr = requests.get(it["url"], proxies=self.proxies, timeout=15)
                            if sr.status_code != 200 or len(sr.content) < 200:
                                continue
                            text = _decode_bytes_to_utf8(sr.content)
                            ext = "." + (it.get("ext") or "srt").lower().lstrip(".")
                            if ext not in SUB_EXTS:
                                ext = ".ass" if "[Script Info]" in text else ".srt"
                            metrics = _extract_sub_metrics(text, ext)
                            if not metrics.get("is_valid"):
                                continue
                            if metrics.get("is_chinese"):
                                res = self._save_subtitle(out_dir, stem, to_simplified(text), ext, "chs", "thunder_cid")
                                return 200.0, res
                            if self.translate_foreign_sub and self.translator and ext == ".srt":
                                zh_text = self.translator.translate_srt_blocks(text)
                                res = self._save_subtitle(out_dir, stem, zh_text, ".srt", "chs", "thunder_cid_translated", translated=True)
                                return 190.0, res
                except Exception:
                    pass

        # 2. Fallback query by JAV number with strict filtering & duration scoring
        qurl = f"https://api-shoulei-ssl.xunlei.com/oracle/subtitle?name={urllib.parse.quote(number)}"
        try:
            r = requests.get(qurl, proxies=self.proxies, timeout=12)
            if r.status_code != 200:
                return None
            items = (r.json() or {}).get("data") or []
            if not isinstance(items, list) or not items:
                return None

            def pre_rank(it: dict) -> tuple:
                langs = " ".join(it.get("languages") or []).lower()
                sname = (it.get("name") or "").strip()
                low_name = sname.lower()
                is_zh = int(any(k in langs or k in low_name for k in ("zh", "cn", "chs", "cht", "中")))
                has_num = int(_number_matches_text(number, sname))
                is_hex = bool(re.fullmatch(r"[0-9a-f]{24,64}\.[a-z0-9]+", low_name))
                return (has_num, is_zh, not is_hex, int(it.get("duration") or 0) > 0, float(it.get("score") or 0))

            filtered: List[dict] = []
            seen_urls = set()
            for it in sorted([x for x in items if isinstance(x, dict) and x.get("url")], key=pre_rank, reverse=True):
                u = it["url"]
                if u in seen_urls:
                    continue
                sname = (it.get("name") or "").strip()
                is_hex = bool(re.fullmatch(r"[0-9a-f]{24,64}\.[a-z0-9]+", sname.lower()))
                # Skip explicit human names that do NOT match target JAV number (keep opaque hex CID names if needed)
                if sname and not is_hex and not _number_matches_text(number, sname):
                    continue
                seen_urls.add(u)
                filtered.append(it)

            best: Optional[Tuple[float, str, str, bool]] = None
            quick_stop = 65.0 if expected_duration_sec else 55.0
            for it in filtered[:4]:
                try:
                    sr = requests.get(it["url"], proxies=self.proxies, timeout=8)
                    if sr.status_code != 200 or len(sr.content) < 200:
                        continue
                    text = _decode_bytes_to_utf8(sr.content)
                    if "-->" not in text and "[Script Info]" not in text:
                        continue
                    ext = "." + (it.get("ext") or "srt").lower().lstrip(".")
                    if ext not in SUB_EXTS:
                        ext = ".ass" if "[Script Info]" in text else ".srt"
                    metrics = _extract_sub_metrics(text, ext)
                    sname = (it.get("name") or "").strip()
                    bonus = 5.0
                    if metrics.get("is_chinese"):
                        sc = _score_candidate(parsed, metrics, sname, expected_duration_sec, source_bonus=bonus)
                        if sc is not None and (best is None or sc > best[0]):
                            best = (sc, to_simplified(text), ext, False)
                            if sc >= quick_stop:
                                break
                    elif self.translate_foreign_sub and self.translator and ext == ".srt":
                        sc = _score_candidate(parsed, metrics, sname, expected_duration_sec, source_bonus=bonus - 10.0)
                        if sc is not None and (best is None or sc > best[0]):
                            best = (sc, text, ext, True)
                except Exception:
                    continue

            if best:
                sc, text, ext, need_trans = best
                if need_trans and self.translator:
                    zh_text = self.translator.translate_srt_blocks(text)
                    return sc, self._save_subtitle(out_dir, stem, zh_text, ".srt", "chs", "thunder_translated", translated=True)
                return sc, self._save_subtitle(out_dir, stem, text, ext, "chs", "thunder")
        except Exception:
            return None
        return None

    def _from_subtitlecat(
        self,
        out_dir: Path,
        stem: str,
        number: str,
        parsed: Optional[ParsedFile] = None,
        expected_duration_sec: Optional[float] = None,
    ) -> Optional[Tuple[float, SubtitleResult]]:
        if not self.enable_subtitlecat:
            return None
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        search_url = f"https://www.subtitlecat.com/index.php?search={urllib.parse.quote(number)}"
        try:
            r = requests.get(search_url, headers=headers, proxies=self.proxies, timeout=15)
            if r.status_code != 200:
                return None
            soup = BeautifulSoup(r.text, "lxml")

            row_candidates: List[Tuple[float, str, str, bool]] = []
            for tr in soup.select("table.sub-table tbody tr"):
                a = tr.select_one("td a")
                if not a:
                    continue
                row_txt = tr.get_text(" ", strip=True)
                title_txt = a.get_text(" ", strip=True)
                if not _number_matches_text(number, title_txt):
                    continue
                if "👎" in row_txt:
                    continue
                # Skip tiny stub files (< 2 KB)
                size_m = re.search(r"Size\s+([0-9.]+)\s*(B|KB|MB)", row_txt, re.IGNORECASE)
                if size_m:
                    sval = float(size_m.group(1))
                    unit = size_m.group(2).upper()
                    size_bytes = sval if unit == "B" else (sval * 1024 if unit == "KB" else sval * 1048576)
                    if size_bytes < 2048:
                        continue

                row_score = 0.0
                low_row = row_txt.lower()
                is_native_zh = "translated from chinese" in low_row
                if is_native_zh:
                    row_score += 35.0
                elif "translated from japanese" in low_row or "translated from english" in low_row:
                    row_score += 5.0
                else:
                    row_score -= 10.0
                if "👍" in row_txt:
                    row_score += 12.0
                dl_m = re.search(r"(\d+)\s+downloads?", low_row)
                if dl_m:
                    row_score += min(15.0, int(dl_m.group(1)) / 20.0)
                if parsed and parsed.is_ltx and "ltx" in title_txt.lower():
                    row_score += 10.0

                href = a.get("href") or ""
                if href:
                    row_candidates.append((row_score, href, title_txt, is_native_zh))

            if not row_candidates:
                return None

            row_candidates.sort(key=lambda x: x[0], reverse=True)
            best: Optional[Tuple[float, str, str, bool]] = None

            for row_score, detail_href, title_txt, is_native_zh in row_candidates[:2]:
                detail_url = urllib.parse.urljoin("https://www.subtitlecat.com/", detail_href)
                dr = requests.get(detail_url, headers=headers, proxies=self.proxies, timeout=10)
                if dr.status_code != 200:
                    continue
                dsoup = BeautifulSoup(dr.text, "lxml")
                zh_link = ""
                fallback_link = ""
                for a in dsoup.select("a.green-link[href*='.srt'], a[href*='/subs/']"):
                    href = a.get("href") or ""
                    if not href.endswith(".srt"):
                        continue
                    low = href.lower()
                    if "-zh-cn." in low or "-zh." in low:
                        zh_link = href
                        break
                    if "-zh-tw." in low and not zh_link:
                        zh_link = href
                    if not fallback_link:
                        fallback_link = href

                target_href = zh_link or (fallback_link if self.translate_foreign_sub else "")
                if not target_href:
                    continue
                sub_url = urllib.parse.urljoin("https://www.subtitlecat.com/", target_href)
                sr = requests.get(sub_url, headers=headers, proxies=self.proxies, timeout=10)
                if sr.status_code != 200 or len(sr.content) < 500:
                    continue
                text = _decode_bytes_to_utf8(sr.content)
                metrics = _extract_sub_metrics(text, ".srt")
                # Native Chinese source bonus vs machine-translated
                src_bonus = 20.0 if is_native_zh else 0.0
                if zh_link or metrics.get("is_chinese"):
                    sc = _score_candidate(parsed, metrics, title_txt, expected_duration_sec, source_bonus=src_bonus + min(row_score, 40.0) * 0.25)
                    if sc is not None and (best is None or sc > best[0]):
                        best = (sc, to_simplified(text), "subtitlecat", False)
                        if is_native_zh and sc >= 75.0:
                            break
                elif self.translate_foreign_sub and self.translator:
                    sc = _score_candidate(parsed, metrics, title_txt, expected_duration_sec, source_bonus=src_bonus - 10.0)
                    if sc is not None and (best is None or sc > best[0]):
                        best = (sc, text, "subtitlecat_translated", True)

            if best:
                sc, text, src_tag, need_trans = best
                if need_trans and self.translator:
                    text = self.translator.translate_srt_blocks(text)
                return sc, self._save_subtitle(out_dir, stem, text, ".srt", "chs", src_tag, translated=need_trans)
        except Exception:
            return None
        return None

    def _from_opensubtitles(
        self,
        out_dir: Path,
        stem: str,
        number: str,
        parsed: Optional[ParsedFile] = None,
        expected_duration_sec: Optional[float] = None,
    ) -> Optional[Tuple[float, SubtitleResult]]:
        if not self.enable_opensubtitles or not self.opensubtitles_api_key:
            return None
        headers = {
            "Api-Key": self.opensubtitles_api_key,
            "User-Agent": "JavOrganizer v1.2.10",
            "Accept": "application/json",
        }
        try:
            r = requests.get(
                "https://api.opensubtitles.com/api/v1/subtitles",
                params={"query": number, "languages": "zh-cn,zh-tw,zh-hans,zh-hant"},
                headers=headers,
                proxies=self.proxies,
                timeout=15,
            )
            if r.status_code != 200:
                return None
            rows = (r.json() or {}).get("data") or []
            cands: List[Tuple[int, int, str]] = []
            for row in rows:
                attrs = (row or {}).get("attributes") or {}
                files = attrs.get("files") or []
                release = str(attrs.get("release") or "")
                feature = (attrs.get("feature_details") or {}).get("title") or ""
                check_txt = f"{release} {feature}"
                if not _number_matches_text(number, check_txt):
                    continue
                for f in files:
                    fid = f.get("file_id")
                    if fid:
                        cands.append((int(attrs.get("download_count") or 0), int(fid), release or f.get("file_name") or number))
                        break
            if not cands:
                return None
            cands.sort(key=lambda x: x[0], reverse=True)

            best: Optional[Tuple[float, str, str]] = None
            for _, fid, rname in cands[:3]:
                dr = requests.post(
                    "https://api.opensubtitles.com/api/v1/download",
                    json={"file_id": fid},
                    headers={**headers, "Content-Type": "application/json"},
                    proxies=self.proxies,
                    timeout=15,
                )
                if dr.status_code != 200:
                    continue
                dl_link = (dr.json() or {}).get("link")
                if not dl_link:
                    continue
                sr = requests.get(dl_link, proxies=self.proxies, timeout=15)
                if sr.status_code != 200 or len(sr.content) < 500:
                    continue
                text = _decode_bytes_to_utf8(sr.content)
                ext = ".ass" if "[Script Info]" in text[:800] else ".srt"
                metrics = _extract_sub_metrics(text, ext)
                if not metrics.get("is_chinese"):
                    continue
                sc = _score_candidate(parsed, metrics, rname, expected_duration_sec, source_bonus=22.0)
                if sc is not None and (best is None or sc > best[0]):
                    best = (sc, to_simplified(text), ext)
            if best:
                return best[0], self._save_subtitle(out_dir, stem, best[1], best[2], "chs", "opensubtitles")
        except Exception:
            return None
        return None

    def _from_subdl(
        self,
        out_dir: Path,
        stem: str,
        number: str,
        parsed: Optional[ParsedFile] = None,
        expected_duration_sec: Optional[float] = None,
    ) -> Optional[Tuple[float, SubtitleResult]]:
        if not self.enable_subdl or not self.subdl_api_key:
            return None
        try:
            r = requests.get(
                "https://api.subdl.com/api/v1/subtitles",
                params={
                    "api_key": self.subdl_api_key,
                    "film_name": number,
                    "languages": "ZH,ZH_BG",
                    "type": "movie",
                },
                proxies=self.proxies,
                timeout=15,
            )
            if r.status_code != 200:
                return None
            subs = (r.json() or {}).get("subtitles") or []
            matched = [
                s for s in subs
                if isinstance(s, dict)
                and s.get("url")
                and _number_matches_text(number, f"{s.get('release_name', '')} {s.get('name', '')}")
            ]
            if not matched:
                return None

            best: Optional[Tuple[float, str, str]] = None
            for s in matched[:3]:
                rel_url = str(s["url"])
                full_url = rel_url if rel_url.startswith("http") else f"https://dl.subdl.com{rel_url}"
                sr = requests.get(full_url, proxies=self.proxies, timeout=20)
                if sr.status_code != 200 or len(sr.content) < 300:
                    continue
                rname = str(s.get("release_name") or s.get("name") or number)
                entries: List[Tuple[str, bytes]] = []
                if sr.content[:2] == b"PK":
                    with zipfile.ZipFile(io.BytesIO(sr.content)) as zf:
                        for info in zf.infolist():
                            if not info.is_dir() and Path(info.filename).suffix.lower() in SUB_EXTS:
                                entries.append((info.filename, zf.read(info.filename)))
                else:
                    entries.append((rname + ".srt", sr.content))

                for ename, raw_bytes in entries[:5]:
                    text = _decode_bytes_to_utf8(raw_bytes)
                    ext = Path(ename).suffix.lower()
                    if ext not in SUB_EXTS:
                        ext = ".ass" if "[Script Info]" in text[:800] else ".srt"
                    metrics = _extract_sub_metrics(text, ext)
                    if not metrics.get("is_chinese"):
                        continue
                    sc = _score_candidate(parsed, metrics, f"{rname} {ename}", expected_duration_sec, source_bonus=20.0)
                    if sc is not None and (best is None or sc > best[0]):
                        best = (sc, to_simplified(text), ext)
            if best:
                return best[0], self._save_subtitle(out_dir, stem, best[1], best[2], "chs", "subdl")
        except Exception:
            return None
        return None

    def find_and_prepare(
        self,
        parsed: ParsedFile,
        out_dir: Path,
        stem: str,
        source_video: Optional[Path] = None,
        expected_duration_sec: Optional[float] = None,
        skip_online_if_subbed: Optional[bool] = None,
        enable_ffsubsync: Optional[bool] = None,
    ) -> Optional[SubtitleResult]:
        if expected_duration_sec is None and source_video:
            expected_duration_sec = probe_video_duration_sec(source_video)

        skip_hard = self.skip_online_if_subbed if skip_online_if_subbed is None else skip_online_if_subbed
        do_sync = self.enable_ffsubsync if enable_ffsubsync is None else enable_ffsubsync

        # 1. Local sibling next to source video
        if source_video:
            res = self._from_local_sibling(source_video, out_dir, stem, parsed.number)
            if res:
                return res

        # 2. Local offline subtitle library
        res = self._from_local_library(
            out_dir,
            stem,
            parsed.number,
            parsed=parsed,
            expected_duration_sec=expected_duration_sec,
        )
        if res:
            if do_sync and source_video and source_video.exists() and source_video.is_file():
                if sync_subtitle_with_ffsubsync(source_video, Path(res.local_path)):
                    res.synced = True
            return res

        # 3. Skip online download when movie already has hardcoded Chinese subs (-C / -UC / 中字)
        if skip_hard and parsed.has_chinese_sub:
            return None

        # 4. Query online sources and pick the highest-scoring candidate
        best_online: Optional[Tuple[float, SubtitleResult]] = None
        for fetcher in (
            lambda: self._from_thunder(source_video, out_dir, stem, parsed.number, parsed=parsed, expected_duration_sec=expected_duration_sec),
            lambda: self._from_subtitlecat(out_dir, stem, parsed.number, parsed=parsed, expected_duration_sec=expected_duration_sec),
            lambda: self._from_opensubtitles(out_dir, stem, parsed.number, parsed=parsed, expected_duration_sec=expected_duration_sec),
            lambda: self._from_subdl(out_dir, stem, parsed.number, parsed=parsed, expected_duration_sec=expected_duration_sec),
        ):
            cand = fetcher()
            if not cand:
                continue
            sc, c_res = cand
            if best_online is None or sc > best_online[0]:
                best_online = (sc, c_res)
            # Short-circuit on CID exact match or confident verified Chinese match
            if sc >= 150.0 or (expected_duration_sec and sc >= 65.0) or (not expected_duration_sec and sc >= 55.0):
                break

        if not best_online:
            return None

        _, final_res = best_online
        if (
            do_sync
            and source_video
            and source_video.exists()
            and source_video.is_file()
            and "thunder_cid" not in (final_res.source or "")
        ):
            if sync_subtitle_with_ffsubsync(source_video, Path(final_res.local_path)):
                final_res.synced = True
        return final_res
