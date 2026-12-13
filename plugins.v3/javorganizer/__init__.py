"""MoviePilot v3 plugin: JavOrganizer (成人电影刮削整理)."""
from __future__ import annotations

import json
import hashlib
import hmac
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import escape as html_escape
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from apscheduler.triggers.interval import IntervalTrigger
from starlette.responses import Response

from app.chain.storage import StorageChain
from app.core.config import settings
from app.core.event import Event, eventmanager
from app.db.site_oper import SiteOper
from app.helper.downloader import DownloaderHelper
from app.helper.mediaserver import MediaServerHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import FileItem, RefreshMediaItem
try:
    from app.schemas.types import ChainEventType, EventType, MediaType, NotificationType
except Exception:  # pragma: no cover
    from app.schemas.types import ChainEventType, EventType, MediaType  # type: ignore

    NotificationType = None  # type: ignore

from .artwork import (
    WATERMARK_FONTS,
    WATERMARK_STYLES,
    _resolve_proxy,
    download_image,
    generate_artwork_files,
    list_custom_font_files,
    render_style_preview_bytes,
)
from .batch_offline import BatchOfflineManager
from .cloud115 import (
    Cloud115Watcher,
    SYSTEM_JUNK_DIRS,
    is_cleanable_manual_source_dir,
    is_cleanable_watch_subfolder,
    is_disposable_cloud_entry,
    is_junk_ad_file,
)
from .download_status import collect_download_status, qb_owned_paths, scan_completed_videos, verified_size
from .dict_pack import TranslationDictPack
from .ed2k import Ed2kLibrary, within
from .file_filter import FILE_FILTER_DEFAULTS, FileFilter
from .models import ActorInfo, JavMetadata, ParsedFile, SubtitleResult
from .mteam import MTeamClient, MTeamRateLimitError, MTeamStore, detect_mteam_features, is_torrent_free
from .naming import CATEGORY_DEFAULTS, DEFAULT_DIRECTORY_TEMPLATE, DEFAULT_MEDIA_TITLE_TEMPLATE, DEFAULT_SUFFIX_TEMPLATE, DEFAULT_VIDEO_TEMPLATE, MOSAIC_DEFAULTS, media_title, migrate_naming_config
from .nfo import write_nfo
from .parser import is_video_file, parse_file
from .qbspace import GIB, reported_free_bytes
from .router import (
    DEFAULT_TARGET_ROOT,
    build_target_paths,
    normalize_library_root,
)
from .scrapers import ScraperEngine
from .subtitles import SUB_EXTS, SubtitleFinder, probe_video_duration_sec
from .translator import DEFAULT_GEMINI_MODEL, Translator

_RT = getattr(sys, "_javorganizer_runtime_locks", None)
if not isinstance(_RT, dict):
    _RT = {
        "post": threading.Lock(),
        "u115": threading.RLock(),
        "scan_115": threading.Lock(),
        "scan_local": threading.Lock(),
        "ck_alert_ts": 0.0,
    }
    setattr(sys, "_javorganizer_runtime_locks", _RT)
_RT.setdefault("manual_stop", threading.Event())
_RT.setdefault("manual_resume_timer", None)
_POST_LOCK = _RT["post"]
_U115_LOCK = _RT["u115"]
_GLOBAL_SCAN_LOCK = _RT["scan_115"]
_GLOBAL_LOCAL_SCAN_LOCK = _RT["scan_local"]
_MANUAL_STOP_EVENT = _RT["manual_stop"]
_U115_DIR_CACHE: Tuple[float, List[str]] = (0.0, [])


class JavOrganizer(_PluginBase):
    plugin_name = "JavOrganizer"
    plugin_desc = "qB / 本地目录 / 115 转存全入口自动化（支持本地存储与 115 网盘双目标）：番号识别、多源刮削、Gemini 中文翻译、封面裁切水印、4级字幕同步、自定义目录命名、115 批量离线、OneSTRM 与 Emby 联动。"
    plugin_icon = "https://raw.githubusercontent.com/Sunytshine/MoviePilot-Plugins/main/plugins.v3/javorganizer/icon.png"
    plugin_version = "1.4.0"
    plugin_author = "wei9527633 / Sunytshine"
    author_url = "https://github.com/wei9527633"
    plugin_config_prefix = "javorganizer_"
    plugin_order = 15
    auth_level = 1
    _mteam_page_delay = 2.5

    def __init__(self):
        super().__init__()
        self._enabled = False
        self._ed2k: Optional[Ed2kLibrary] = None
        self._ed2k_download_secret = secrets.token_bytes(32)
        self._ed2k_scan_lock = threading.Lock()
        self._config: Dict[str, Any] = {}
        self._file_filter = FileFilter()
        self._data_dir = Path("/config/plugins/JavOrganizer")
        self._history_db = self._data_dir / "history.db"
        self._scraper: Optional[ScraperEngine] = None
        self._dict_pack: Optional[TranslationDictPack] = None
        self._translator: Optional[Translator] = None
        self._sub_finder: Optional[SubtitleFinder] = None
        self._watcher: Optional[Cloud115Watcher] = None
        self._mteam_store: Optional[MTeamStore] = None
        self._batch_offline: Optional[BatchOfflineManager] = None
        self._scan_lock = _GLOBAL_SCAN_LOCK
        self._local_scan_lock = _GLOBAL_LOCAL_SCAN_LOCK
        self._mteam_lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._rescue_lock = threading.Lock()
        self._rescue_exec_lock = threading.Lock()
        self._stranded_rescue_lock = threading.Lock()
        self._manual_rescrape_lock = threading.Lock()
        self._dict_pack_lock = threading.Lock()
        self._pending_upload_lock = threading.RLock()
        self._manual_rescrape_status: Dict[str, Any] = {"running": False, "state": "idle"}
        self._batch_retranslate_lock = threading.Lock()
        self._batch_retranslate_status: Dict[str, Any] = {"running": False}
        self._rescue_inflight: set[str] = set()
        self._rescue_fail_ts: Dict[str, float] = {}
        self._download_status_lock = threading.Lock()
        self._download_status_snapshot: Optional[Dict[str, Any]] = None
        self._download_stages: Dict[str, Tuple[str, str]] = {}
        self._last_115_full_scan: float = 0.0
        self._last_115_folder_delete: float = 0.0

    def init_plugin(self, config: dict = None):
        self.stop_service()
        # Ensure local/Docker-bridge addresses (e.g. OneSTRM 172.17.0.1) never route through HTTP_PROXY
        os.environ.pop("HTTP_PROXY", None)
        for np_key in ("no_proxy", "NO_PROXY"):
            cur_np = os.environ.get(np_key, "")
            if "172.17.0.1" not in cur_np:
                os.environ[np_key] = f"{cur_np},172.17.0.1".lstrip(",")

        self._data_dir.mkdir(parents=True, exist_ok=True)
        (self._data_dir / "fonts").mkdir(parents=True, exist_ok=True)
        self._init_history_db()
        self._mteam_store = MTeamStore(self._data_dir / "mteam.db")

        cfg = dict(config or {})
        naming_config_migrated = migrate_naming_config(cfg)
        for old_field in ("qb_space_message", "ed2k_month"):
            if old_field in cfg:
                cfg.pop(old_field)
                naming_config_migrated = True
        self._config = cfg
        self._file_filter = FileFilter(cfg)
        self._enabled = bool(cfg.get("enabled", False))
        self._ed2k = Ed2kLibrary(self._data_dir / "ed2k.db", self._file_filter) if cfg.get("qb_ed2k_enabled") else None
        if naming_config_migrated:
            self.update_config(cfg)

        use_mp_proxy = bool(cfg.get("use_mp_proxy", True))
        proxy = str(cfg.get("proxy", "") or "").strip()
        sources_raw = cfg.get("sources") if "sources" in cfg else ["r18dev", "dmm", "javbus", "javdb", "avbase", "mgstage", "jav321", "javmenu", "javgg", "fc2", "madou"]
        if sources_raw is None:
            sources_raw = []
        if isinstance(sources_raw, str):
            sources_raw = [s.strip() for s in sources_raw.split(",") if s.strip()]

        self._scraper = ScraperEngine(
            cache_dir=self._data_dir,
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
            javdb_cookie=str(cfg.get("javdb_cookie", "") or "").strip(),
            theporndb_api_key=str(cfg.get("theporndb_api_key", "") or "").strip(),
            theporndb_fallback=bool(cfg.get("theporndb_fallback", True)),
            fc2_official_fallback=bool(cfg.get("fc2_official_fallback", True)),
            enabled_sources=list(sources_raw),
        )
        self._dict_pack = TranslationDictPack(
            cache_dir=self._data_dir / "translations",
            enabled=bool(cfg.get("dict_pack_enabled", False)),
            base_url=str(cfg.get("dict_pack_url", "") or "").strip(),
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
        )
        self._translator = Translator(
            provider=str(cfg.get("ai_provider", "gemini") or "gemini"),
            api_key=str(cfg.get("ai_api_key", "") or ""),
            model=str(cfg.get("ai_model", DEFAULT_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL),
            base_url=str(cfg.get("ai_base_url", "") or ""),
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
            plot_translate_mode=str(cfg.get("plot_translate_mode", "follow_ai") or "follow_ai"),
        )
        self._sub_finder = SubtitleFinder(
            local_sub_dir=str(cfg.get("local_sub_dir", "") or "").strip(),
            enable_thunder=bool(cfg.get("sub_thunder", True)),
            enable_subtitlecat=bool(cfg.get("sub_subtitlecat", True)),
            enable_opensubtitles=bool(cfg.get("sub_opensubtitles", False)),
            opensubtitles_api_key=str(cfg.get("opensubtitles_api_key", "") or "").strip(),
            enable_subdl=bool(cfg.get("sub_subdl", False)),
            subdl_api_key=str(cfg.get("subdl_api_key", "") or "").strip(),
            translate_foreign_sub=bool(cfg.get("sub_translate_foreign", False)),
            skip_online_if_subbed=bool(cfg.get("sub_skip_if_hardsub", True)),
            enable_ffsubsync=bool(cfg.get("sub_ffsubsync", False)),
            translator=self._translator,
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
        )
        self._watcher = Cloud115Watcher(self._data_dir / "cloud115.db")
        self._batch_offline = self._build_batch_offline_manager()

        if self._enabled:
            logger.info(
                f"JavOrganizer 已启用 | 目标存储={self._target_storage()} | 默认目标目录={self._default_target_root()} | "
                f"AI={self._translator.provider}:{self._translator.model}"
            )
            if bool(cfg.get("dict_pack_sync_now", False)):
                cfg["dict_pack_sync_now"] = False
                self._config = cfg
                self.update_config(cfg)
                threading.Thread(target=self.run_sync_dict_pack, kwargs={"force": True}, daemon=True).start()
            elif self._dict_pack and self._dict_pack.enabled and not self._dict_pack.is_ready():
                threading.Thread(target=self.run_sync_dict_pack, kwargs={"force": False}, daemon=True).start()

            if bool(cfg.get("manual_rescrape_stop_now", False)):
                cfg["manual_rescrape_stop_now"] = False
                _MANUAL_STOP_EVENT.set()
                self._save_manual_status(running=False, state="stopping", stop_reason="用户手动停止")
            if bool(cfg.get("manual_rescrape_resume_now", False)):
                cfg["manual_rescrape_resume_now"] = False
                threading.Thread(target=self.run_resume_manual_rescrape, daemon=True).start()
            if bool(cfg.get("manual_retry_pending_uploads", False)):
                cfg["manual_retry_pending_uploads"] = False
                threading.Thread(target=self.run_retry_pending_115_uploads, daemon=True).start()
            self._config = cfg
            self.update_config(cfg)
            self._restore_manual_resume_timer()

            if bool(cfg.get("local_watch_run_once", False)):
                cfg["local_watch_run_once"] = False
                self._config = cfg
                self.update_config(cfg)
                threading.Thread(target=self.run_local_watch, daemon=True).start()
            if bool(cfg.get("mteam_run_once", False)):
                cfg["mteam_run_once"] = False
                self._config = cfg
                self.update_config(cfg)
                threading.Thread(target=self.run_mteam_batch, daemon=True).start()
            if bool(cfg.get("manual_rescrape_run_once", False)):
                manual_dirs = str(cfg.get("manual_rescrape_dir", "") or "").strip()
                manual_num = str(cfg.get("manual_rescrape_number", "") or "").strip()
                refresh_art = bool(cfg.get("manual_rescrape_refresh_artwork", True))
                sync_emby = bool(cfg.get("manual_rescrape_sync_emby", True))
                cfg["manual_rescrape_run_once"] = False
                self._config = cfg
                self.update_config(cfg)
                if manual_dirs:
                    threading.Thread(
                        target=self.run_manual_rescrape_dirs,
                        args=(manual_dirs,),
                        kwargs={
                            "override_number": manual_num,
                            "refresh_artwork": refresh_art,
                            "sync_emby": sync_emby,
                            "force_scrape": True,
                            "fill_missing": bool(cfg.get("manual_rescrape_fill_missing", False)),
                        },
                        daemon=True,
                    ).start()
            if bool(cfg.get("batch_retranslate_run_once", False)):
                bt_since = str(cfg.get("batch_retranslate_since", "2026-12-01 19:30:00") or "2026-12-01 19:30:00").strip()
                bt_rescrape = bool(cfg.get("batch_retranslate_rescrape_missing", True))
                bt_upload = bool(cfg.get("batch_retranslate_upload_115", True))
                bt_emby = bool(cfg.get("batch_retranslate_sync_emby", True))
                bt_reset = bool(cfg.get("batch_retranslate_reset_checkpoint", False))
                cfg["batch_retranslate_run_once"] = False
                cfg["batch_retranslate_reset_checkpoint"] = False
                self._config = cfg
                self.update_config(cfg)
                threading.Thread(
                    target=self.run_batch_retranslate,
                    kwargs={
                        "since": bt_since,
                        "rescrape_missing_plot": bt_rescrape,
                        "upload_115": bt_upload,
                        "sync_emby": bt_emby,
                        "reset_checkpoint": bt_reset,
                    },
                    daemon=True,
                ).start()

            bo_action = str(cfg.get("batch_offline_action", "none") or "none").strip().lower()
            bo_links = str(cfg.get("batch_offline_links", "") or "").strip()
            bo_file = str(cfg.get("batch_offline_file", "") or "").strip()
            bo_pwd = str(cfg.get("batch_offline_zip_pwd", "") or "")
            bo_ed2k_only = bool(cfg.get("batch_offline_ed2k_only", True))
            bo_dedup = bool(cfg.get("batch_offline_dedup", True))
            bo_notify = bool(cfg.get("batch_offline_notify", True))
            bo_batch_size = max(1, min(100, int(cfg.get("batch_offline_batch_size", 85) or 85)))
            bo_cooldown = max(10, int(cfg.get("batch_offline_cooldown", 60) or 60))

            if bo_action and bo_action != "none":
                cfg["batch_offline_action"] = "none"
                if bo_action in ("start", "import"):
                    cfg["batch_offline_links"] = ""
                self._config = cfg
                self.update_config(cfg)
                if bo_action == "reset":
                    self._batch_offline.reset()
                elif bo_action == "pause":
                    self._batch_offline.pause("用户在插件设置暂停")
                elif bo_action in ("start", "import"):
                    def _start_bo():
                        try:
                            if bo_links or bo_file:
                                self._batch_offline.import_and_save_queue(
                                    links_text=bo_links,
                                    file_path=bo_file,
                                    zip_password=bo_pwd,
                                    ed2k_only=bo_ed2k_only,
                                    dedup=bo_dedup,
                                )
                            if bo_action == "start":
                                self._batch_offline.start(
                                    batch_size=bo_batch_size,
                                    cooldown=bo_cooldown,
                                    notify=bo_notify,
                                )
                        except Exception as boe:
                            logger.warning(f"[JavOrganizer] 启动 115 批量离线失败: {boe}")
                            self._send_plugin_notify("⚠️ JavOrganizer 批量离线导入失败", str(boe))
                    threading.Thread(target=_start_bo, daemon=True).start()
            else:
                cur_bo = self._batch_offline.get_status()
                if cur_bo.get("status") == "paused_reload" and cur_bo.get("next_index", 0) < cur_bo.get("total_items", 0):
                    self._batch_offline.start(
                        batch_size=bo_batch_size,
                        cooldown=bo_cooldown,
                        notify=bo_notify,
                    )

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/download_status",
                "endpoint": self.api_download_status,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "查询 qB 已完成视频的上传整理状态",
            },
            {
                "path": "/naming_preview",
                "endpoint": self.api_naming_preview,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "预览命名规则",
            },
            {
                "path": "/ed2k_month",
                "endpoint": self.api_ed2k_month,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "读取 ED2K 默认导出月份",
            },
            {
                "path": "/ed2k.xlsx",
                "endpoint": self.api_ed2k_export,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "下载 ED2K Excel",
            },
            {
                "path": "/ed2k_page_download.xlsx",
                "endpoint": self.api_ed2k_page_download,
                "methods": ["GET"],
                "allow_anonymous": True,
                "summary": "凭查看数据页面签发的短期链接下载 ED2K Excel",
            },
            {
                "path": "/scan_ed2k",
                "endpoint": self.api_scan_ed2k,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "扫描 qB 已完成的视频",
            },
            {
                "path": "/ai_models",
                "endpoint": self.api_ai_models,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "读取当前 AI 模型列表",
                "description": "使用已保存的 AI 引擎、密钥和 Base URL 查询可用模型",
            },
            {
                "path": "/test_scrape",
                "endpoint": self.api_test_scrape,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "测试番号刮削与翻译",
                "description": "输入番号测试多源刮削、翻译与整理路径",
            },
            {
                "path": "/scan_115",
                "endpoint": self.api_scan_115,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "立即扫描 115 转存目录",
                "description": "扫描自定义 115 转存目录中的新增成人影片",
            },
            {
                "path": "/scan_local",
                "endpoint": self.api_scan_local,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "立即扫描本地下载目录并整理",
                "description": "扫描本地下载目录中尚未入库的成人影片并按配置的目标存储（本地或 115）自动刮削整理",
            },
            {
                "path": "/list_115_dirs",
                "endpoint": self.api_list_115_dirs,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "列出 115 子目录",
                "description": "读取 u115 指定路径下的子目录",
            },
            {
                "path": "/history",
                "endpoint": self.api_history,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "获取整理历史",
                "description": "返回最近的成人电影刮削整理历史",
            },
            {
                "path": "/move_115",
                "endpoint": self.api_move_115,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "云端迁移 115 目录文件",
                "description": "将 115 指定目录下的文件迁移到目标目录并清理空目录",
            },
            {
                "path": "/retranslate",
                "endpoint": self.api_retranslate,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "用当前 AI 重新翻译并更新 NFO",
                "description": "强制用当前配置的翻译引擎重译指定番号并更新 115 与本地 NFO",
            },
            {
                "path": "/watermark_preview",
                "endpoint": self.api_watermark_preview,
                "methods": ["GET"],
                "allow_anonymous": True,
                "summary": "获取角标水印风格预览图",
                "description": "实时渲染指定角标风格、位置和字体的 JPEG 预览图",
            },
            {
                "path": "/mteam_preview",
                "endpoint": self.api_mteam_preview,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "预览馒头待下载 LTX 列表",
                "description": "按当前筛选条件试搜馒头站点（不推种）",
            },
            {
                "path": "/mteam_run",
                "endpoint": self.api_mteam_run,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "立即拉取一批馒头 LTX 到 qB",
                "description": "检索馒头免费 LTX 种子并推送到 qB /pt/小姐姐/ 目录",
            },
            {
                "path": "/qb_cleanup",
                "endpoint": self.api_qb_cleanup,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "查看或执行 qB 自动删种队列",
                "description": "查看待清理列表，传 run=true 时立即清理到期已完成任务",
            },
            {
                "path": "/sync_emby_actors",
                "endpoint": self.api_sync_emby_actors,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "同步演员头像到 Emby",
                "description": "使用代理下载高清女优头像并直接推送到 Emby 人物库",
            },
            {
                "path": "/trigger_onestrm",
                "endpoint": self.api_trigger_onestrm,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "补发 OneSTRM 通知生成 STRM",
                "description": "扫描本地镜像目录中缺少 .strm 的影片文件夹并向 OneSTRM 补发入库通知",
            },
            {
                "path": "/rescue_local",
                "endpoint": self.api_rescue_local,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "补救整理本地下载目录中未入库的影片",
                "description": "自动接管被 TMDB 误判或整理失败而滞留在本地 /pt/小姐姐/ 的影片",
            },
            {
                "path": "/notify_strm",
                "endpoint": self.api_notify_strm,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "按指定 115 路径补发 STRM 通知",
                "description": "解析指定 115 视频文件或目录的 fileid 并向 OneSTRM 补发完整 TransferComplete Webhook",
            },
            {
                "path": "/manual_rescrape",
                "endpoint": self.api_manual_rescrape,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "手动指定 115 目录重新识别与刮削",
                "description": "根据手动输入的 115 影片目录（或父目录）重新识别/指定番号、强制刮削翻译、生成封面与 NFO 上传到 115 并同步刷新 Emby",
            },
            {
                "path": "/batch_retranslate",
                "endpoint": self.api_batch_retranslate,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "批量用当前 AI 重译历史入库影片并同步 NFO 与 Emby",
                "description": "使用当前配置的 AI（如 Gemini）批量重译指定时间后的入库影片（带 115 锁、断点续跑，并可选重刮缺失简介），更新 NFO 与 Emby",
            },
            {
                "path": "/clean_junk",
                "endpoint": self.api_clean_junk,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "扫描或清理指定目录中的广告垃圾文件",
                "description": "支持 115 与本地目录深度扫描，默认 dry_run=true 仅预览，传 dry_run=false 时才执行删除",
            },
            {
                "path": "/batch_offline",
                "endpoint": self.api_batch_offline,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "115 批量离线任务管理（查询状态/导入/启动/暂停/重置）",
                "description": "支持 action=status|start|pause|reset|import；支持 ed2k/磁力去重与分批防风控调度",
            },
            {
                "path": "/manual_status",
                "endpoint": self.api_manual_status,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "查看、停止或恢复手动重刮任务",
            },
            {
                "path": "/retry_pending_115_uploads",
                "endpoint": self.api_retry_pending_115_uploads,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "重试待补传的 115 元数据目录",
            },
            {
                "path": "/dict_pack",
                "endpoint": self.api_dict_pack,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "离线翻译词典状态与同步",
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        services: List[Dict[str, Any]] = []
        if not self._enabled:
            return services
        if bool(self._config.get("local_watch_enabled", False)):
            local_mins = max(1, int(self._config.get("local_watch_interval", 5) or 5))
            services.append(
                {
                    "id": "JavOrganizerLocalWatch",
                    "name": "本地下载目录成人影片监控整理",
                    "trigger": IntervalTrigger(minutes=local_mins),
                    "func": self.run_local_watch,
                    "kwargs": {"include_qb": False},
                }
            )
        if self._target_storage() == "u115" and bool(self._config.get("cloud115_enabled", True)):
            interval_mins = max(1, int(self._config.get("cloud115_interval", 3) or 3))
            services.append(
                {
                    "id": "JavOrganizer115Watch",
                    "name": "115转存成人影片监控整理",
                    "trigger": IntervalTrigger(minutes=interval_mins),
                    "func": self.run_cloud115_watch,
                    "kwargs": {},
                }
            )
        if bool(self._config.get("mteam_enabled", False)):
            mt_mins = max(1, int(self._config.get("mteam_interval", 5) or 5))
            services.append(
                {
                    "id": "JavOrganizerMTeamBatch",
                    "name": "馒头 LTX 滚动批量下载",
                    "trigger": IntervalTrigger(minutes=mt_mins),
                    "func": self.run_mteam_batch,
                    "kwargs": {},
                }
            )
        if bool(self._config.get("qb_auto_delete_enabled", True)):
            services.append(
                {
                    "id": "JavOrganizerQbCleanup",
                    "name": "qB 已整理成人种自动清理",
                    "trigger": IntervalTrigger(minutes=2),
                    "func": self.run_qb_cleanup,
                    "kwargs": {},
                }
            )
        if self._ed2k:
            services.append({
                "id": "JavOrganizerQbEd2k",
                "name": "重试整理后的 qB ED2K 收集",
                "trigger": IntervalTrigger(minutes=2),
                "func": self.run_qb_ed2k,
                "kwargs": {},
            })
        if self._watch_local_dirs():
            services.append(
                {
                    "id": "JavOrganizerStrandedRescue",
                    "name": "qB 已完成视频检查与整理",
                    "trigger": IntervalTrigger(minutes=2),
                    "func": self.run_stranded_rescue,
                    "kwargs": {},
                }
            )
        if bool(self._config.get("dict_pack_enabled", False)) and bool(self._config.get("dict_pack_auto_update", True)):
            services.append(
                {
                    "id": "JavOrganizerDictPackUpdate",
                    "name": "离线翻译词典包定时更新",
                    "trigger": IntervalTrigger(hours=24),
                    "func": self.run_sync_dict_pack,
                    "kwargs": {"force": False},
                }
            )
        return services

    # ------------------------------------------------------------------
    # History SQLite
    # ------------------------------------------------------------------
    def _init_history_db(self) -> None:
        with sqlite3.connect(self._history_db) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS organize_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_type TEXT NOT NULL,
                    number TEXT NOT NULL,
                    title TEXT,
                    src_path TEXT NOT NULL,
                    dest_path TEXT NOT NULL,
                    badges TEXT,
                    subtitle_source TEXT,
                    status TEXT NOT NULL,
                    message TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def _add_history(
        self,
        entry_type: str,
        number: str,
        title: str,
        src_path: str,
        dest_path: str,
        badges: List[str],
        subtitle_source: str,
        status: str,
        message: str = "",
    ) -> None:
        try:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with sqlite3.connect(self._history_db) as conn:
                conn.execute(
                    """
                    INSERT INTO organize_history
                    (entry_type, number, title, src_path, dest_path, badges, subtitle_source, status, message, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_type,
                        number,
                        title,
                        src_path,
                        dest_path,
                        ",".join(badges),
                        subtitle_source,
                        status,
                        message,
                        now_str,
                    ),
                )
                conn.commit()
        except Exception as e:
            logger.debug(f"写入 JavOrganizer 历史失败: {e}")

    def _get_history(self, limit: int = 30) -> List[Dict[str, Any]]:
        try:
            with sqlite3.connect(self._history_db) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM organize_history ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def _get_history_summary(self) -> Dict[str, Any]:
        summary = {"total_ok": 0, "today_ok": 0, "manual_ok": 0, "fail_count": 0}
        db_path = getattr(self, "_history_db", None)
        if not db_path:
            return summary
        today_prefix = datetime.now().strftime("%Y-%m-%d")
        try:
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(CASE WHEN status='成功' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN status='成功' AND created_at LIKE ? THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN entry_type='手动重刮' AND status='成功' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN status!='成功' THEN 1 ELSE 0 END), 0)
                    FROM organize_history
                    """,
                    (f"{today_prefix}%",),
                ).fetchone()
                if row:
                    summary = {
                        "total_ok": int(row[0] or 0),
                        "today_ok": int(row[1] or 0),
                        "manual_ok": int(row[2] or 0),
                        "fail_count": int(row[3] or 0),
                    }
        except Exception:
            pass
        return summary

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------
    def _watch_local_dirs(self) -> List[str]:
        raw = str(self._config.get("watch_local_dirs", "/pt/小姐姐/") or "/pt/小姐姐/")
        return [normalize_library_root(x) for x in raw.replace("\n", ",").split(",") if x.strip()]

    def _default_target_root(self) -> str:
        raw = str(self._config.get("target_115_root", DEFAULT_TARGET_ROOT) or DEFAULT_TARGET_ROOT)
        return normalize_library_root(raw)

    def _target_storage(self) -> str:
        raw = str((getattr(self, "_config", None) or {}).get("target_storage", "u115") or "u115").strip().lower()
        return "local" if raw == "local" else "u115"

    def _local_transfer_mode(self) -> str:
        raw = str((getattr(self, "_config", None) or {}).get("local_transfer_mode", "link") or "link").strip().lower()
        return raw if raw in ("link", "move", "copy", "softlink") else "link"

    @staticmethod
    def _is_file_settled(fp: Path, min_age_sec: float = 10.0) -> bool:
        """Return True if local file is not a temp download fragment and hasn't just been modified."""
        low = fp.name.lower()
        if low.endswith((".!qb", ".part", ".tmp", ".downloading", ".aria2")):
            return False
        if min_age_sec > 0:
            try:
                if (time.time() - fp.stat().st_mtime) < min_age_sec:
                    return False
            except OSError:
                return False
        return True

    @staticmethod
    def _transfer_local_file(src: Path, dst: Path, mode: str = "link") -> str:
        """Organize local video to dst via link/move/copy/softlink; fallback link->copy on EXDEV."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if dst.exists() or dst.is_symlink():
                return "exists"
            if src.resolve() == dst.resolve():
                return "exists"
        except OSError:
            if dst.exists() or dst.is_symlink():
                return "exists"

        m = (mode or "link").strip().lower()
        if m == "link":
            try:
                os.link(src, dst)
                return "link"
            except OSError as exc:
                logger.warn(f"[JavOrganizer] 硬链接失败（可能跨磁盘），自动降级为复制: {src} -> {dst} ({exc})")
                shutil.copy2(src, dst)
                return "copy"
        if m == "softlink":
            os.symlink(src, dst)
            return "softlink"
        if m == "move":
            shutil.move(str(src), str(dst))
            return "move"
        shutil.copy2(src, dst)
        return "copy"

    def _cloud115_watch_dirs(self) -> List[str]:
        raw = str(self._config.get("cloud115_watch_dirs", "/云下载") or "/云下载")
        return ["/" + x.strip().strip("/") for x in raw.replace("\n", ",").split(",") if x.strip()]

    def _cloud115_exclude_dirs(self) -> List[str]:
        raw = str(
            self._config.get("cloud115_exclude_dirs", "remux,4k特效remux,纪录片,种子文件")
            or "remux,4k特效remux,纪录片,种子文件"
        )
        return [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]

    def _is_in_local_watch(self, path_str: str) -> bool:
        if not path_str:
            return False
        try:
            path = Path(path_str).resolve()
            return any(within(path, root) for root in self._ed2k_watch_roots())
        except (OSError, RuntimeError, ValueError):
            return False

    def _iter_watched_local_files(self):
        library = Path(self._default_target_root()).resolve() if self._target_storage() == "local" else None
        for root in self._ed2k_watch_roots():
            if library and root != library and within(root, library):
                continue
            for parent, dirs, files in os.walk(root):
                parent = Path(parent)
                if library and library != root and library.parent == parent and library.name in dirs:
                    dirs.remove(library.name)
                dirs.sort()
                for name in sorted(files):
                    yield parent / name

    # ------------------------------------------------------------------
    # Scrape + Translate helper
    # ------------------------------------------------------------------
    def _scrape_and_translate(self, parsed: ParsedFile, force_refresh: bool = False) -> Optional[JavMetadata]:
        if not self._scraper or not self._translator:
            return None
        meta = self._scraper.scrape(parsed, force_refresh=force_refresh)
        if not meta:
            return JavMetadata(
                number=parsed.number,
                title=parsed.number,
                original_title=parsed.number,
                source="local",
                category=parsed.category,
            )
        if parsed.category == "domestic":
            from .translator import to_simplified
            meta.title_zh = to_simplified(meta.title_zh or meta.title)
            if meta.plot and not meta.plot_zh:
                meta.plot_zh = to_simplified(meta.plot)
            self._scraper.save_cache(meta)
            return meta

        dict_pack = getattr(self, "_dict_pack", None)
        if dict_pack and dict_pack.enabled:
            try:
                dict_pack.apply_to_metadata(meta)
                if not meta.title_zh or re.search(r"[\u3040-\u30ff]", meta.title_zh):
                    for candidate in (meta.original_title, meta.title, meta.title_zh):
                        translated = dict_pack.lookup_title(candidate or "")
                        if translated:
                            meta.title_zh = translated
                            break
            except Exception as exc:
                logger.warning(f"[JavOrganizer] 离线翻译词典查询失败，继续使用现有翻译流程: {exc}")

        import re as _re
        has_kana = bool(_re.search(r"[\u3040-\u30ff]", meta.title_zh or ""))
        plot_mode = getattr(self._translator, "plot_translate_mode", "follow_ai")
        need_plot_zh = bool(meta.plot and not meta.plot_zh and plot_mode != "off")
        if plot_mode == "off" and meta.plot_zh:
            meta.plot_zh = ""
        if not meta.title_zh or has_kana or need_plot_zh:
            meta = self._translator.translate_metadata(meta)
            self._scraper.save_cache(meta)
        return meta

    # ------------------------------------------------------------------
    # MP Native Chain Hooks: MediaRecognize -> TransferRename -> TransferComplete
    # ------------------------------------------------------------------
    def _matches_local_file(self, path: Path) -> bool:
        try:
            return path.is_file() and self._file_filter.accepts(path, path.stat().st_size)
        except OSError:
            return False

    def _matches_cloud_file(self, item: FileItem) -> bool:
        return item.type == "file" and self._file_filter.accepts(item.name or item.path, getattr(item, "size", None))

    @eventmanager.register(ChainEventType.MediaRecognize)
    def handle_media_recognize(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        data = event.event_data
        # If another plugin already provided mediainfo, skip
        if isinstance(data.get("mediainfo"), dict):
            return
        raw_title = str(data.get("title") or "").strip()
        meta_obj = data.get("meta")
        org_str = str(getattr(meta_obj, "org_string", "") or "").strip() if meta_obj else ""
        if not raw_title and not org_str:
            return

        if org_str and self._file_filter.denied_name(org_str):
            return
        if raw_title and self._file_filter.denied_name(raw_title):
            return
        parsed = parse_file(raw_title + ".mp4", file_filter=self._file_filter) if raw_title else None
        if not parsed and org_str:
            parsed = parse_file(org_str + ".mp4", file_filter=self._file_filter)
        if not parsed:
            return

        meta = self._scrape_and_translate(parsed)
        if not meta or meta.source == "local":
            return

        logger.info(f"[JavOrganizer] 补充识别命中番号: {parsed.number} (原标题: {raw_title})")

        data["mediainfo"] = {
            "media_source": "jav",
            "media_id": parsed.number,
            "type": MediaType.MOVIE.value,
            "title": f"{parsed.number} {meta.display_title}".strip(),
            "original_title": meta.original_title or meta.title,
            "year": meta.year or "",
            "overview": meta.display_plot,
            "poster_path": meta.cover_url,
            "backdrop_path": meta.cover_url,
            "release_date": meta.release_date,
            "vote_average": meta.rating,
        }

    @eventmanager.register(ChainEventType.TransferRename)
    def handle_transfer_rename(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        ed = event.event_data
        source_path = str(getattr(ed, "source_path", "") or "")
        rename_dict = getattr(ed, "rename_dict", None) or {}
        in_watch = self._is_in_local_watch(source_path)

        # Only intercept files in watched local AV dirs or explicitly recognized by this plugin
        input_name = source_path or str(rename_dict.get("original_name") or "")
        if not self._file_filter.accepts_name(input_name):
            return
        if source_path and Path(source_path).is_file() and not self._matches_local_file(Path(source_path)):
            return
        parsed = parse_file(input_name, file_filter=self._file_filter)
        if not parsed:
            return
        if not in_watch and not (self._scraper and self._scraper.get_cached(parsed.number)):
            return
        parsed = self._enrich_parsed_from_mteam(parsed)

        meta = self._scraper.get_cached(parsed.number) if self._scraper else None
        dest_base = getattr(ed, "path", None)
        target_root = self._default_target_root()
        _, file_abs, rename_str = build_target_paths(
            parsed=parsed,
            default_root=target_root,
            meta=meta,
            library_root=str(dest_base) if dest_base else None,
            naming=self._config,
        )

        # If target_115_root differs from MP directory setting root, keep relative fallback for MP
        if rename_str == file_abs and dest_base:
            prefix = target_root.rstrip("/") + "/"
            if file_abs.startswith(prefix):
                rename_str = file_abs[len(prefix):]

        ed.updated = True
        ed.updated_str = rename_str
        ed.source = "JavOrganizer"
        logger.info(f"[JavOrganizer] 整理重命名: {source_path} -> {rename_str}")

    @eventmanager.register(EventType.TransferComplete)
    def handle_transfer_complete(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        data = event.event_data
        fileitem = data.get("fileitem")
        transferinfo = data.get("transferinfo")
        mediainfo = data.get("mediainfo")
        if not transferinfo or not getattr(transferinfo, "target_item", None):
            return

        target_item: FileItem = transferinfo.target_item
        if target_item.storage != self._target_storage():
            return

        src_path = fileitem.path if fileitem else ""
        media_source = getattr(mediainfo, "media_source", None) if mediainfo else None
        size = getattr(fileitem, "size", None) if fileitem else None
        if size is None:
            size = getattr(target_item, "size", None)
        if not self._file_filter.accepts(src_path or target_item.path, size):
            return
        parsed = (parse_file(src_path, file_filter=self._file_filter) if src_path else None) or parse_file(
            target_item.path, file_filter=self._file_filter,
        )
        if not parsed:
            return
        if media_source != "jav" and not self._is_in_local_watch(src_path):
            return

        # Run post-processing asynchronously so TransferChain isn't blocked
        t = threading.Thread(
            target=self._safe_post_process,
            args=(
                "qB整理",
                parsed,
                Path(src_path) if src_path else None,
                target_item,
                getattr(transferinfo, "target_diritem", None),
                data,
            ),
            daemon=True,
        )
        t.start()

    @eventmanager.register(EventType.TransferFailed)
    def handle_transfer_failed(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        data = event.event_data
        fileitem = data.get("fileitem")
        src_path = str(fileitem.path or "") if fileitem else ""
        if not src_path or not self._is_in_local_watch(src_path):
            return
        local_file = Path(src_path)
        if not self._matches_local_file(local_file):
            return
        parsed = parse_file(local_file, file_filter=self._file_filter)
        if not parsed:
            return
        if self._organize_key(parsed) in self._done_video_keys():
            return
        with self._rescue_lock:
            if src_path in self._rescue_inflight:
                return
            self._rescue_inflight.add(src_path)
        logger.info(f"[JavOrganizer] 捕获到 MP 原生整理失败（疑被 TMDB 误判），启动插件自动接管: {parsed.number} ({src_path})")
        threading.Thread(target=self._rescue_failed_local_event, args=(local_file,), daemon=True).start()

    def _ordinary_local_file_allowed(self, local_file: Path, owned_paths: set[Path]) -> bool:
        try:
            resolved = local_file.resolve()
            return self._is_file_settled(resolved) and not any(within(resolved, root) for root in owned_paths)
        except (OSError, RuntimeError):
            return False

    def _local_ownership(self):
        services = self._get_qb_services(allow_fallback_all=True, include_unselected=True)
        configured = {item["value"] for item in self._fetch_qb_downloader_options()} | set(self._selected_qb_names())
        if (configured - {name for name, _ in services}) or (not services and self._config.get("mteam_enabled")):
            return set(), ["已配置 qB 下载器，但当前不可用，暂缓普通本地目录扫描"]
        return qb_owned_paths(services, self._ed2k_watch_roots())

    def _rescue_failed_local_event(self, local_file: Path) -> None:
        # For qB files, leave the retry to the completion poll instead of assuming a failed event proves completion.
        try:
            owned, warnings = self._local_ownership()
            if not warnings and self._ordinary_local_file_allowed(local_file, owned):
                self._direct_transfer_local_file(local_file)
        finally:
            with self._rescue_lock:
                self._rescue_inflight.discard(str(local_file))

    def _direct_transfer_local_file(self, local_file: Path, expected_size: Optional[int] = None) -> Dict[str, Any]:
        src_path = str(local_file)
        res_out: Dict[str, Any] = {"success": False, "reason": "unknown"}
        parsed = None
        started = time.monotonic()
        try:
            self._set_download_stage(local_file, "processing", "等待或正在识别与刮削")
            with self._rescue_exec_lock:
                if not self._matches_local_file(local_file) or not self._is_in_local_watch(src_path):
                    res_out = {"success": False, "reason": "invalid_local_file"}
                    return res_out
                if expected_size is not None and not verified_size(local_file, expected_size):
                    res_out = {"success": False, "reason": "qb_file_changed"}
                    return res_out
                parsed = parse_file(local_file, file_filter=self._file_filter)
                if not parsed:
                    res_out = {"success": False, "reason": "not_jav"}
                    return res_out
                parsed = self._enrich_parsed_from_mteam(parsed)
                meta = self._scrape_and_translate(parsed)
                if not meta or meta.source == "local":
                    logger.warning(f"[JavOrganizer] 自动接管跳过 ({parsed.number}): 未匹配到在线元数据 (source={getattr(meta, 'source', None)})")
                    res_out = {"success": False, "reason": "no_online_meta", "number": parsed.number}
                    return res_out

                folder_abs, file_abs, _ = build_target_paths(
                    parsed=parsed,
                    default_root=self._default_target_root(),
                    meta=meta,
                    naming=self._config,
                )
                if expected_size is not None and not verified_size(local_file, expected_size):
                    res_out = {"success": False, "reason": "qb_file_changed"}
                    return res_out
                target_storage = self._target_storage()
                if target_storage == "local":
                    dest_path_obj = Path(file_abs)
                    verified_qb_file = None
                    if self._ed2k and self._local_transfer_mode() == "move":
                        try:
                            verified_qb_file = self._ed2k.verify_before_move(
                                self._get_qb_services(allow_fallback_all=True), local_file, self._ed2k_watch_roots()
                            )
                        except Exception as exc:
                            logger.warning(f"[JavOrganizer] 移动前读取 qB 文件清单失败 ({parsed.number}): {exc}")
                    actual_mode = self._transfer_local_file(
                        local_file, dest_path_obj, mode=self._local_transfer_mode()
                    )
                    dest_dir = FileItem(
                        storage="local",
                        type="dir",
                        path=folder_abs,
                        name=Path(folder_abs).name,
                    )
                    size = dest_path_obj.stat().st_size if dest_path_obj.exists() else None
                    target_item = FileItem(
                        storage="local",
                        type="file",
                        path=file_abs,
                        name=dest_path_obj.name,
                        basename=dest_path_obj.stem,
                        extension=dest_path_obj.suffix.lstrip("."),
                        size=size,
                    )
                    logger.info(
                        f"[JavOrganizer] 本地整理接管影片 ({actual_mode}): {local_file.name} -> {file_abs}"
                    )
                    final_path = self._safe_post_process(
                        "本地整理", parsed, local_file, target_item, dest_dir, moved_source=actual_mode == "move",
                        verified_qb_file=verified_qb_file if actual_mode == "move" else None, prepared_meta=meta,
                    )
                    if not final_path:
                        res_out = {"success": False, "reason": "post_process_failed"}
                        return res_out
                    self._reconcile_mp_transfer_history(
                        local_file, parsed, meta, target_item, dest_dir, transfer_mode=actual_mode
                    )
                    res_out = {
                        "success": True,
                        "number": parsed.number,
                        "dest": final_path,
                        "storage": "local",
                        "mode": actual_mode,
                    }
                    return res_out

                with _U115_LOCK:
                    sc = StorageChain()
                    dest_dir = Cloud115Watcher.ensure_u115_folder(sc, folder_abs)
                    if not dest_dir:
                        logger.warning(f"[JavOrganizer] 自动接管失败 ({parsed.number}): 无法创建 115 目录 {folder_abs}")
                        res_out = {"success": False, "reason": "cannot_create_115_dir", "folder": folder_abs}
                        return res_out

                    dest_name = PurePosixPath(file_abs).name
                    existing = sc.get_item(FileItem(storage="u115", path=file_abs))
                    if existing:
                        target_item = existing
                    else:
                        self._set_download_stage(local_file, "uploading", "正在上传正片到 115")
                        logger.info(f"[JavOrganizer] 接管上传本地影片到 115: {local_file.name} -> {file_abs}")
                        upload_start = time.monotonic()
                        uploaded = sc.upload_file(dest_dir, local_file, dest_name)
                        target_item = uploaded or sc.get_item(FileItem(storage="u115", path=file_abs))
                        if target_item:
                            logger.info(f"[JavOrganizer] 115 正片上传已确认 ({parsed.number}): {time.monotonic() - upload_start:.1f} 秒")
                    if not target_item:
                        logger.warning(f"[JavOrganizer] 自动接管失败 ({parsed.number}): 115 上传未返回目标文件 ({file_abs})")
                        res_out = {"success": False, "reason": "upload_failed", "dest": file_abs}
                        return res_out

                final_path = self._safe_post_process("qB整理", parsed, local_file, target_item, dest_dir, prepared_meta=meta)
                if not final_path:
                    res_out = {"success": False, "reason": "post_process_failed"}
                    return res_out
                self._reconcile_mp_transfer_history(local_file, parsed, meta, target_item, dest_dir)
                logger.info(f"[JavOrganizer] qB 补扫处理耗时 ({parsed.number}): {time.monotonic() - started:.1f} 秒")
                res_out = {"success": True, "number": parsed.number, "dest": final_path, "storage": "u115"}
                return res_out
        except Exception as e:
            logger.error(f"[JavOrganizer] 自动接管整理异常 ({src_path}): {e}", exc_info=True)
            res_out = {"success": False, "error": str(e)}
            return res_out
        finally:
            reason = res_out.get("reason")
            if parsed and not res_out.get("success") and reason not in {"post_process_failed", "qb_file_changed"}:
                message = {"no_online_meta": "未匹配到在线元数据",
                           "cannot_create_115_dir": "无法创建 115 目录",
                           "upload_failed": "115 上传未返回目标文件"}.get(reason, "补扫整理异常，详见插件日志")
                self._add_history("本地整理" if self._target_storage() == "local" else "qB整理",
                                  parsed.number, "", src_path, res_out.get("dest", ""), [], "", "失败", message)
            fail_ts = getattr(self, "_rescue_fail_ts", None)
            if isinstance(fail_ts, dict):
                if res_out.get("success") or reason == "qb_file_changed":
                    fail_ts.pop(src_path, None)
                else:
                    fail_ts[src_path] = time.time()
            with self._rescue_lock:
                self._rescue_inflight.discard(src_path)
                self._download_stages.pop(src_path, None)

    def _reconcile_mp_transfer_history(
        self,
        local_file: Path,
        parsed: ParsedFile,
        meta: JavMetadata,
        target_item: FileItem,
        dest_dir: Optional[FileItem],
        transfer_mode: str = "copy",
    ) -> bool:
        """Replace MP native failed transfer history with the rescued success record."""
        try:
            from app.core.context import MediaInfo
            from app.core.metainfo import MetaInfo
            from app.db.transferhistory_oper import TransferHistoryOper
            from app.schemas import TransferInfo

            oper = TransferHistoryOper()
            existing = oper.get_by_src(str(local_file), storage="local")
            if not existing or bool(getattr(existing, "status", False)):
                return False

            size = local_file.stat().st_size if local_file.exists() else None
            src_item = FileItem(
                storage="local",
                type="file",
                path=str(local_file),
                name=local_file.name,
                basename=local_file.stem,
                extension=local_file.suffix.lstrip("."),
                size=size,
            )
            mp_meta = MetaInfo(title=local_file.name)
            mp_media = MediaInfo()
            mp_media.type = MediaType.MOVIE
            mp_media.media_source = "jav"
            mp_media.media_id = parsed.number
            mp_media.title = f"{parsed.number} {meta.display_title}".strip()
            mp_media.year = meta.year or ""
            mp_media.poster_path = meta.cover_url or ""

            tinfo = TransferInfo(
                success=True,
                fileitem=src_item,
                target_item=target_item,
                target_diritem=dest_dir,
                transfer_type=transfer_mode,
                file_list=[str(local_file)],
                file_list_new=[target_item.path],
            )
            oper.add_success(
                fileitem=src_item,
                mode=transfer_mode,
                meta=mp_meta,
                mediainfo=mp_media,
                transferinfo=tinfo,
                downloader=getattr(existing, "downloader", None),
                download_hash=getattr(existing, "download_hash", None),
            )
            logger.info(f"[JavOrganizer] 已将 MP 原生失败记录同步更新为成功: {parsed.number} -> {target_item.path}")
            return True
        except Exception as e:
            logger.debug(f"[JavOrganizer] 同步更新 MP 原生整理历史失败 ({parsed.number}): {e}")
            return False

    # ------------------------------------------------------------------
    # Post-processing: Subtitles + Artwork/Watermark + NFO + 115 Upload + Local Mirror + Webhook + Emby
    # ------------------------------------------------------------------
    def _safe_post_process(
        self,
        entry_type: str,
        parsed: ParsedFile,
        source_video: Optional[Path],
        target_item: FileItem,
        target_diritem: Optional[FileItem],
        raw_event_data: Optional[Dict[str, Any]] = None,
        moved_source: bool = False,
        verified_qb_file: Optional[tuple] = None,
        prepared_meta: Optional[JavMetadata] = None,
    ) -> Optional[str]:
        with _POST_LOCK:
            try:
                return self._post_process_item(
                    entry_type=entry_type,
                    parsed=parsed,
                    source_video=source_video,
                    target_item=target_item,
                    target_diritem=target_diritem,
                    raw_event_data=raw_event_data,
                    moved_source=moved_source,
                    verified_qb_file=verified_qb_file,
                    prepared_meta=prepared_meta,
                )
            except Exception as e:
                logger.error(f"[JavOrganizer] 后处理异常 ({parsed.number}): {e}", exc_info=True)
                self._add_history(
                    entry_type=entry_type,
                    number=parsed.number,
                    title="",
                    src_path=str(source_video or ""),
                    dest_path=target_item.path,
                    badges=parsed.watermark_badges,
                    subtitle_source="",
                    status="失败",
                    message=str(e),
                )

    def _post_process_item(
        self,
        entry_type: str,
        parsed: ParsedFile,
        source_video: Optional[Path],
        target_item: FileItem,
        target_diritem: Optional[FileItem],
        raw_event_data: Optional[Dict[str, Any]] = None,
        cloud_sibling_subs: Optional[List[FileItem]] = None,
        moved_source: bool = False,
        verified_qb_file: Optional[tuple] = None,
        prepared_meta: Optional[JavMetadata] = None,
        refresh_artwork: bool = True,
        sync_emby: Optional[bool] = None,
        pre_scraped_meta: Optional[JavMetadata] = None,
        replace_existing_115_meta: bool = False,
        src_path_override: str = "",
        pre_sub_res: Optional[SubtitleResult] = None,
    ) -> str:
        is_local = target_item.storage == "local"
        storagechain = None if is_local else StorageChain()
        effective_meta = prepared_meta or pre_scraped_meta
        if effective_meta is None:
            parsed = self._enrich_parsed_from_mteam(parsed)
        target_path = PurePosixPath(target_item.path)
        target_folder = str(target_path.parent)
        stem = target_path.stem

        if source_video and effective_meta is not None:
            self._set_download_stage(source_video, "processing", "正片已就位，正在整理字幕、封面和 NFO")
        meta = effective_meta or self._scrape_and_translate(parsed) or JavMetadata(number=parsed.number, title=parsed.number)

        with tempfile.TemporaryDirectory(prefix="javorg_") as tmpdir:
            tmp = Path(tmpdir)
            sub_res: Optional[SubtitleResult] = None

            sub_finder = getattr(self, "_sub_finder", None)
            # 1. Subtitles first (domestic skips online foreign/JAV sub search; reuse prefetched subtitle if ready)
            if pre_sub_res and pre_sub_res.local_path and Path(pre_sub_res.local_path).exists():
                ext = pre_sub_res.ext or Path(pre_sub_res.local_path).suffix.lower() or ".srt"
                lang = pre_sub_res.language or "chs"
                copied_sub = tmp / f"{stem}.{lang}{ext}"
                shutil.copy2(pre_sub_res.local_path, copied_sub)
                sub_res = SubtitleResult(
                    local_path=str(copied_sub),
                    ext=ext,
                    language=lang,
                    source=pre_sub_res.source,
                    translated=pre_sub_res.translated,
                    synced=pre_sub_res.synced,
                )
                if sub_res.language == "chs" and bool(self._config.get("sub_auto_badge", True)):
                    parsed.has_chinese_sub = True
            elif bool(self._config.get("sub_enabled", True)) and sub_finder and not cloud_sibling_subs:
                expected_duration_sec: Optional[float] = None
                if is_local:
                    probe_target = source_video if (source_video and source_video.exists()) else Path(target_item.path)
                    expected_duration_sec = probe_video_duration_sec(probe_target)
                if not expected_duration_sec and isinstance(raw_event_data, dict):
                    raw_dur = raw_event_data.get("play_long") or raw_event_data.get("duration") or 0
                    try:
                        if float(raw_dur) > 60:
                            expected_duration_sec = float(raw_dur)
                    except Exception:
                        pass
                if not expected_duration_sec and getattr(meta, "runtime", 0):
                    try:
                        if int(meta.runtime) > 0:
                            expected_duration_sec = float(int(meta.runtime) * 60)
                    except Exception:
                        pass

                if parsed.category == "domestic":
                    if source_video:
                        sub_res = self._sub_finder._from_local_sibling(source_video, tmp, stem, parsed.number)
                else:
                    local_video_for_sub = source_video if (source_video and source_video.exists()) else (Path(target_item.path) if is_local else None)
                    sub_res = sub_finder.find_and_prepare(
                        parsed=parsed,
                        out_dir=tmp,
                        stem=stem,
                        source_video=local_video_for_sub,
                        expected_duration_sec=expected_duration_sec,
                    )
                if sub_res and sub_res.language == "chs" and bool(self._config.get("sub_auto_badge", True)):
                    parsed.has_chinese_sub = True

            # 2. Re-evaluate routing after subtitle discovery; move on local or 115 if needed
            desired_folder, desired_file, _ = build_target_paths(
                parsed=parsed,
                default_root=self._default_target_root(),
                meta=meta,
                naming=self._config,
            )
            desired_name = PurePosixPath(desired_file).name
            if target_item.path != desired_file and entry_type in ("qB整理", "本地整理", "115转存"):
                if is_local:
                    try:
                        old_local_dir = Path(target_folder)
                        new_local_dir = Path(desired_folder)
                        new_local_dir.mkdir(parents=True, exist_ok=True)
                        new_local_file = Path(desired_file)
                        if new_local_file.exists() or new_local_file.is_symlink():
                            raise FileExistsError(new_local_file)
                        shutil.move(target_item.path, new_local_file)
                        target_folder = desired_folder
                        target_item = FileItem(
                            storage="local",
                            type="file",
                            path=str(new_local_file),
                            name=new_local_file.name,
                            basename=new_local_file.stem,
                            extension=new_local_file.suffix.lstrip("."),
                            size=new_local_file.stat().st_size if new_local_file.exists() else None,
                        )
                        target_diritem = FileItem(
                            storage="local",
                            type="dir",
                            path=desired_folder,
                            name=new_local_dir.name,
                        )
                        logger.info(f"[JavOrganizer] 已按命名规则调整本地路径: {new_local_file}")
                        if old_local_dir.exists() and str(old_local_dir) != self._default_target_root():
                            try:
                                if not any(old_local_dir.iterdir()):
                                    old_local_dir.rmdir()
                            except Exception:
                                pass
                    except Exception as le:
                        logger.warn(f"[JavOrganizer] 调整本地路径失败 ({parsed.number}): {le}")
                elif storagechain is not None:
                    with _U115_LOCK:
                        u115_oper = Cloud115Watcher.get_u115_oper(storagechain)
                        old_dir_item = target_diritem
                        new_dir_item = Cloud115Watcher.ensure_u115_folder(storagechain, desired_folder)
                        if u115_oper and new_dir_item:
                            if self._relocate_115(u115_oper, target_item, desired_folder, desired_name):
                                for subtitle in cloud_sibling_subs or []:
                                    try:
                                        suffix = subtitle.name[len(stem):]
                                        self._relocate_115(u115_oper, subtitle, desired_folder, PurePosixPath(desired_name).stem + suffix)
                                    except Exception as exc:
                                        logger.warning(f"[JavOrganizer] 115 字幕改名失败: {exc}")
                                target_folder = desired_folder
                                target_item = storagechain.get_item(FileItem(storage="u115", path=desired_file)) or FileItem(
                                    storage="u115", path=desired_file, name=desired_name, type="file",
                                    fileid=target_item.fileid, size=target_item.size,
                                )
                                target_diritem = new_dir_item
                                logger.info(f"[JavOrganizer] 已按命名规则调整 115 路径: {desired_file}")
                                if old_dir_item and old_dir_item.path.rstrip('/') != desired_folder.rstrip('/'):
                                    try:
                                        if (old_dir_item.path.rstrip('/') != self._default_target_root().rstrip('/')
                                                and storagechain.list_files(old_dir_item, recursion=False) == []):
                                            self._delete_empty_115_folder(u115_oper, old_dir_item)
                                    except Exception:
                                        pass

            target_path = PurePosixPath(target_item.path.replace("\\", "/"))
            final_stem = target_path.stem
            if sub_res and final_stem != stem:
                old_sub = Path(sub_res.local_path)
                if old_sub.is_file():
                    tail = old_sub.name[len(stem):] if old_sub.name.startswith(stem + ".") else f".{sub_res.language}{sub_res.ext}"
                    sub_res.local_path = str(old_sub.rename(old_sub.with_name(final_stem + tail)))
            stem = final_stem

            if not target_diritem and not is_local and storagechain is not None:
                with _U115_LOCK:
                    target_diritem = Cloud115Watcher.ensure_u115_folder(storagechain, target_folder)

            # 3. Artwork + Watermark
            use_crack_model = bool(self._config.get("watermark_crack_model", True))
            badges = self._filter_enabled_badges(parsed.get_watermark_badges(use_crack_model_badge=use_crack_model))
            art_files = generate_artwork_files(
                out_dir=tmp,
                stem=stem,
                cover_url=meta.cover_url,
                poster_url=meta.poster_url,
                badges=badges,
                watermark_enabled=bool(self._config.get("watermark_enabled", True)),
                watermark_style=str(self._config.get("watermark_style", "pill_row") or "pill_row"),
                watermark_position=str(self._config.get("watermark_position", "top_left") or "top_left"),
                watermark_thumb=bool(self._config.get("watermark_thumb", True)),
                watermark_font=str(self._config.get("watermark_font", "pmzd") or "pmzd"),
                watermark_custom_font=str(self._config.get("watermark_custom_font", "") or "").strip(),
                proxy=str(self._config.get("proxy", "") or "").strip() or None,
                use_mp_proxy=bool(self._config.get("use_mp_proxy", True)),
                name_mode=str(self._config.get("artwork_name_mode", "video_stem")),
            )

            # 4. NFO
            nfo_path = write_nfo(tmp, stem=stem, meta=meta, parsed=parsed, title_override=media_title(parsed, meta, self._config))

            # Collect all files to upload or copy locally
            generated_files: List[Path] = [nfo_path]
            generated_files.extend(art_files.values())
            if sub_res and Path(sub_res.local_path).exists():
                generated_files.append(Path(sub_res.local_path))

            if is_local:
                local_target_dir = Path(target_folder)
                local_target_dir.mkdir(parents=True, exist_ok=True)
                for gf in generated_files:
                    try:
                        shutil.copy2(gf, local_target_dir / gf.name)
                    except Exception as le:
                        logger.warn(f"[JavOrganizer] 写入本地文件 {gf.name} 失败: {le}")
                logger.info(f"[JavOrganizer] 已写入本地元数据/封面/字幕: {local_target_dir}")
            else:
                # 5. Upload to 115 target folder
                if target_diritem and storagechain is not None:
                    if source_video and effective_meta is not None:
                        self._set_download_stage(source_video, "processing", f"正片已就位，正在上传 {len(generated_files)} 个配套文件")
                    meta_upload_start = time.monotonic()
                    with _U115_LOCK:
                        for idx, gf in enumerate(generated_files):
                            if idx > 0:
                                delay = max(0.0, float(self._config.get("upload_115_file_delay", 0) or 0))
                                if delay > 0:
                                    time.sleep(delay)
                            self._upload_115_file(storagechain, target_diritem, gf, parsed.number)
                    if entry_type == "qB整理":
                        logger.info(f"[JavOrganizer] 115 配套文件上传结束 ({parsed.number}): "
                                    f"{len(generated_files)} 项，{time.monotonic() - meta_upload_start:.1f} 秒")

                # 6. Local /媒体库 mirror write (for OneSTRM where download_other_files=no)
                if bool(self._config.get("mirror_local_media", True)) and target_folder.startswith("/媒体库"):
                    local_mirror_dir = Path(target_folder)
                    try:
                        local_mirror_dir.mkdir(parents=True, exist_ok=True)
                        for gf in generated_files:
                            shutil.copy2(gf, local_mirror_dir / gf.name)
                        logger.info(f"[JavOrganizer] 已镜像写入本地元数据/字幕: {local_mirror_dir}")
                    except Exception as me:
                        logger.warn(f"[JavOrganizer] 本地镜像写入失败: {me}")

        # 7. Re-trigger OneSTRM Webhook (only for 115 items)
        webhook_url = str(self._config.get("webhook_url", "") or "").strip()
        if not is_local and webhook_url:
            self._send_webhook(
                webhook_url,
                target_item,
                target_folder,
                target_diritem=target_diritem,
                source_path=str(source_video or ""),
            )

        # 8. Delayed Emby Refresh + Actor Portrait Sync
        if bool(self._config.get("emby_refresh_enabled", True)):
            delay_sec = max(0, int(self._config.get("emby_refresh_delay", 10) or 10))
            threading.Timer(delay_sec, self._refresh_emby, args=(target_item, meta.actors, meta)).start()

        sub_src = sub_res.source if sub_res else ("cloud_sibling" if cloud_sibling_subs else "")
        self._add_history(
            entry_type=entry_type,
            number=parsed.number,
            title=meta.display_title,
            src_path=str(source_video or ""),
            dest_path=f"{target_folder}/{stem}{parsed.ext}",
            badges=badges,
            subtitle_source=sub_src,
            status="成功",
            message=f"源:{','.join(meta.sources_used or [meta.source])}",
        )
        logger.info(f"[JavOrganizer] 完成整理 [{entry_type}]: {parsed.number} -> {target_folder}/{stem}{parsed.ext}")
        if entry_type == "115转存" or (source_video and entry_type in ("qB整理", "本地整理")):
            self._queue_organized_ed2k(
                parsed.number, source_video, target_item, raw_event_data, moved_source, verified_qb_file
            )

        if self._mteam_store:
            try:
                self._mteam_store.mark_number_done(parsed.number)
            except Exception:
                pass
            if (
                entry_type in ("qB整理", "本地整理")
                and source_video
                and bool(self._config.get("qb_auto_delete_enabled", True))
                and self._is_in_local_watch(str(source_video))
            ):
                unsafe_symlink = False
                if is_local:
                    dest_p = Path(f"{target_folder}/{stem}{parsed.ext}")
                    try:
                        if dest_p.is_symlink() or str(source_video) == str(dest_p):
                            unsafe_symlink = True
                    except OSError:
                        unsafe_symlink = True
                if not unsafe_symlink:
                    delay_mins = max(1, int(self._config.get("qb_auto_delete_delay", 5) or 5))
                    self._mteam_store.enqueue_cleanup(
                        number=parsed.number,
                        source_path=str(source_video),
                        delay_minutes=delay_mins,
                    )
                    threading.Timer(delay_mins * 60 + 5, self.run_qb_cleanup).start()
                    logger.info(f"[JavOrganizer] 已加入 qB 延迟删种队列 ({delay_mins} 分钟后清理): {source_video}")

        return target_item.path

    def _filter_enabled_badges(self, badges: List[str]) -> List[str]:
        allowed_raw = self._config.get("watermark_badges")
        if not allowed_raw:
            return badges
        if isinstance(allowed_raw, str):
            allowed = {x.strip() for x in allowed_raw.split(",") if x.strip()}
        else:
            allowed = set(allowed_raw)
        return [b for b in badges if b in allowed]

    @staticmethod
    def _send_webhook(
        url: str,
        target_item: FileItem,
        target_folder: str,
        target_diritem: Optional[FileItem] = None,
        source_path: str = "",
    ) -> int:
        def _dump_item(item: Optional[FileItem]) -> Dict[str, Any]:
            if item is None:
                return {}
            if hasattr(item, "model_dump"):
                return dict(item.model_dump())
            if hasattr(item, "dict"):
                return dict(item.dict())
            return dict(getattr(item, "__dict__", {}))

        folder_clean = "/" + target_folder.strip("/")
        folder_name = PurePosixPath(folder_clean).name or ""
        dir_id = getattr(target_diritem, "fileid", None) if target_diritem else None

        dir_dict = _dump_item(target_diritem)
        dir_dict.setdefault("storage", target_item.storage)
        dir_dict["storage"] = dir_dict.get("storage") or target_item.storage
        dir_dict["type"] = "dir"
        dir_dict["path"] = folder_clean.rstrip("/") + "/"
        dir_dict["name"] = dir_dict.get("name") or folder_name
        if dir_id is not None:
            dir_dict["fileid"] = dir_id

        item_path_obj = PurePosixPath(target_item.path)
        item_name = target_item.name or item_path_obj.name
        item_stem = item_path_obj.stem
        item_ext = item_path_obj.suffix.lstrip(".")
        item_dict = _dump_item(target_item)
        item_dict["storage"] = item_dict.get("storage") or target_item.storage
        item_dict["type"] = "file"
        item_dict["path"] = target_item.path
        item_dict["name"] = item_name
        item_dict["basename"] = item_dict.get("basename") or item_stem
        item_dict["extension"] = item_dict.get("extension") or item_ext
        item_dict["fileid"] = item_dict.get("fileid") if item_dict.get("fileid") is not None else getattr(target_item, "fileid", None)
        if not item_dict.get("parent_fileid") and dir_id is not None:
            item_dict["parent_fileid"] = dir_id
        item_dict["pickcode"] = item_dict.get("pickcode") if item_dict.get("pickcode") is not None else getattr(target_item, "pickcode", None)
        item_dict["size"] = item_dict.get("size") if item_dict.get("size") is not None else getattr(target_item, "size", None)

        src = source_path or target_item.path
        src_name = PurePosixPath(src).name
        file_size = int(getattr(target_item, "size", 0) or 0)
        fileitem_dict = {
            "storage": "local",
            "type": "file",
            "path": src,
            "name": src_name,
        }

        payload = {
            "type": "transfer.complete",
            "data": {
                "fileitem": fileitem_dict,
                "meta": {
                    "title": item_stem,
                    "org_string": item_name,
                },
                "mediainfo": {
                    "type": "电影",
                    "title": item_stem,
                },
                "transferinfo": {
                    "success": True,
                    "fileitem": fileitem_dict,
                    "target_item": item_dict,
                    "target_diritem": dir_dict,
                    "transfer_type": "copy",
                    "file_count": 1,
                    "file_list": [src],
                    "file_list_new": [target_item.path],
                    "total_size": file_size,
                    "fail_list": [],
                },
            },
        }
        try:
            import urllib.parse as _up
            host = (_up.urlparse(url).hostname or "").lower()
            is_local = host in ("localhost", "127.0.0.1") or host.startswith(("172.", "192.168.", "10."))
            kw = {"proxies": {"http": None, "https": None}} if is_local else {}
            r = requests.post(url, json=payload, timeout=10, **kw)
            resp_snippet = (r.text or "").strip().replace("\n", " ")[:200]
            logger.info(f"[JavOrganizer] 补发 Webhook ({url}) -> HTTP {r.status_code} {resp_snippet}")
            return r.status_code
        except Exception as e:
            logger.warn(f"[JavOrganizer] 补发 Webhook 失败: {e}")
            return 0

    @staticmethod
    def _get_emby_credentials() -> Tuple[str, str]:
        try:
            services = MediaServerHelper().get_services() or {}
            for svc in services.values():
                if not svc:
                    continue
                cfg = getattr(getattr(svc, "config", None), "config", None) or {}
                inst = getattr(svc, "instance", None)
                host = str(cfg.get("host") or getattr(inst, "_host", "") or "").strip().rstrip("/")
                apikey = str(cfg.get("apikey") or getattr(inst, "_apikey", "") or "").strip()
                stype = str(getattr(getattr(svc, "config", None), "type", "") or "").lower()
                if host and apikey and ("emby" in stype or not stype):
                    return host, apikey
        except Exception as e:
            logger.debug(f"[JavOrganizer] 读取 Emby 配置失败: {e}")
        return "", ""

    def _sync_emby_actor_images(self, actors: Optional[List[ActorInfo]]) -> Dict[str, Any]:
        if not actors:
            return {"synced": [], "failed": []}
        host, apikey = self._get_emby_credentials()
        if not host or not apikey:
            return {"synced": [], "failed": [], "reason": "no_emby"}

        import base64 as _b64
        import urllib.parse as _up
        from io import BytesIO

        proxy = str(self._config.get("proxy", "") or "").strip() or None
        use_mp_proxy = bool(self._config.get("use_mp_proxy", True))
        synced: List[str] = []
        failed: List[str] = []

        for actor in actors:
            name = (actor.name or "").strip()
            if not name:
                continue
            url = ""
            if self._scraper and getattr(self._scraper, "gfriends", None):
                url = self._scraper.gfriends.lookup(name)
            url = url or actor.thumb
            if not url:
                continue

            img = download_image(url, proxy=proxy, use_mp_proxy=use_mp_proxy)
            if not img:
                failed.append(name)
                continue
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=92)
            b64_bytes = _b64.b64encode(buf.getvalue())

            person_id = None
            for attempt in range(2):
                try:
                    r = requests.get(
                        f"{host}/emby/Persons/{_up.quote(name)}?api_key={apikey}",
                        timeout=10,
                    )
                    if r.status_code == 200:
                        person_id = r.json().get("Id")
                    if not person_id:
                        r2 = requests.get(
                            f"{host}/emby/Persons?SearchTerm={_up.quote(name)}&api_key={apikey}",
                            timeout=10,
                        )
                        if r2.status_code == 200:
                            for it in (r2.json() or {}).get("Items") or []:
                                if str(it.get("Name") or "").strip() == name:
                                    person_id = it.get("Id")
                                    break
                except Exception:
                    pass
                if person_id:
                    break
                if attempt == 0:
                    time.sleep(3)

            if not person_id:
                failed.append(name)
                continue

            try:
                up_res = requests.post(
                    f"{host}/emby/Items/{person_id}/Images/Primary?api_key={apikey}",
                    headers={"Content-Type": "image/jpeg"},
                    data=b64_bytes,
                    timeout=15,
                )
                if up_res.status_code in (200, 204):
                    synced.append(name)
                    logger.info(f"[JavOrganizer] 已推送高清女优头像到 Emby: {name} (id={person_id})")
                else:
                    failed.append(name)
            except Exception:
                failed.append(name)

        return {"synced": synced, "failed": failed}

    def _refresh_emby(
        self,
        target_item: FileItem,
        actors: Optional[List[ActorInfo]] = None,
        meta: Optional[JavMetadata] = None,
    ) -> None:
        try:
            selected_libs = self._config.get("emby_libraries") or []
            if isinstance(selected_libs, str):
                selected_libs = [x.strip() for x in selected_libs.split(",") if x.strip()]
            services = MediaServerHelper().get_services() or {}
            for name, service in services.items():
                if not service or not service.instance:
                    continue
                inst = service.instance
                if hasattr(inst, "refresh_library_by_items"):
                    items = [
                        RefreshMediaItem(
                            title=target_item.name,
                            year="",
                            type=MediaType.MOVIE,
                            category="",
                            target_path=Path(target_item.path),
                        )
                    ]
                    inst.refresh_library_by_items(items)
                    logger.info(f"[JavOrganizer] 已触发媒体服务器 {name} 局部刷新: {target_item.path}")
                elif hasattr(inst, "refresh_root_library"):
                    inst.refresh_root_library()
                    logger.info(f"[JavOrganizer] 已触发媒体服务器 {name} 根目录刷新")
            if meta:
                self._sync_emby_item_metadata(target_item, meta)
            if actors:
                time.sleep(4)
                self._sync_emby_actor_images(actors)
        except Exception as e:
            logger.warn(f"[JavOrganizer] 刷新 Emby 失败: {e}")

    def _sync_emby_item_metadata(self, target_item: FileItem, meta: JavMetadata) -> None:
        host, apikey = self._get_emby_credentials()
        if not host or not apikey:
            return
        try:
            users = requests.get(f"{host}/emby/Users?api_key={apikey}", timeout=10).json()
            if not users:
                return
            uid = users[0]["Id"]
            import urllib.parse as _up

            search = requests.get(
                f"{host}/emby/Users/{uid}/Items?Recursive=true&SearchTerm={_up.quote(meta.number)}&Fields=Path,Overview&api_key={apikey}",
                timeout=10,
            ).json()
            target_stem = Path(target_item.path).stem
            for it in search.get("Items") or []:
                p = str(it.get("Path") or "")
                if meta.number in p or (target_stem and target_stem in p):
                    item_id = it.get("Id")
                    full = requests.get(f"{host}/emby/Users/{uid}/Items/{item_id}?api_key={apikey}", timeout=10).json()
                    title = meta.display_title
                    full["Name"] = f"{meta.number} {title}" if not title.startswith(meta.number) else title
                    if meta.display_plot:
                        full["Overview"] = meta.display_plot
                    requests.post(f"{host}/emby/Items/{item_id}?api_key={apikey}", json=full, timeout=10)
                    logger.info(f"[JavOrganizer] 已同步 Emby 标题与简介: {meta.number} (id={item_id})")
                    break
        except Exception as e:
            logger.debug(f"[JavOrganizer] 同步 Emby 简介失败: {e}")

    # ------------------------------------------------------------------
    # 115 Transfer Watcher Service
    # ------------------------------------------------------------------
    @staticmethod
    def _relocate_115(operator, item: FileItem, folder: str, name: str) -> bool:
        if PurePosixPath(item.path).parent != PurePosixPath(folder):
            moved = operator.move(item, Path(folder), name)
            try:
                confirmed = operator.get_item_strict(Path(folder) / name)
                if confirmed and confirmed.type == "file" and (not item.size or confirmed.size == item.size):
                    return True
            except Exception as exc:
                logger.warning(f"[JavOrganizer] 115 跨目录移动后二次确认失败: {exc}")
            return bool(moved)
        if PurePosixPath(item.path).name == name:
            return True
        try:
            current = operator.get_item_strict(Path(item.path))
            if (not current or not current.fileid or current.type != "file"
                    or (item.fileid and item.fileid != current.fileid)
                    or (item.size is not None and item.size != current.size)):
                return False
            dest = Path(folder) / name
            if operator.get_item_strict(dest) or not operator.rename(current, name):
                return False
            renamed = operator.get_item_strict(dest)
            return bool(renamed and renamed.fileid == current.fileid and renamed.size == current.size)
        except Exception as exc:
            logger.warning(f"[JavOrganizer] 115 同目录改名无法确认: {exc}")
            return False

    def _delete_empty_115_folder(self, operator, item):
        # Call under _U115_LOCK after confirming the folder contains no entries.
        wait = 1.5 - (time.monotonic() - self._last_115_folder_delete)
        if wait > 0:
            time.sleep(wait)
        try:
            return operator.delete(item)
        finally:
            self._last_115_folder_delete = time.monotonic()
    def _apply_sibling_sub_badge(self, parsed: ParsedFile, sibling_subs: Optional[List[Any]]) -> None:
        """Apply Chinese subtitle flag and normalize suffix tokens when sibling subtitle files exist."""
        if sibling_subs and bool(self._config.get("sub_auto_badge", True)) and not parsed.has_chinese_sub:
            parsed.has_chinese_sub = True
            if parsed.suffix_tokens:
                if "U" in parsed.suffix_tokens:
                    parsed.suffix_tokens = ["UC" if t == "U" else t for t in parsed.suffix_tokens]
                elif "C" not in parsed.suffix_tokens and "UC" not in parsed.suffix_tokens:
                    res_idx = next((i for i, t in enumerate(parsed.suffix_tokens) if t in ("4K", "8K")), len(parsed.suffix_tokens))
                    parsed.suffix_tokens.insert(res_idx, "C")

    def api_clean_junk(self, dir_path: str = "", dry_run: bool = True, max_depth: int = 2):
        raw_dir = str(dir_path or "").strip()
        if not raw_dir:
            return {"success": False, "message": "请提供 dir_path 参数"}
        clean_path = "/" + raw_dir.strip("/")
        depth = max(1, min(3, int(max_depth or 2)))
        found: List[Dict[str, Any]] = []
        deleted: List[Dict[str, Any]] = []
        scanned_dirs = 0

        use_local = self._target_storage() == "local"
        if not use_local and Path(clean_path).exists():
            # Explicit non-library local path only exists on local disk; check u115 first otherwise
            pass

        if not use_local:
            sc = StorageChain()
            with _U115_LOCK:
                u115_oper = Cloud115Watcher.get_u115_oper(sc)
                root_item = sc.get_item(FileItem(storage="u115", path=clean_path + "/")) or sc.get_item(
                    FileItem(storage="u115", path=clean_path)
                )
                if not root_item or not u115_oper:
                    if not Path(clean_path).exists():
                        return {"success": False, "message": f"115 路径不存在或未挂载: {clean_path}"}
                    use_local = True
                else:
                    queue: List[Tuple[FileItem, int]] = [(root_item, 1)]
                    while queue:
                        cur_dir, cur_d = queue.pop(0)
                        scanned_dirs += 1
                        entries = sc.list_files(cur_dir, recursion=False) or []
                        for it in entries:
                            if it.type == "dir":
                                if cur_d < depth:
                                    queue.append((it, cur_d + 1))
                            elif it.type == "file":
                                sz = getattr(it, "size", None)
                                if is_junk_ad_file(it.name, sz):
                                    rec = {"path": it.path, "name": it.name, "size": sz, "storage": "u115"}
                                    found.append(rec)
                                    if not dry_run:
                                        try:
                                            if u115_oper.delete(it):
                                                deleted.append(rec)
                                                mirror_p = Path(it.path)
                                                if it.path.startswith("/媒体库") and mirror_p.is_file():
                                                    mirror_p.unlink(missing_ok=True)
                                        except Exception:
                                            pass
                        if queue:
                            time.sleep(0.2)

        if use_local:
            lp = Path(clean_path)
            if not lp.exists() or not lp.is_dir():
                return {"success": False, "message": f"本地目录不存在: {clean_path}"}
            queue_local: List[Tuple[Path, int]] = [(lp, 1)]
            while queue_local:
                cur_lp, cur_d = queue_local.pop(0)
                scanned_dirs += 1
                try:
                    entries_local = sorted(cur_lp.iterdir())
                except OSError:
                    continue
                for p in entries_local:
                    if p.is_dir():
                        if cur_d < depth:
                            queue_local.append((p, cur_d + 1))
                    elif p.is_file():
                        try:
                            sz = p.stat().st_size
                        except OSError:
                            sz = None
                        if is_junk_ad_file(p.name, sz):
                            rec = {"path": str(p), "name": p.name, "size": sz, "storage": "local"}
                            found.append(rec)
                            if not dry_run:
                                try:
                                    p.unlink()
                                    deleted.append(rec)
                                except Exception:
                                    pass

        return {
            "success": True,
            "storage": "local" if use_local else "u115",
            "dry_run": bool(dry_run),
            "dir": clean_path,
            "max_depth": depth,
            "scanned_dirs": scanned_dirs,
            "found_count": len(found),
            "deleted_count": len(deleted),
            "found": found,
            "deleted": deleted,
        }

    def _prepare_cloud115_candidate(
        self,
        video_item: FileItem,
        sibling_subs: List[FileItem],
        parent_dir_item: Optional[FileItem],
    ) -> Tuple[Optional[ParsedFile], Optional[JavMetadata], Optional[Path], Optional[SubtitleResult]]:
        """Read-only per-item prep (parse, scrape/translate, pre-fetch subtitle) safe for worker threads."""
        parsed = parse_file(
            video_item.path,
            extra_context=parent_dir_item.name if parent_dir_item else "",
            file_filter=self._file_filter,
        )
        if not parsed:
            return None, None, None, None
        parsed = self._enrich_parsed_from_mteam(parsed)
        self._apply_sibling_sub_badge(parsed, sibling_subs)

        meta = self._scrape_and_translate(parsed)
        if not meta or meta.source == "local":
            return parsed, meta, None, None

        pre_tmp: Optional[Path] = None
        pre_sub_res: Optional[SubtitleResult] = None
        sub_finder = getattr(self, "_sub_finder", None)
        if (
            bool(self._config.get("sub_enabled", True))
            and sub_finder
            and not sibling_subs
            and parsed.category != "domestic"
        ):
            expected_dur: Optional[float] = None
            if getattr(meta, "runtime", 0):
                try:
                    if int(meta.runtime) > 0:
                        expected_dur = float(int(meta.runtime) * 60)
                except Exception:
                    pass
            pre_tmp = Path(tempfile.mkdtemp(prefix="javpre_"))
            try:
                pre_sub_res = sub_finder.find_and_prepare(
                    parsed=parsed,
                    out_dir=pre_tmp,
                    stem=parsed.output_stem,
                    source_video=None,
                    expected_duration_sec=expected_dur,
                )
                if pre_sub_res and pre_sub_res.language == "chs" and bool(self._config.get("sub_auto_badge", True)):
                    parsed.has_chinese_sub = True
            except Exception:
                pass
        return parsed, meta, pre_tmp, pre_sub_res

    def run_cloud115_watch(self, force: bool = False) -> Dict[str, Any]:
        if not self._enabled or not self._watcher or self._target_storage() != "u115":
            return {"skipped": True, "reason": "disabled"}
        cooldown_until = float(_RT.get("cloud115_cooldown_until", 0) or 0)
        if not force and cooldown_until > time.time():
            return {"skipped": True, "reason": "risk_cooldown", "remaining": int(cooldown_until - time.time())}
        scan_lock = getattr(self, "_scan_lock", _GLOBAL_SCAN_LOCK)
        if not scan_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        summary = {"scanned": 0, "processed": 0, "errors": 0, "life_events": 0, "items": []}
        try:
            cookie = str(self._config.get("cloud115_cookie", "") or "").strip()
            if cookie and not force:
                evs = self._watcher.poll_life_events(cookie)
                if getattr(self._watcher, "last_cookie_error", ""):
                    self._notify_115_cookie_expired(self._watcher.last_cookie_error)
                summary["life_events"] = len(evs)
                if (
                    len(evs) == 0
                    and self._watcher.has_life_baseline()
                    and (time.time() - self._last_115_full_scan) < 900
                ):
                    return {**summary, "skipped": True, "reason": "no_life_events"}

            if not _U115_LOCK.acquire(blocking=False):
                return {**summary, "skipped": True, "reason": "u115_busy"}
            try:
                storagechain = StorageChain()
                u115_oper = Cloud115Watcher.get_u115_oper(storagechain)
                if not u115_oper:
                    return {**summary, "skipped": True, "reason": "u115_not_configured"}

                candidates = self._watcher.scan_watch_dirs(
                    storagechain=storagechain,
                    watch_dirs=self._cloud115_watch_dirs(),
                    exclude_dirs=self._cloud115_exclude_dirs(),
                    file_filter=self._file_filter,
                )
                self._last_115_full_scan = time.time()
            finally:
                _U115_LOCK.release()
            summary["scanned"] = len(candidates)
            mode = str(self._config.get("cloud115_mode", "move") or "move").lower()
            clean_empty = bool(self._config.get("cloud115_clean_empty", True))
            consecutive_115_failures = 0

            def _iter_prepared_candidates():
                if len(candidates) <= 1:
                    for c in candidates:
                        yield c, self._prepare_cloud115_candidate(*c)
                    return
                with ThreadPoolExecutor(max_workers=3, thread_name_prefix="javorg_pre") as pool:
                    pending = deque()
                    it = iter(candidates)
                    while len(pending) < 4:
                        try:
                            c = next(it)
                            pending.append((c, pool.submit(self._prepare_cloud115_candidate, *c)))
                        except StopIteration:
                            break
                    while pending:
                        c, fut = pending.popleft()
                        try:
                            nx = next(it)
                            pending.append((nx, pool.submit(self._prepare_cloud115_candidate, *nx)))
                        except StopIteration:
                            pass
                        try:
                            prep = fut.result()
                        except Exception:
                            prep = (None, None, None, None)
                        yield c, prep

            for (video_item, sibling_subs, parent_dir_item), (parsed, meta, pre_tmp, pre_sub_res) in _iter_prepared_candidates():
                try:
                    fkey = f"u115:{video_item.fileid or video_item.path}"
                    if not parsed:
                        continue
                    if not meta or meta.source == "local":
                        logger.info(f"[JavOrganizer] 115 监控跳过未命中在线源的文件: {video_item.path}")
                        self._watcher.mark_processed(fkey, video_item.path, "", "skipped_no_meta")
                        continue
                    if self._watcher.is_processed(fkey):
                        continue

                    folder_abs, file_abs, _ = build_target_paths(
                        parsed=parsed,
                        default_root=self._default_target_root(),
                        meta=meta,
                        naming=self._config,
                    )
                    dest_name = PurePosixPath(file_abs).name
                    dest_stem = PurePosixPath(file_abs).stem
                    moved_file_abs = file_abs

                    with _U115_LOCK:
                        dest_dir_item = Cloud115Watcher.ensure_u115_folder(storagechain, folder_abs)
                        if not dest_dir_item:
                            summary["errors"] += 1
                            consecutive_115_failures += 1
                            cooldown = self._detect_115_risk_cooldown(u115_oper)
                            if cooldown > 0 or consecutive_115_failures >= 3:
                                summary["stopped"] = "115 风控冷却" if cooldown > 0 else "连续 3 次 115 操作失败"
                                _RT["cloud115_cooldown_until"] = time.time() + max(cooldown, 1800) + 1800
                                logger.warning(f"[JavOrganizer] 115 转存监控已熔断: {summary['stopped']}")
                                break
                            continue

                        move_error = ""
                        try:
                            ok = (
                                u115_oper.copy(video_item, Path(folder_abs), dest_name)
                                if mode == "copy"
                                else u115_oper.move(video_item, Path(folder_abs), dest_name)
                            )
                        except Exception as exc:
                            ok = False
                            move_error = str(exc)
                            logger.warning(f"[JavOrganizer] 115 转存移动失败 ({video_item.path}): {exc}")
                        if not ok and mode != "copy":
                            if storagechain.get_item(FileItem(storage="u115", path=video_item.path)) is None:
                                moved_fallback = f"{folder_abs}/{video_item.name}"
                                if storagechain.get_item(FileItem(storage="u115", path=moved_fallback)):
                                    moved_file_abs = moved_fallback
                                ok = True
                        if not ok:
                            summary["errors"] += 1
                            consecutive_115_failures += 1
                            cooldown = self._detect_115_risk_cooldown(u115_oper, move_error)
                            if cooldown > 0 or consecutive_115_failures >= 3:
                                summary["stopped"] = "115 风控冷却" if cooldown > 0 else "连续 3 次 115 操作失败"
                                _RT["cloud115_cooldown_until"] = time.time() + max(cooldown, 1800) + 1800
                                logger.warning(f"[JavOrganizer] 115 转存监控已熔断: {summary['stopped']}")
                                break
                            continue
                        consecutive_115_failures = 0

                        # Also move/copy sibling subtitles in 115 folder
                        moved_subs: List[FileItem] = []
                        for sub_item in sibling_subs:
                            sub_ext = Path(sub_item.name).suffix.lower()
                            sub_new_name = f"{dest_stem}.chs{sub_ext}"
                            sub_ok = (
                                u115_oper.copy(sub_item, Path(folder_abs), sub_new_name)
                                if mode == "copy"
                                else u115_oper.move(sub_item, Path(folder_abs), sub_new_name)
                            )
                            if not sub_ok and mode != "copy":
                                if storagechain.get_item(FileItem(storage="u115", path=f"{folder_abs}/{sub_new_name}")):
                                    try:
                                        u115_oper.delete(sub_item)
                                        sub_ok = True
                                    except Exception:
                                        pass
                            if sub_ok:
                                moved_subs.append(sub_item)

                        moved_name = PurePosixPath(moved_file_abs).name
                        new_video_item = storagechain.get_item(FileItem(storage="u115", path=moved_file_abs)) or FileItem(
                            storage="u115", path=moved_file_abs, name=moved_name, type="file"
                        )

                    final_file_abs = self._post_process_item(
                        entry_type="115转存",
                        parsed=parsed,
                        source_video=None,
                        target_item=new_video_item,
                        target_diritem=dest_dir_item,
                        cloud_sibling_subs=moved_subs,
                        pre_scraped_meta=meta,
                        pre_sub_res=pre_sub_res,
                    ) or moved_file_abs
                    self._watcher.mark_processed(fkey, video_item.path, final_file_abs, "done")

                    # Clean leftover subtitles, system/ad junk, & empty source subfolder after move
                    if mode == "move" and parent_dir_item and (clean_junk or clean_empty):
                        with _U115_LOCK:
                            try:
                                rem = storagechain.list_files(parent_dir_item, recursion=False) or []
                                if clean_empty and is_cleanable_watch_subfolder(
                                    parent_dir_item.name, rem, clean_junk=clean_junk
                                ):
                                    if u115_oper.delete(parent_dir_item):
                                        deleted_parent_ids.add(str(getattr(parent_dir_item, "fileid", "") or parent_dir_item.path))
                                        summary["cleaned_dirs"].append(parent_dir_item.path)
                                        logger.info(
                                            f"[JavOrganizer] 已清理 115 来源目录（空/系统元数据/广告与残留字幕）: {parent_dir_item.path}"
                                        )
                                elif (
                                    clean_junk
                                    and rem
                                    and all(is_disposable_cloud_entry(x, allow_subtitles=False) for x in rem)
                                ):
                                    deleted_names: List[str] = []
                                    for jf in rem:
                                        try:
                                            if u115_oper.delete(jf):
                                                deleted_names.append(jf.name)
                                        except Exception:
                                            pass
                                    if deleted_names:
                                        logger.info(
                                            f"[JavOrganizer] 已清理 115 来源目录垃圾文件 ({len(deleted_names)} 个): "
                                            f"{parent_dir_item.path} -> {', '.join(deleted_names)}"
                                        )
                            except Exception:
                                pass

                    summary["processed"] += 1
                    summary["items"].append({"number": parsed.number, "dest": final_file_abs})
                finally:
                    if pre_tmp and pre_tmp.exists():
                        shutil.rmtree(pre_tmp, ignore_errors=True)

            # Sweep historical empty / @eaDir-only / leftover-sub-only JAV folders left in 115 watch dirs
            if mode == "move" and clean_empty and cleanable_dirs:
                for dir_item, _ in cleanable_dirs:
                    dkey = str(getattr(dir_item, "fileid", "") or dir_item.path)
                    if dkey in deleted_parent_ids:
                        continue
                    with _U115_LOCK:
                        try:
                            rem = storagechain.list_files(dir_item, recursion=False) or []
                            if is_cleanable_watch_subfolder(dir_item.name, rem, clean_junk=clean_junk):
                                if u115_oper.delete(dir_item):
                                    deleted_parent_ids.add(dkey)
                                    summary["cleaned_dirs"].append(dir_item.path)
                                    logger.info(
                                        f"[JavOrganizer] 已清理 115 监控残留文件夹 ({len(rem)} 项残留): {dir_item.path}"
                                    )
                                    time.sleep(1.5)
                        except Exception:
                            pass
        finally:
            scan_lock.release()
        return summary

    # ------------------------------------------------------------------
    # M-Team LTX Batch Downloader & Safe qB Auto-Cleanup
    # ------------------------------------------------------------------
    def _enrich_parsed_from_mteam(self, parsed: ParsedFile) -> ParsedFile:
        if not self._mteam_store:
            return parsed
        try:
            hint = self._mteam_store.get_feature_hint_by_number(parsed.number)
        except Exception:
            return parsed
        if not hint:
            return parsed

        changed = False
        hint_model = str(hint.get("crack_model") or ("LTX" if hint.get("is_ltx") else "")).strip()
        if hint_model and not parsed.crack_model:
            parsed.crack_model = hint_model
            parsed.is_ltx = hint_model == "LTX"
            parsed.is_cracked = True
            parsed.is_uncensored = False
            changed = True
        elif hint.get("is_ltx") and not parsed.is_ltx:
            parsed.is_ltx = True
            parsed.crack_model = parsed.crack_model or "LTX"
            parsed.is_cracked = True
            parsed.is_uncensored = False
            changed = True
        elif hint.get("is_cracked") and not parsed.is_cracked:
            parsed.is_cracked = True
            parsed.is_uncensored = False
            changed = True
        if hint.get("has_chinese_sub") and not parsed.has_chinese_sub:
            parsed.has_chinese_sub = True
            changed = True

        if changed and not parsed.is_leak:
            tokens: List[str] = []
            if parsed.is_ltx:
                tokens.append("LTX")
            elif parsed.is_cracked and parsed.has_chinese_sub:
                tokens.append("UC")
            elif parsed.is_cracked:
                tokens.append("U")
            if parsed.has_chinese_sub and "UC" not in tokens:
                tokens.append("C")
            if parsed.is_8k:
                tokens.append("8K")
            elif parsed.is_4k:
                tokens.append("4K")
            parsed.suffix_tokens = tokens
        return parsed

    @staticmethod
    def _get_mteam_site_config() -> Tuple[str, str, bool]:
        try:
            sites = SiteOper().list() or []
            for s in sites:
                dom = str(getattr(s, "domain", "") or "").lower()
                key = str(getattr(s, "apikey", "") or "").strip()
                if "m-team" in dom and key and bool(getattr(s, "is_active", True)):
                    return key, dom, bool(getattr(s, "proxy", False))
        except Exception as e:
            logger.warn(f"[JavOrganizer] 读取站点配置失败: {e}")
        return "", "m-team.cc", False

    @staticmethod
    def _fetch_qb_downloader_options() -> List[Dict[str, str]]:
        """Return enabled qBittorrent downloaders from MoviePilot ordered with default first."""
        try:
            cfgs = DownloaderHelper().get_configs() or {}
            items = [
                (name, cfg)
                for name, cfg in cfgs.items()
                if getattr(cfg, "type", None) == "qbittorrent"
            ]
            items.sort(key=lambda pair: (not bool(getattr(pair[1], "default", False)), pair[0]))
            return [
                {
                    "title": f"{name}（默认）" if bool(getattr(cfg, "default", False)) else name,
                    "value": name,
                }
                for name, cfg in items
            ]
        except Exception as e:
            logger.debug(f"[JavOrganizer] 读取 qBittorrent 下载器列表失败: {e}")
            return []

    def _selected_qb_names(self) -> List[str]:
        """Parse configured qBittorrent downloader names in order without duplicates."""
        raw = (self._config or {}).get("qb_downloaders")
        if not raw:
            return []
        if isinstance(raw, str):
            parts = [p.strip() for p in raw.split(",") if p.strip()]
        elif isinstance(raw, (list, tuple, set)):
            parts = [str(p).strip() for p in raw if str(p).strip()]
        else:
            parts = [str(raw).strip()] if str(raw).strip() else []
        seen: set[str] = set()
        out: List[str] = []
        for p in parts:
            if p not in seen:
                seen.add(p)
                out.append(p)
        return out

    def _get_qb_services(
        self, *, allow_fallback_all: bool = False, include_unselected: bool = False
    ) -> List[Tuple[str, Any]]:
        """Resolve active qBittorrent instances respecting explicit selection or MP default flag."""
        try:
            services = DownloaderHelper().get_services(type_filter="qbittorrent") or {}
            valid: Dict[str, Any] = {
                name: svc
                for name, svc in services.items()
                if svc and getattr(svc, "instance", None) is not None
            }
            if not valid:
                return []

            selected = self._selected_qb_names()
            if selected and not include_unselected:
                picked = [(name, valid[name].instance) for name in selected if name in valid]
                if not picked:
                    logger.warn(f"[JavOrganizer] 已配置的 qBittorrent 下载器均不可用或未启用: {selected}")
                    return []
                return picked

            defaults = sorted(
                [
                    (name, svc.instance)
                    for name, svc in valid.items()
                    if bool(getattr(getattr(svc, "config", None), "default", False))
                ],
                key=lambda pair: pair[0],
            )
            if defaults:
                primary = defaults
            elif "qb" in valid:
                primary = [("qb", valid["qb"].instance)]
            else:
                first_name = next(iter(valid))
                primary = [(first_name, valid[first_name].instance)]

            if not allow_fallback_all:
                return primary

            seen = {name for name, _ in primary}
            extras = [(name, svc.instance) for name, svc in valid.items() if name not in seen]
            return primary + extras
        except Exception as e:
            logger.warn(f"[JavOrganizer] 获取 qBittorrent 实例失败: {e}")
            return []

    def _get_qb_instance(self):
        svcs = self._get_qb_services()
        return svcs[0][1] if svcs else None

    def _done_numbers_from_history(self) -> set[str]:
        try:
            with sqlite3.connect(self._history_db) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT number FROM organize_history WHERE status = '成功'"
                ).fetchall()
            return {str(r[0]).upper() for r in rows if r and r[0]}
        except Exception:
            return set()

    @staticmethod
    def _organize_key(parsed: ParsedFile) -> tuple[str, str]:
        return parsed.number.upper(), parsed.part_suffix.upper()

    def _done_video_keys(self) -> set[tuple[str, str]]:
        try:
            with sqlite3.connect(self._history_db) as conn:
                rows = conn.execute("SELECT DISTINCT number, dest_path FROM organize_history WHERE status = '成功'").fetchall()
            keys = set()
            for number, path in rows:
                if number:
                    match = re.search(r"-CD[0-9]{1,2}$", PurePosixPath(str(path or "").replace("\\", "/")).stem, re.I)
                    keys.add((str(number).upper(), match.group(0).upper() if match else ""))
            return keys
        except sqlite3.Error:
            return set()

    def _ed2k_watch_roots(self) -> tuple[Path, ...]:
        roots = []
        for root in self._watch_local_dirs():
            try:
                roots.append(Path(root).resolve())
            except (OSError, RuntimeError, ValueError):
                continue
        return tuple(roots)

    @staticmethod
    def _ed2k_month() -> str:
        try:
            clock = datetime.now(ZoneInfo(str(getattr(settings, "TZ", "Asia/Shanghai"))))
        except (ValueError, ZoneInfoNotFoundError):
            clock = datetime.now().astimezone()
        return clock.strftime("%Y-%m")

    def _queue_organized_ed2k(self, number, source, target, event_data, moved_source, verified_qb_file) -> None:
        if not self._ed2k or (source and not self._is_in_local_watch(str(source))):
            return
        event_data = event_data or {}
        try:
            torrent_hash = str(event_data.get("download_hash") or "")
            downloader = str(event_data.get("downloader") or "") if torrent_hash else ""
            source_text = str(source.resolve()) if source else ""
            use_target = target.storage == "local" and source and not source.is_file() and (moved_source or torrent_hash)
            self._ed2k.enqueue(
                self._ed2k_month(), number, source_text, str(Path(target.path).resolve()) if use_target else "",
                downloader, torrent_hash, verified_qb_file,
            )
            threading.Thread(target=self.run_qb_ed2k, daemon=True).start()
        except (OSError, ValueError, sqlite3.Error) as exc:
            logger.warning(f"[JavOrganizer] ED2K 入队失败 ({number}): {exc}")

    def run_qb_ed2k(self, force: bool = False) -> Dict[str, Any]:
        library = self._ed2k
        if not self._enabled or not library:
            return {"success": False, "message": "请开启并保存 qB ED2K 收集"}
        if not self._ed2k_scan_lock.acquire(blocking=False):
            return {"success": False, "message": "ED2K 队列正在处理"}
        try:
            added, errors = library.collect_organized(
                self._get_qb_services(allow_fallback_all=True), self._ed2k_watch_roots(), force=force
            )
            if added:
                logger.info(f"[JavOrganizer] ED2K 已新增 {added} 条整理记录，并更新月度 Excel")
            if errors:
                logger.warning(f"[JavOrganizer] ED2K 收集待重试: {errors[0]}")
            return {"success": not errors, "added": added, "errors": errors[:10]}
        finally:
            self._ed2k_scan_lock.release()

    def run_mteam_batch(
        self,
        dry_run: bool = False,
        override_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not self._enabled and not dry_run:
            return {"skipped": True, "reason": "disabled"}
        if not self._mteam_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        try:
            if not self._mteam_store:
                self._mteam_store = MTeamStore(self._data_dir / "mteam.db")

            apikey, domain, site_use_proxy = self._get_mteam_site_config()
            if not apikey:
                return {"success": False, "error": "未在 MoviePilot 站点中配置有效的馒头 (m-team) API Key"}

            qb_services = self._get_qb_services()
            if not qb_services and not dry_run:
                return {"success": False, "error": "未找到可用的 qBittorrent 下载器（请检查插件「qB 入库」中的下载器设置）"}

            cfg = self._config
            keyword = str(cfg.get("mteam_keyword", "LTX") or "LTX").strip()
            only_free = bool(cfg.get("mteam_only_free", True))
            only_chinese = bool(cfg.get("mteam_only_chinese", False))
            max_active = max(1, int(cfg.get("mteam_max_active", 5) or 5))
            batch_limit = (
                max(1, int(override_limit))
                if override_limit is not None
                else max(1, int(cfg.get("mteam_batch_limit", 5) or 5))
            )
            min_seeders = max(0, int(cfg.get("mteam_min_seeders", 2) or 0))
            max_size_gb = float(cfg.get("mteam_max_size_gb", 15) or 0)
            min_free_gb = max(0, float(cfg.get("mteam_min_free_gb", 100) or 0))
            min_free_bytes = int(min_free_gb * GIB)
            max_pages = max(1, min(50, int(cfg.get("mteam_max_pages", 20) or 20)))
            watch_dirs = self._watch_local_dirs()
            download_dir = (watch_dirs[0] if watch_dirs else "/pt/小姐姐") + "/"

            reported = {name: reported_free_bytes(qb) for name, qb in qb_services}
            space_gb = {name: round(value / GIB, 1) if value is not None else None for name, value in reported.items()}
            free_gb = max((value for value in space_gb.values() if value is not None), default=None)
            usable_qb = [(name, qb) for name, qb in qb_services
                         if reported[name] is not None and reported[name] >= min_free_bytes]
            remaining = {name: reported[name] for name, _ in usable_qb}
            if not dry_run and not usable_qb:
                return {
                    "success": True,
                    "skipped": True,
                    "reason": (f"可读的 qB 剩余空间均低于保留值 {min_free_gb:g} GiB"
                               if free_gb is not None else "未能读取任何 qB 的剩余空间，暂停推种"),
                    "disk_free_gb": free_gb,
                    "qb_free_gb": space_gb,
                }

            active_qb = 0
            qb_numbers: set[str] = set()
            active_per_qb: Dict[str, int] = {name: 0 for name, _ in qb_services}
            total_per_qb: Dict[str, int] = {name: 0 for name, _ in qb_services}
            for qb_name, qb_inst in qb_services:
                try:
                    all_torrents, _ = qb_inst.get_torrents()
                    torrents_list = list(all_torrents or [])
                    total_per_qb[qb_name] = len(torrents_list)
                    for t in torrents_list:
                        t_name = str(getattr(t, "name", "") or "")
                        p_t = parse_file(t_name + ".mp4")
                        if p_t:
                            qb_numbers.add(p_t.number.upper())
                        t_tags = str(getattr(t, "tags", "") or "")
                        if "JavOrganizer" in t_tags:
                            active_qb += 1
                            active_per_qb[qb_name] = active_per_qb.get(qb_name, 0) + 1
                except Exception as qe:
                    logger.warn(f"[JavOrganizer] 读取 qB [{qb_name}] 队列失败: {qe}")

            allowed_slots = max(0, min(batch_limit, max_active - active_qb))
            if not dry_run and allowed_slots <= 0:
                return {
                    "success": True,
                    "skipped": True,
                    "reason": f"qB 中已有 {active_qb} 个 JavOrganizer 任务下载中（上限 {max_active}），等待完成后再拉取",
                    "disk_free_gb": free_gb,
                    "qb_free_gb": space_gb,
                    "active_qb": active_qb,
                    "allowed_slots": 0,
                }

            proxies = _resolve_proxy(
                str(cfg.get("proxy", "") or "").strip() or None,
                bool(cfg.get("use_mp_proxy", True)),
            ) if site_use_proxy else None

            done_numbers = self._done_numbers_from_history()
            seen_batch: set[str] = set()
            items_out: List[Dict[str, Any]] = []
            skipped = {"not_free": 0, "no_number": 0, "seeders": 0, "size": 0, "no_sub": 0, "dup": 0, "disk_space": 0}
            scanned_pages = 0
            target_count = batch_limit if dry_run else allowed_slots

            cursor_key = f"next_page:{keyword.lower()}"
            try:
                saved_page = max(1, int(self._mteam_store.get_state(cursor_key, "1") or "1"))
            except (TypeError, ValueError):
                saved_page = 1
            if saved_page > max_pages:
                saved_page = 1

            pages_to_scan = [1] + (
                list(range(saved_page, max_pages + 1)) if saved_page > 1 else list(range(2, max_pages + 1))
            )
            max_pages_per_run = 3 if dry_run else 5
            pages_to_scan = pages_to_scan[:max_pages_per_run]

            page_delay = max(0.0, float(getattr(self, "_mteam_page_delay", 2.5)))
            rate_limited = False
            rate_limit_msg = ""
            last_page = 1
            last_total_pages = 1

            for idx_p, page in enumerate(pages_to_scan):
                if idx_p > 0 and page_delay > 0:
                    time.sleep(page_delay)
                try:
                    rows, total_pages = MTeamClient.search_adult(
                        apikey=apikey,
                        domain=domain,
                        keyword=keyword,
                        page_number=page,
                        page_size=100,
                        proxies=proxies,
                    )
                except MTeamRateLimitError as rle:
                    rate_limited = True
                    rate_limit_msg = str(rle)
                    logger.warning(
                        f"[JavOrganizer] 馒头搜索触发限流 (第 {page} 页): {rle}，保留页码断点 ({page if page > 1 else saved_page}) 待下轮继续"
                    )
                    if not dry_run and page > 1:
                        self._mteam_store.set_state(cursor_key, str(page))
                    break

                scanned_pages += 1
                last_page = page
                if total_pages > 0:
                    last_total_pages = total_pages
                if not rows:
                    break

                for item in rows:
                    if len(items_out) >= target_count:
                        break
                    if only_free and not is_torrent_free(item):
                        skipped["not_free"] += 1
                        continue
                    tid = str(item.get("id") or "")
                    name = str(item.get("name") or "")
                    parsed = parse_file(name + ".mp4")
                    if not parsed:
                        skipped["no_number"] += 1
                        continue
                    num = parsed.number.upper()
                    status_obj = item.get("status") or {}
                    seeders = int(status_obj.get("seeders") or 0)
                    if seeders < min_seeders:
                        skipped["seeders"] += 1
                        continue
                    size_bytes = max(0, int(item.get("size") or 0))
                    size_gb = round(size_bytes / (1024 ** 3), 2)
                    if max_size_gb > 0 and size_gb > max_size_gb:
                        skipped["size"] += 1
                        continue

                    feat = detect_mteam_features(item)
                    if only_chinese and not feat["has_chinese_sub"]:
                        skipped["no_sub"] += 1
                        continue

                    if (
                        num in seen_batch
                        or num in done_numbers
                        or num in qb_numbers
                        or self._mteam_store.is_already_pushed(tid, num)
                    ):
                        skipped["dup"] += 1
                        continue
                    seen_batch.add(num)

                    entry = {
                        "id": tid,
                        "number": num,
                        "name": name[:80],
                        "size_gb": size_gb,
                        "seeders": seeders,
                        "is_ltx": feat["is_ltx"],
                        "has_chinese_sub": feat["has_chinese_sub"],
                        "labels": item.get("labelsNew") or [],
                    }
                    if dry_run:
                        items_out.append(entry)
                        continue

                    eligible_qb = [(name, qb) for name, qb in usable_qb
                                   if remaining[name] >= min_free_bytes + size_bytes]
                    if not eligible_qb:
                        skipped["disk_space"] += 1
                        continue
                    target_name, target_qb = min(
                        eligible_qb,
                        key=lambda pair: (active_per_qb.get(pair[0], 0), total_per_qb.get(pair[0], 0)),
                    )
                    torrent_bytes = MTeamClient.fetch_torrent_bytes(
                        apikey=apikey,
                        domain=domain,
                        torrent_id=tid,
                        proxies=proxies,
                    )
                    if not torrent_bytes:
                        logger.warn(f"[JavOrganizer] 获取馒头种子文件失败: {num} (id={tid})")
                        continue

                    mp_tag = str(getattr(settings, "TORRENT_TAG", "") or "MOVIEPILOT").strip()
                    tags = list(dict.fromkeys(t for t in (mp_tag, "JavOrganizer", "R18", "LTX" if feat["is_ltx"] else "") if t))
                    ok, _ = target_qb.add_torrent(
                        content=torrent_bytes,
                        is_paused=False,
                        download_dir=download_dir,
                        tag=tags,
                    )
                    if ok:
                        remaining[target_name] -= size_bytes
                        active_per_qb[target_name] = active_per_qb.get(target_name, 0) + 1
                        total_per_qb[target_name] = total_per_qb.get(target_name, 0) + 1
                        entry["downloader"] = target_name
                        self._mteam_store.record_pushed(
                            torrent_id=tid,
                            number=num,
                            name=name,
                            small_descr=str(item.get("smallDescr") or ""),
                            labels=[str(x) for x in (item.get("labelsNew") or [])],
                            size_bytes=size_bytes,
                            is_ltx=feat["is_ltx"],
                            crack_model=str(feat.get("crack_model") or ""),
                            is_cracked=feat["is_cracked"],
                            has_chinese_sub=feat["has_chinese_sub"],
                            status="pushed",
                        )
                        items_out.append(entry)
                        logger.info(
                            f"[JavOrganizer] 已推送馒头种子到 qB [{target_name}]: {num} ({size_gb}GB, seeders={seeders}, LTX={feat['is_ltx']}, 中字={feat['has_chinese_sub']})"
                        )
                        time.sleep(1.5)

                if len(items_out) >= target_count or page >= last_total_pages:
                    break

            next_page = saved_page
            if not dry_run and not rate_limited and scanned_pages > 0:
                if last_page >= last_total_pages or last_page >= max_pages:
                    next_page = 1
                elif len(items_out) >= target_count:
                    next_page = last_page if last_page > 1 else saved_page
                else:
                    next_page = last_page + 1 if last_page < min(max_pages, last_total_pages) else 1
                self._mteam_store.set_state(cursor_key, str(next_page))

            out_res: Dict[str, Any] = {
                "success": True,
                "dry_run": dry_run,
                "disk_free_gb": free_gb,
                "qb_free_gb": space_gb,
                "active_qb": active_qb,
                "allowed_slots": allowed_slots,
                "scanned_pages": scanned_pages,
                "next_page": next_page,
                "rate_limited": rate_limited,
                "pushed": len(items_out) if not dry_run else 0,
                "candidates": len(items_out),
                "skipped": skipped,
                "items": items_out,
            }
            if rate_limit_msg:
                out_res["rate_limit_message"] = rate_limit_msg
            return out_res
        finally:
            self._mteam_lock.release()

    def run_qb_cleanup(self) -> Dict[str, Any]:
        if not self._enabled or not self._mteam_store:
            return {"skipped": True, "reason": "disabled"}
        if not self._cleanup_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        deleted = 0
        checked = 0
        try:
            due_rows = self._mteam_store.list_due_cleanups()
            if not due_rows:
                return {"success": True, "checked": 0, "deleted": 0}

            qb_services = self._get_qb_services(allow_fallback_all=not bool(self._selected_qb_names()))
            if not qb_services:
                return {"success": False, "error": "qBittorrent 不可用", "checked": len(due_rows)}

            qb_torrents: List[Tuple[str, Any, List[Any]]] = []
            for qb_name, qb_inst in qb_services:
                try:
                    torrents, _ = qb_inst.get_torrents()
                    qb_torrents.append((qb_name, qb_inst, list(torrents or [])))
                except Exception as qe:
                    logger.warn(f"[JavOrganizer] 读取 qB [{qb_name}] 待清理种子失败: {qe}")
            if not qb_torrents:
                return {"success": False, "error": "qBittorrent 队列读取失败", "checked": len(due_rows)}

            watch_roots = self._ed2k_watch_roots()

            for row in due_rows:
                checked += 1
                src_path = str(row["source_path"] or "")
                if not self._is_in_local_watch(src_path):
                    self._mteam_store.mark_cleanup(row["id"], "blocked_outside_watch")
                    continue
                source = Path(src_path).resolve()

                matched_qb_name: Optional[str] = None
                matched_qb_inst: Any = None
                matched_hash: Optional[str] = None
                matched_torrent = None
                for qb_name, qb_inst, torrents in qb_torrents:
                    for t in torrents:
                        prog = float(getattr(t, "progress", 0) or 0)
                        if prog < 1:
                            continue
                        save_path = str(getattr(t, "save_path", "") or "")
                        content_path = str(getattr(t, "content_path", "") or "")
                        t_name = str(getattr(t, "name", "") or "")
                        if not self._is_in_local_watch(content_path or save_path):
                            continue
                        if content_path and within(source, Path(content_path).resolve()):
                            matched_hash = getattr(t, "hash", None)
                            matched_qb_name = qb_name
                            matched_qb_inst = qb_inst
                            matched_torrent = t
                            break
                        if save_path and t_name:
                            joined = (Path(save_path) / t_name).resolve()
                            if within(source, joined) and self._is_in_local_watch(str(joined)):
                                matched_hash = getattr(t, "hash", None)
                                matched_qb_name = qb_name
                                matched_qb_inst = qb_inst
                                matched_torrent = t
                                break
                    if matched_hash:
                        break

                if matched_hash and matched_qb_inst:
                    if self._ed2k:
                        try:
                            ready = self._ed2k.can_clean(
                                matched_qb_name, matched_qb_inst, matched_torrent, source, watch_roots
                            )
                        except Exception as exc:
                            logger.warning(f"[JavOrganizer] 读取 ED2K 清理记录失败 ({matched_hash[:12]}): {exc}")
                            ready = False
                        if not ready:
                            logger.debug(f"[JavOrganizer] 等待待清理种子的已整理视频写入 ED2K: {matched_hash[:12]}")
                            continue
                    if matched_qb_inst.delete_torrents(delete_file=True, ids=[matched_hash]):
                        self._mteam_store.mark_cleanup(row["id"], "deleted")
                        deleted += 1
                        logger.info(f"[JavOrganizer] 已自动删除 qB [{matched_qb_name}] 种子及本地文件: {row['number']} ({src_path})")
                        # Clean empty parent subfolder under watch root
                        parent = Path(src_path).parent
                        if parent.resolve() not in watch_roots and parent.exists():
                            try:
                                if not any(parent.iterdir()):
                                    parent.rmdir()
                            except Exception:
                                pass
                else:
                    if not Path(src_path).exists():
                        self._mteam_store.mark_cleanup(row["id"], "gone")
                    elif time.time() - float(row["delete_after"]) > 3600:
                        self._mteam_store.mark_cleanup(row["id"], "unmatched")

            return {"success": True, "checked": checked, "deleted": deleted}
        finally:
            self._cleanup_lock.release()

    # ------------------------------------------------------------------
    # REST API endpoints
    # ------------------------------------------------------------------
    def api_scan_ed2k(self):
        if not self._enabled or not self._ed2k:
            return {"success": False, "message": "请开启并保存 qB ED2K 收集"}
        threading.Thread(target=self.run_qb_ed2k, kwargs={"force": True}, daemon=True).start()
        return {"success": True, "message": "已请求处理已整理视频的 ED2K 队列"}

    def api_ed2k_month(self):
        return {"month": self._ed2k_month()}

    def api_ed2k_export(self, month: str = ""):
        month = month.strip() or self._ed2k_month()
        try:
            filename = Ed2kLibrary.report_name(month)
        except ValueError as exc:
            return Response(content=str(exc), status_code=400, media_type="text/plain")
        path = self._data_dir / "ed2k.db"
        archive = self._data_dir / "ed2k" / filename
        content = None
        if month != self._ed2k_month() or not path.is_file():
            try:
                if not archive.is_symlink():
                    content = archive.read_bytes()
            except OSError as exc:
                if not isinstance(exc, (FileNotFoundError, IsADirectoryError)):
                    logger.warning(f"[JavOrganizer] 无法读取已保存的 ED2K 报表 {filename}: {exc}")
        if content is None:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            library = self._ed2k or Ed2kLibrary(path)
            content = library.export_xlsx(month)
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
        )

    def _ed2k_page_signature(self, month: str, expires: int) -> str:
        return hmac.new(self._ed2k_download_secret, f"ed2k-xlsx:{month}:{expires}".encode(), hashlib.sha256).hexdigest()

    def api_ed2k_page_download(self, month: str = "", expires: int = 0, signature: str = "", report: str = ""):
        now = int(time.time())
        if report:
            if month or signature or report.count(".") != 1:
                return Response("无效的历史报表选项", status_code=400, media_type="text/plain")
            month, signature = report.split(".", 1)
        try:
            Ed2kLibrary.report_name(month)
        except ValueError:
            return Response("无效的报表月份", status_code=400, media_type="text/plain")
        if (not now <= expires <= now + 600 or len(signature) != 64
                or not hmac.compare_digest(self._ed2k_page_signature(month, expires).encode(), signature.encode())):
            return Response("下载链接无效或已过期，请重新打开「查看数据」。", status_code=403, media_type="text/plain",
                            headers={"Cache-Control": "no-store"})
        return self.api_ed2k_export(month)

    def _ed2k_page_card(self) -> dict:
        current = self._ed2k_month()
        path = self._data_dir / "ed2k.db"
        months = Ed2kLibrary.saved_report_months(self._data_dir / "ed2k")
        try:
            library = self._ed2k or (Ed2kLibrary(path) if path.is_file() else None)
            if library:
                months.update(library.report_months())
        except sqlite3.Error as exc:
            logger.warning(f"[JavOrganizer] 读取 ED2K 历史月份失败: {exc}")
        history = sorted(months - {current, "legacy"}, reverse=True)
        if "legacy" in months:
            history.append("legacy")
        expires = int(time.time()) + 600
        plugin_id = quote(self.__class__.__name__, safe="")
        endpoint = f"/api/v1/plugin/{plugin_id}/ed2k_page_download.xlsx"

        def button(month: str, label: str, variant: str) -> dict:
            signature = self._ed2k_page_signature(month, expires)
            href = f"{endpoint}?month={month}&expires={expires}&signature={signature}"
            return {"component": "VBtn", "props": {"href": href, "variant": variant, "color": "primary", "rel": "noreferrer",
                         "size": "small", "prependIcon": "mdi-download", "class": "text-none"}, "text": label}

        options = "".join(
            f'<option value="{html_escape(month)}.{self._ed2k_page_signature(month, expires)}">'
            f'{html_escape("旧版记录（无月份）" if month == "legacy" else month)}</option>'
            for month in history
        ) or '<option value="">暂无历史报表</option>'
        disabled = "" if history else " disabled"
        selector = (
            f'<form action="{html_escape(endpoint)}" method="get" class="d-flex flex-wrap align-center ga-2">'
            f'<input type="hidden" name="expires" value="{expires}">'
            '<label class="text-body-2 d-flex flex-wrap align-center ga-2">'
            '历史报表'
            f'<select name="report" class="rounded border px-3 py-2" style="color-scheme:light dark;min-width:10rem;'
            f'background-color:rgb(var(--v-theme-surface));color:rgb(var(--v-theme-on-surface))"{disabled}>'
            f'{options}</select></label>'
            f'<button type="submit" class="v-btn v-btn--size-small v-btn--variant-outlined text-primary text-none"{disabled}>'
            '下载所选 Excel</button></form>'
        )
        return {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4 mb-3"}, "content": [
            {"component": "div", "props": {"class": "text-subtitle-2 mb-2"}, "text": "ED2K 月度报表"},
            button(current, f"下载月度 ED2K Excel（{current}）", "tonal"),
            {"component": "div", "props": {"class": "mt-3"}, "html": selector},
        ]}

    def api_naming_preview(self, config: dict):
        from jinja2 import TemplateError
        from .naming import validate_naming_templates

        try:
            validate_naming_templates(config)
            samples = [
                ("单人主演 · 破解 / 中字 / 4K", "ABC-123", "ltx", ["演员甲"],
                 {"has_chinese_sub": True, "is_cracked": True, "is_ltx": True, "is_4k": True}),
                ("四人合演 · 分集", "XYZ-456", "censored", ["演员甲", "演员乙", "演员丙", "演员丁"],
                 {"part_suffix": "-CD1"}),
                ("未标注演员", "ABC-789", "censored", [], {}),
                ("FC2", "FC2-PPV-1234567", "fc2", [], {"is_uncensored": True}),
                ("素人", "300MIUM-123", "amateur", ["演员甲"], {}),
            ]
            examples = []
            root = normalize_library_root(str(config.get("target_115_root") or DEFAULT_TARGET_ROOT))
            for label, number, category, actor_names, features in samples:
                parsed = ParsedFile(raw_name=f"{number}{features.get('part_suffix', '')}.mp4",
                                    number=number, category=category, **features)
                meta = JavMetadata(number=number, title="示例标题", studio="示例厂商", release_date="2026-01-01",
                                   actors=[ActorInfo(name=name) for name in actor_names])
                _, file, _ = build_target_paths(
                    parsed,
                    default_root=root,
                    meta=meta,
                    naming=config,
                )
                stem = PurePosixPath(file).stem
                prefix = "" if config.get("artwork_name_mode") == "plain" else f"{stem}-"
                examples.append({"label": label, "path": file, "nfo_title": media_title(parsed, meta, config),
                                 "sidecars": [f"{stem}.nfo", f"{prefix}poster.jpg", f"{prefix}fanart.jpg", f"{stem}.chs.srt"]})
            return {"success": True, "examples": examples,
                    "preview": "\n\n".join(f"{example['path']}\n  " + "   ".join(example["sidecars"]) for example in examples)}
        except (TemplateError, TypeError, ValueError) as exc:
            return {"success": False, "message": f"命名规则有误：{exc}"}

    def api_test_scrape(self, number: str = "START-663", translate: bool = True):
        parsed = parse_file(f"{number}.mp4")
        if not parsed:
            return {"success": False, "message": f"未识别到合法番号: {number}"}
        if not self._scraper:
            self.init_plugin(self._config)
        meta = self._scrape_and_translate(parsed, force_refresh=False)
        folder_abs, file_abs, _ = build_target_paths(
            parsed=parsed,
            default_root=self._default_target_root(),
            meta=meta,
            naming=self._config,
        )
        return {
            "success": True,
            "parsed": parsed.to_dict(),
            "target_folder": folder_abs,
            "target_file": file_abs,
            "metadata": meta.to_dict() if meta else None,
        }

    def api_ai_models(self):
        if not self._translator:
            return {"success": False, "message": "请先保存 AI 设置"}
        try:
            models = self._translator.list_models()
        except Exception as exc:
            return {"success": False, "message": f"读取模型失败：{str(exc)[:160]}"}
        return {"success": True, "models": models, "message": f"读取到 {len(models)} 个模型"}

    def run_local_watch(self, include_qb: bool = True) -> Dict[str, Any]:
        """Handle ordinary local files without using the directory scan as a qB completion signal."""
        if not self._enabled:
            return {"skipped": True, "reason": "disabled"}
        if not self._scraper or not self._translator:
            self.init_plugin(self._config)
        if not self._local_scan_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        summary: Dict[str, Any] = {"success": True, "scanned": 0, "processed": 0, "failed": 0, "items": []}
        try:
            if include_qb:
                qb_result = self.run_stranded_rescue()
                for key in ("scanned", "processed", "failed"):
                    summary[key] += qb_result.get(key, 0)
                summary["items"].extend(qb_result.get("items", []))
                summary["qb"] = qb_result
            owned, warnings = self._local_ownership()
            if warnings:
                summary["local_skipped"] = warnings
                logger.warning(f"[JavOrganizer] {'；'.join(warnings)}")
                return summary
            done_keys = self._done_video_keys()
            candidates: List[Path] = []
            for f in self._iter_watched_local_files():
                if not self._matches_local_file(f) or not self._ordinary_local_file_allowed(f, owned):
                    continue
                parsed = parse_file(f, file_filter=self._file_filter)
                if not parsed or self._organize_key(parsed) in done_keys:
                    continue
                candidates.append(f)

            summary["scanned"] += len(candidates)
            for fp in candidates:
                if not self._enabled:
                    break
                sp = str(fp)
                with self._rescue_lock:
                    if sp in self._rescue_inflight:
                        continue
                    self._rescue_inflight.add(sp)
                res = self._direct_transfer_local_file(fp)
                if res.get("success"):
                    summary["processed"] += 1
                    summary["items"].append({"number": res.get("number"), "dest": res.get("dest"), "mode": res.get("mode")})
                else:
                    summary["failed"] += 1
            return summary
        finally:
            self._local_scan_lock.release()

    def run_stranded_rescue(
        self,
        retry_cooldown_sec: float = 1800.0,
        max_per_run: int = 5,
    ) -> Dict[str, Any]:
        """Organize qB-confirmed videos in watch directories without waiting for an aged mtime."""
        if not self._enabled:
            return {"skipped": True, "reason": "disabled"}
        if not self._scraper or not self._translator:
            self.init_plugin(self._config)
        lock = getattr(self, "_stranded_rescue_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._stranded_rescue_lock = lock
        if not lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        summary: Dict[str, Any] = {"success": True, "scanned": 0, "processed": 0, "failed": 0, "items": [],
                                   "verified": 0, "unavailable": 0, "warnings": []}
        try:
            services = self._get_qb_services(allow_fallback_all=True)
            roots = self._ed2k_watch_roots()
            videos, warnings = scan_completed_videos(services, roots, self._file_filter, include_tagged_outside=True)
            summary["warnings"] = warnings
            if warnings and services:
                logger.warning(f"[JavOrganizer] qB 完成检查：{'；'.join(warnings)}")
            done_keys = self._done_video_keys()
            fail_ts = getattr(self, "_rescue_fail_ts", None)
            if not isinstance(fail_ts, dict):
                fail_ts = {}
                self._rescue_fail_ts = fail_ts

            now = time.time()
            candidates = {}
            for video in videos:
                f = video.path
                if not any(within(f, root) for root in roots) or not verified_size(f, video.size):
                    summary["unavailable"] += 1
                    continue
                summary["verified"] += 1
                if (not self._is_in_local_watch(str(f)) or not self._matches_local_file(f)
                        or not self._is_file_settled(f, min_age_sec=0)):
                    continue
                parsed = parse_file(f, file_filter=self._file_filter)
                if not parsed or self._organize_key(parsed) in done_keys:
                    continue
                sp = str(f)
                if now - float(fail_ts.get(sp, 0.0)) < retry_cooldown_sec:
                    continue
                candidates.setdefault(f, video)

            ordered = sorted(candidates.values(), key=lambda video: (video.completed_at <= 0, video.completed_at, str(video.path)))
            summary["scanned"] = len(ordered)
            for video in ordered:
                if summary["processed"] + summary["failed"] >= max(1, int(max_per_run)):
                    break
                if not self._enabled:
                    break
                fp = video.path
                sp = str(fp)
                with self._rescue_lock:
                    if sp in self._rescue_inflight:
                        continue
                    self._rescue_inflight.add(sp)
                if video.completed_at > 0:
                    wait_sec = max(0, int(time.time()) - video.completed_at)
                    logger.info(f"[JavOrganizer] qB 已确认视频下载完成，开始整理 {fp.name}（距完成 {wait_sec} 秒）")
                res = self._direct_transfer_local_file(fp, expected_size=video.size)
                if res.get("success"):
                    summary["processed"] += 1
                    summary["items"].append({"number": res.get("number"), "dest": res.get("dest")})
                else:
                    summary["failed"] += 1
            if summary["processed"] or summary["failed"] or summary["unavailable"]:
                logger.info(
                    f"[JavOrganizer] qB 完成检查：本地可用 {summary['verified']} 个，路径不可见或大小不符 "
                    f"{summary['unavailable']} 个；待整理 {summary['scanned']} 个，成功 {summary['processed']} 个，失败 {summary['failed']} 个"
                )
            return summary
        finally:
            lock.release()

    def api_scan_115(self, force: bool = False):
        return {"success": True, "data": self.run_cloud115_watch(force=force)}

    def api_scan_local(self):
        return {"success": True, "data": self.run_local_watch()}

    def _set_download_stage(self, source: Path, status: str, detail: str) -> None:
        with self._rescue_lock:
            self._download_stages[str(source)] = (status, detail)

    def api_download_status(self):
        if not self._download_status_lock.acquire(blocking=False):
            return {"success": False, "message": "正在查询，请稍后刷新"}
        try:
            with self._rescue_lock:
                active = dict(self._download_stages)
            result = collect_download_status(
                self._get_qb_services(allow_fallback_all=True), self._ed2k_watch_roots(),
                self._history_db, self._data_dir / "ed2k.db", self._file_filter, active,
            )
            self._download_status_snapshot = {**result, "checked_at": datetime.now().strftime("%H:%M:%S")}
            return {"success": True, "total": result["total"]}
        finally:
            self._download_status_lock.release()

    def _download_status_card(self) -> dict:
        snapshot = self._download_status_snapshot
        styles = {
            "organized": ("已整理", "success"), "uploading": ("上传正片中", "info"),
            "processing": ("整理中", "info"), "pending": ("待整理", "warning"),
            "not_visible": ("本地文件不可用", "warning"), "filtered": ("已筛选", "secondary"),
            "unrecognized": ("未识别番号", "warning"), "duplicate": ("同番号已整理", "secondary"),
            "failed": ("整理失败", "error"),
        }
        content = [
            {"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mb-1"}, "text": "已完成视频 · 上传整理状态"},
            {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis mb-3"},
             "text": "核对 qB 已完成且位于待整理目录的视频，以及 JavOrganizer 推送的视频。只查询，不触发整理。"},
            {"component": "VBtn", "props": {"variant": "tonal", "color": "primary", "size": "small",
                                          "prependIcon": "mdi-magnify", "class": "mb-3 text-none"},
             "events": {"click": {"api": "plugin/JavOrganizer/download_status", "method": "POST"}},
             "text": "检查已完成视频"},
        ]
        if snapshot is not None:
            counts = snapshot["counts"]
            content.append({"component": "div", "props": {"class": "text-body-2 mb-2"},
                            "text": f'{snapshot["checked_at"]} 查询：共 {snapshot["total"]} 个，'
                                    f'已整理 {counts.get("organized", 0)} 个'})
            for warning in snapshot["warnings"]:
                content.append({"component": "div", "props": {"class": "text-body-2 text-warning mb-1"}, "text": warning})
            if not snapshot["rows"]:
                content.append({"component": "div", "props": {"class": "text-body-2 text-medium-emphasis"},
                                "text": "未找到符合范围的 qB 已完成视频。"})
            elif snapshot["total"] > len(snapshot["rows"]):
                content.append({"component": "div", "props": {"class": "text-caption text-medium-emphasis"},
                                "text": "显示前 100 个视频，未整理项目优先。"})
            for row in snapshot["rows"]:
                label, color = styles[row["status"]]
                subtitle = f'{row["detail"]} · {row["downloader"]}'
                if row["created_at"]:
                    subtitle += f' · {row["created_at"]}'
                if row["completed_at"] > 0:
                    subtitle += " · qB 完成于 " + datetime.fromtimestamp(row["completed_at"]).strftime("%m-%d %H:%M:%S")
                if row["ed2k"]:
                    subtitle += " · ED2K 已收集"
                blocks = [
                    {"component": "div", "props": {"class": "d-flex align-center flex-wrap ga-2"},
                     "content": [
                         {"component": "VChip", "props": {"color": color, "size": "small", "variant": "tonal"}, "text": label},
                         {"component": "span", "props": {"class": "text-body-2 font-weight-medium",
                                                         "style": "overflow-wrap:anywhere"}, "text": row["name"]},
                     ]},
                    {"component": "div", "props": {"class": "text-caption mt-1"}, "text": subtitle},
                ]
                for label, key in (("源文件", "source"), ("整理目标", "dest")):
                    if row[key]:
                        blocks.append({"component": "div", "props": {"class": "text-caption text-medium-emphasis",
                                                                      "style": "overflow-wrap:anywhere"},
                                       "text": f"{label}：{row[key]}"})
                content.append({"component": "div", "props": {"class": "border-t py-2"}, "content": blocks})
        return {"component": "VCard", "props": {"variant": "outlined", "class": "pa-4 mb-3"}, "content": content}

    def api_list_115_dirs(self, path: str = "/"):
        sc = StorageChain()
        clean = "/" + path.strip().strip("/") if path.strip() != "/" else "/"
        item = FileItem(storage="u115", path=clean if clean == "/" else clean + "/", type="dir")
        dirs = [f.path.rstrip("/") for f in (sc.list_files(item, recursion=False) or []) if f.type == "dir"]
        return {"success": True, "data": dirs}

    def api_history(self, limit: int = 30):
        return {"success": True, "data": self._get_history(limit=limit)}

    def api_mteam_preview(self, limit: int = 10):
        return self.run_mteam_batch(dry_run=True, override_limit=limit)

    def api_mteam_run(self, limit: Optional[int] = None):
        return self.run_mteam_batch(dry_run=False, override_limit=limit)

    def api_qb_cleanup(self, run: bool = False):
        if not self._mteam_store:
            self._mteam_store = MTeamStore(self._data_dir / "mteam.db")
        res = self.run_qb_cleanup() if run else {}
        return {
            "success": True,
            "run_result": res,
            "stats": self._mteam_store.stats(),
            "pending": self._mteam_store.list_pending_cleanups(),
        }

    @staticmethod
    def api_watermark_preview(
        style: str = "pill_row",
        position: str = "top_left",
        font: str = "pmzd",
        custom_font: str = "",
        crack_model: bool = True,
    ):
        from io import BytesIO
        from fastapi.responses import StreamingResponse  # type: ignore

        valid_styles = {s["id"] for s in WATERMARK_STYLES}
        valid_positions = {"top_left", "top_right", "bottom_left", "bottom_right"}
        safe_style = style if style in valid_styles else "pill_row"
        safe_pos = position if position in valid_positions else "top_left"

        raw = render_style_preview_bytes(
            style=safe_style,
            position=safe_pos,
            font_id=font or "pmzd",
            custom_font=custom_font or "",
            use_crack_model=bool(crack_model),
        )
        return StreamingResponse(
            BytesIO(raw),
            media_type="image/jpeg",
            headers={"Cache-Control": "no-cache"},
        )

    def api_move_115(self, src_folder: str, dest_folder: str, only_ext: str = ""):
        sc = StorageChain()
        u115_oper = Cloud115Watcher.get_u115_oper(sc)
        if not u115_oper:
            return {"success": False, "message": "u115 未初始化"}
        src_clean = "/" + src_folder.strip().strip("/")
        dest_clean = "/" + dest_folder.strip().strip("/")
        src_dir = sc.get_item(FileItem(storage="u115", path=src_clean + "/")) or sc.get_item(FileItem(storage="u115", path=src_clean))
        if not src_dir:
            return {"success": False, "message": f"源目录不存在: {src_clean}"}
        dest_dir = Cloud115Watcher.ensure_u115_folder(sc, dest_clean)
        if not dest_dir:
            return {"success": False, "message": f"无法创建目标目录: {dest_clean}"}
        items = sc.list_files(src_dir, recursion=False) or []
        moved = []
        for it in items:
            if only_ext and not it.name.lower().endswith(only_ext.lower()):
                continue
            if u115_oper.move(it, Path(dest_clean), it.name):
                moved.append(it.name)
        rem = sc.list_files(src_dir, recursion=False) or []
        if not rem:
            try:
                u115_oper.delete(src_dir)
            except Exception:
                pass
        return {"success": True, "moved": moved, "remaining": [r.name for r in rem]}

    def api_sync_emby_actors(self, number: str):
        if not self._scraper:
            self.init_plugin(self._config)
        parsed = parse_file(f"{number}.mp4")
        if not parsed:
            return {"success": False, "message": f"无法解析番号: {number}"}
        meta = self._scraper.scrape(parsed, force_refresh=False)
        if not meta or not meta.actors:
            return {"success": False, "message": f"未找到演员信息: {number}"}
        res = self._sync_emby_actor_images(meta.actors)
        return {"success": True, "number": parsed.number, **res}

    def api_trigger_onestrm(self, root_dir: str = "/媒体库/小姐姐/岛国AV/无码破解"):
        webhook_url = str(self._config.get("webhook_url", "") or "").strip()
        if not webhook_url:
            return {"success": False, "message": "未配置 OneSTRM Webhook 地址"}
        base = Path("/" + root_dir.strip().strip("/"))
        if not base.exists():
            return {"success": False, "message": f"本地目录不存在: {base}"}

        sc = StorageChain()
        triggered: List[Dict[str, Any]] = []
        for sub in sorted(base.iterdir()):
            if not sub.is_dir():
                continue
            has_strm = any(f.suffix.lower() == ".strm" for f in sub.iterdir() if f.is_file())
            if has_strm:
                continue
            folder_115 = str(sub)
            dir_item = sc.get_item(FileItem(storage="u115", path=folder_115 + "/")) or sc.get_item(
                FileItem(storage="u115", path=folder_115)
            )
            if not dir_item:
                triggered.append({"folder": folder_115, "status": "not_found_on_115"})
                continue
            files = sc.list_files(dir_item, recursion=False) or []
            vid = next((f for f in files if f.type == "file" and is_video_file(f.name)), None)
            if not vid:
                triggered.append({"folder": folder_115, "status": "no_video_on_115"})
                continue
            code = self._send_webhook(webhook_url, vid, folder_115, target_diritem=dir_item)
            triggered.append({"folder": folder_115, "file": vid.name, "http": code})
        return {"success": True, "count": len(triggered), "items": triggered}

    def api_notify_strm(self, path: str = ""):
        webhook_url = str(self._config.get("webhook_url", "") or "").strip()
        if not webhook_url:
            return {"success": False, "message": "未配置 OneSTRM Webhook 地址"}
        clean = "/" + (path or "").strip().strip("/")
        if clean == "/":
            return {"success": False, "message": "请提供 115 视频文件或目录路径"}

        with _U115_LOCK:
            sc = StorageChain()
            item = sc.get_item(FileItem(storage="u115", path=clean))
            if not item:
                item = sc.get_item(FileItem(storage="u115", path=clean + "/"))
            if not item:
                return {"success": False, "message": f"115 上未找到路径: {clean}"}

            if item.type == "dir":
                target_diritem = item
                target_folder = "/" + item.path.strip("/")
                files = sc.list_files(target_diritem, recursion=False) or []
                vid = next((f for f in files if f.type == "file" and is_video_file(f.name)), None)
                if not vid:
                    return {"success": False, "message": f"115 目录中未找到视频文件: {target_folder}"}
                target_item = vid
            else:
                target_item = item
                target_folder = str(PurePosixPath(item.path).parent)
                target_diritem = (
                    sc.get_item(FileItem(storage="u115", path=target_folder.rstrip("/") + "/"))
                    or sc.get_item(FileItem(storage="u115", path=target_folder))
                )

        code = self._send_webhook(
            webhook_url,
            target_item,
            target_folder,
            target_diritem=target_diritem,
        )
        return {
            "success": code == 200,
            "status_code": code,
            "folder": target_folder,
            "folder_id": getattr(target_diritem, "fileid", None) if target_diritem else None,
            "file_path": target_item.path,
        }

    def api_rescue_local(self, number: str = ""):
        done = self._done_video_keys()
        target_num = number.strip().upper()
        services = self._get_qb_services(allow_fallback_all=True)
        roots = self._ed2k_watch_roots()
        videos, qb_warnings = scan_completed_videos(services, roots, self._file_filter)
        owned, local_warnings = self._local_ownership()
        candidates: Dict[Path, Optional[int]] = {
            video.path: video.size for video in videos if verified_size(video.path, video.size)
        }
        if not local_warnings:
            for f in self._iter_watched_local_files():
                if self._ordinary_local_file_allowed(f, owned):
                    candidates.setdefault(f, None)

        launched: List[Dict[str, str]] = []
        to_run: List[Tuple[Path, Optional[int]]] = []
        for f, size in candidates.items():
            if not self._is_file_settled(f, min_age_sec=0) or not self._matches_local_file(f):
                continue
            p = parse_file(f, file_filter=self._file_filter)
            if not p or (target_num and p.number.upper() != target_num) or self._organize_key(p) in done:
                continue
            sp = str(f)
            with self._rescue_lock:
                if sp in self._rescue_inflight:
                    continue
                self._rescue_inflight.add(sp)
            launched.append({"number": p.number, "path": sp})
            to_run.append((f, size))

        def _worker(files: List[Tuple[Path, Optional[int]]]):
            for fp, size in files:
                self._direct_transfer_local_file(fp, expected_size=size)

        if to_run:
            threading.Thread(target=_worker, args=(to_run,), daemon=True).start()
        return {"success": True, "count": len(launched), "items": launched, "warnings": qb_warnings + local_warnings}

    def api_retranslate(
        self,
        number: str,
        folder_115: str,
        stem: str = "",
        force_scrape: bool = False,
        refresh_artwork: bool = False,
    ):
        if not self._scraper or not self._translator:
            self.init_plugin(self._config)
        parsed = parse_file(f"{stem or number}.mp4")
        if not parsed:
            return {"success": False, "message": f"无法解析番号: {number}"}
        meta = self._scraper.scrape(parsed, force_refresh=force_scrape)
        if not meta:
            return {"success": False, "message": f"未找到元数据: {number}"}

        old_title = meta.display_title
        src_title = meta.original_title or meta.title
        if parsed.category != "domestic":
            if self._dict_pack and self._dict_pack.enabled:
                self._dict_pack.apply_to_metadata(meta)
                for candidate in (meta.original_title, meta.title, meta.title_zh):
                    translated = self._dict_pack.lookup_title(candidate or "")
                    if translated:
                        meta.title_zh = translated
                        break
            if src_title:
                if not meta.title_zh or re.search(r"[\u3040-\u30ff]", meta.title_zh):
                    meta.title_zh = self._translator.translate_text(src_title, kind="title") or meta.title_zh
            if getattr(self._translator, "plot_translate_mode", "follow_ai") == "off":
                meta.plot_zh = ""
            elif meta.plot:
                meta.plot_zh = self._translator.translate_plot(meta.plot) or meta.plot_zh
        self._scraper.save_cache(meta)

        use_stem = stem or parsed.output_stem
        folder_clean = "/" + folder_115.strip().strip("/")
        sc = StorageChain()
        u115_oper = Cloud115Watcher.get_u115_oper(sc)
        dir_item = Cloud115Watcher.ensure_u115_folder(sc, folder_clean)

        with tempfile.TemporaryDirectory(prefix="javorg_re_") as td:
            tmp = Path(td)
            nfo_path = write_nfo(tmp, stem=use_stem, meta=meta, parsed=parsed, title_override=media_title(parsed, meta, self._config))
            files_to_upload = [nfo_path]

            if refresh_artwork:
                use_crack_model = bool(self._config.get("watermark_crack_model", True))
                badges = self._filter_enabled_badges(parsed.get_watermark_badges(use_crack_model_badge=use_crack_model))
                art_files = generate_artwork_files(
                    out_dir=tmp,
                    stem=use_stem,
                    cover_url=meta.cover_url,
                    poster_url=meta.poster_url,
                    badges=badges,
                    watermark_enabled=bool(self._config.get("watermark_enabled", True)),
                    watermark_style=str(self._config.get("watermark_style", "pill_row") or "pill_row"),
                    watermark_position=str(self._config.get("watermark_position", "top_left") or "top_left"),
                    watermark_thumb=bool(self._config.get("watermark_thumb", True)),
                    watermark_font=str(self._config.get("watermark_font", "pmzd") or "pmzd"),
                    watermark_custom_font=str(self._config.get("watermark_custom_font", "") or "").strip(),
                    proxy=str(self._config.get("proxy", "") or "").strip() or None,
                    use_mp_proxy=bool(self._config.get("use_mp_proxy", True)),
                    name_mode=str(self._config.get("artwork_name_mode", "video_stem")),
                )
                files_to_upload.extend(art_files.values())

            with _U115_LOCK:
                if dir_item:
                    existing = {it.name: it for it in (sc.list_files(dir_item, recursion=False) or [])}
                    for gf in files_to_upload:
                        if gf.name in existing and u115_oper:
                            try:
                                u115_oper.delete(existing[gf.name])
                            except Exception:
                                pass
                        self._upload_115_file(sc, dir_item, gf, parsed.number)

            if bool(self._config.get("mirror_local_media", True)) and folder_clean.startswith("/媒体库"):
                local_dir = Path(folder_clean)
                local_dir.mkdir(parents=True, exist_ok=True)
                for gf in files_to_upload:
                    shutil.copy2(gf, local_dir / gf.name)

        # Update latest history row title
        try:
            with sqlite3.connect(self._history_db) as conn:
                conn.execute(
                    "UPDATE organize_history SET title = ? WHERE id = (SELECT id FROM organize_history WHERE number = ? ORDER BY id DESC LIMIT 1)",
                    (meta.display_title, parsed.number),
                )
                conn.commit()
        except Exception:
            pass

        # Refresh Emby & sync actress portraits
        actors_sync: Dict[str, Any] = {}
        if bool(self._config.get("emby_refresh_enabled", True)):
            self._refresh_emby(
                FileItem(storage="u115", path=f"{folder_clean}/{use_stem}.mp4", name=f"{use_stem}.mp4", type="file"),
                actors=meta.actors,
                meta=meta,
            )
            actors_sync = {"actors": [a.name for a in meta.actors]}

        return {
            "success": True,
            "number": parsed.number,
            "cover_url": meta.cover_url,
            "sources_used": meta.sources_used,
            "old_title_zh": old_title,
            "new_title_zh": meta.display_title,
            "plot_zh": meta.display_plot[:120],
            **actors_sync,
        }

    def _json_state_read(self, name: str, default: Any) -> Any:
        path = self._data_dir / name
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value
        except Exception:
            return default

    def _json_state_write(self, name: str, value: Any) -> None:
        path = self._data_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _save_manual_status(self, **changes: Any) -> Dict[str, Any]:
        status = dict(getattr(self, "_manual_rescrape_status", {}) or {})
        status.update(changes)
        status["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._manual_rescrape_status = status
        try:
            self._json_state_write("manual_rescrape_status.json", status)
        except Exception as exc:
            logger.warning(f"[JavOrganizer] 保存手动任务状态失败: {exc}")
        return status

    def _load_manual_status(self) -> Dict[str, Any]:
        memory = dict(getattr(self, "_manual_rescrape_status", {}) or {})
        disk = self._json_state_read("manual_rescrape_status.json", {})
        if not isinstance(disk, dict):
            return memory
        return disk if str(disk.get("updated_at", "")) >= str(memory.get("updated_at", "")) else memory

    def _get_pending_115_uploads(self) -> List[Dict[str, Any]]:
        rows = self._json_state_read("pending_115_uploads.json", [])
        return [row for row in rows if isinstance(row, dict) and row.get("folder")] if isinstance(rows, list) else []

    def _record_pending_115_upload(self, folder: str, number: str, error: str = "") -> None:
        with self._pending_upload_lock:
            rows = self._get_pending_115_uploads()
            key = folder.rstrip("/")
            row = next((item for item in rows if str(item.get("folder", "")).rstrip("/") == key), None)
            payload = {
                "folder": key,
                "number": str(number or "").upper(),
                "error": str(error or "")[:500],
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            if row is None:
                rows.append(payload)
            else:
                row.update(payload)
            self._json_state_write("pending_115_uploads.json", rows)

    def _remove_pending_115_upload(self, folder: str) -> None:
        with self._pending_upload_lock:
            key = folder.rstrip("/")
            rows = [row for row in self._get_pending_115_uploads() if str(row.get("folder", "")).rstrip("/") != key]
            self._json_state_write("pending_115_uploads.json", rows)

    def _upload_115_file(self, storagechain: StorageChain, dir_item: FileItem, local_file: Path, number: str = "") -> bool:
        folder = "/" + str(dir_item.path or "").strip("/")
        target = f"{folder.rstrip('/')}/{local_file.name}"
        try:
            uploaded = storagechain.upload_file(dir_item, local_file, local_file.name)
            if uploaded or storagechain.get_item(FileItem(storage="u115", path=target)):
                return True
            error = "上传返回空且目标文件不存在"
        except Exception as exc:
            error = str(exc)
        self._last_115_upload_error = error
        logger.warning(f"[JavOrganizer] 上传 {local_file.name} 到 115 失败: {error}")
        self._record_pending_115_upload(folder, number, error)
        return False

    @staticmethod
    def _risk_error_text(value: Any) -> bool:
        text_value = str(value or "").lower()
        return any(word in text_value for word in ("风控", "cooldown", "too many", "频繁", "403", "risk control"))

    def _detect_115_risk_cooldown(self, u115_oper: Any = None, error: Any = None) -> int:
        now = time.time()
        if u115_oper is not None:
            for attr in ("_cooldown_until", "cooldown_until", "risk_until", "_risk_until", "block_until"):
                value = getattr(u115_oper, attr, None)
                if isinstance(value, (int, float)) and value > now:
                    return max(1, int(value - now))
        return 1800 if self._risk_error_text(error) else 0

    def _get_manual_resume_info(self) -> Dict[str, Any]:
        value = self._json_state_read("manual_rescrape_resume.json", {})
        return value if isinstance(value, dict) else {}

    def _clear_manual_resume_info(self) -> None:
        timer = _RT.get("manual_resume_timer")
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        _RT["manual_resume_timer"] = None
        try:
            (self._data_dir / "manual_rescrape_resume.json").unlink(missing_ok=True)
        except Exception:
            pass

    def _schedule_manual_resume(self, info: Dict[str, Any]) -> None:
        if not bool(self._config.get("manual_auto_resume_115", True)):
            return
        resume_after = float(info.get("resume_after", 0) or 0)
        wait_seconds = max(1.0, resume_after - time.time())
        old_timer = _RT.get("manual_resume_timer")
        if old_timer is not None:
            try:
                old_timer.cancel()
            except Exception:
                pass
        timer = threading.Timer(wait_seconds, self.run_resume_manual_rescrape, kwargs={"auto_triggered": True})
        timer.daemon = True
        timer.start()
        _RT["manual_resume_timer"] = timer

    def _restore_manual_resume_timer(self) -> None:
        info = self._get_manual_resume_info()
        if info.get("remaining_paths") and info.get("resume_after"):
            self._schedule_manual_resume(info)

    def run_resume_manual_rescrape(self, auto_triggered: bool = False) -> Dict[str, Any]:
        info = self._get_manual_resume_info()
        remaining = [str(path).strip() for path in (info.get("remaining_paths") or []) if str(path).strip()]
        if not remaining:
            return {"success": False, "message": "暂无可恢复的中断任务"}
        if self._load_manual_status().get("running"):
            return {"success": False, "message": "已有手动任务正在运行"}
        kwargs = dict(info.get("kwargs") or {})
        logger.info(f"[JavOrganizer] {'自动' if auto_triggered else '手动'}恢复中断任务，剩余 {len(remaining)} 个文件")
        return self.run_manual_rescrape_dirs("\n".join(remaining), **kwargs)

    def run_retry_pending_115_uploads(self) -> Dict[str, Any]:
        rows = self._get_pending_115_uploads()
        if not rows:
            return {"success": True, "total": 0, "ok": 0, "message": "没有待补传目录"}
        ok = 0
        failed = 0
        for row in rows:
            if _MANUAL_STOP_EVENT.is_set():
                break
            result = self.run_manual_rescrape_dirs(
                str(row.get("folder") or ""),
                override_number=str(row.get("number") or ""),
                refresh_artwork=True,
                sync_emby=False,
                force_scrape=False,
                fill_missing=False,
            )
            if result.get("success") and int(result.get("ok", 0) or 0) > 0:
                self._remove_pending_115_upload(str(row.get("folder") or ""))
                ok += 1
            else:
                failed += 1
        return {"success": failed == 0, "total": len(rows), "ok": ok, "failed": failed}

    def run_sync_dict_pack(self, force: bool = False) -> Dict[str, Any]:
        if not self._dict_pack:
            return {"ok": False, "error": "离线词典包未初始化"}
        with self._dict_pack_lock:
            result = self._dict_pack.sync(force=bool(force))
        if result.get("ok"):
            logger.info(f"[JavOrganizer] 离线翻译词典同步完成: {result.get('version') or '未知版本'}")
        else:
            logger.warning(f"[JavOrganizer] 离线翻译词典同步失败: {result.get('error')}")
        return result

    def run_manual_rescrape_dirs(
        self,
        dirs_text: str,
        override_number: str = "",
        refresh_artwork: bool = True,
        sync_emby: bool = True,
        force_scrape: bool = True,
        fill_missing: bool = False,
    ) -> Dict[str, Any]:
        """Manually re-identify/re-scrape specified local or 115 video directories, write NFO/artwork, and sync Emby."""
        if not self._scraper or not self._translator:
            self.init_plugin(self._config)

        raw_lines = [ln.strip() for ln in str(dirs_text or "").splitlines() if ln.strip()]
        if not raw_lines:
            return {"success": False, "message": "请输入至少一个影片目录路径"}

        results: List[Dict[str, Any]] = []
        with self._manual_rescrape_lock:
            _MANUAL_STOP_EVENT.clear()
            self._save_manual_status(running=True, state="running", done=0, total=0, current="", stop_reason="")
            sc: Optional[StorageChain] = None
            targets: List[Tuple[str, Optional[FileItem], FileItem, bool]] = []
            default_local = self._target_storage() == "local"

            for raw_dir in raw_lines:
                clean_path = "/" + raw_dir.strip().strip("/")
                lp = Path(clean_path)
                has_local_videos = False
                if lp.is_file():
                    has_local_videos = True
                elif lp.is_dir():
                    try:
                        direct_v = [f for f in lp.iterdir() if f.is_file() and is_video_file(f, self._file_filter.extensions)]
                        if direct_v:
                            has_local_videos = True
                        else:
                            for sub in lp.iterdir():
                                if sub.is_dir() and any(f.is_file() and is_video_file(f, self._file_filter.extensions) for f in sub.iterdir()):
                                    has_local_videos = True
                                    break
                    except OSError:
                        has_local_videos = False

                if default_local or has_local_videos:
                    if not lp.exists():
                        msg = f"本地路径不存在: {clean_path}"
                        logger.warning(f"[JavOrganizer] 手动重刮失败: {msg}")
                        self._add_history("手动重刮", override_number.strip().upper() or lp.name, "", clean_path, clean_path, [], "", "失败", msg)
                        results.append({"dir": clean_path, "success": False, "reason": "not_found"})
                        continue
                    if lp.is_file():
                        if self._matches_local_file(lp):
                            pdir = str(lp.parent)
                            targets.append((pdir, FileItem(storage="local", type="dir", path=pdir, name=lp.parent.name), FileItem(storage="local", type="file", path=str(lp), name=lp.name), True))
                        continue
                    direct_videos = sorted(f for f in lp.iterdir() if self._matches_local_file(f))
                    if direct_videos:
                        dir_fi = FileItem(storage="local", type="dir", path=clean_path, name=lp.name)
                        for v in direct_videos:
                            targets.append((clean_path, dir_fi, FileItem(storage="local", type="file", path=str(v), name=v.name), True))
                    else:
                        for cdir in sorted([f for f in lp.iterdir() if f.is_dir()]):
                            cpath = str(cdir)
                            cdir_fi = FileItem(storage="local", type="dir", path=cpath, name=cdir.name)
                            for v in sorted(f for f in cdir.iterdir() if self._matches_local_file(f)):
                                targets.append((cpath, cdir_fi, FileItem(storage="local", type="file", path=str(v), name=v.name), True))
                    continue

                if sc is None:
                    sc = StorageChain()
                with _U115_LOCK:
                    item = sc.get_item(FileItem(storage="u115", path=clean_path + "/")) or sc.get_item(
                        FileItem(storage="u115", path=clean_path)
                    )
                    if not item:
                        msg = f"115 路径不存在: {clean_path}"
                        logger.warning(f"[JavOrganizer] 手动重刮失败: {msg}")
                        self._add_history("手动重刮", override_number.strip().upper() or PurePosixPath(clean_path).name, "", clean_path, clean_path, [], "", "失败", msg)
                        results.append({"dir": clean_path, "success": False, "reason": "not_found"})
                        continue

                    if item.type != "dir":
                        if self._matches_cloud_file(item):
                            parent_path = str(PurePosixPath(item.path).parent)
                            parent_item = sc.get_item(FileItem(storage="u115", path=parent_path.rstrip("/") + "/")) or sc.get_item(
                                FileItem(storage="u115", path=parent_path)
                            )
                            if parent_item:
                                targets.append((parent_path, parent_item, item, False))
                        continue

                    entries = sc.list_files(item, recursion=False) or []
                    direct_videos = [f for f in entries if self._matches_cloud_file(f)]
                    if direct_videos:
                        for v in direct_videos:
                            targets.append((clean_path, item, v, False))
                    else:
                        child_dirs = [f for f in entries if f.type == "dir"]
                        for cdir in child_dirs:
                            cpath = "/" + cdir.path.strip("/")
                            cfiles = sc.list_files(cdir, recursion=False) or []
                            for v in cfiles:
                                if self._matches_cloud_file(v):
                                    targets.append((cpath, cdir, v, False))
                            time.sleep(0.2)

            override_clean = override_number.strip().upper()
            apply_override = bool(override_clean and len(targets) == 1)
            self._save_manual_status(total=len(targets))
            consecutive_115_failures = 0
            stop_reason = ""

            for idx, (folder_clean, folder_diritem, video_item, is_local_target) in enumerate(targets):
                if _MANUAL_STOP_EVENT.is_set():
                    stop_reason = "用户手动停止"
                    break
                self._save_manual_status(done=len(results), current=video_item.name)
                if idx > 0 and not is_local_target:
                    if _MANUAL_STOP_EVENT.wait(0.5):
                        stop_reason = "用户手动停止"
                        break
                parsed = parse_file(video_item.path, extra_context=PurePosixPath(folder_clean).name, file_filter=self._file_filter)
                if apply_override:
                    ov = parse_file(f"{override_clean}.mp4")
                    if parsed:
                        parsed.number = ov.number if ov else override_clean
                        if ov:
                            parsed.category = ov.category
                    else:
                        parsed = ov or ParsedFile(raw_name=video_item.name, number=override_clean, category="censored", ext=PurePosixPath(video_item.name).suffix or ".mp4")

                if not parsed:
                    msg = f"无法识别番号，请在“强制指定番号”中填写后重试: {video_item.name}"
                    logger.warning(f"[JavOrganizer] 手动重刮失败 ({folder_clean}): {msg}")
                    self._add_history("手动重刮", PurePosixPath(folder_clean).name, "", video_item.path, video_item.path, [], "", "失败", msg)
                    results.append({"dir": folder_clean, "file": video_item.name, "success": False, "reason": "unrecognized"})
                    continue

                if fill_missing:
                    names: List[str] = []
                    if is_local_target:
                        try:
                            names = [item.name for item in Path(folder_clean).iterdir() if item.is_file()]
                        except OSError:
                            names = []
                    elif folder_diritem and sc is not None:
                        with _U115_LOCK:
                            names = [str(item.name or "") for item in (sc.list_files(folder_diritem, recursion=False) or []) if item.type == "file"]
                    current_stem = PurePosixPath(video_item.name).stem
                    current_number = parsed.number.upper()
                    has_nfo = False
                    has_poster = False
                    for name in names:
                        lower = name.lower()
                        candidate_stem = ""
                        if lower.endswith(".nfo"):
                            candidate_stem = name[:-4]
                            kind = "nfo"
                        else:
                            match = re.match(r"^(.+)-poster\.(?:jpg|jpeg|png)$", name, re.I)
                            if not match:
                                continue
                            candidate_stem = match.group(1)
                            kind = "poster"
                        same_video = candidate_stem == current_stem
                        same_number = False
                        if current_number and not same_video:
                            parsed_candidate = parse_file(candidate_stem + ".mp4", file_filter=self._file_filter)
                            same_number = bool(parsed_candidate and parsed_candidate.number.upper() == current_number)
                        if same_video or same_number:
                            has_nfo = has_nfo or kind == "nfo"
                            has_poster = has_poster or kind == "poster"
                    if has_nfo and has_poster:
                        results.append({"dir": folder_clean, "number": parsed.number, "success": True, "skipped": True, "reason": "metadata_complete"})
                        self._save_manual_status(done=len(results), current=video_item.name)
                        continue

                meta = self._scraper.scrape(parsed, force_refresh=force_scrape)
                if not meta or meta.source == "local":
                    msg = f"未匹配到在线元数据 ({parsed.number})"
                    logger.warning(f"[JavOrganizer] 手动重刮失败 ({folder_clean}): {msg}")
                    self._add_history("手动重刮", parsed.number, "", video_item.path, video_item.path, [], "", "失败", msg)
                    results.append({"dir": folder_clean, "number": parsed.number, "success": False, "reason": "no_online_meta"})
                    continue

                src_title = meta.original_title or meta.title
                if parsed.category == "domestic":
                    from .translator import to_simplified
                    meta.title_zh = to_simplified(meta.title_zh or meta.title)
                    if meta.plot and not meta.plot_zh:
                        meta.plot_zh = to_simplified(meta.plot)
                else:
                    if self._dict_pack and self._dict_pack.enabled:
                        self._dict_pack.apply_to_metadata(meta)
                        for candidate in (meta.original_title, meta.title, meta.title_zh):
                            translated = self._dict_pack.lookup_title(candidate or "")
                            if translated:
                                meta.title_zh = translated
                                break
                    if src_title:
                        if not meta.title_zh or re.search(r"[\u3040-\u30ff]", meta.title_zh):
                            meta.title_zh = self._translator.translate_text(src_title, kind="title") or meta.title_zh
                    if getattr(self._translator, "plot_translate_mode", "follow_ai") == "off":
                        meta.plot_zh = ""
                    elif meta.plot:
                        meta.plot_zh = self._translator.translate_plot(meta.plot) or meta.plot_zh
                self._scraper.save_cache(meta)

                use_stem = PurePosixPath(video_item.name).stem
                use_crack_model = bool(self._config.get("watermark_crack_model", True))
                badges = self._filter_enabled_badges(parsed.get_watermark_badges(use_crack_model_badge=use_crack_model))

                with tempfile.TemporaryDirectory(prefix="javorg_man_") as td:
                    tmp = Path(td)
                    nfo_path = write_nfo(tmp, stem=use_stem, meta=meta, parsed=parsed, title_override=media_title(parsed, meta, self._config))
                    files_to_upload = [nfo_path]

                    if refresh_artwork:
                        art_files = generate_artwork_files(
                            out_dir=tmp,
                            stem=use_stem,
                            cover_url=meta.cover_url,
                            poster_url=meta.poster_url,
                            badges=badges,
                            watermark_enabled=bool(self._config.get("watermark_enabled", True)),
                            watermark_style=str(self._config.get("watermark_style", "pill_row") or "pill_row"),
                            watermark_position=str(self._config.get("watermark_position", "top_left") or "top_left"),
                            watermark_thumb=bool(self._config.get("watermark_thumb", True)),
                            watermark_font=str(self._config.get("watermark_font", "pmzd") or "pmzd"),
                            watermark_custom_font=str(self._config.get("watermark_custom_font", "") or "").strip(),
                            proxy=str(self._config.get("proxy", "") or "").strip() or None,
                            use_mp_proxy=bool(self._config.get("use_mp_proxy", True)),
                            name_mode=str(self._config.get("artwork_name_mode", "video_stem")),
                        )
                        files_to_upload.extend(art_files.values())

                    if is_local_target:
                        local_dir = Path(folder_clean)
                        local_dir.mkdir(parents=True, exist_ok=True)
                        for gf in files_to_upload:
                            shutil.copy2(gf, local_dir / gf.name)
                    else:
                        if sc is None:
                            sc = StorageChain()
                        with _U115_LOCK:
                            u115_oper = Cloud115Watcher.get_u115_oper(sc)
                            existing = {it.name: it for it in (sc.list_files(folder_diritem, recursion=False) or [])}
                            upload_failed = False
                            last_upload_error = ""
                            for gf in files_to_upload:
                                if gf.name in existing and u115_oper:
                                    try:
                                        u115_oper.delete(existing[gf.name])
                                    except Exception:
                                        pass
                                if not self._upload_115_file(sc, folder_diritem, gf, parsed.number):
                                    upload_failed = True
                                    last_upload_error = f"上传 {gf.name} 失败"
                            if upload_failed:
                                consecutive_115_failures += 1
                                cooldown = self._detect_115_risk_cooldown(u115_oper, getattr(self, "_last_115_upload_error", last_upload_error))
                                results.append({"dir": folder_clean, "number": parsed.number, "success": False, "reason": "upload_failed"})
                                if cooldown > 0 or consecutive_115_failures >= 3:
                                    stop_reason = "115 风控冷却" if cooldown > 0 else "连续 3 个目录上传失败"
                                    remaining = [target[2].path for target in targets[idx:]]
                                    resume_after = time.time() + max(cooldown, 1800) + 1800
                                    resume_info = {
                                        "remaining_paths": remaining,
                                        "resume_after": resume_after,
                                        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                        "kwargs": {
                                            "override_number": "",
                                            "refresh_artwork": refresh_artwork,
                                            "sync_emby": sync_emby,
                                            "force_scrape": False,
                                            "fill_missing": fill_missing,
                                        },
                                    }
                                    self._json_state_write("manual_rescrape_resume.json", resume_info)
                                    self._schedule_manual_resume(resume_info)
                                    logger.warning(f"[JavOrganizer] {stop_reason}，已保存剩余 {len(remaining)} 个文件的断点")
                                    break
                                continue
                            consecutive_115_failures = 0
                            self._remove_pending_115_upload(folder_clean)

                        if bool(self._config.get("mirror_local_media", True)) and folder_clean.startswith("/媒体库"):
                            local_dir = Path(folder_clean)
                            local_dir.mkdir(parents=True, exist_ok=True)
                            for gf in files_to_upload:
                                shutil.copy2(gf, local_dir / gf.name)

                webhook_url = str(self._config.get("webhook_url", "") or "").strip()
                if not is_local_target and webhook_url:
                    local_dir = Path(folder_clean)
                    has_strm = local_dir.is_dir() and any(f.suffix.lower() == ".strm" for f in local_dir.iterdir() if f.is_file())
                    if not has_strm:
                        self._send_webhook(webhook_url, video_item, folder_clean, target_diritem=folder_diritem)

                if sync_emby and bool(self._config.get("emby_refresh_enabled", True)):
                    self._refresh_emby(video_item, actors=meta.actors, meta=meta)

                self._add_history(
                    "手动重刮",
                    parsed.number,
                    meta.display_title,
                    video_item.path,
                    video_item.path,
                    badges,
                    "",
                    "成功",
                    f"源:{','.join(meta.sources_used)}",
                )
                logger.info(f"[JavOrganizer] 完成手动重刮 [{parsed.number}]: {folder_clean} (源={','.join(meta.sources_used)}, 有简介={bool(meta.display_plot)})")
                results.append(
                    {
                        "dir": folder_clean,
                        "number": parsed.number,
                        "success": True,
                        "title_zh": meta.display_title,
                        "plot_zh": meta.display_plot[:120],
                        "cover_url": meta.cover_url,
                        "sources_used": meta.sources_used,
                    }
                )
                self._save_manual_status(done=len(results), current=video_item.name)

        ok_count = sum(1 for r in results if r.get("success"))
        if not stop_reason:
            self._clear_manual_resume_info()
        final_state = "interrupted" if stop_reason else "completed"
        self._save_manual_status(
            running=False,
            state=final_state,
            done=len(results),
            total=max(len(results), len(targets)),
            current="",
            stop_reason=stop_reason,
            ok=ok_count,
            failed=sum(1 for row in results if not row.get("success")),
        )
        return {"success": not stop_reason and (ok_count > 0 or len(results) == 0), "total": len(results), "ok": ok_count, "stop_reason": stop_reason, "items": results}

    def api_manual_rescrape(
        self,
        dir_path: str = "",
        number: str = "",
        refresh_artwork: bool = True,
        sync_emby: bool = True,
        force_scrape: bool = True,
        fill_missing: bool = False,
        sync: bool = False,
    ):
        target_dirs = (dir_path or "").strip() or str(self._config.get("manual_rescrape_dir", "") or "").strip()
        if not target_dirs:
            return {"success": False, "message": "请提供 115 目录路径 (dir_path)"}
        lines = [ln.strip() for ln in target_dirs.splitlines() if ln.strip()]
        if sync or len(lines) == 1:
            return self.run_manual_rescrape_dirs(
                target_dirs,
                override_number=number,
                refresh_artwork=refresh_artwork,
                sync_emby=sync_emby,
                force_scrape=force_scrape,
                fill_missing=fill_missing,
            )
        threading.Thread(
            target=self.run_manual_rescrape_dirs,
            args=(target_dirs,),
            kwargs={
                "override_number": number,
                "refresh_artwork": refresh_artwork,
                "sync_emby": sync_emby,
                "force_scrape": force_scrape,
                "fill_missing": fill_missing,
            },
            daemon=True,
        ).start()
        return {"success": True, "async": True, "message": f"已启动后台手动重刮任务（共 {len(lines)} 个目录）"}

    def api_manual_status(self, action: str = "status") -> Dict[str, Any]:
        act = str(action or "status").strip().lower()
        if act == "stop":
            _MANUAL_STOP_EVENT.set()
            return {"success": True, "message": "已发送安全停止信号", "status": self._load_manual_status()}
        if act == "resume":
            threading.Thread(target=self.run_resume_manual_rescrape, daemon=True).start()
            return {"success": True, "message": "已启动断点恢复", "status": self._load_manual_status()}
        return {
            "success": True,
            "status": self._load_manual_status(),
            "resume": self._get_manual_resume_info(),
            "pending_uploads": self._get_pending_115_uploads(),
        }

    def api_retry_pending_115_uploads(self) -> Dict[str, Any]:
        if self._load_manual_status().get("running"):
            return {"success": False, "message": "当前已有手动任务正在运行"}
        threading.Thread(target=self.run_retry_pending_115_uploads, daemon=True).start()
        return {"success": True, "message": f"已开始补传 {len(self._get_pending_115_uploads())} 个目录"}

    def api_dict_pack(self, action: str = "status", force: bool = False, kind: str = "title", q: str = "") -> Dict[str, Any]:
        if not self._dict_pack:
            return {"ok": False, "error": "离线词典包未初始化"}
        act = str(action or "status").strip().lower()
        if act == "sync":
            return self.run_sync_dict_pack(force=bool(force))
        if act == "lookup":
            lookups = {
                "title": self._dict_pack.lookup_title,
                "actress": self._dict_pack.lookup_actress,
                "category": self._dict_pack.lookup_category,
                "maker": self._dict_pack.lookup_maker,
                "label": self._dict_pack.lookup_label,
            }
            fn = lookups.get(str(kind or "title").lower(), self._dict_pack.lookup_title)
            return {"ok": True, "kind": kind, "query": q, "value": fn(q)}
        return {"ok": True, "status": self._dict_pack.get_status()}

    def run_batch_retranslate(
        self,
        since: str = "2026-12-01 19:30:00",
        rescrape_missing_plot: bool = True,
        upload_115: bool = True,
        sync_emby: bool = True,
        reset_checkpoint: bool = False,
    ) -> Dict[str, Any]:
        """Batch re-translate organized movies using the current AI provider/key with checkpointing and 115 lock."""
        if not self._scraper or not self._translator:
            self.init_plugin(self._config)
        if self._translator.provider in ("off", "google") or not self._translator.api_key:
            return {"success": False, "message": "当前未配置有效的 AI 翻译引擎或 API Key"}

        if not self._batch_retranslate_lock.acquire(blocking=False):
            return {"success": False, "message": "已有批量重译任务正在运行中", "status": dict(self._batch_retranslate_status)}

        ckpt_file = self._data_dir / "retranslate_done.json"
        try:
            done_set: set[str] = set()
            if not reset_checkpoint and ckpt_file.exists():
                try:
                    raw_ckpt = json.loads(ckpt_file.read_text(encoding="utf-8"))
                    done_set = {str(x).upper() for x in (raw_ckpt.get("done") or [])}
                except Exception:
                    done_set = set()

            with sqlite3.connect(self._history_db) as conn:
                rows = conn.execute(
                    "SELECT number, dest_path, title, created_at FROM organize_history WHERE status='成功' AND created_at >= ? ORDER BY id DESC",
                    (since,),
                ).fetchall()

            seen_nums: set[str] = set()
            queue: List[Tuple[str, str, str, str]] = []
            for num, dest_path, old_title, created_at in rows:
                u_num = str(num or "").upper().strip()
                if not u_num or u_num in seen_nums:
                    continue
                seen_nums.add(u_num)
                if u_num not in done_set:
                    queue.append((u_num, str(dest_path or ""), str(old_title or ""), str(created_at or "")))

            status: Dict[str, Any] = {
                "running": True,
                "since": since,
                "total": len(queue),
                "done": 0,
                "skipped": 0,
                "failed": 0,
                "plots_recovered": 0,
                "already_checkpointed": len(done_set),
                "current": "",
                "recent_samples": [],
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._batch_retranslate_status = status
            logger.info(f"[JavOrganizer] 启动批量 AI 重译任务: 待处理={len(queue)} 部 (已完成断点={len(done_set)}, since={since})")

            sc: Optional[StorageChain] = None
            for idx, (u_num, dest_path, old_title, _) in enumerate(queue, 1):
                if not self._enabled:
                    break
                status["current"] = u_num
                dest_p = PurePosixPath(dest_path)
                use_stem = dest_p.stem or u_num
                folder_clean = "/" + str(dest_p.parent).strip("/")
                parsed = parse_file(dest_p.name) or ParsedFile(raw_name=u_num, number=u_num, category="censored")
                is_local_item = (self._target_storage() == "local") or (
                    bool(dest_path) and Path(dest_path).is_file() and not dest_path.lower().endswith(".strm")
                )

                meta = self._scraper.get_cached(u_num)
                had_plot = bool(meta and meta.plot)
                if not meta or (rescrape_missing_plot and not meta.plot and (meta.category or parsed.category) in ("censored", "amateur")):
                    fresh = self._scraper.scrape(parsed, force_refresh=True)
                    if fresh:
                        meta = fresh
                        if not had_plot and meta.plot:
                            status["plots_recovered"] += 1

                if not meta or meta.source == "local":
                    status["skipped"] += 1
                    continue
                if (meta.category or parsed.category) == "domestic":
                    done_set.add(u_num)
                    status["skipped"] += 1
                    continue

                src_title = meta.original_title or meta.title or u_num
                title_zh, plot_zh, used_ai = self._translator.translate_title_and_plot(
                    src_title, meta.plot, fallback_google_on_block=True
                )
                if not used_ai and not title_zh:
                    time.sleep(5)
                    title_zh, plot_zh, used_ai = self._translator.translate_title_and_plot(
                        src_title, meta.plot, fallback_google_on_block=True
                    )
                if not title_zh:
                    status["failed"] += 1
                    err_reason = getattr(self._translator, "last_ai_error", "") or "未知原因"
                    logger.warning(f"[JavOrganizer] 批量重译跳过 ({u_num}): AI 与兜底翻译均失败 ({err_reason})")
                    continue
                if not used_ai:
                    err_reason = getattr(self._translator, "last_ai_error", "") or "AI 拦截"
                    logger.warning(f"[JavOrganizer] 批量重译降级 Google 翻译 ({u_num}): {err_reason}")

                meta.title_zh = title_zh
                if getattr(self._translator, "plot_translate_mode", "follow_ai") == "off":
                    meta.plot_zh = ""
                elif plot_zh:
                    meta.plot_zh = plot_zh
                self._scraper.save_cache(meta)

                with tempfile.TemporaryDirectory(prefix="javorg_bt_") as td:
                    nfo_path = write_nfo(Path(td), stem=use_stem, meta=meta, parsed=parsed, title_override=media_title(parsed, meta, self._config))
                    if is_local_item or (bool(self._config.get("mirror_local_media", True)) and folder_clean.startswith("/媒体库")):
                        local_dir = Path(folder_clean)
                        local_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(nfo_path, local_dir / nfo_path.name)

                    if upload_115 and not is_local_item:
                        if sc is None:
                            sc = StorageChain()
                        with _U115_LOCK:
                            u115_oper = Cloud115Watcher.get_u115_oper(sc)
                            dir_item = sc.get_item(FileItem(storage="u115", path=folder_clean + "/")) or sc.get_item(
                                FileItem(storage="u115", path=folder_clean)
                            )
                            if dir_item:
                                existing = {it.name: it for it in (sc.list_files(dir_item, recursion=False) or [])}
                                if nfo_path.name in existing and u115_oper:
                                    try:
                                        u115_oper.delete(existing[nfo_path.name])
                                    except Exception:
                                        pass
                                self._upload_115_file(sc, dir_item, nfo_path, u_num)

                try:
                    with sqlite3.connect(self._history_db) as conn:
                        conn.execute(
                            "UPDATE organize_history SET title = ? WHERE number = ? AND status = '成功'",
                            (meta.display_title, u_num),
                        )
                        conn.commit()
                except Exception:
                    pass

                if sync_emby and bool(self._config.get("emby_refresh_enabled", True)):
                    self._sync_emby_item_metadata(
                        FileItem(storage="local" if is_local_item else "u115", path=dest_path, name=dest_p.name, type="file"),
                        meta,
                    )

                done_set.add(u_num)
                status["done"] += 1
                samples = status["recent_samples"]
                samples.append({"number": u_num, "old": old_title[:40], "new": meta.display_title[:45], "has_plot": bool(meta.display_plot)})
                if len(samples) > 10:
                    del samples[:-10]

                try:
                    ckpt_file.write_text(json.dumps({"done": sorted(done_set)}, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass

                if status["done"] % 10 == 0 or status["done"] <= 3:
                    logger.info(
                        f"[JavOrganizer] 批量重译进度: {status['done']}/{status['total']} "
                        f"(失败={status['failed']}, 补全简介={status['plots_recovered']}) | 最新: {u_num} -> {meta.display_title[:36]}"
                    )
                time.sleep(1.2)

            status["running"] = False
            status["current"] = ""
            status["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            logger.info(
                f"[JavOrganizer] 批量 AI 重译完成: 成功={status['done']}, 跳过={status['skipped']}, "
                f"失败={status['failed']}, 补全简介={status['plots_recovered']}"
            )
            return {"success": True, **status}
        except Exception as e:
            logger.error(f"[JavOrganizer] 批量 AI 重译异常: {e}", exc_info=True)
            self._batch_retranslate_status["running"] = False
            self._batch_retranslate_status["error"] = str(e)
            return {"success": False, "message": str(e)}
        finally:
            self._batch_retranslate_status["running"] = False
            self._batch_retranslate_lock.release()

    def api_batch_retranslate(
        self,
        since: str = "2026-12-01 19:30:00",
        rescrape_missing_plot: bool = True,
        upload_115: bool = True,
        sync_emby: bool = True,
        status_only: bool = False,
        reset_checkpoint: bool = False,
    ):
        if status_only or self._batch_retranslate_status.get("running"):
            return {"success": True, "status": dict(self._batch_retranslate_status)}
        threading.Thread(
            target=self.run_batch_retranslate,
            kwargs={
                "since": since,
                "rescrape_missing_plot": rescrape_missing_plot,
                "upload_115": upload_115,
                "sync_emby": sync_emby,
                "reset_checkpoint": reset_checkpoint,
            },
            daemon=True,
        ).start()
        return {"success": True, "started": True, "message": f"已启动后台批量 AI 重译任务 (since={since})"}

    # ------------------------------------------------------------------
    # 115 Cookie Alert & Batch Offline Engine Helpers
    # ------------------------------------------------------------------
    def _send_plugin_notify(self, title: str, text: str) -> None:
        try:
            mtype = NotificationType.Plugin if NotificationType is not None else None
            kwargs: Dict[str, Any] = {"title": title, "text": text}
            if mtype is not None:
                kwargs["mtype"] = mtype
            self.post_message(**kwargs)
        except Exception as e:
            logger.debug(f"[JavOrganizer] 发送系统通知失败: {e}")

    def _notify_115_cookie_expired(self, reason: str) -> None:
        now = time.time()
        last_ts = float(_RT.get("ck_alert_ts") or 0.0)
        if (now - last_ts) < 21600:
            return
        _RT["ck_alert_ts"] = now
        logger.warning(f"[JavOrganizer] {reason}")
        if bool(self._config.get("batch_offline_notify", True)):
            self._send_plugin_notify(
                "⚠️ JavOrganizer 115 Cookie 已失效",
                f"检测到 {reason}。\n请前往插件设置「115 网盘」更新 115 Cookie，以免影响 115 转存监控与离线任务。",
            )

    def _collect_owned_numbers_for_batch(self) -> set[str]:
        owned: set[str] = set()
        try:
            owned.update(self._done_numbers_from_history())
        except Exception:
            pass
        scan_roots: List[str] = []
        for k in ("local_mirror_dir", "target_local_root"):
            v = str((self._config or {}).get(k, "") or "").strip()
            if v and v not in scan_roots:
                scan_roots.append(v)
        for root_str in scan_roots:
            if not os.path.isdir(root_str):
                continue
            for rdir, _, files in os.walk(root_str):
                for fn in files:
                    low = fn.lower()
                    if low.endswith((".strm", ".mp4", ".mkv", ".avi", ".ts", ".nfo")):
                        p = parse_file(os.path.join(rdir, fn))
                        if p and p.number:
                            owned.add(p.number.upper())
        return owned

    def _build_batch_offline_manager(self) -> BatchOfflineManager:
        data_dir = getattr(self, "_data_dir", Path("/config/plugins/JavOrganizer"))
        return BatchOfflineManager(
            data_dir=data_dir,
            get_config_fn=lambda: dict(getattr(self, "_config", {}) or {}),
            get_owned_numbers_fn=self._collect_owned_numbers_for_batch,
            trigger_scan_fn=lambda: self.run_cloud115_watch(force=True),
            notify_fn=self._send_plugin_notify,
        )

    def api_batch_offline(
        self,
        action: str = "status",
        links: str = "",
        file_path: str = "",
        zip_password: str = "",
        ed2k_only: bool = True,
        dedup: bool = True,
        notify: bool = True,
        batch_size: int = 85,
        cooldown: int = 60,
        wait_timeout: int = 3600,
    ) -> Dict[str, Any]:
        mgr = getattr(self, "_batch_offline", None) or self._build_batch_offline_manager()
        self._batch_offline = mgr
        act = str(action or "status").strip().lower()
        if act == "status":
            return {"success": True, "status": mgr.get_status()}
        if act == "pause":
            return mgr.pause("API 请求暂停")
        if act == "reset":
            return mgr.reset()
        if act in ("import", "start"):
            imported = None
            if links.strip() or file_path.strip():
                try:
                    imported = mgr.import_and_save_queue(
                        links_text=links,
                        file_path=file_path,
                        zip_password=zip_password,
                        ed2k_only=ed2k_only,
                        dedup=dedup,
                    )
                except Exception as e:
                    return {"success": False, "message": str(e)}
            if act == "import":
                return {"success": True, "imported": imported, "status": mgr.get_status()}
            res = mgr.start(
                batch_size=batch_size,
                cooldown=cooldown,
                notify=notify,
                wait_timeout=wait_timeout,
            )
            if imported is not None:
                res["imported"] = imported
            return res
        return {"success": False, "message": f"未知 action: {act}"}

    # ------------------------------------------------------------------
    # Dynamic 115 directory options for UI form
    # ------------------------------------------------------------------
    @staticmethod
    def _fetch_u115_dir_options() -> List[str]:
        return ["/云下载"]

    # ------------------------------------------------------------------
    # Vuetify UI Form & Detail Page
    # ------------------------------------------------------------------
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        dir_options = self._fetch_u115_dir_options()
        qb_options = self._fetch_qb_downloader_options()

        preview_fields = {
            "target_115_root", "directory_template", "directory_max_bytes", "artwork_name_mode",
            "video_template", "video_suffix_template", "media_title_template",
            "unknown_actor", "multi_actor_threshold", "multi_actor_label", "subtitle_yes", "subtitle_no",
            "resolution_types", "resolution_template", "resolution_unknown", "category_rules",
        } | {f"category_{key}" for key in CATEGORY_DEFAULTS} | {f"mosaic_{key}" for key in MOSAIC_DEFAULTS}

        def _preview_event(field: Optional[str] = None) -> str:
            # FormRender's explicit update handler replaces its built-in model setter.
            assign = f"model[{json.dumps(field)}] = value;" if field else ""
            return "(value) => {" + assign + """
                const key = Symbol.for('javorganizer.naming.preview');
                const states = window[key] ??= new WeakMap();
                if (!states.has(model)) {
                    states.set(model, {revision: 0});
                    // Keep the reactive preview out of the config JSON sent when saving.
                    Object.defineProperty(model, 'naming_preview_result', {value: null, configurable: true, writable: true, enumerable: false});
                }
                const state = states.get(model);
                const revision = ++state.revision;
                clearTimeout(state.timer);
                state.timer = setTimeout(async () => {
                    const config = {};
                    for (const key of """ + json.dumps(sorted(preview_fields)) + """) {
                        if (key in model) config[key] = model[key];
                    }
                    try {
                        const res = await window.MoviePilotAPI.post('plugin/JavOrganizer/naming_preview', config);
                        const data = res.data ?? res;
                        if (revision !== state.revision) return;
                        model.naming_preview_result = data.success && Array.isArray(data.examples)
                            ? {examples: data.examples}
                            : {error: data.message || '未能生成预览，请重新刷新。'};
                    } catch (e) {
                        if (revision === state.revision) model.naming_preview_result = {error: String(e.message || e)};
                    }
                }, """ + ("350" if field else "0") + """);
            }"""

        def _col(item: dict, md: int = 6, sm: Optional[int] = None) -> dict:
            props: Dict[str, Any] = {"cols": 12, "md": md}
            if sm is not None:
                props["sm"] = sm
            return {"component": "VCol", "props": props, "content": [item]}

        def _switch(model: str, label: str, md: int = 6, *, hint: str = "") -> dict:
            props = {"model": model, "label": label, "color": "primary", "hideDetails": "auto"}
            if hint:
                props.update(hint=hint, persistentHint=True)
            return _col(
                {"component": "VSwitch", "props": props},
                md=max(6, md),
                sm=6,
            )

        def _field(comp: str, model: str, label: str, md: int = 6, *, stacked_label: bool = False, **extra: Any) -> dict:
            props: Dict[str, Any] = {
                "model": model,
                "label": label,
                "variant": "outlined",
                "density": "comfortable",
                "hideDetails": "auto",
            }
            if extra.get("hint") or extra.get("persistentHint"):
                props["hideDetails"] = False
            props.update(extra)
            if model in preview_fields:
                props["onUpdate:modelValue"] = _preview_event(model)
            control = {"component": comp, "props": props}
            if stacked_label:
                input_id = f"javorganizer-{model}"
                props.pop("label")
                props.update({"id": input_id, "aria-label": label})
                control = {"component": "div", "content": [
                    {"component": "label", "props": {"for": input_id, "class": "d-block text-body-2 font-weight-medium mb-1"}, "text": label},
                    control,
                ]}
            return _col(control, md=md)

        def _row(*cols: dict) -> dict:
            return {"component": "VRow", "props": {"dense": True, "class": "mb-1"}, "content": list(cols)}

        def _button(label: str, script: str, md: int = 4) -> dict:
            return _col({
                "component": "VBtn",
                "props": {"color": "primary", "variant": "tonal", "onClick": script},
                "text": label,
            }, md=md)

        def _section_header(title: str, subtitle: str) -> List[dict]:
            return [
                {"component": "div", "props": {"class": "text-h6 font-weight-bold"}, "text": title},
                {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis mt-1"}, "text": subtitle},
                {"component": "VDivider", "props": {"class": "my-4"}},
            ]

        def _panels(model: str, items: List[Tuple[str, str, List[dict]]]) -> dict:
            return {
                "component": "VExpansionPanels",
                "props": {"model": model, "multiple": True, "variant": "accordion"},
                "content": [
                    {
                        "component": "VExpansionPanel",
                        "content": [
                            {
                                "component": "VExpansionPanelTitle",
                                "content": [
                                    {"component": "VIcon", "props": {"icon": icon, "color": "primary", "size": "small", "class": "me-2"}},
                                    {"component": "span", "props": {"class": "font-weight-medium"}, "text": p_title},
                                ],
                            },
                            {"component": "VExpansionPanelText", "content": content},
                        ],
                    }
                    for p_title, icon, content in items
                ],
            }

        nav_tabs = [
            ("base_tab", "基础设置", "mdi-tune-variant"),
            ("naming_tab", "命名与分类", "mdi-tag-outline"),
            ("qb_tab", "qB 与本地入库", "mdi-folder-move-outline"),
            ("filter_tab", "文件筛选", "mdi-filter-outline"),
            ("cloud115_tab", "115 网盘", "mdi-cloud-outline"),
            ("scrape_ai_tab", "刮削与翻译", "mdi-translate"),
            ("artwork_sub_tab", "封面与字幕", "mdi-image-multiple-outline"),
            ("tools_tab", "手动工具", "mdi-wrench-outline"),
            ("external_tab", "外部联动", "mdi-connection"),
            ("mteam_tab", "馒头与清理", "mdi-download-box-outline"),
        ]

        preview_cards = [
            {
                "component": "VCol",
                "props": {"cols": 6, "sm": 4, "md": 2},
                "content": [
                    {
                        "component": "VCard",
                        "props": {
                            "variant": "outlined",
                            "color": "{{ (model.watermark_style || 'pill_row') === '" + s["id"] + "' ? 'primary' : '' }}",
                            "class": "pa-2 text-center",
                            "style": "cursor: pointer;",
                            "onClick": "() => { model.watermark_style = '" + s["id"] + "' }",
                        },
                        "content": [
                            {
                                "component": "VImg",
                                "props": {
                                    "src": "{{ '/api/v1/plugin/JavOrganizer/watermark_preview?style="
                                    + s["id"]
                                    + "&position=' + encodeURIComponent(model.watermark_position || 'top_left') + '&font=' + encodeURIComponent(model.watermark_font || 'pmzd') + '&custom_font=' + encodeURIComponent(model.watermark_custom_font || '') + '&crack_model=' + (model.watermark_crack_model === false ? '0' : '1') }}",
                                    "aspectRatio": "2/3",
                                    "cover": True,
                                    "class": "rounded mb-1",
                                },
                            },
                            {"component": "div", "props": {"class": "text-caption font-weight-medium"}, "text": s["title"]},
                        ],
                    }
                ],
            }
            for s in WATERMARK_STYLES
        ]

        base_tab_panel = [
            *_section_header("基础设置", "设置媒体库目录、115 本地镜像和网络代理。"),
            _row(
                _switch("enabled", "启用插件"),
                _switch("mirror_local_media", "115 本地镜像", hint="同时写入本地 /媒体库"),
            ),
            _row(
                _switch("use_mp_proxy", "复用 MP 系统代理"),
                _field("VTextField", "proxy", "自定义代理地址", md=6, placeholder="http://127.0.0.1:7890", hint="关闭「复用 MP 系统代理」时生效", persistentHint=True),
            ),
            _row(
                _field("VCombobox", "target_115_root", "媒体库目录", md=12, items=dir_options, hint="可选择 /云下载 或手动输入。本地入库请填 MoviePilot 可访问的绝对路径。", persistentHint=True),
            ),
        ]

        qb_tab_panel = [
            *_section_header("qB 与本地入库", "配置入库存储和待整理目录；整理后的路径由媒体库目录和命名模板决定。"),
            _row(
                _field(
                    "VSelect",
                    "target_storage",
                    "入库存储位置",
                    md=6,
                    items=[
                        {"title": "115 网盘 (u115)", "value": "u115"},
                        {"title": "本地存储 (local，无需 115)", "value": "local"},
                    ],
                    hint="没有 115 网盘请选择「本地存储」，将直接通过硬链接/移动/复制整理到本地媒体库目录",
                    persistentHint=True,
                ),
                _field(
                    "VSelect",
                    "local_transfer_mode",
                    "本地整理方式",
                    md=6,
                    items=[
                        {"title": "硬链接 (link，不占双份空间，推荐)", "value": "link"},
                        {"title": "移动 (move，节省空间并清理源文件)", "value": "move"},
                        {"title": "复制 (copy，保留源文件)", "value": "copy"},
                        {"title": "软链接 (softlink)", "value": "softlink"},
                    ],
                    hint="仅在入库存储为「本地存储」时生效；跨磁盘硬链接失败时会自动降级为复制",
                    persistentHint=True,
                ),
            ),
            _row(
                _field(
                    "VSelect",
                    "qb_downloaders",
                    "qBittorrent 下载器",
                    md=12,
                    items=qb_options,
                    multiple=True,
                    chips=True,
                    closableChips=True,
                    clearable=True,
                    hint="留空则优先使用 MoviePilot 中设为「默认」的 qB；多选时馒头推种按负载分配，每个种子仅发往一个下载器",
                    persistentHint=True,
                ),
            ),
            _row(
                _field(
                    "VPathField",
                    "watch_local_dirs",
                    "qB / 本地待整理目录",
                    md=12,
                    storage="local",
                    placeholder="/pt/小姐姐/",
                    hint="可点击文件夹浏览 MP 容器内目录，也可手填（多目录逗号分隔）；建议 MP 目录设置中该目录媒体类型设为「全部」",
                    persistentHint=True,
                ),
            ),
            _row(
                _switch("local_watch_enabled", "同时扫描非 qB 的本地文件", md=4),
                _field("VTextField", "local_watch_interval", "本地扫描间隔(分钟)", md=4, type="number"),
                _switch("local_watch_run_once", "保存后立即扫描一次本地目录", md=4),
            ),
            *_section_header("整理后自动生成 ED2K", "整理成功后读取 qB 待整理目录中的对应视频；月度 Excel 可在「查看数据」下载。"),
            _row(
                _switch("qb_ed2k_enabled", "启用整理后 qB ED2K 收集", md=6),
            ),
            _row(
                _button("重试 ED2K 队列", """
                    async () => {
                        try {
                            const res = await window.MoviePilotAPI.post('plugin/JavOrganizer/scan_ed2k', {});
                            model.ed2k_message = (res.data || res).message || '';
                        } catch (e) { model.ed2k_message = String(e.message || e); }
                    }
                """, md=3),
                _field("VTextField", "ed2k_message", "操作结果", md=6, readonly=True),
            ),
        ]

        def _filter_list(key: str, label: str, hint: str) -> dict:
            return _field("VCombobox", key, label, md=12, multiple=True, chips=True, closableChips=True,
                          returnObject=False, persistentHint=True, hint=hint, placeholder="输入一项后按回车")

        filter_tab_panel = [
            *_section_header("文件筛选", "适用于 JavOrganizer 的目录扫描、补救和入库识别。被筛掉的文件会跳过。"),
            _row(_field("VTextField", "file_min_size_mb", "文件大小过滤 (MB)", type="number", min=0,
                        hint="跳过小于此大小的文件，0 表示不限制；.strm 不受大小限制。", persistentHint=True)),
            _row(_filter_list("file_extensions", "文件类型白名单", "只处理名单中的扩展名，不区分大小写。")),
            _row(_filter_list("file_name_blacklist", "文件名黑名单", "文件名含任意一项即跳过，不区分大小写。")),
            _row(_filter_list("file_name_noise", "文件名垃圾信息过滤", "仅清理用于识别的文本。普通词按字面匹配，正则用 r: 开头。")),
            _row(_filter_list("file_crack_keywords", "破解关键词", "匹配文件名和路径，不区分大小写。")),
            _row(_filter_list("file_ltx_keywords", "LTX 破解关键词", "优先于普通破解；保留内置 LTX / JASNA 标记识别。")),
        ]

        naming_tab_panel = [
            *_section_header("模板语法", "使用 Jinja2 变量和过滤器，例如 {{ number | upper }}、{{ number | split('-') | first }}。"),
            {"component": "div", "props": {"class": "text-body-2 mb-4"}, "text": "可用变量：number、category、title、first_actor、actor、studio、director、year、subtitle、mosaic、resolution、resolution_text、source_filename、series。"},
            _row(_field("VTextarea", "directory_template", "目录命名规则", md=12, rows=2, autoGrow=True, hint="相对媒体库目录。默认 FC2 和素人按分类/番号存放，其他分类增加演员层。", persistentHint=True)),
            _row(_field("VTextField", "directory_max_bytes", "目录最大长度（每级 UTF-8 字节）", md=6, type="number", hint="0 使用文件系统上限 255 字节", persistentHint=True), _field("VSelect", "artwork_name_mode", "图片命名规则", md=6, items=[{"title": "添加视频文件名前缀（ABC-123-poster.jpg）", "value": "video_stem"}, {"title": "标准文件名（poster.jpg）", "value": "plain"}])),
            _row(
                _field("VTextField", "video_template", "视频命名规则", md=6),
                _field("VTextField", "video_suffix_template", "视频命名后缀", md=6,
                       hint="字幕、马赛克和分辨率后缀在这里配置；留空则不追加。", persistentHint=True),
            ),
            _row(_field("VTextField", "media_title_template", "Emby/Plex 标题", md=12, hint="用于生成 NFO 标题", persistentHint=True)),
            _row(
                _field("VTextField", "unknown_actor", "演员未知时显示", md=4),
                _field("VTextField", "multi_actor_threshold", "多人归组人数", md=4, type="number", min=0, hint="0 表示不归组", persistentHint=True),
                _field("VTextField", "multi_actor_label", "多人归组名称", md=4),
            ),
            *_section_header("字段 · 分类", "按番号类型自动归类，也可用下方正则规则覆盖。"),
            _row(*[_field("VTextField", f"category_{key}", label, md=3) for key, label in [("ltx", "LTX"), ("censored", "日本有码"), ("uncensored", "日本无码"), ("amateur", "素人")]]),
            _row(*[_field("VTextField", f"category_{key}", label, md=3) for key, label in [("fc2", "FC2"), ("domestic", "国产"), ("western", "欧美"), ("unknown", "未知")]]),
            _row(_field("VTextarea", "category_rules", "自定义分类规则", md=12, rows=4, hint="每行一条：番号正则 => 分类名称；按顺序匹配首条", persistentHint=True)),
            *_section_header("字段 · 马赛克与字幕", "字段值会进入视频命名后缀模板。"),
            _row(*[_field("VTextField", f"mosaic_{key}", label, md=4) for key, label in [("ltx", "LTX 破解"), ("cracked", "无码破解"), ("leak", "无码流出")]]),
            _row(*[_field("VTextField", f"mosaic_{key}", label, md=6) for key, label in [("uncensored", "无码"), ("censored", "有码")]]),
            _row(_field("VTextField", "subtitle_yes", "有中文字幕字段", md=6), _field("VTextField", "subtitle_no", "无字幕字段", md=6)),
            *_section_header("字段 · 分辨率", "仅检测到已勾选类型时添加分辨率字段。"),
            _row(_field("VTextField", "resolution_types", "生效的分辨率类型", md=6, hint="逗号分隔：4K,8K", persistentHint=True), _field("VTextField", "resolution_template", "分辨率字段模板", md=6, hint="例如 {{ resolution_text }}", persistentHint=True)),
            _row(_field("VTextField", "resolution_unknown", "未生效分辨率字段", md=12)),
            {
                "component": "VCard",
                "props": {"variant": "outlined", "rounded": "lg", "class": "pa-4 mt-4", "onVnodeMounted": _preview_event()},
                "content": [
                    *_section_header("实时命名预览", "修改设置后自动刷新。以下示例使用当前表单中的值，无需先保存。"),
                    _row(_button("刷新预览", _preview_event())),
                    {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "density": "compact",
                        "show": "{{ !model.naming_preview_result }}", "text": "正在读取命名预览…"}},
                    {"component": "VAlert", "props": {"type": "error", "variant": "tonal", "class": "mb-2",
                        "style": "{{ ({ overflowWrap: 'anywhere', display: model.naming_preview_result?.error ? '' : 'none' }) }}",
                        "text": "{{ model.naming_preview_result?.error || '' }}"}},
                    *[
                        {"component": "VAlert", "props": {"type": tone, "variant": "tonal", "density": "compact",
                            "class": "mb-2", "style": "{{ ({ overflowWrap: 'anywhere', display: model.naming_preview_result?.examples?.["
                            + str(index) + "] ? '' : 'none' }) }}",
                            "title": "{{ model.naming_preview_result?.examples?.[" + str(index) + "]?.label || '' }}",
                            "text": "{{ model.naming_preview_result?.examples?.[" + str(index) + "]?.path || '' }}"}}
                        for index, tone in enumerate(("success", "info", "warning", "info", "info"))
                    ],
                    {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "density": "compact",
                        "style": "{{ ({ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', display: model.naming_preview_result?.examples?.[0] ? '' : 'none' }) }}",
                        "title": "配套文件名与 NFO 标题（以第一个示例为例）",
                        "text": "{{ (model.naming_preview_result?.examples?.[0]?.sidecars?.join('\\n') || '') + '\\nNFO 标题：' + (model.naming_preview_result?.examples?.[0]?.nfo_title || '') }}"}},
                ],
            },
        ]

        cloud115_tab_panel = [
            *_section_header("115 网盘", "配置 115 转存目录自动整理、云端秒移与生活事件防风控监听。"),
            _row(
                _switch("cloud115_enabled", "启用 115 转存监控", md=3),
                _switch("cloud115_clean_empty", "移动后清理空目录", md=3),
                _field(
                    "VSelect",
                    "cloud115_mode",
                    "115 整理方式",
                    md=3,
                    items=[
                        {"title": "云端秒移 (move)", "value": "move"},
                        {"title": "云端复制 (copy)", "value": "copy"},
                    ],
                ),
                _field("VTextField", "cloud115_interval", "监控间隔(分钟)", md=3, type="number"),
            ),
            _row(
                _field("VCombobox", "cloud115_watch_dirs", "115 转存监控目录", md=6, items=dir_options, placeholder="/云下载（多个用逗号分隔）"),
                _field("VTextField", "cloud115_exclude_dirs", "监控排除子目录", md=6, placeholder="remux,4k特效remux,纪录片,种子文件"),
            ),
            _row(
                _field(
                    "VTextField",
                    "cloud115_cookie",
                    "115 Cookie（可选）",
                    md=12,
                    type="password",
                    autocomplete="new-password",
                    placeholder="CID=xxx; KID=xxx; SEID=xxx; UID=xxx",
                    hint="填写后优先启用生活事件驱动并按 15 分钟保底扫描，多余空格会自动清理",
                    persistentHint=True,
                ),
            ),
        ]

        scrape_ai_tab_panel = [
            *_section_header("刮削与翻译", "配置 Gemini / OpenAI 中文精译标题与剧情简介，以及 JavDB 登录凭据。"),
            _row(
                _field(
                    "VSelect",
                    "ai_provider",
                    "AI 翻译引擎",
                    md=4,
                    items=[
                        {"title": "Google Gemini (默认)", "value": "gemini"},
                        {"title": "OpenAI / DeepSeek 兼容", "value": "openai"},
                        {"title": "仅免费 Google 翻译", "value": "google"},
                        {"title": "关闭翻译", "value": "off"},
                    ],
                ),
                _field("VCombobox", "ai_model", "AI 模型", md=4, autocomplete="off", items="{{ model.ai_model_options }}"),
                _field(
                    "VSelect",
                    "plot_translate_mode",
                    "简介翻译策略",
                    md=4,
                    items=[
                        {"title": "跟随 AI 引擎精译（默认）", "value": "follow_ai"},
                        {"title": "仅免费 Google 译简介", "value": "google"},
                        {"title": "保留原版简介（不译）", "value": "off"},
                    ],
                ),
            ),
            _row(
                _field("VTextField", "ai_api_key", "AI API Key", md=6, type="password", autocomplete="new-password", placeholder="Gemini Key 或 OpenAI sk-..."),
                _field("VTextField", "ai_base_url", "自定义 Base URL（可选）", md=6, placeholder="OpenAI / DeepSeek 兼容接口地址，Gemini 留空"),
            ),
            _row(
                _col({"component": "VBtn", "props": {"color": "primary", "variant": "tonal", "onClick": "async () => { model.ai_models_message = '正在读取...'; try { const result = await window.MoviePilotAPI.get('plugin/JavOrganizer/ai_models'); model.ai_models_message = result.message || ''; if (result.success && Array.isArray(result.models)) model.ai_model_options = result.models; } catch (e) { model.ai_models_message = String(e.message || e); } }"}, "text": "读取当前 AI 模型列表"}, md=4),
                _field("VTextField", "ai_models_message", "读取结果", md=8, readonly=True),
            ),
            _row(
                _field("VTextField", "javdb_cookie", "JavDB Cookie（可选）", md=12, type="password", autocomplete="new-password", placeholder="仅需登录才可见的条目使用"),
            ),
            _row(
                _field(
                    "VSelect",
                    "sources",
                    "常规刮削数据源",
                    md=12,
                    multiple=True,
                    chips=True,
                    closableChips=True,
                    items=[
                        {"title": "R18.dev", "value": "r18dev"},
                        {"title": "DMM / FANZA", "value": "dmm"},
                        {"title": "JavBus", "value": "javbus"},
                        {"title": "JavDB", "value": "javdb"},
                        {"title": "AVBase", "value": "avbase"},
                        {"title": "MGStage", "value": "mgstage"},
                        {"title": "Jav321", "value": "jav321"},
                        {"title": "JavMenu", "value": "javmenu"},
                        {"title": "JavGG", "value": "javgg"},
                        {"title": "FC2PPVDB", "value": "fc2"},
                        {"title": "麻豆/国产", "value": "madou"},
                    ],
                    hint="Jav321、JavMenu、JavGG 位于后置顺序，仅在前序来源信息不足时调用",
                    persistentHint=True,
                ),
            ),
            _row(
                _switch("theporndb_fallback", "启用 ThePornDB 备用刮削", md=6),
                _switch("fc2_official_fallback", "启用 FC2 官方备用刮削", md=6),
            ),
            _row(_field("VTextField", "theporndb_api_key", "ThePornDB API Key（可选）", md=12, type="password", autocomplete="new-password", hint="普通刮削源全部失败时尝试；留空跳过 ThePornDB", persistentHint=True)),
            {"component": "VDivider", "props": {"class": "my-4"}},
            _row(
                _switch("dict_pack_enabled", "启用离线翻译词典包", md=4),
                _switch("dict_pack_auto_update", "每 24 小时检查词典更新", md=4),
                _switch("dict_pack_sync_now", "保存后立即同步词典", md=4),
            ),
            _row(
                _field(
                    "VTextField",
                    "dict_pack_url",
                    "词典包源地址（可选）",
                    md=12,
                    placeholder="https://raw.githubusercontent.com/Kongmei-ovo/JavHub-Release/translations",
                    hint="默认使用 JavHub translations 数据；下载失败时自动继续使用现有 AI 翻译",
                    persistentHint=True,
                ),
            ),
        ]

        artwork_sub_tab_panel = [
            *_section_header("封面与字幕", "配置竖版海报角标样式、自定义字体预览，以及 4 级中文字幕自动同步策略。"),
            _panels(
                "_exp_artwork",
                [
                    (
                        "海报角标、字体与实时预览",
                        "mdi-palette-swatch",
                        [
                            _row(
                                _switch("watermark_enabled", "启用封面角标", md=4),
                                _switch("watermark_thumb", "缩略图同步打标", md=4),
                                _switch("watermark_crack_model", "区分破解模型(LTX等)", md=4),
                            ),
                            _row(
                                _field("VSelect", "watermark_style", "水印风格", md=6, items=[{"title": s["title"], "value": s["id"]} for s in WATERMARK_STYLES]),
                                _field(
                                    "VSelect",
                                    "watermark_position",
                                    "水印位置",
                                    md=6,
                                    items=[
                                        {"title": "左上角", "value": "top_left"},
                                        {"title": "右上角", "value": "top_right"},
                                        {"title": "左下角", "value": "bottom_left"},
                                        {"title": "右下角", "value": "bottom_right"},
                                    ],
                                ),
                            ),
                            _row(
                                _field("VSelect", "watermark_font", "角标字体", md=6, items=[{"title": f["title"], "value": f["id"]} for f in WATERMARK_FONTS]),
                                _field(
                                    "VCombobox",
                                    "watermark_custom_font",
                                    "自定义字体路径",
                                    md=6,
                                    items=list_custom_font_files(),
                                    placeholder="/config/plugins/JavOrganizer/fonts/myfont.ttf",
                                    clearable=True,
                                    hint="将 .ttf/.otf/.ttc 放入 /config/plugins/JavOrganizer/fonts/ 后可直接下拉选择",
                                    persistentHint=True,
                                ),
                            ),
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis mb-2 mt-2"}, "text": "点击下方任意角标卡片即可切换选中并实时预览："},
                            {"component": "VRow", "props": {"dense": True}, "content": preview_cards},
                        ],
                    ),
                    (
                        "中文字幕自动同步",
                        "mdi-subtitles-outline",
                        [
                            _row(
                                _switch("sub_enabled", "同步下载中文字幕", md=4),
                                _switch("sub_thunder", "迅雷 CID/番号字幕", md=4),
                                _switch("sub_subtitlecat", "SubtitleCat 字幕", md=4),
                            ),
                            _row(
                                _switch("sub_opensubtitles", "OpenSubtitles 字幕", md=4),
                                _switch("sub_subdl", "SubDL 字幕", md=4),
                                _switch("sub_skip_if_hardsub", "已有硬字幕(-C/UC)跳过在线", md=4),
                            ),
                            _row(
                                _switch("sub_translate_foreign", "AI 翻译外语字幕", md=4),
                                _switch("sub_auto_badge", "字幕命中自动加「中字」标", md=4),
                                _switch("sub_ffsubsync", "本地整理启用音轨自动校轴（免安装）", md=4),
                            ),
                            _row(
                                _field("VTextField", "opensubtitles_api_key", "OpenSubtitles API Key（可选）", md=6, type="password", autocomplete="new-password", placeholder="开启 OpenSubtitles 时填写免费 Api-Key"),
                                _field("VTextField", "subdl_api_key", "SubDL API Key（可选）", md=6, type="password", autocomplete="new-password", placeholder="开启 SubDL 时填写免费 API Key"),
                            ),
                            _row(
                                _field("VPathField", "local_sub_dir", "本地字幕库目录（可选）", md=12, storage="local", placeholder="/pt/subtitles（优先于在线下载匹配）"),
                            ),
                        ],
                    ),
                ],
            ),
        ]

        external_tab_panel = [
            *_section_header("外部联动", "入库 115 后自动触发 OneSTRM Webhook 生成 .strm，并局部刷新 Emby 与高清女优头像。"),
            _row(
                _field("VTextField", "webhook_url", "OneSTRM Webhook", md=12, placeholder="http://<OneSTRM_IP>:18003/update_db/moviepilot"),
            ),
            _row(
                _switch("emby_refresh_enabled", "自动刷新 Emby 与女优头像", md=6),
                _field("VTextField", "emby_refresh_delay", "刷新延迟(秒)", md=6, type="number"),
            ),
        ]

        mteam_tab_panel = [
            *_section_header("馒头与清理", "控制 M-Team LTX 自动搜索推种过滤条件、并发限流与入库后自动删种。"),
            _panels(
                "_exp_mteam",
                [
                    (
                        "M-Team LTX 自动检索与过滤",
                        "mdi-magnify-scan",
                        [
                            _row(
                                _switch("mteam_enabled", "启用自动滚动拉取", md=3),
                                _switch("mteam_run_once", "保存后立即拉取一批", md=3),
                                _switch("mteam_only_free", "仅限 Free / 站免", md=3),
                                _switch("mteam_only_chinese", "仅限中字标签/标题", md=3),
                            ),
                            _row(
                                _field("VTextField", "mteam_keyword", "搜索关键词", placeholder="LTX", stacked_label=True),
                                _field("VTextField", "mteam_min_seeders", "最少做种数", type="number", stacked_label=True),
                            ),
                            _row(
                                _field("VTextField", "mteam_max_pages", "每次最多翻页", type="number", stacked_label=True),
                                _field("VTextField", "mteam_interval", "轮询间隔", type="number", suffix="分钟", stacked_label=True),
                            ),
                        ],
                    ),
                    (
                        "并发限流、空间保护与自动删种",
                        "mdi-harddisk",
                        [
                            _row(
                                _field("VTextField", "mteam_max_active", "qB 最大同时下载数", type="number", stacked_label=True),
                                _field("VTextField", "mteam_batch_limit", "单轮最多推送部数", type="number", stacked_label=True),
                            ),
                            _row(
                                _field("VTextField", "mteam_max_size_gb", "单部体积上限", type="number", suffix="GB",
                                       hint="填 0 表示不限制体积", persistentHint=True, stacked_label=True),
                                _field("VTextField", "mteam_min_free_gb", "qB 最低保留空间", type="number", min=0, suffix="GiB",
                                       hint="投种时检查 qB 默认保存盘", persistentHint=True, stacked_label=True),
                            ),
                            _row(
                                _switch("qb_auto_delete_enabled", "整理完成后自动删种", md=6),
                                _field("VTextField", "qb_auto_delete_delay", "延迟删种", type="number", suffix="分钟", stacked_label=True),
                            ),
                        ],
                    ),
                ],
            ),
        ]

        tools_tab_panel = [
            *_section_header("手动工具", "无需重新下载，直接对本地或 115 目录执行单部/批量重新刮削，或断点批量 AI 重译历史库。"),
            _panels(
                "_exp_tools",
                [
                    (
                        "手动指定目录重新刮削（支持本地 / 115）",
                        "mdi-folder-refresh-outline",
                        [
                            _row(
                                _field(
                                    "VTextarea",
                                    "manual_rescrape_dir",
                                    "待重刮的影片目录（本地或 115）",
                                    md=8,
                                    rows=2,
                                    placeholder="/媒体库/小姐姐/岛国AV/无码破解/ABF-399",
                                    hint="支持单个影片目录或父目录批量（一行一个），自动识别本地磁盘路径或 115 网盘路径",
                                    persistentHint=True,
                                ),
                                _field(
                                    "VTextField",
                                    "manual_rescrape_number",
                                    "强制指定番号（可选）",
                                    md=4,
                                    placeholder="留空自动识别，如 ABF-399",
                                    hint="仅单目录无法自动识别时填写",
                                    persistentHint=True,
                                ),
                            ),
                            _row(
                                _switch("manual_rescrape_refresh_artwork", "重下封面并重绘角标", md=4),
                                _switch("manual_rescrape_sync_emby", "同步刷新 Emby 与头像", md=4),
                                _switch("manual_rescrape_run_once", "保存后立即执行手动重刮", md=4),
                            ),
                            _row(
                                _switch("manual_rescrape_fill_missing", "仅补缺：正确番号已有 NFO 和海报时跳过", md=6),
                                _switch("manual_auto_resume_115", "115 风控冷却后自动续跑", md=6),
                            ),
                            _row(
                                _switch("manual_rescrape_stop_now", "保存后安全停止当前手动任务", md=4),
                                _switch("manual_rescrape_resume_now", "恢复上次中断的手动任务", md=4),
                                _switch("manual_retry_pending_uploads", "补传 115 上传失败的目录", md=4),
                            ),
                            _row(
                                _field("VTextField", "upload_115_file_delay", "115 配套文件上传间隔（秒）", md=6, type="number", hint="默认 0；遇到 OSS 403 时可设为 0.5～2", persistentHint=True),
                            ),
                        ],
                    ),
                    (
                        "批量 AI 重译历史库（含缺简介补刮）",
                        "mdi-auto-fix",
                        [
                            _row(
                                _field(
                                    "VTextField",
                                    "batch_retranslate_since",
                                    "起始入库时间 (since)",
                                    md=6,
                                    placeholder="2026-12-01 19:30:00",
                                    hint="仅处理该时间之后整理成功的影片",
                                    persistentHint=True,
                                ),
                                _switch("batch_retranslate_rescrape_missing", "缺简介时尝试补刮", md=3),
                                _switch("batch_retranslate_upload_115", "同步覆盖 115 NFO", md=3),
                            ),
                            _row(
                                _switch("batch_retranslate_sync_emby", "同步更新 Emby 元数据", md=4),
                                _switch("batch_retranslate_reset_checkpoint", "清空断点从头重译", md=4),
                                _switch("batch_retranslate_run_once", "保存后立即启动批量重译", md=4),
                            ),
                        ],
                    ),
                    (
                        "115 批量离线入库（ed2k / 磁力 · 流控断点）",
                        "mdi-cloud-upload-outline",
                        [
                            _row(
                                _field(
                                    "VTextarea",
                                    "batch_offline_links",
                                    "粘贴离线链接（每行一条，可选）",
                                    md=12,
                                    rows=4,
                                    placeholder="ed2k://|file|...\nmagnet:?xt=urn:btih:...",
                                    hint="保存启动后将自动清空此输入框；大数据包建议用下方文件/压缩包路径",
                                    persistentHint=True,
                                ),
                            ),
                            _row(
                                _field(
                                    "VPathField",
                                    "batch_offline_file",
                                    "或选择 .txt / .zip 链接文件（可选）",
                                    md=8,
                                    storage="local",
                                    placeholder="/config/plugins/JavOrganizer/links.zip",
                                ),
                                _field(
                                    "VTextField",
                                    "batch_offline_zip_pwd",
                                    "ZIP 解压密码（可选）",
                                    md=4,
                                    type="password",
                                    autocomplete="new-password",
                                    placeholder="无密码可留空",
                                ),
                            ),
                            _row(
                                _switch("batch_offline_ed2k_only", "仅提交秒离线率最高的 ed2k", md=4),
                                _switch("batch_offline_dedup", "包内 + 已有库双重去重", md=4),
                                _switch("batch_offline_notify", "CK 失效 / 进度微信通知", md=4),
                            ),
                            _row(
                                _field(
                                    "VTextField",
                                    "batch_offline_batch_size",
                                    "每批链接数（1~100）",
                                    md=4,
                                    type="number",
                                ),
                                _field(
                                    "VTextField",
                                    "batch_offline_cooldown",
                                    "批次间隔冷却（秒）",
                                    md=4,
                                    type="number",
                                ),
                                _field(
                                    "VSelect",
                                    "batch_offline_action",
                                    "保存后批量离线操作",
                                    md=4,
                                    items=[
                                        {"title": "不操作（保持当前状态）", "value": "none"},
                                        {"title": "保存后启动 / 继续断点", "value": "start"},
                                        {"title": "仅导入去重队列暂不启动", "value": "import"},
                                        {"title": "暂停当前批量任务", "value": "pause"},
                                        {"title": "重置并清空当前队列", "value": "reset"},
                                    ],
                                    hint="操作触发后会自动重置为「不操作」",
                                    persistentHint=True,
                                ),
                            ),
                        ],
                    ),
                ],
            ),
        ]

        tab_contents = {
            "base_tab": base_tab_panel,
            "naming_tab": naming_tab_panel,
            "qb_tab": qb_tab_panel,
            "filter_tab": filter_tab_panel,
            "cloud115_tab": cloud115_tab_panel,
            "scrape_ai_tab": scrape_ai_tab_panel,
            "artwork_sub_tab": artwork_sub_tab_panel,
            "external_tab": external_tab_panel,
            "mteam_tab": mteam_tab_panel,
            "tools_tab": tools_tab_panel,
        }

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VCard",
                        "props": {"variant": "outlined", "rounded": "lg", "class": "mb-3 px-2 py-1"},
                        "content": [
                            {
                                "component": "VTabs",
                                "props": {
                                    "model": "_tabs",
                                    "color": "primary",
                                    "density": "compact",
                                    "showArrows": True,
                                    "alignTabs": "start",
                                },
                                "content": [
                                    {
                                        "component": "VTab",
                                        "props": {"value": val, "prependIcon": icon, "class": "text-none px-3"},
                                        "text": title,
                                    }
                                    for val, title, icon in nav_tabs
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VCard",
                        "props": {"variant": "outlined", "rounded": "lg", "class": "pa-3 pa-sm-5"},
                        "content": [
                            {
                                "component": "VWindow",
                                "props": {"model": "_tabs"},
                                "content": [
                                    {
                                        "component": "VWindowItem",
                                        "props": {"value": val},
                                        "content": tab_contents[val],
                                    }
                                    for val, _, _ in nav_tabs
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "_tabs": "base_tab",
            "_exp_artwork": [0],
            "_exp_mteam": [0, 1],
            "_exp_tools": [0, 1],
            "enabled": False,
            "mirror_local_media": True,
            "use_mp_proxy": True,
            "proxy": "",
            "qb_downloaders": [],
            "qb_ed2k_enabled": False,
            "ed2k_message": "",
            **{key: list(value) if isinstance(value, tuple) else value for key, value in FILE_FILTER_DEFAULTS.items()},
            "target_storage": "u115",
            "local_transfer_mode": "link",
            "local_watch_enabled": False,
            "local_watch_interval": 5,
            "local_watch_run_once": False,
            "watch_local_dirs": "/pt/小姐姐/",
            "target_115_root": DEFAULT_TARGET_ROOT,
            "directory_template": DEFAULT_DIRECTORY_TEMPLATE,
            "directory_max_bytes": 0,
            "artwork_name_mode": "video_stem",
            "video_template": DEFAULT_VIDEO_TEMPLATE,
            "video_suffix_template": DEFAULT_SUFFIX_TEMPLATE,
            "media_title_template": DEFAULT_MEDIA_TITLE_TEMPLATE,
            "unknown_actor": "未知演员",
            "multi_actor_threshold": 0,
            "multi_actor_label": "多人合演",
            "naming_preview_result": None,
            **{f"category_{key}": value for key, value in CATEGORY_DEFAULTS.items()},
            "category_rules": "",
            **{f"mosaic_{key}": value for key, value in MOSAIC_DEFAULTS.items()},
            "subtitle_yes": "中字",
            "subtitle_no": "",
            "resolution_types": "4K,8K",
            "resolution_template": "{{ resolution_text }}",
            "resolution_unknown": "",
            "ai_provider": "gemini",
            "ai_model": DEFAULT_GEMINI_MODEL,
            "ai_model_options": [DEFAULT_GEMINI_MODEL, "deepseek-chat"],
            "ai_models_message": "保存 AI 设置后点击读取",
            "ai_api_key": "",
            "ai_base_url": "",
            "sources": ["r18dev", "dmm", "javbus", "javdb", "avbase", "mgstage", "jav321", "javmenu", "javgg", "fc2", "madou"],
            "theporndb_api_key": "",
            "theporndb_fallback": True,
            "fc2_official_fallback": True,
            "plot_translate_mode": "follow_ai",
            "dict_pack_enabled": False,
            "dict_pack_url": "",
            "dict_pack_auto_update": True,
            "dict_pack_sync_now": False,
            "watermark_enabled": True,
            "watermark_style": "pill_row",
            "watermark_position": "top_left",
            "watermark_thumb": True,
            "watermark_crack_model": True,
            "watermark_font": "pmzd",
            "watermark_custom_font": "",
            "sub_enabled": True,
            "sub_thunder": True,
            "sub_subtitlecat": True,
            "sub_opensubtitles": False,
            "opensubtitles_api_key": "",
            "sub_subdl": False,
            "subdl_api_key": "",
            "sub_skip_if_hardsub": True,
            "sub_ffsubsync": False,
            "sub_translate_foreign": False,
            "sub_auto_badge": True,
            "local_sub_dir": "",
            "cloud115_enabled": True,
            "cloud115_mode": "move",
            "cloud115_interval": 3,
            "cloud115_clean_empty": True,
            "cloud115_watch_dirs": "/云下载",
            "cloud115_exclude_dirs": "remux,4k特效remux,纪录片,种子文件",
            "cloud115_cookie": "",
            "javdb_cookie": "",
            "webhook_url": "",
            "emby_refresh_enabled": True,
            "emby_refresh_delay": 10,
            "manual_rescrape_dir": "",
            "manual_rescrape_number": "",
            "manual_rescrape_refresh_artwork": True,
            "manual_rescrape_sync_emby": True,
            "manual_rescrape_run_once": False,
            "manual_rescrape_fill_missing": False,
            "manual_auto_resume_115": True,
            "manual_rescrape_stop_now": False,
            "manual_rescrape_resume_now": False,
            "manual_retry_pending_uploads": False,
            "upload_115_file_delay": 0,
            "batch_retranslate_since": "2026-12-01 19:30:00",
            "batch_retranslate_rescrape_missing": True,
            "batch_retranslate_upload_115": True,
            "batch_retranslate_sync_emby": True,
            "batch_retranslate_reset_checkpoint": False,
            "batch_retranslate_run_once": False,
            "batch_offline_links": "",
            "batch_offline_file": "",
            "batch_offline_zip_pwd": "",
            "batch_offline_ed2k_only": True,
            "batch_offline_dedup": True,
            "batch_offline_notify": True,
            "batch_offline_batch_size": 85,
            "batch_offline_cooldown": 60,
            "batch_offline_action": "none",
            "mteam_enabled": False,
            "mteam_run_once": False,
            "mteam_keyword": "LTX",
            "mteam_only_free": True,
            "mteam_only_chinese": False,
            "mteam_max_active": 5,
            "mteam_batch_limit": 5,
            "mteam_min_seeders": 2,
            "mteam_max_size_gb": 15,
            "mteam_min_free_gb": 100,
            "mteam_interval": 5,
            "mteam_max_pages": 20,
            "qb_auto_delete_enabled": True,
            "qb_auto_delete_delay": 5,
        }

    def get_page(self) -> List[dict]:
        rows = self._get_history(limit=30)
        summary = self._get_history_summary()
        bt = dict(getattr(self, "_batch_retranslate_status", {}) or {})
        bt_running = bool(bt.get("running", False))
        bt_text = f"{bt.get('done', 0)}/{bt.get('total', 0)}" if bt_running else "空闲"
        bt_color = "warning" if bt_running else "secondary"

        bo_mgr = getattr(self, "_batch_offline", None)
        if bo_mgr is None and hasattr(self, "_data_dir"):
            bo_mgr = self._build_batch_offline_manager()
        bo = bo_mgr.get_status() if bo_mgr is not None else {}
        manual = self._load_manual_status()
        pending_uploads = self._get_pending_115_uploads()
        resume_info = self._get_manual_resume_info()

        def _stat_card(label: str, value: str, icon: str, color: str) -> dict:
            return {
                "component": "VCol",
                "props": {"cols": 6, "md": 3},
                "content": [
                    {
                        "component": "VCard",
                        "props": {"variant": "tonal", "color": color},
                        "content": [
                            {
                                "component": "VCardText",
                                "props": {"class": "d-flex align-center justify-space-between py-3 px-4"},
                                "content": [
                                    {
                                        "component": "div",
                                        "content": [
                                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": label},
                                            {"component": "div", "props": {"class": "text-h6 font-weight-bold"}, "text": value},
                                        ],
                                    },
                                    {"component": "VIcon", "props": {"icon": icon, "size": "large"}},
                                ],
                            }
                        ],
                    }
                ],
            }

        def _chip(text: str, color: str) -> dict:
            return {
                "component": "VChip",
                "props": {"size": "small", "variant": "tonal", "color": color, "class": "me-1"},
                "text": text,
            }

        entry_colors = {"qB整理": "primary", "本地整理": "teal", "115转存": "purple", "手动重刮": "info", "手动补救": "cyan"}
        badge_colors = {"中字": "success", "LTX": "warning", "破解": "orange", "无码": "cyan", "流出": "pink", "4K": "indigo", "8K": "deep-purple"}

        trs = []
        for r in rows:
            etype = str(r.get("entry_type") or "")
            raw_badges = [b.strip() for b in str(r.get("badges") or "").split(",") if b.strip()]
            badge_nodes = [_chip(b, badge_colors.get(b, "secondary")) for b in raw_badges] or [{"component": "span", "props": {"class": "text-medium-emphasis"}, "text": "-"}]
            st_txt = str(r.get("status") or "")
            st_color = "success" if st_txt == "成功" else "error"
            title_txt = str(r.get("title") or "")
            short_title = title_txt[:34] + ("…" if len(title_txt) > 34 else "")
            trs.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "props": {"class": "text-caption text-no-wrap"}, "text": str(r.get("created_at") or "")},
                        {"component": "td", "content": [_chip(etype or "-", entry_colors.get(etype, "secondary"))]},
                        {"component": "td", "props": {"class": "font-weight-bold text-no-wrap"}, "text": str(r.get("number") or "")},
                        {"component": "td", "text": short_title},
                        {"component": "td", "props": {"class": "text-no-wrap"}, "content": badge_nodes},
                        {"component": "td", "props": {"class": "text-caption"}, "text": str(r.get("subtitle_source") or "-")},
                        {"component": "td", "props": {"class": "text-caption"}, "text": str(r.get("dest_path") or "")},
                        {"component": "td", "content": [_chip(st_txt or "-", st_color)]},
                    ],
                }
            )
        if not trs:
            trs.append(
                {
                    "component": "tr",
                    "content": [
                        {
                            "component": "td",
                            "props": {"colspan": 8, "class": "text-center text-medium-emphasis py-6"},
                            "text": "暂无整理记录，等待 qB 下载完成、115 转存或手动工具触发...",
                        }
                    ],
                }
            )

        elements = [
            {
                "component": "VRow",
                "props": {"dense": True, "class": "mb-3"},
                "content": [
                    _stat_card("累计成功整理", str(summary["total_ok"]), "mdi-check-decagram-outline", "primary"),
                    _stat_card("今日整理", str(summary["today_ok"]), "mdi-calendar-today", "success"),
                    _stat_card("手动重刮", str(summary["manual_ok"]), "mdi-wrench-outline", "info"),
                    _stat_card("批量 AI 重译", bt_text, "mdi-translate", bt_color),
                ],
            },
            self._download_status_card(),
            {
                "component": "VCard",
                "props": {"variant": "outlined", "rounded": "lg", "class": "mb-3"},
                "content": [
                    {
                        "component": "VCardText",
                        "content": [
                            {"component": "div", "props": {"class": "d-flex align-center ga-2 mb-2"}, "content": [
                                {"component": "VIcon", "props": {"icon": "mdi-progress-wrench", "color": "primary"}},
                                {"component": "span", "props": {"class": "font-weight-bold"}, "text": "手动重刮与 115 补传状态"},
                            ]},
                            {"component": "div", "props": {"class": "text-body-2"}, "text": (
                                f"状态：{manual.get('state') or 'idle'} · 进度 {manual.get('done', 0)}/{manual.get('total', 0)}"
                                f" · 待补传 {len(pending_uploads)} 个目录 · 可恢复 {len(resume_info.get('remaining_paths') or [])} 个文件"
                            )},
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis mt-1"}, "text": str(manual.get("stop_reason") or manual.get("current") or "空闲")},
                        ],
                    }
                ],
            },
            self._ed2k_page_card(),
        ]

        if bo.get("total_items", 0) > 0:
            bo_total = int(bo["total_items"])
            bo_idx = int(bo["next_index"])
            bo_pct = round(min(100.0, (bo_idx * 100.0) / max(1, bo_total)), 1)
            bo_st = str(bo.get("status") or "ready")
            bo_chip_map = {
                "running": ("运行中", "primary"),
                "paused": ("已暂停", "warning"),
                "paused_reload": ("重载续跑中", "info"),
                "completed": ("已完成", "success"),
                "ready": ("待启动", "secondary"),
            }
            bo_label, bo_color = bo_chip_map.get(bo_st, (bo_st, "secondary"))
            bo_info = (
                f"已提交 {bo_idx} / {bo_total}（第 {bo.get('batches_done', 0)}/{bo.get('total_batches', 0)} 批 · {bo_pct}%）"
                f"  |  新建 {bo.get('submitted', 0)} · 已存在 {bo.get('already_in_115', 0)} · 失败 {bo.get('failed_count', 0)}"
                f"  |  库内已有跳过 {bo.get('skipped_owned', 0)}"
                f"  |  监控目录待消化 {bo.get('watch_items_now', 0)}"
            )
            bo_body = [
                {
                    "component": "div",
                    "props": {"class": "d-flex align-center justify-space-between mb-2 flex-wrap ga-2"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "d-flex align-center ga-2"},
                            "content": [
                                {"component": "VIcon", "props": {"icon": "mdi-cloud-upload-outline", "color": bo_color, "size": "small"}},
                                {"component": "span", "props": {"class": "text-subtitle-2 font-weight-bold"}, "text": "115 批量离线入库进度"},
                                _chip(bo_label, bo_color),
                            ],
                        },
                        {"component": "span", "props": {"class": "text-caption text-medium-emphasis"}, "text": f"更新于 {bo.get('updated_at') or '-'}"},
                    ],
                },
                {
                    "component": "VProgressLinear",
                    "props": {"modelValue": bo_pct, "color": bo_color, "height": 8, "rounded": True, "class": "mb-2"},
                },
                {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": bo_info},
            ]
            if bo.get("paused_reason"):
                bo_body.append(
                    {
                        "component": "VAlert",
                        "props": {"type": "warning", "variant": "tonal", "density": "compact", "class": "mt-2"},
                        "text": f"暂停原因：{bo['paused_reason']}",
                    }
                )
            elements.append(
                {
                    "component": "VRow",
                    "props": {"dense": True, "class": "mb-3"},
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VCard",
                                    "props": {"variant": "outlined"},
                                    "content": [{"component": "VCardText", "props": {"class": "py-3 px-4"}, "content": bo_body}],
                                }
                            ],
                        }
                    ],
                }
            )

        elements.append(
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [
                            {
                                "component": "VCard",
                                "props": {"variant": "outlined"},
                                "content": [
                                    {
                                        "component": "VCardTitle",
                                        "props": {"class": "text-subtitle-1 font-weight-bold d-flex align-center ga-2 py-3 px-4"},
                                        "content": [
                                            {"component": "VIcon", "props": {"icon": "mdi-history", "color": "primary", "size": "small"}},
                                            {"component": "span", "text": "最近整理记录"},
                                        ],
                                    },
                                    {"component": "VDivider"},
                                    {
                                        "component": "VTable",
                                        "props": {"hover": True, "density": "comfortable"},
                                        "content": [
                                            {
                                                "component": "thead",
                                                "content": [
                                                    {
                                                        "component": "tr",
                                                        "content": [
                                                            {"component": "th", "text": "时间"},
                                                            {"component": "th", "text": "入口"},
                                                            {"component": "th", "text": "番号"},
                                                            {"component": "th", "text": "中文标题"},
                                                            {"component": "th", "text": "角标"},
                                                            {"component": "th", "text": "字幕"},
                                                            {"component": "th", "text": "目标路径"},
                                                            {"component": "th", "text": "状态"},
                                                        ],
                                                    }
                                                ],
                                            },
                                            {"component": "tbody", "content": trs},
                                        ],
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        )
        return elements

    def stop_service(self):
        _MANUAL_STOP_EVENT.set()
        current = self._load_manual_status() if hasattr(self, "_data_dir") else {}
        if current.get("running"):
            self._save_manual_status(running=False, state="interrupted", stop_reason="插件重载或停止")
        timer = _RT.get("manual_resume_timer")
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            _RT["manual_resume_timer"] = None
        bo_mgr = getattr(self, "_batch_offline", None)
        if bo_mgr is not None:
            try:
                bo_mgr.pause_for_reload()
            except Exception:
                pass
        self._enabled = False
