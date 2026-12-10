"""Resumable, rate-limited 115 batch ed2k/magnet offline & auto-ingestion engine."""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.parse
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

try:
    from app.log import logger  # type: ignore
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("JavOrganizer")

from .parser import parse_file

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

RISK_ERRCODES = {99, 911, 10008, 10009, 10010, 990001}
RISK_KEYWORDS = ("验证", "captcha", "频繁", "异常", "重新登录", "登录超时", "配额不足", "上限", "limit")

# Process-global runtime state so hot-reloads never spawn duplicate background workers
_BO_RT = getattr(sys, "_javorganizer_batch_offline_rt", None)
if not isinstance(_BO_RT, dict):
    _BO_RT = {
        "lock": threading.Lock(),
        "thread": None,
        "stop_event": None,
    }
    setattr(sys, "_javorganizer_batch_offline_rt", _BO_RT)


def _wait_stop(ev: threading.Event, sec: float) -> bool:
    return ev.wait(sec)


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_links_from_source(
    links_text: str = "",
    file_path: str = "",
    zip_password: str = "",
    ed2k_only: bool = True,
) -> List[str]:
    """Extract unique ed2k/magnet lines from pasted text and/or a local .txt/.zip file."""
    raw_lines: List[str] = []
    if links_text:
        raw_lines.extend(links_text.splitlines())

    fp_str = (file_path or "").strip()
    if fp_str:
        fp = Path(fp_str)
        if not fp.exists() or not fp.is_file():
            raise FileNotFoundError(f"找不到批量离线源文件: {fp_str}")
        if fp.suffix.lower() == ".zip":
            pwd_bytes = zip_password.encode("utf-8") if zip_password else None
            with zipfile.ZipFile(fp) as zf:
                txt_members = [
                    info for info in zf.infolist()
                    if not info.is_dir() and info.filename.lower().endswith((".txt", ".list", ".urls", ".csv"))
                ]
                if not txt_members:
                    txt_members = [info for info in zf.infolist() if not info.is_dir()]
                for info in txt_members:
                    raw_lines.extend(_decode_text_bytes(zf.read(info, pwd=pwd_bytes)).splitlines())
        else:
            raw_lines.extend(_decode_text_bytes(fp.read_bytes()).splitlines())

    seen: Set[str] = set()
    result: List[str] = []
    for line in raw_lines:
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("ed2k://"):
            pass
        elif not ed2k_only and low.startswith("magnet:?"):
            pass
        else:
            continue
        if s not in seen:
            seen.add(s)
            result.append(s)
    return result


def _parse_link_entry(url: str) -> Tuple[str, str, int, str]:
    """Return (scheme, filename_or_dn, size_bytes, raw_url)."""
    low = url.lower()
    if low.startswith("ed2k://"):
        parts = url.split("|")
        fname = urllib.parse.unquote(parts[2]) if len(parts) > 3 else ""
        try:
            size = int(parts[3]) if len(parts) > 3 else 0
        except Exception:
            size = 0
        return "ed2k", fname, size, url
    if low.startswith("magnet:?"):
        qs = urllib.parse.parse_qs(url[8:])
        dn = qs.get("dn", [""])[0]
        return "magnet", dn, 0, url
    return "other", "", 0, url


def build_deduped_queue(
    raw_links: List[str],
    owned_numbers: Optional[Set[str]] = None,
    dedup: bool = True,
) -> Dict[str, Any]:
    """Deduplicate links in-pack by JAV number and exclude already-owned numbers."""
    owned = {n.upper().strip() for n in (owned_numbers or set()) if n}
    by_num: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    items: List[Dict[str, Any]] = []
    skipped_unparsed = 0
    skipped_owned_nums: Set[str] = set()

    for url in raw_links:
        scheme, fname, size, raw = _parse_link_entry(url)
        probe_name = f"{fname}.mp4" if (scheme == "magnet" and fname and "." not in Path(fname).suffix) else fname
        parsed = parse_file(probe_name) if probe_name else None
        if not parsed or not parsed.number:
            if dedup:
                skipped_unparsed += 1
                continue
            items.append({
                "number": "",
                "filename": fname,
                "size": size,
                "has_sub": False,
                "scheme": scheme,
                "url": raw,
            })
            continue

        num = parsed.number.upper()
        has_sub = bool(
            parsed.has_chinese_sub
            or re.search(r"(-C\b|-UC\b|_C\b|中字|中文|字幕)", fname or "", re.I)
        )
        entry = {
            "number": num,
            "filename": fname,
            "size": size,
            "has_sub": has_sub,
            "scheme": scheme,
            "url": raw,
        }
        if dedup:
            by_num[num].append(entry)
        else:
            if num in owned:
                skipped_owned_nums.add(num)
                continue
            items.append(entry)

    inpack_unique = len(by_num) if dedup else len(items)
    skipped_inpack = 0
    if dedup:
        total_parsed = sum(len(v) for v in by_num.values())
        skipped_inpack = max(0, total_parsed - inpack_unique)
        for num in sorted(by_num.keys()):
            if num in owned:
                skipped_owned_nums.add(num)
                continue
            best = max(
                by_num[num],
                key=lambda x: (
                    1 if x["scheme"] == "ed2k" else 0,
                    1 if (x["has_sub"] and x["size"] >= 1_500_000_000) else 0,
                    x["size"],
                ),
            )
            items.append(best)

    total_bytes = sum(int(x.get("size") or 0) for x in items)
    return {
        "raw_count": len(raw_links),
        "inpack_unique": inpack_unique,
        "skipped_inpack": skipped_inpack,
        "skipped_owned": len(skipped_owned_nums),
        "skipped_unparsed": skipped_unparsed,
        "total_bytes": total_bytes,
        "items": items,
    }


def _is_risk_or_auth_error(errcode: Any, msg: str) -> bool:
    try:
        if errcode is not None and int(errcode) in RISK_ERRCODES:
            return True
    except Exception:
        pass
    low = (msg or "").lower()
    return any(k in low for k in RISK_KEYWORDS)


class BatchOfflineManager:
    """Thread-managed, checkpointed 115 batch offline uploader with scan orchestration."""

    def __init__(
        self,
        data_dir: Path,
        get_config_fn: Callable[[], Dict[str, Any]],
        get_owned_numbers_fn: Callable[[], Set[str]],
        trigger_scan_fn: Callable[[], Any],
        notify_fn: Optional[Callable[[str, str], None]] = None,
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.queue_path = self.data_dir / "batch_offline_queue.json"
        self.state_path = self.data_dir / "batch_offline_state.json"
        self.get_config_fn = get_config_fn
        self.get_owned_numbers_fn = get_owned_numbers_fn
        self.trigger_scan_fn = trigger_scan_fn
        self.notify_fn = notify_fn

    def _load_queue(self) -> Dict[str, Any]:
        if self.queue_path.exists():
            try:
                return json.loads(self.queue_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"items": [], "skipped_owned": 0, "total_bytes": 0}

    def _load_state(self, total_items: Optional[int] = None) -> Dict[str, Any]:
        st: Dict[str, Any] = {}
        if self.state_path.exists():
            try:
                st = json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception:
                st = {}
        if total_items is None:
            total_items = len(self._load_queue().get("items") or [])
        st.setdefault("next_index", 0)
        st.setdefault("batches_done", 0)
        st.setdefault("submitted", 0)
        st.setdefault("already_in_115", 0)
        st.setdefault("failed_items", [])
        st.setdefault("status", "idle" if total_items == 0 else "ready")
        st.setdefault("paused_reason", "")
        st.setdefault("watch_items_now", 0)
        st.setdefault("batch_size", 85)
        st.setdefault("updated_at", "")
        st["total_items"] = total_items
        return st

    def _save_state(self, state: Dict[str, Any]) -> None:
        state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    @staticmethod
    def is_running() -> bool:
        t = _BO_RT.get("thread")
        return bool(t is not None and t.is_alive())

    def get_status(self) -> Dict[str, Any]:
        q = self._load_queue()
        items = q.get("items") or []
        total = len(items)
        st = self._load_state(total_items=total)
        bs = max(1, int(st.get("batch_size") or 85))
        total_batches = (total + bs - 1) // bs if total > 0 else 0
        running = self.is_running()
        status = st.get("status", "idle")
        if running:
            status = "running"
        elif status == "running":
            status = "paused"
        return {
            "status": status,
            "running": running,
            "next_index": int(st.get("next_index") or 0),
            "total_items": total,
            "batches_done": int(st.get("batches_done") or 0),
            "total_batches": total_batches,
            "submitted": int(st.get("submitted") or 0),
            "already_in_115": int(st.get("already_in_115") or 0),
            "failed_count": len(st.get("failed_items") or []),
            "skipped_owned": int(q.get("skipped_owned") or 0),
            "total_gb": round(float(q.get("total_bytes") or 0) / (1024**3), 1),
            "watch_items_now": int(st.get("watch_items_now") or 0),
            "paused_reason": str(st.get("paused_reason") or ""),
            "updated_at": str(st.get("updated_at") or ""),
            "batch_size": bs,
        }

    def import_and_save_queue(
        self,
        links_text: str = "",
        file_path: str = "",
        zip_password: str = "",
        ed2k_only: bool = True,
        dedup: bool = True,
    ) -> Dict[str, Any]:
        raw_links = extract_links_from_source(
            links_text=links_text,
            file_path=file_path,
            zip_password=zip_password,
            ed2k_only=ed2k_only,
        )
        if not raw_links:
            raise ValueError("未提取到有效 ed2k / 磁力链接")
        owned = self.get_owned_numbers_fn() if dedup else set()
        queue = build_deduped_queue(raw_links, owned_numbers=owned, dedup=dedup)
        tmp_q = self.queue_path.with_suffix(".tmp")
        tmp_q.write_text(json.dumps(queue, ensure_ascii=False), encoding="utf-8")
        tmp_q.replace(self.queue_path)

        total = len(queue["items"])
        state = {
            "total_items": total,
            "next_index": 0,
            "batches_done": 0,
            "submitted": 0,
            "already_in_115": 0,
            "failed_items": [],
            "status": "ready" if total > 0 else "completed",
            "paused_reason": "",
            "watch_items_now": 0,
            "batch_size": 85,
        }
        self._save_state(state)
        logger.info(
            f"[JavOrganizer] 批量离线队列已导入: 原始={queue['raw_count']}, 包内去重后={queue['inpack_unique']}, "
            f"库内已有跳过={queue['skipped_owned']}, 净新增={total}"
        )
        return {
            "raw_count": queue["raw_count"],
            "inpack_unique": queue["inpack_unique"],
            "skipped_inpack": queue["skipped_inpack"],
            "skipped_owned": queue["skipped_owned"],
            "skipped_unparsed": queue["skipped_unparsed"],
            "net_new": total,
        }

    def start(
        self,
        batch_size: int = 85,
        cooldown: int = 60,
        notify: bool = True,
        wait_timeout: int = 3600,
    ) -> Dict[str, Any]:
        batch_size = max(1, min(100, int(batch_size or 85)))
        cooldown = max(10, int(cooldown or 60))
        wait_timeout = max(120, int(wait_timeout or 3600))

        with _BO_RT["lock"]:
            if self.is_running():
                return {"success": True, "already_running": True, "status": self.get_status()}
            q = self._load_queue()
            items = q.get("items") or []
            if not items:
                return {"success": False, "message": "暂无待离线队列，请先粘贴链接或指定文件/压缩包路径"}
            st = self._load_state(total_items=len(items))
            if int(st.get("next_index") or 0) >= len(items):
                st["status"] = "completed"
                self._save_state(st)
                return {"success": True, "message": "队列已全部提交完成", "status": self.get_status()}

            st["status"] = "running"
            st["paused_reason"] = ""
            st["batch_size"] = batch_size
            self._save_state(st)

            stop_ev = threading.Event()
            _BO_RT["stop_event"] = stop_ev
            t = threading.Thread(
                target=self._worker_loop,
                args=(stop_ev, batch_size, cooldown, notify, wait_timeout),
                name="JavOrganizerBatchOffline",
                daemon=True,
            )
            _BO_RT["thread"] = t
            t.start()
            return {"success": True, "status": self.get_status()}

    def pause(self, reason: str = "用户手动暂停") -> Dict[str, Any]:
        with _BO_RT["lock"]:
            ev = _BO_RT.get("stop_event")
            if ev is not None:
                ev.set()
            t = _BO_RT.get("thread")
        if t is not None and t.is_alive():
            t.join(timeout=5)
        st = self._load_state()
        if st.get("status") not in ("completed", "idle"):
            st["status"] = "paused"
            st["paused_reason"] = reason
            self._save_state(st)
        return {"success": True, "status": self.get_status()}

    def pause_for_reload(self) -> None:
        if not self.is_running():
            return
        with _BO_RT["lock"]:
            ev = _BO_RT.get("stop_event")
            if ev is not None:
                ev.set()
            t = _BO_RT.get("thread")
        if t is not None and t.is_alive():
            t.join(timeout=5)
        st = self._load_state()
        if int(st.get("next_index") or 0) < int(st.get("total_items") or 0):
            st["status"] = "paused_reload"
            st["paused_reason"] = ""
            self._save_state(st)

    def reset(self) -> Dict[str, Any]:
        self.pause("已重置清空队列")
        for p in (self.queue_path, self.state_path):
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass
        return {"success": True, "status": self.get_status()}

    def _emit_notify(self, notify: bool, title: str, text: str) -> None:
        if not notify or not self.notify_fn:
            return
        try:
            self.notify_fn(title, text)
        except Exception:
            pass

    @staticmethod
    def _headers(cookie_str: str) -> Dict[str, str]:
        return {"User-Agent": UA, "Cookie": cookie_str, "Referer": "https://115.com/"}

    @staticmethod
    def _parse_uid(cookie_str: str) -> str:
        m = re.search(r"(?:^|;\s*)UID=([^;\s]+)", cookie_str or "")
        if not m:
            raise RuntimeError("115 Cookie 缺少 UID 字段")
        return m.group(1).split("_", 1)[0]

    def _get_watch_cid(self, hdr: Dict[str, str], watch_dir: str) -> str:
        r = requests.get(
            f"https://webapi.115.com/files/getid?path={urllib.parse.quote(watch_dir)}",
            headers=hdr,
            timeout=15,
        )
        if r.status_code in (403, 429):
            raise RuntimeError(f"115 返回 HTTP {r.status_code}")
        data = r.json()
        cid = str(data.get("id") or "")
        if not cid:
            ec = data.get("errno") or data.get("errNo")
            err = data.get("error") or data.get("error_msg") or json.dumps(data, ensure_ascii=False)[:120]
            raise RuntimeError(f"读取监控目录失败 ({watch_dir}): err={ec} {err}")
        return cid

    @staticmethod
    def _count_watch_items(hdr: Dict[str, str], cid: str) -> Optional[int]:
        try:
            r = requests.get(
                f"https://webapi.115.com/files?cid={cid}&limit=20&show_dir=1",
                headers=hdr,
                timeout=15,
            )
            if r.status_code == 200:
                j = r.json()
                if j.get("state"):
                    return int(j.get("count") or 0)
        except Exception:
            pass
        return None

    def _wait_for_drain(
        self,
        stop_ev: threading.Event,
        hdr: Dict[str, str],
        cid: str,
        target_floor: int,
        batch_no: int,
        wait_timeout: int,
        state: Dict[str, Any],
    ) -> None:
        wait_start = time.time()
        last_cnt: Optional[int] = None
        stable_ticks = 0
        while (time.time() - wait_start) < wait_timeout:
            if _wait_stop(stop_ev, 60):
                return
            cur_cnt = self._count_watch_items(hdr, cid)
            if cur_cnt is None:
                continue
            state["watch_items_now"] = cur_cnt
            self._save_state(state)
            elapsed = int(time.time() - wait_start)
            logger.info(f"[JavOrganizer] 批量离线第 #{batch_no} 批等待入库消化: 目录剩余={cur_cnt}, 已等={elapsed}s")
            if cur_cnt <= target_floor:
                break
            if last_cnt is not None and cur_cnt >= last_cnt:
                stable_ticks += 1
                if stable_ticks == 2:
                    try:
                        threading.Thread(target=self.trigger_scan_fn, daemon=True).start()
                    except Exception:
                        pass
                if stable_ticks >= 4 and elapsed >= 240:
                    logger.info(f"[JavOrganizer] 第 #{batch_no} 批目录数稳定在 {cur_cnt}，继续下一批")
                    break
            else:
                stable_ticks = 0
            last_cnt = cur_cnt

    def _worker_loop(
        self,
        stop_ev: threading.Event,
        batch_size: int,
        cooldown: int,
        notify: bool,
        wait_timeout: int,
    ) -> None:
        q = self._load_queue()
        items = q.get("items") or []
        total = len(items)
        state = self._load_state(total_items=total)
        state["status"] = "running"
        state["paused_reason"] = ""
        self._save_state(state)

        try:
            # If resuming mid-queue with items still waiting in watch dir, wait drain first
            if state["batches_done"] > 0 and state["next_index"] < total and not stop_ev.is_set():
                try:
                    cfg0 = self.get_config_fn() or {}
                    ck0 = str(cfg0.get("cloud115_cookie") or "").strip()
                    wdirs0 = [x.strip() for x in str(cfg0.get("cloud115_watch_dirs") or "/云下载").split(",") if x.strip()]
                    if ck0:
                        hdr0 = self._headers(ck0)
                        cid0 = self._get_watch_cid(hdr0, wdirs0[0] if wdirs0 else "/云下载")
                        cur0 = self._count_watch_items(hdr0, cid0)
                        if cur0 is not None:
                            state["watch_items_now"] = cur0
                            self._save_state(state)
                            if cur0 > 15:
                                self._wait_for_drain(
                                    stop_ev, hdr0, cid0, target_floor=12,
                                    batch_no=state["batches_done"], wait_timeout=wait_timeout, state=state,
                                )
                except Exception:
                    pass

            while state["next_index"] < total and not stop_ev.is_set():
                cfg = self.get_config_fn() or {}
                cookie_str = str(cfg.get("cloud115_cookie") or "").strip()
                if not cookie_str:
                    reason = "115 Cookie 未配置或为空，请在「115 网盘」填写后再继续"
                    state["status"] = "paused"
                    state["paused_reason"] = reason
                    self._save_state(state)
                    self._emit_notify(notify, "JavOrganizer 批量离线已暂停", reason)
                    return

                watch_dirs = [x.strip() for x in str(cfg.get("cloud115_watch_dirs") or "/云下载").split(",") if x.strip()]
                watch_dir = watch_dirs[0] if watch_dirs else "/云下载"
                idx = int(state["next_index"])
                batch = items[idx : idx + batch_size]
                batch_no = int(state["batches_done"]) + 1

                uid = self._parse_uid(cookie_str)
                hdr = self._headers(cookie_str)
                cid = self._get_watch_cid(hdr, watch_dir)
                pre_cnt = self._count_watch_items(hdr, cid) or 0

                # Quota check before submitting
                rq = requests.get(
                    "https://115.com/web/lixian/?ct=lixian&ac=get_quota_package_info",
                    headers=hdr,
                    timeout=15,
                )
                if rq.status_code in (403, 429):
                    raise RuntimeError(f"HTTP {rq.status_code} 触发流控或拦截")
                rq_json = rq.json()
                if rq_json.get("state") is False and _is_risk_or_auth_error(rq_json.get("errcode") or rq_json.get("errno"), str(rq_json.get("error_msg") or "")):
                    raise RuntimeError(f"115 Cookie 已失效或触发风控: {rq_json.get('error_msg') or rq_json.get('errcode')}")
                surplus = int(rq_json.get("surplus") or ((rq_json.get("package") or {}).get("1") or {}).get("surplus") or 0)
                if surplus < len(batch):
                    reason = f"115 离线配额不足：剩余 {surplus} < 本批 {len(batch)}（断点 {idx}/{total}）"
                    logger.warning(f"[JavOrganizer] {reason}")
                    state["status"] = "paused"
                    state["paused_reason"] = reason
                    self._save_state(state)
                    self._emit_notify(notify, "JavOrganizer 批量离线暂停（配额不足）", reason)
                    return

                # Fetch sign & time token
                rsp = requests.get("https://115.com/?ct=offline&ac=space", headers=hdr, timeout=15)
                if rsp.status_code in (403, 429):
                    raise RuntimeError(f"HTTP {rsp.status_code} 触发流控")
                sp_json = rsp.json()
                if not sp_json.get("state"):
                    raise RuntimeError(f"115 离线签名获取失败（CK 可能已失效）: {json.dumps(sp_json, ensure_ascii=False)[:150]}")

                form: List[Tuple[str, str]] = [
                    ("uid", uid),
                    ("sign", str(sp_json["sign"])),
                    ("time", str(int(sp_json["time"]))),
                    ("wp_path_id", cid),
                ]
                for i, item in enumerate(batch):
                    form.append((f"url[{i}]", item["url"]))

                rpost = requests.post(
                    "https://115.com/web/lixian/?ct=lixian&ac=add_task_urls",
                    data=form,
                    headers=hdr,
                    timeout=30,
                )
                if rpost.status_code in (403, 429):
                    raise RuntimeError(f"115 批量离线返回 HTTP {rpost.status_code} 触发流控")

                pdata = rpost.json()
                ec_global = pdata.get("errcode") if pdata.get("errcode") is not None else pdata.get("errno")
                em_global = str(pdata.get("error_msg") or pdata.get("error") or "")
                if not pdata.get("state"):
                    raise RuntimeError(f"115 离线提交中止: errcode={ec_global} {em_global}")

                results = pdata.get("result") or []
                b_sub = 0
                b_exists = 0
                for i, res_item in enumerate(results):
                    src = batch[i] if i < len(batch) else {"number": "?"}
                    if res_item.get("state"):
                        b_sub += 1
                    else:
                        ec = res_item.get("errcode")
                        em = str(res_item.get("error_msg") or "")
                        if ec == 10008 or "存在" in em:
                            b_exists += 1
                        elif _is_risk_or_auth_error(ec, em):
                            raise RuntimeError(f"第 #{batch_no} 批单条触发风控/认证 ({src.get('number')}): errcode={ec} {em}")
                        else:
                            if len(state["failed_items"]) < 500:
                                state["failed_items"].append({
                                    "number": src.get("number", ""),
                                    "filename": src.get("filename", ""),
                                    "errcode": ec,
                                    "error_msg": em,
                                })

                if not results:
                    b_sub = len(batch)

                state["submitted"] = int(state["submitted"]) + b_sub
                state["already_in_115"] = int(state["already_in_115"]) + b_exists
                state["next_index"] = idx + len(batch)
                state["batches_done"] = batch_no
                self._save_state(state)
                logger.info(
                    f"[JavOrganizer] 批量离线第 #{batch_no} 批已提交 {len(batch)} 条 "
                    f"(新={b_sub}, 已存在={b_exists}, 总进度={state['next_index']}/{total})"
                )

                if batch_no % 5 == 0:
                    self._emit_notify(
                        notify,
                        f"JavOrganizer 批量离线进度 ({state['next_index']}/{total})",
                        f"已完成第 {batch_no} 批，累计新建离线 {state['submitted']} 条，已存在 {state['already_in_115']} 条，115 剩余配额约 {max(0, surplus - len(batch))}。",
                    )

                if _wait_stop(stop_ev, 25):
                    return
                try:
                    threading.Thread(target=self.trigger_scan_fn, daemon=True).start()
                except Exception:
                    pass

                self._wait_for_drain(
                    stop_ev, hdr, cid, target_floor=min(pre_cnt + 2, 15),
                    batch_no=batch_no, wait_timeout=wait_timeout, state=state,
                )
                if state["next_index"] < total and not stop_ev.is_set():
                    if _wait_stop(stop_ev, cooldown):
                        return

            if stop_ev.is_set():
                if state.get("status") == "running":
                    state["status"] = "paused"
                    self._save_state(state)
                return

            state["status"] = "completed"
            state["paused_reason"] = ""
            self._save_state(state)
            self._emit_notify(
                notify,
                "JavOrganizer 批量离线已全部完成",
                f"共 {total}/{total} 条已提交完成（累计新建 {state['submitted']}，已存在 {state['already_in_115']}，失败 {len(state['failed_items'])}）。",
            )
            logger.info(f"[JavOrganizer] 批量离线全部完成: {total}/{total}")
        except Exception as e:
            reason = str(e)
            logger.warning(f"[JavOrganizer] 批量离线已自动暂停（保留断点）: {reason}")
            state["status"] = "paused"
            state["paused_reason"] = reason
            self._save_state(state)
            self._emit_notify(
                notify,
                "⚠️ JavOrganizer 批量离线已暂停",
                f"原因：{reason}\n当前断点：{state['next_index']}/{total}（第 {state['batches_done']} 批）。\n请在插件更新 115 Cookie 或解除风控后重新点击「保存后启动 / 继续断点」。",
            )
