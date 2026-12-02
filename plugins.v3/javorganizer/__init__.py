"""MoviePilot v3 plugin: JavOrganizer (成人电影刮削整理)."""
from __future__ import annotations

import json
import ipaddress
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

import requests
from apscheduler.triggers.interval import IntervalTrigger

from app.chain.storage import StorageChain
from app.core.config import settings
from app.core.event import Event, eventmanager
from app.db.site_oper import SiteOper
from app.helper.downloader import DownloaderHelper
from app.helper.mediaserver import MediaServerHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import FileItem, RefreshMediaItem
from app.schemas.types import ChainEventType, EventType, MediaType

from .artwork import (
    WATERMARK_FONTS,
    WATERMARK_STYLES,
    _resolve_proxy,
    download_image,
    generate_artwork_files,
    list_custom_font_files,
    render_style_preview_bytes,
)
from .cloud115 import Cloud115Watcher
from .models import ActorInfo, JavMetadata, ParsedFile, SubtitleResult
from .mteam import MTeamClient, MTeamStore, detect_mteam_features, is_torrent_free
from .naming import DEFAULT_FOLDER_TEMPLATE, DEFAULT_TITLE_TEMPLATE, DEFAULT_VIDEO_TEMPLATE, OutputNaming
from .nfo import write_nfo
from .parser import is_video_file, parse_file
from .router import DEFAULT_ROUTING_RULES, DEFAULT_TARGET_ROOT, build_target_paths
from .scrapers import ScraperEngine
from .subtitles import SubtitleFinder
from .translator import ModelListError, Translator, list_provider_models, provider_settings
from .verified_transfer import (
    Cloud115Unavailable, TransferConflict, TransferReview, advance_step, is_storage_query_error, match_subtitle,
    probe_transfer, safe_cloud_path, source_snapshot,
)

_POST_LOCK = threading.Lock()
_U115_LOCK = threading.RLock()
_MAX_CLOUD_PAIRS = 8
_115_DIR_TTL = 600
_115_DIR_CACHE_SIZE = 24
_115_DIR_PAGE_SIZE = 20


class JavOrganizer(_PluginBase):
    plugin_name = "成人电影刮削整理"
    plugin_desc = "qB 与 115 转存双入口自动化：番号识别、多源刮削、Gemini 中文翻译、封面裁切水印、4级字幕同步、115 分流上传、OneSTRM 与 Emby 联动。"
    plugin_icon = "mdi-movie-open-star"
    plugin_version = "1.0.9"
    plugin_author = "Sunytshine"
    author_url = "https://github.com/Sunytshine"
    plugin_config_prefix = "javorganizer_"
    plugin_order = 15
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._enabled = False
        self._config: Dict[str, Any] = {}
        self._data_dir = Path("/config/plugins/JavOrganizer")
        self._history_db = self._data_dir / "history.db"
        self._scraper: Optional[ScraperEngine] = None
        self._translator: Optional[Translator] = None
        self._sub_finder: Optional[SubtitleFinder] = None
        self._watcher: Optional[Cloud115Watcher] = None
        self._mteam_store: Optional[MTeamStore] = None
        self._scan_lock = threading.Lock()
        self._mteam_lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._rescue_lock = threading.Lock()
        self._rescue_inflight: set[str] = set()
        self._last_115_full_scan: float = 0.0
        self._ai_model_lock = threading.Lock()
        self._ai_model_cache: Dict[str, Tuple[str, str, List[str]]] = {}
        self._ai_model_status: str = ""
        self._ai_model_status_provider: str = ""
        self._115_directory_status: str = ""
        self._115_probe_status: str = ""
        self._115_dir_cache_lock = threading.Lock()
        self._115_dir_cache: Dict[str, Tuple[float, Tuple[str, ...]]] = {}
        self._115_dir_view: Dict[str, Any] = {}

    def init_plugin(self, config: dict = None):
        self.stop_service()
        self._data_dir.mkdir(parents=True, exist_ok=True)
        (self._data_dir / "fonts").mkdir(parents=True, exist_ok=True)
        self._init_history_db()
        self._mteam_store = MTeamStore(self._data_dir / "mteam.db")

        cfg = dict(config or {})
        self._config = cfg
        self._enabled = bool(cfg.get("enabled", False))

        use_mp_proxy = bool(cfg.get("use_mp_proxy", True))
        proxy = str(cfg.get("proxy", "") or "").strip()
        sources_raw = cfg.get("sources") or ["r18dev", "dmm", "javbus", "javdb", "avbase", "mgstage", "fc2"]
        if isinstance(sources_raw, str):
            sources_raw = [s.strip() for s in sources_raw.split(",") if s.strip()]

        self._scraper = ScraperEngine(
            cache_dir=self._data_dir,
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
            javdb_cookie=str(cfg.get("javdb_cookie", "") or "").strip(),
            theporndb_api_key=str(cfg.get("theporndb_api_key", "") or "").strip(),
            enabled_sources=list(sources_raw),
        )
        provider = str(cfg.get("ai_provider") or "gemini")
        self._translator = Translator(
            provider=provider,
            **provider_settings(cfg, provider),
            exact_model=True,
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
            plot_translate_mode=str(cfg.get("plot_translate_mode", "follow_ai") or "follow_ai"),
        )
        self._sub_finder = SubtitleFinder(
            local_sub_dir=str(cfg.get("local_sub_dir", "") or "").strip(),
            enable_thunder=bool(cfg.get("sub_thunder", True)),
            enable_subtitlecat=bool(cfg.get("sub_subtitlecat", True)),
            translate_foreign_sub=bool(cfg.get("sub_translate_foreign", False)),
            translator=self._translator,
            proxy=proxy or None,
            use_mp_proxy=use_mp_proxy,
        )
        self._watcher = Cloud115Watcher(self._data_dir / "cloud115.db")

        if self._enabled:
            target = (str(cfg.get("target_local_root") or "未设置")
                      if self._target_storage() == "local" else self._default_target_root())
            logger.info(
                f"JavOrganizer 已启用 | qB 监控目录={', '.join(self._watch_local_dirs()) or '未设置'} | "
                f"qB 默认入库目录={self._target_storage()}:{target} | "
                f"AI={self._translator.provider}:{self._translator.model}"
            )
            if self._target_storage() == "u115" and target == "/":
                logger.warn("[JavOrganizer] 115 默认上传目录是网盘根目录，已阻止插件处理 qB 入库，请选具体目录")
            if bool(cfg.get("mteam_run_once", False)):
                cfg["mteam_run_once"] = False
                self._config = cfg
                self.update_config(cfg)
                threading.Thread(target=self.run_mteam_batch, daemon=True).start()

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/refresh_ai_models",
                "endpoint": self.api_refresh_ai_models,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "读取已保存的 AI 引擎的模型列表",
            },
            {
                "path": "/verify_115_pending",
                "endpoint": self.api_verify_115_pending,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "只读核查 115 待办，不执行转存",
            },
            {
                "path": "/check_115_directory",
                "endpoint": self.api_check_115_directory,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "验证已保存的 115 目录是否可读",
            },
            {
                "path": "/test_scrape",
                "endpoint": self.api_test_scrape,
                "methods": ["GET", "POST"],
                "auth": "bear",
                "summary": "测试番号刮削与翻译",
                "description": "输入番号测试多源刮削、翻译与分流路径",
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
                "path": "/list_115_dirs",
                "endpoint": self.api_list_115_dirs,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "列出 115 子目录",
                "description": "读取 u115 指定路径下的子目录",
            },
            {
                "path": "/browse_115_directory",
                "endpoint": self.api_browse_115_directory,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "按需读取 115 子目录并缓存下拉选项",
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
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        services: List[Dict[str, Any]] = []
        if not self._enabled:
            return services
        if bool(self._config.get("cloud115_enabled", False)):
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
        if self._target_storage() == "u115" and bool(self._config.get("qb_auto_delete_enabled", False)):
            services.append(
                {
                    "id": "JavOrganizerQbCleanup",
                    "name": "qB 已整理成人种自动清理",
                    "trigger": IntervalTrigger(minutes=2),
                    "func": self.run_qb_cleanup,
                    "kwargs": {},
                }
            )
        return services

    # ------------------------------------------------------------------
    # History SQLite
    # ------------------------------------------------------------------
    def _init_history_db(self) -> None:
        with closing(sqlite3.connect(self._history_db)) as conn, conn:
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
            with closing(sqlite3.connect(self._history_db)) as conn, conn:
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
            with closing(sqlite3.connect(self._history_db)) as conn, conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM organize_history ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------
    def _watch_local_dirs(self) -> List[str]:
        raw = str(self._config.get("watch_local_dirs", "/pt/小姐姐/") or "")
        dirs = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
        paths = [Path(x) for x in dirs]
        return [p.as_posix() for p in paths if p.is_absolute() and p != p.parent and ".." not in p.parts]

    def _default_target_root(self) -> str:
        raw = str(self._config.get("target_115_root", DEFAULT_TARGET_ROOT) or DEFAULT_TARGET_ROOT)
        return "/" + raw.strip().strip("/")

    def _routing_rules_text(self) -> str:
        return str(self._config.get("routing_rules", DEFAULT_ROUTING_RULES) or DEFAULT_ROUTING_RULES)

    def _target_storage(self) -> str:
        return "local" if self._config.get("target_storage") == "local" else "u115"

    def _local_target_root(self) -> Path:
        raw = str(self._config.get("target_local_root") or "").strip()
        root = Path(raw)
        if not raw or not root.is_absolute() or ".." in root.parts:
            raise ValueError("请在插件中选择已存在的本地入库目录")
        root = root.resolve()
        if root == root.parent or not root.is_dir():
            raise ValueError("请使用已挂载的本地媒体目录，不要选择文件系统根目录")
        if any(root.is_relative_to(Path(p).resolve()) for p in self._watch_local_dirs()):
            raise ValueError("本地入库目录不能位于 qB 下载目录内")
        return root

    def _local_output_folder(self, folder: Path) -> Path:
        root = self._local_target_root()
        resolved = folder.resolve()
        if not resolved.is_relative_to(root) or any(
            resolved.is_relative_to(Path(p).resolve()) for p in self._watch_local_dirs()
        ):
            raise ValueError("实际目标不在本地入库目录内，或与 qB 下载目录重叠")
        return resolved

    def _qb_target_paths(
        self, parsed: ParsedFile, meta: Optional[JavMetadata], library_root: Optional[str] = None,
        *, source_path: str = "",
    ) -> Tuple[str, str, str]:
        preserve_suffix = bool(self._config.get("preserve_suffix", True))
        naming = OutputNaming.from_config(self._config)
        if self._target_storage() == "local":
            folder = self._local_output_folder(self._local_target_root().joinpath(*naming.folder_parts(parsed, meta, source_path)))
            stem = naming.video_stem(parsed, meta, preserve_suffix, source_path)
            dest = folder / f"{stem}{parsed.ext}"
            rename = str(dest)
            if library_root:
                try:
                    rename = dest.relative_to(Path(library_root).resolve()).as_posix()
                except ValueError:
                    pass  # MP does not allow a rename hook to escape its configured library.
            return str(folder), str(dest), rename
        if self._default_target_root() == "/":
            raise ValueError("请在基础设置选择具体的 115 默认上传目录，不能使用网盘根目录")
        return build_target_paths(
            parsed=parsed, default_root=self._default_target_root(), raw_rules=self._routing_rules_text(),
            preserve_suffix=preserve_suffix, meta=meta, library_root=library_root,
            naming=naming, source_path=source_path,
        )

    def _cloud115_watch_dirs(self) -> List[str]:
        if self._config.get("cloud115_paired"):
            return [str(source) for source, _ in self._cloud115_pairs()]
        raw = str(self._config.get("cloud115_watch_dirs", "/云下载") or "/云下载")
        return ["/" + x.strip().strip("/") for x in raw.replace("\n", ",").split(",") if x.strip()]

    def _cloud115_pairs(self) -> List[Tuple[PurePosixPath, PurePosixPath]]:
        if not self._config.get("cloud115_paired"):
            return []
        pairs = {}
        for index in range(1, _MAX_CLOUD_PAIRS + 1):
            src = str(self._config.get(f"cloud115_pair_src_{index}") or "").strip()
            dst = str(self._config.get(f"cloud115_pair_dst_{index}") or "").strip()
            if not src and not dst:
                continue
            if not src or not dst:
                raise ValueError(f"115 目录配对第 {index} 行：请同时填写待整理目录与入库目录")
            try:
                source, target = safe_cloud_path(src), safe_cloud_path(dst)
            except ValueError as exc:
                raise ValueError(f"115 目录配对第 {index} 行：请输入网盘内的绝对路径") from exc
            if source == PurePosixPath("/") or target == PurePosixPath("/"):
                raise ValueError(f"115 目录配对第 {index} 行：不能选择网盘根目录")
            if source in pairs:
                raise ValueError(f"115 目录配对第 {index} 行：待整理目录重复")
            pairs[source] = target
        if not pairs:
            raise ValueError("已启用 115 目录配对，但没有填写任何配对；未扫描旧目录")
        if any(target.is_relative_to(source) for target in pairs.values() for source in pairs):
            raise ValueError("115 配对的入库目录不能位于任何待整理目录内，以免循环搬运")
        return sorted(pairs.items(), key=lambda pair: len(pair[0].parts), reverse=True)

    def _cloud115_pair_destination(self, source_path: str) -> Optional[str]:
        if not self._config.get("cloud115_paired"):
            return None
        source = safe_cloud_path(source_path)
        for root, target in self._cloud115_pairs():
            if source.is_relative_to(root) and source != root:
                return str(target)
        raise TransferReview("源文件不在已配置的待整理目录下，未转移")

    def _cloud115_exclude_dirs(self) -> List[str]:
        raw = str(
            self._config.get("cloud115_exclude_dirs", "remux,4k特效remux,纪录片,种子文件")
            or "remux,4k特效remux,纪录片,种子文件"
        )
        return [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]

    def _is_in_local_watch(self, path_str: str) -> bool:
        if not path_str:
            return False
        path = Path(path_str)
        return path.is_absolute() and ".." not in path.parts and any(
            path.is_relative_to(Path(d)) for d in self._watch_local_dirs()
        )

    def _qb_source_allowed(self, source_path: str, source_item=None, downloader: str = "") -> bool:
        if getattr(source_item, "storage", None) not in (None, "local"):
            return False
        selected = self._qb_selected_names()
        if downloader and selected and downloader not in selected:
            return False
        return self._is_in_local_watch(source_path) and is_video_file(source_path)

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
    @eventmanager.register(ChainEventType.MediaRecognize)
    def handle_media_recognize(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        data = event.event_data
        # If another plugin already provided mediainfo, skip
        if isinstance(data.get("mediainfo"), dict):
            return
        fileitem = data.get("fileitem") or data.get("source_item")
        source_path = str(getattr(fileitem, "path", "") or data.get("source_path") or "")
        # Global recognition can carry a torrent title but no real file path.
        if not self._qb_source_allowed(source_path, fileitem, str(data.get("downloader") or "")):
            return
        parsed = parse_file(source_path)
        if not parsed:
            return

        meta = self._scrape_and_translate(parsed)
        if not meta or meta.source == "local":
            return

        logger.info(f"[JavOrganizer] 补充识别命中番号: {parsed.number}，源文件: {source_path}（尚未整理）")

        try:
            display_title = OutputNaming.from_config(self._config).display_title(parsed, meta)
        except ValueError as exc:
            logger.warn(f"[JavOrganizer] 媒体标题模板未采用: {exc}")
            display_title = f"{parsed.number} {meta.display_title}".strip()
        data["mediainfo"] = {
            "media_source": "jav",
            "media_id": parsed.number,
            "type": MediaType.MOVIE.value,
            "title": display_title,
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
        if not self._qb_source_allowed(source_path, getattr(ed, "source_item", None)):
            return
        parsed = parse_file(source_path)
        if not parsed:
            return
        parsed = self._enrich_parsed_from_mteam(parsed)

        meta = self._scraper.get_cached(parsed.number) if self._scraper else None
        dest_base = getattr(ed, "path", None)
        if not dest_base:
            return
        try:
            folder, _, rename_str = self._qb_target_paths(
                parsed, meta, str(dest_base) if dest_base else None, source_path=source_path)
            if Path(rename_str).is_absolute() or PurePosixPath(rename_str).is_absolute():
                logger.warn(f"[JavOrganizer] qB 分流未应用：MP 整理目录 {dest_base} 不包含插件目标 {folder}")
                return
            if self._target_storage() == "u115":
                self._validated_cloud_destination(folder, allow_invalid_mapping=True)
        except (ValueError, OSError, RuntimeError) as exc:
            logger.warn(f"[JavOrganizer] 整理重命名跳过: {exc}")
            return

        ed.updated = True
        ed.updated_str = rename_str
        ed.source = "JavOrganizer"
        logger.info(f"[JavOrganizer] 整理分流计划: {source_path} -> {self._target_storage()}:{folder}（尚未入库）")

    @eventmanager.register(EventType.TransferComplete)
    def handle_transfer_complete(self, event: Event):
        if not self._enabled or not event or not event.event_data:
            return
        data = event.event_data
        fileitem = data.get("fileitem")
        transferinfo = data.get("transferinfo")
        if not transferinfo or not getattr(transferinfo, "target_item", None):
            return

        target_item: FileItem = transferinfo.target_item
        src_path = fileitem.path if fileitem else ""
        if not self._qb_source_allowed(src_path, fileitem, str(data.get("downloader") or "")):
            return
        storage = self._target_storage()
        if storage == "local" and self._is_in_local_watch(src_path) and target_item.storage != "local":
            logger.warn("[JavOrganizer] 请将 MP 对应整理规则的目标存储也设置为本地")
        if target_item.storage != storage:
            return
        if storage == "local":
            if not self._is_in_local_watch(src_path) or getattr(fileitem, "storage", None) != "local":
                return
            try:
                self._local_output_folder(Path(target_item.path).parent)
            except (ValueError, OSError, RuntimeError) as exc:
                logger.warn(f"[JavOrganizer] 本地后处理跳过: {exc}；请检查 MP 目录设置")
                return

        parsed = parse_file(src_path)
        if not parsed:
            return
        if storage == "u115":
            try:
                meta = self._scraper.get_cached(parsed.number) if self._scraper else None
                expected, _, _ = self._qb_target_paths(parsed, meta, source_path=src_path)
                self._validated_cloud_destination(expected, allow_invalid_mapping=True)
                if safe_cloud_path(target_item.path).parent != safe_cloud_path(expected):
                    logger.warn(f"[JavOrganizer] 115 后处理跳过：MP 实际目标 {target_item.path} 与插件目标 {expected} 不一致")
                    return
            except (ValueError, OSError, RuntimeError) as exc:
                logger.warn(f"[JavOrganizer] 115 后处理跳过：{exc}")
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
        if not self._qb_source_allowed(src_path, fileitem, str(data.get("downloader") or "")):
            return
        local_file = Path(src_path)
        if not local_file.is_file() or not is_video_file(local_file):
            return
        parsed = parse_file(local_file)
        if not parsed:
            return
        if parsed.number.upper() in self._done_numbers_from_history():
            return
        with self._rescue_lock:
            if src_path in self._rescue_inflight:
                return
            self._rescue_inflight.add(src_path)
        logger.info(f"[JavOrganizer] 捕获到 MP 原生整理失败（疑被 TMDB 误判），启动插件自动接管: {parsed.number} ({src_path})")
        threading.Thread(target=self._direct_transfer_local_file, args=(local_file, data), daemon=True).start()

    def _direct_transfer_local_file(self, local_file: Path, event_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        src_path = str(local_file)
        try:
            if not local_file.is_file() or not self._qb_source_allowed(src_path):
                return {"success": False, "reason": "invalid_local_file"}
            if not any(local_file.resolve().is_relative_to(Path(p).resolve()) for p in self._watch_local_dirs()):
                return {"success": False, "reason": "source_outside_local_watch"}
            parsed = parse_file(local_file)
            if not parsed:
                return {"success": False, "reason": "not_jav"}
            parsed = self._enrich_parsed_from_mteam(parsed)
            meta = self._scrape_and_translate(parsed)
            if not meta or meta.source == "local":
                return {"success": False, "reason": "no_online_meta", "number": parsed.number}

            folder_abs, file_abs, _ = self._qb_target_paths(parsed, meta, source_path=src_path)
            if self._target_storage() == "local":
                sc = StorageChain()
                dest_dir = sc.get_folder("local", Path(folder_abs))
                if not dest_dir:
                    return {"success": False, "reason": "cannot_create_local_dir", "folder": folder_abs}
                dest = self._local_output_folder(Path(dest_dir.path)) / Path(file_abs).name
                # MP's local upload removes the upload source. The qB file must remain for seeding.
                try:
                    self._copy_local_video(local_file, dest)
                except FileExistsError:
                    return {"success": False, "reason": "local_target_exists", "dest": str(dest)}
                target_item = sc.get_file_item("local", dest)
                if not target_item:
                    return {"success": False, "reason": "cannot_read_local_target", "dest": str(dest)}
                completed = self._safe_post_process("qB整理", parsed, local_file, target_item, dest_dir)
                return {"success": completed, "number": parsed.number, "dest": str(dest)}

            with _U115_LOCK:
                sc = StorageChain()
                folder_path = self._validated_cloud_destination(folder_abs, allow_invalid_mapping=True)
                operator = Cloud115Watcher.get_u115_oper(sc)
                if not operator or not callable(getattr(operator, "get_item_strict", None)):
                    return {"success": False, "reason": "u115_strict_required"}
                if remaining := self._cloud115_retry_remaining(operator):
                    return {"success": False, "reason": "115 查询退避中", "retry_after": remaining}
                if operator.get_item_strict(Path(file_abs)):
                    return {"success": False, "reason": "cloud_target_exists", "dest": file_abs}
                dest_dir = self._ensure_verified_cloud_folder(sc, operator, folder_path)
                if not dest_dir:
                    return {"success": False, "reason": "cannot_create_115_dir", "folder": folder_abs}

                dest_name = PurePosixPath(file_abs).name
                size = local_file.stat().st_size
                logger.info(f"[JavOrganizer] 接管上传本地影片到 115: {local_file.name} -> {file_abs}")
                target_item = sc.upload_file(dest_dir, local_file, dest_name)
                if (not target_item or target_item.type != "file" or not target_item.fileid or target_item.size != size
                        or safe_cloud_path(target_item.path) != safe_cloud_path(file_abs)):
                    return {"success": False, "reason": "upload_failed", "dest": file_abs}

            completed = self._safe_post_process("qB整理", parsed, local_file, target_item, dest_dir, event_data)
            return {"success": completed, "number": parsed.number, "dest": file_abs}
        except Exception as e:
            logger.error(f"[JavOrganizer] 自动接管整理异常 ({src_path}): {e}", exc_info=True)
            return {"success": False, "error": str(e)}
        finally:
            with self._rescue_lock:
                self._rescue_inflight.discard(src_path)

    # ------------------------------------------------------------------
    # Post-processing: Subtitles + Artwork/Watermark + NFO + 115 Upload + Local Mirror + Webhook + Emby
    # ------------------------------------------------------------------
    @staticmethod
    def _copy_local_video(source: Path, destination: Path) -> None:
        """Copy without removing the source or overwriting any existing destination."""
        with source.open("rb") as src:
            # Exclusive create also refuses an existing symlink at the destination.
            with destination.open("xb") as dst:
                try:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                    dst.flush()
                except BaseException:
                    dst.close()
                    destination.unlink(missing_ok=True)
                    raise

    def _safe_post_process(
        self,
        entry_type: str,
        parsed: ParsedFile,
        source_video: Optional[Path],
        target_item: FileItem,
        target_diritem: Optional[FileItem],
        raw_event_data: Optional[Dict[str, Any]] = None,
        cloud_sibling_subs: Optional[List[FileItem]] = None,
        cloud_subtitles_planned: bool = False,
        naming_source_path: str = "",
        raise_cloud_query_errors: bool = False,
    ) -> bool:
        with _POST_LOCK:
            try:
                self._post_process_item(
                    entry_type=entry_type,
                    parsed=parsed,
                    source_video=source_video,
                    target_item=target_item,
                    target_diritem=target_diritem,
                    raw_event_data=raw_event_data,
                    cloud_sibling_subs=cloud_sibling_subs,
                    cloud_subtitles_planned=cloud_subtitles_planned,
                    naming_source_path=naming_source_path,
                )
                return True
            except Exception as e:
                if raise_cloud_query_errors and is_storage_query_error(e):
                    raise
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
                return False

    def _post_process_item(
        self,
        entry_type: str,
        parsed: ParsedFile,
        source_video: Optional[Path],
        target_item: FileItem,
        target_diritem: Optional[FileItem],
        raw_event_data: Optional[Dict[str, Any]] = None,
        cloud_sibling_subs: Optional[List[FileItem]] = None,
        cloud_subtitles_planned: bool = False,
        naming_source_path: str = "",
    ) -> None:
        storagechain = StorageChain()
        parsed = self._enrich_parsed_from_mteam(parsed)
        target_path = PurePosixPath(target_item.path)
        target_folder = str(target_path.parent)
        stem = target_path.stem
        is_local = target_item.storage == "local"
        if is_local:
            local_folder = self._local_output_folder(Path(target_item.path).parent)
            target_folder = str(local_folder)
            stem = Path(target_item.path).stem

        meta = self._scrape_and_translate(parsed) or JavMetadata(number=parsed.number, title=parsed.number)
        naming = OutputNaming.from_config(self._config)

        with tempfile.TemporaryDirectory(prefix="javorg_") as tmpdir:
            tmp = Path(tmpdir)
            sub_res: Optional[SubtitleResult] = None

            # 1. Subtitles first (domestic skips online foreign/JAV sub search)
            if not cloud_subtitles_planned and bool(self._config.get("sub_enabled", True)) and self._sub_finder:
                if parsed.category == "domestic":
                    if source_video:
                        sub_res = self._sub_finder._from_local_sibling(source_video, tmp, stem, parsed.number)
                else:
                    sub_res = self._sub_finder.find_and_prepare(
                        parsed=parsed,
                        out_dir=tmp,
                        stem=stem,
                        source_video=source_video,
                    )
                if sub_res and sub_res.language == "chs" and bool(self._config.get("sub_auto_badge", True)):
                    parsed.has_chinese_sub = True

            # MP already settled the native target; sidecar discovery never moves that video again.
            if is_local:
                target_diritem = storagechain.get_file_item("local", local_folder)
                if not target_diritem or target_diritem.type != "dir":
                    raise OSError("无法读取 MoviePilot 本地目标目录")
            elif not target_diritem or target_diritem.type != "dir" or not target_diritem.fileid or (
                safe_cloud_path(target_diritem.path) != safe_cloud_path(target_folder)
            ):
                with _U115_LOCK:
                    target_diritem = storagechain.get_file_item_strict("u115", Path(target_folder))
                    if not target_diritem or target_diritem.type != "dir" or not target_diritem.fileid:
                        raise OSError("无法确认 115 目标目录")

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
                watermark_font=str(self._config.get("watermark_font", "wqy") or "wqy"),
                watermark_custom_font=str(self._config.get("watermark_custom_font", "") or "").strip(),
                proxy=str(self._config.get("proxy", "") or "").strip() or None,
                use_mp_proxy=bool(self._config.get("use_mp_proxy", True)),
                image_prefix=naming.image_prefix,
            )

            # 3. NFO
            try:
                display_title = naming.display_title(parsed, meta, naming_source_path or str(source_video or ""))
            except ValueError as exc:
                logger.warn(f"[JavOrganizer] 媒体标题模板未采用: {exc}")
                display_title = OutputNaming().display_title(parsed, meta)
            nfo_path = write_nfo(tmp, stem=stem, meta=meta, parsed=parsed,
                                 display_title=display_title, image_prefix=naming.image_prefix)

            # Collect all files to upload & mirror
            generated_files: List[Path] = [nfo_path]
            generated_files.extend(art_files.values())
            if sub_res and Path(sub_res.local_path).exists():
                generated_files.append(Path(sub_res.local_path))

            # 4. Upload to 115 target folder
            if is_local:
                for gf in generated_files:
                    if not naming.image_prefix and gf in art_files.values() and (local_folder / gf.name).exists():
                        continue
                    if not storagechain.upload_file(target_diritem, gf, gf.name):
                        raise OSError(f"无法写入本地侧车文件 {gf.name}")
            else:
                with _U115_LOCK:
                    for idx, gf in enumerate(generated_files):
                        if idx > 0:
                            time.sleep(0.8)
                        if storagechain.get_file_item_strict("u115", Path(target_folder) / gf.name):
                            continue
                        if not storagechain.upload_file(target_diritem, gf, gf.name):
                            raise Cloud115Unavailable(f"无法确认 115 侧车文件 {gf.name} 已上传")

            # 5. Local /媒体库 mirror write (for OneSTRM where download_other_files=no)
            if not is_local and bool(self._config.get("mirror_local_media", False)) and target_folder.startswith("/媒体库"):
                local_mirror_dir = Path(target_folder)
                try:
                    local_mirror_dir.mkdir(parents=True, exist_ok=True)
                    for gf in generated_files:
                        shutil.copy2(gf, local_mirror_dir / gf.name)
                    logger.info(f"[JavOrganizer] 已镜像写入本地元数据/字幕: {local_mirror_dir}")
                except Exception as me:
                    logger.warn(f"[JavOrganizer] 本地镜像写入失败: {me}")

        # 6. Re-trigger OneSTRM Webhook
        webhook_url = str(self._config.get("webhook_url", "") or "").strip()
        if not is_local and webhook_url:
            self._send_webhook(
                webhook_url,
                target_item,
                target_folder,
                target_diritem=target_diritem,
                source_path=str(source_video or ""),
            )

        # 7. Delayed Emby Refresh + Actor Portrait Sync
        if bool(self._config.get("emby_refresh_enabled", False)):
            delay_sec = max(0, int(self._config.get("emby_refresh_delay", 10) or 10))
            threading.Timer(delay_sec, self._refresh_emby, args=(target_item, meta.actors, meta, display_title)).start()

        sub_src = sub_res.source if sub_res else ("cloud_sibling" if cloud_sibling_subs else "")
        self._add_history(
            entry_type=entry_type,
            number=parsed.number,
            title=meta.display_title,
            src_path=str(source_video or ""),
            dest_path=target_item.path if is_local else f"{target_folder}/{stem}{parsed.ext}",
            badges=badges,
            subtitle_source=sub_src,
            status="成功",
            message=f"源:{','.join(meta.sources_used or [meta.source])}",
        )
        logger.info(f"[JavOrganizer] 完成整理 [{entry_type}]: {parsed.number} -> {target_folder}/{stem}{parsed.ext}")

        if self._mteam_store:
            try:
                self._mteam_store.mark_number_done(parsed.number)
            except Exception:
                pass
            if (
                not is_local
                and self._target_storage() == "u115"
                and entry_type == "qB整理"
                and source_video
                and bool(self._config.get("qb_auto_delete_enabled", False))
                and self._is_in_local_watch(str(source_video))
                and raw_event_data
                and raw_event_data.get("downloader") in self._qb_selected_names()
                and raw_event_data.get("download_hash")
            ):
                delay_mins = max(1, int(self._config.get("qb_auto_delete_delay", 5) or 5))
                self._mteam_store.enqueue_cleanup(
                    number=parsed.number,
                    source_path=str(source_video),
                    delay_minutes=delay_mins,
                    downloader=str(raw_event_data["downloader"]),
                    torrent_hash=str(raw_event_data["download_hash"]),
                )
                threading.Timer(delay_mins * 60 + 5, self.run_qb_cleanup).start()
                logger.info(f"[JavOrganizer] 已加入 qB 延迟删种队列 ({delay_mins} 分钟后清理): {source_video}")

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
            try:
                address = ipaddress.ip_address(host)
                is_local = address.is_private or address.is_loopback
            except ValueError:
                is_local = host == "localhost"
            with requests.Session() as session:
                if is_local:
                    session.trust_env = False
                r = session.post(url, json=payload, timeout=10, allow_redirects=False)
            logger.info(f"[JavOrganizer] 补发 Webhook -> HTTP {r.status_code}")
            return r.status_code
        except Exception as e:
            logger.warning(f"[JavOrganizer] 补发 Webhook 失败: {type(e).__name__}")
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
        display_title: str = "",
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
                self._sync_emby_item_metadata(target_item, meta, display_title)
            if actors:
                time.sleep(4)
                self._sync_emby_actor_images(actors)
        except Exception as e:
            logger.warn(f"[JavOrganizer] 刷新 Emby 失败: {e}")

    def _sync_emby_item_metadata(self, target_item: FileItem, meta: JavMetadata, display_title: str = "") -> None:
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
            target = PurePosixPath(target_item.path.replace("\\", "/")).with_suffix("")
            matches = [it for it in search.get("Items") or [] if it.get("Path") and
                       PurePosixPath(it["Path"].replace("\\", "/")).with_suffix("") == target]
            for it in matches[:1] if len(matches) == 1 else []:
                if it.get("Id"):
                    item_id = it.get("Id")
                    full = requests.get(f"{host}/emby/Users/{uid}/Items/{item_id}?api_key={apikey}", timeout=10).json()
                    title = meta.display_title
                    full["Name"] = display_title or (f"{meta.number} {title}" if not title.startswith(meta.number) else title)
                    if meta.display_plot:
                        full["Overview"] = meta.display_plot
                    requests.post(f"{host}/emby/Items/{item_id}?api_key={apikey}", json=full, timeout=10)
                    logger.info(f"[JavOrganizer] 已同步 Emby 标题与简介: {meta.number} (id={item_id})")
                    break
        except Exception as e:
            logger.debug(f"[JavOrganizer] 同步 Emby 简介失败: {type(e).__name__}")

    # ------------------------------------------------------------------
    # 115 Transfer Watcher Service
    # ------------------------------------------------------------------
    def _validated_cloud_destination(self, raw_path: str, *, allow_invalid_mapping: bool = False) -> PurePosixPath:
        target = safe_cloud_path(raw_path)
        try:
            watch_dirs = self._cloud115_watch_dirs()
        except ValueError:
            if not allow_invalid_mapping:
                raise
            watch_dirs = []  # Invalid pairs stop the watcher, not the independent qB rescue path.
        for raw_watch in watch_dirs:
            watched = safe_cloud_path(raw_watch)
            if watched != PurePosixPath("/") and target.is_relative_to(watched):
                raise TransferReview("115 目标目录位于监控目录内，已停止以免循环搬运")
        return target

    @staticmethod
    def _ensure_verified_cloud_folder(chain, operator, folder: PurePosixPath):
        directory = operator.get_item_strict(Path(str(folder)))
        if directory is None:
            directory = Cloud115Watcher.ensure_u115_folder(chain, str(folder))
        if (not directory or directory.type != "dir" or not directory.fileid
                or safe_cloud_path(directory.path) != folder):
            raise TransferReview("115 目标目录无法确认")
        return directory

    def _build_cloud_plan(self, key, video, subtitles, parent, mode):
        snapshot = source_snapshot(video)
        parsed = parse_file(snapshot["path"], extra_context=parent.name if parent else "")
        if not parsed:
            return None
        paired_target = self._cloud115_pair_destination(snapshot["path"])
        if paired_target is None and self._default_target_root() == "/":
            raise TransferReview("115 默认上传目录是网盘根目录，请先选择具体目录或使用目录配对")
        sub_matches = []
        if self._config.get("sub_enabled", True):
            for sub in subtitles:
                language = match_subtitle(snapshot["path"], sub.path)
                if language is not None:
                    sub_matches.append((sub, language))
        if any(language in {"chs", "cht", "zh"} for _, language in sub_matches):
            parsed.has_chinese_sub = True
        meta = self._scrape_and_translate(parsed)
        if not meta or meta.source == "local":
            self._watcher.mark_processed(key, snapshot["path"], "", "skipped_no_meta")
            return None
        folder, filename, _ = build_target_paths(
            parsed=parsed, default_root=paired_target or self._default_target_root(),
            raw_rules="" if paired_target is not None else self._routing_rules_text(),
            preserve_suffix=bool(self._config.get("preserve_suffix", True)), meta=meta,
            naming=OutputNaming.from_config(self._config), source_path=snapshot["path"],
        )
        target_dir = self._validated_cloud_destination(folder)
        target = safe_cloud_path(filename)
        if target.parent != target_dir or target.parent == safe_cloud_path(snapshot["path"]).parent:
            raise TransferReview("115 源目录和目标目录配置冲突")
        steps = [{"source": snapshot, "target": str(target)}]
        sub_targets = set()
        for sub, language in sorted(sub_matches, key=lambda matched: matched[0].path):
            ext = PurePosixPath(sub.path).suffix.lower()
            suffix = f".{language}" if language else ""
            sub_target = str(target.with_name(f"{target.stem}{suffix}{ext}"))
            if sub_target in sub_targets:
                logger.warn(f"[JavOrganizer] 同一视频有重复字幕标签，保留未选中的源字幕: {sub.path!r}")
                continue
            sub_targets.add(sub_target)
            steps.append({"source": source_snapshot(sub), "target": sub_target, "language": language})
        plan = {
            "key": key, "number": parsed.number, "mode": mode, "steps": steps,
            "source_parent": {"path": parent.path, "id": str(parent.fileid)} if parent and parent.fileid else None,
            "post_processed": False,
        }
        self._watcher.save_plan(plan)
        return plan

    def _run_cloud_plan(self, chain, operator, plan):
        steps = plan["steps"]
        folder = self._validated_cloud_destination(str(safe_cloud_path(steps[0]["target"]).parent))

        def save():
            self._watcher.save_plan(plan)

        def advance(step):
            return advance_step(operator, plan["mode"], step, save)

        with _U115_LOCK:
            # Recovery observes the previous destination; a missing folder does not authorize replay.
            if steps[0].get("state", "ready") != "ready":
                dest_dir = operator.get_item_strict(Path(str(folder)))
                if not dest_dir or dest_dir.type != "dir" or not dest_dir.fileid or safe_cloud_path(dest_dir.path) != folder:
                    raise TransferReview("已执行任务的 115 目标目录无法确认")
            else:
                dest_dir = self._ensure_verified_cloud_folder(chain, operator, folder)
            if plan.get("target_dir_id") and plan["target_dir_id"] != str(dest_dir.fileid):
                raise TransferReview("115 目标目录已被替换，未执行转移")
            if not plan.get("target_dir_id"):
                plan["target_dir_id"] = str(dest_dir.fileid)
                save()
            target_item = advance(steps[0])
            matched_subs = []
            attachment_errors = []
            for step in steps[1:]:
                try:
                    matched_subs.append((advance(step), step))
                except Exception as exc:
                    if is_storage_query_error(exc):
                        raise
                    reason = str(exc) if isinstance(exc, TransferReview) else type(exc).__name__
                    attachment_errors.append(f"{PurePosixPath(step['target']).name}: {reason}")

        if not plan["post_processed"]:
            src = steps[0]["source"]["path"]
            parent = plan.get("source_parent")
            parsed = parse_file(src, extra_context=PurePosixPath(parent["path"]).name if parent else "")
            if not parsed:
                raise TransferReview("无法重新解析源文件")
            if any(step.get("language") in {"chs", "cht", "zh"} for _, step in matched_subs):
                parsed.has_chinese_sub = True
            if not self._safe_post_process(
                "115转存", parsed, None, target_item, dest_dir,
                cloud_sibling_subs=[item for item, _ in matched_subs],
                cloud_subtitles_planned=len(steps) > 1,
                naming_source_path=src,
                raise_cloud_query_errors=True,
            ):
                raise TransferReview("视频已确认入库，刮削文件写入未完成；后续只补后处理")
            plan["post_processed"] = True
            save()
        if attachment_errors:
            raise TransferReview("视频已入库，字幕待确认：" + "；".join(attachment_errors))
        self._watcher.finish_plan(plan)
        if plan["mode"] == "move" and self._config.get("cloud115_clean_empty", False):
            self._clean_verified_cloud_parent(chain, operator, plan.get("source_parent"))
        return steps[0]["target"]

    def _clean_verified_cloud_parent(self, chain, operator, parent):
        if not parent:
            return
        try:
            path = safe_cloud_path(parent["path"])
            watch_dirs = {safe_cloud_path(p) for p in self._cloud115_watch_dirs()}
            if any(root.is_relative_to(path) for root in watch_dirs) or (
                path.parent not in watch_dirs or path.parent == PurePosixPath("/")
            ):
                return  # Never delete a watch root or any of its ancestors.
            with _U115_LOCK:
                item = operator.get_item_strict(Path(str(path)))
                if (item and item.type == "dir" and item.fileid and str(item.fileid) == parent["id"]
                        and safe_cloud_path(item.path) == path and chain.list_files(item, recursion=False) == []):
                    operator.delete(item)
        except Exception as exc:
            logger.warn(f"[JavOrganizer] 已入库，源目录未清理: {type(exc).__name__}")

    def _cloud115_retry_remaining(self, operator=None) -> int:
        local = self._watcher.query_retry_remaining() if self._watcher else 0
        return max(local, Cloud115Watcher.mp_cooldown_remaining(operator))

    def _record_cloud_issue(self, plan, exc, operator=None) -> str:
        if is_storage_query_error(exc):
            issue = "storage"
            reason = ("影片已确认，115 后处理请求未确认，暂停本轮"
                      if plan["steps"][0].get("state") == "confirmed"
                      else "115 查询或转存回执未确认，暂不发起或补发")
            self._watcher.defer_queries(operator)
        elif isinstance(exc, TransferConflict):
            issue = "conflict"
            reason = str(exc)
        else:
            issue = "review"
            reason = str(exc) if isinstance(exc, TransferReview) else f"状态不明（{type(exc).__name__}），不补发已发起的操作"
        if (plan.get("last_issue"), plan.get("last_error")) != (issue, reason):
            plan["last_issue"], plan["last_error"] = issue, reason
            plan.pop("last_probe", None)
            self._watcher.save_plan(plan)
            logger.warn(f"[JavOrganizer] 115 转存待核查 {plan['steps'][0]['target']!r}: {reason}")
        return reason

    def run_cloud115_watch(self) -> Dict[str, Any]:
        if not self._enabled or not self._watcher:
            return {"skipped": True, "reason": "disabled"}
        if not self._scan_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        summary = {"scanned": 0, "processed": 0, "errors": 0, "life_events": 0, "items": [], "review": []}
        try:
            if remaining := self._cloud115_retry_remaining():
                return {**summary, "skipped": True, "reason": "115 查询退避中", "retry_after": remaining}
            try:
                watch_dirs = self._cloud115_watch_dirs()
            except ValueError as exc:
                return {**summary, "error": str(exc)}
            plans = self._watcher.pending_plans()
            chain = StorageChain()
            operator = Cloud115Watcher.get_u115_oper(chain)
            if not operator or not all(callable(getattr(operator, m, None)) for m in (
                "get_item_strict", "copy_item", "move_item", "rename",
            )):
                return {**summary, "error": "请配置 u115 并升级支持严格转移接口的 MoviePilot V3，未执行转移"}
            if remaining := self._cloud115_retry_remaining(operator):
                return {**summary, "skipped": True, "reason": "MP 的 115 存储正在风控冷却", "retry_after": remaining}

            def process(plan):
                try:
                    target = self._run_cloud_plan(chain, operator, plan)
                    summary["processed"] += 1
                    summary["items"].append({"number": plan.get("number", ""), "dest": target})
                except Exception as exc:
                    reason = self._record_cloud_issue(plan, exc, operator)
                    summary["errors"] += 1
                    summary["review"].append({"dest": plan["steps"][0]["target"], "reason": reason})

            for plan in plans:
                if plan.get("last_issue") != "conflict":
                    process(plan)
                if self._cloud115_retry_remaining(operator):
                    return {**summary, "error": "115 查询暂不可用，已暂停本轮"}

            cookie = str(self._config.get("cloud115_cookie") or "").strip()
            if cookie:
                evs = self._watcher.poll_life_events(cookie)
                summary["life_events"] = len(evs)
                if not evs and self._watcher.has_life_baseline() and time.time() - self._last_115_full_scan < 900:
                    return summary
            try:
                with _U115_LOCK:
                    candidates = self._watcher.scan_watch_dirs(chain, watch_dirs, self._cloud115_exclude_dirs())
                    self._last_115_full_scan = time.time()
            except Exception as exc:
                if is_storage_query_error(exc) or self._cloud115_retry_remaining(operator):
                    self._watcher.defer_queries(operator)
                logger.warn(f"[JavOrganizer] 115 目录扫描失败: {type(exc).__name__}")
                return {**summary, "error": "115 目录扫描失败，请检查 MP 存储和监控路径"}
            summary["scanned"] = len(candidates)
            mode = "move" if self._config.get("cloud115_mode") == "move" else "copy"
            for video, subs, parent in candidates:
                try:
                    key = f"u115:{video.fileid or video.path}"
                    plan = self._build_cloud_plan(key, video, subs, parent, mode)
                    if plan:
                        process(plan)
                    if self._cloud115_retry_remaining(operator):
                        return {**summary, "error": "115 查询暂不可用，已暂停本轮"}
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, TransferReview) else type(exc).__name__
                    summary["errors"] += 1
                    summary["review"].append({"source": video.path, "reason": reason})
                    logger.warn(f"[JavOrganizer] 115 计划未执行 {video.path!r}: {reason!r}")
            return summary
        finally:
            self._scan_lock.release()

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
    def _qb_services():
        try:
            services = DownloaderHelper().get_services() or {}
            return {name: service for name, service in services.items()
                    if name and getattr(service, "type", None) in ("qbittorrent", "qb")
                    and getattr(service, "instance", None)}
        except Exception as e:
            logger.warn(f"[JavOrganizer] 获取 qBittorrent 列表失败: {type(e).__name__}")
            return {}

    def _qb_selected_names(self) -> List[str]:
        raw = self._config.get("qb_downloaders")
        return list(dict.fromkeys(name for name in raw if isinstance(name, str) and name)) if isinstance(raw, list) else []

    def _selected_qb_services(self):
        names = self._qb_selected_names()
        services = self._qb_services() if names else {}
        return {name: services[name] for name in names if name in services}

    @staticmethod
    def _qb_path(service, name: str, path: str, *, from_client: bool = False) -> str:
        method = "normalize_return_path" if from_client else "normalize_path"
        normalize = getattr(getattr(service, "module", None), method, None)
        if callable(normalize):
            return str(normalize(Path(path), name))
        if getattr(getattr(service, "config", None), "path_mapping", None):
            raise ValueError("下载器路径映射不可用")
        return path

    def _qb_torrent_rows(self, services):
        rows = {}
        for name, service in services.items():
            try:
                torrents, failed = service.instance.get_torrents()
                if failed:
                    raise OSError("queue unavailable")
                rows[name] = torrents or []
            except Exception:
                logger.warn(f"[JavOrganizer] 读取所选 qB 队列失败: {name}，本轮不推种或删种")
                return None
        return rows

    def _done_numbers_from_history(self) -> set[str]:
        try:
            with closing(sqlite3.connect(self._history_db)) as conn, conn:
                rows = conn.execute(
                    "SELECT DISTINCT number FROM organize_history WHERE status = '成功'"
                ).fetchall()
            return {str(r[0]).upper() for r in rows if r and r[0]}
        except Exception:
            return set()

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

            services = self._selected_qb_services()
            if not dry_run and (not services or len(services) != len(self._qb_selected_names())):
                return {"success": False, "error": "请在「qB 入库」选择可用的 qBittorrent 下载器；不会回退到其他下载器"}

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
            min_free_gb = float(cfg.get("mteam_min_free_gb", 100) or 0)
            max_pages = max(1, min(50, int(cfg.get("mteam_max_pages", 20) or 20)))
            watch_dirs = self._watch_local_dirs()
            if not watch_dirs or not Path(watch_dirs[0]).is_dir():
                return {"success": False, "error": "请在「qB 入库」选择容器内可用的下载目录"}
            download_dir = watch_dirs[0]
            du = shutil.disk_usage(download_dir)
            free_gb = round(du.free / (1024 ** 3), 1)

            if not dry_run and min_free_gb > 0 and free_gb < min_free_gb:
                return {
                    "success": True,
                    "skipped": True,
                    "reason": f"磁盘剩余空间 {free_gb}GB 低于保护阈值 {min_free_gb}GB，暂停推种",
                    "disk_free_gb": free_gb,
                }

            active_by_client: Dict[str, int] = {}
            qb_numbers: set[str] = set()
            queues = self._qb_torrent_rows(services)
            if queues is None and not dry_run:
                return {"success": False, "error": "至少一个所选下载器队列不可读，无法核对跨下载器重复任务"}
            for name, torrents in (queues or {}).items():
                active_by_client[name] = 0
                for t in torrents:
                    t_name = str(getattr(t, "name", "") or "")
                    p_t = parse_file(t_name + ".mp4")
                    if p_t:
                        qb_numbers.add(p_t.number.upper())
                    t_tags = str(getattr(t, "tags", "") or "")
                    tags_in_queue = {tag.strip() for tag in t_tags.split(",")}
                    if "JavOrganizer" in tags_in_queue and float(getattr(t, "progress", 0) or 0) < 0.999:
                        active_by_client[name] += 1
            active_qb = sum(active_by_client.values())
            try:
                client_paths = {name: self._qb_path(service, name, download_dir)
                                for name, service in services.items()} if not dry_run else {}
            except Exception:
                return {"success": False, "error": "无法应用所选 qB 下载器的路径映射"}

            allowed_slots = max(0, min(batch_limit, max_active - active_qb))
            if not dry_run and allowed_slots <= 0:
                return {
                    "success": True,
                    "skipped": True,
                    "reason": f"qB 中已有 {active_qb} 个 JavOrganizer 任务下载中（上限 {max_active}），等待完成后再拉取",
                    "disk_free_gb": free_gb,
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
            skipped = {"not_free": 0, "no_number": 0, "seeders": 0, "size": 0, "no_sub": 0, "dup": 0}
            scanned_pages = 0
            target_count = batch_limit if dry_run else allowed_slots

            for page in range(1, max_pages + 1):
                rows, total_pages = MTeamClient.search_adult(
                    apikey=apikey,
                    domain=domain,
                    keyword=keyword,
                    page_number=page,
                    page_size=100,
                    proxies=proxies,
                )
                scanned_pages = page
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
                    size_bytes = int(item.get("size") or 0)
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
                    tags = list(dict.fromkeys([t for t in (mp_tag, "JavOrganizer", "LTX" if feat["is_ltx"] else "") if t]))
                    downloader = min(active_by_client, key=active_by_client.get)
                    try:
                        ok, _ = services[downloader].instance.add_torrent(
                            content=torrent_bytes, is_paused=False,
                            download_dir=client_paths[downloader], tag=tags,
                        )
                    except Exception:
                        ok = False
                    if ok:
                        active_by_client[downloader] += 1
                        entry["downloader"] = downloader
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
                            f"[JavOrganizer] 已推送馒头种子到 qB [{downloader}]: {num} ({size_gb}GB)"
                        )
                        time.sleep(1.5)
                    else:
                        return {"success": False, "error": f"下载器 {downloader} 未确认接种，未改投其他下载器",
                                "pushed": len(items_out), "items": items_out}

                if len(items_out) >= target_count or page >= total_pages:
                    break
                time.sleep(0.5)

            return {
                "success": True,
                "dry_run": dry_run,
                "disk_free_gb": free_gb,
                "active_qb": active_qb,
                "active_by_downloader": active_by_client,
                "allowed_slots": allowed_slots,
                "scanned_pages": scanned_pages,
                "pushed": len(items_out) if not dry_run else 0,
                "candidates": len(items_out) if dry_run else len(items_out),
                "skipped": skipped,
                "items": items_out,
            }
        finally:
            self._mteam_lock.release()

    def run_qb_cleanup(self) -> Dict[str, Any]:
        if self._target_storage() != "u115" or not self._enabled or not self._mteam_store or not self._config.get("qb_auto_delete_enabled", False):
            return {"skipped": True, "reason": "disabled"}
        if not self._cleanup_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "already_running"}

        deleted = 0
        checked = 0
        try:
            due_rows = self._mteam_store.list_due_cleanups()
            if not due_rows:
                return {"success": True, "checked": 0, "deleted": 0}

            services = self._selected_qb_services()
            if not services or len(services) != len(self._qb_selected_names()):
                return {"success": False, "error": "所选 qB 下载器不可用，未删种", "checked": 0}
            queues = self._qb_torrent_rows(services)
            if queues is None:
                return {"success": False, "error": "所选 qB 队列不可读，未删种", "checked": 0}
            try:
                candidates = []
                for name, torrents in queues.items():
                    for torrent in torrents:
                        raw = str(getattr(torrent, "content_path", "") or "")
                        if not raw:
                            continue
                        mapped = Path(self._qb_path(services[name], name, raw, from_client=True))
                        if mapped.is_absolute() and ".." not in mapped.parts:
                            candidates.append((name, torrent, mapped.resolve()))
            except Exception:
                return {"success": False, "error": "无法核对 qB 路径，未删种", "checked": 0}

            for row in due_rows:
                checked += 1
                src_path = str(row["source_path"] or "")
                src = Path(src_path).resolve()
                if not self._qb_source_allowed(src_path) or not any(
                    src.is_relative_to(Path(p).resolve()) for p in self._watch_local_dirs()
                ):
                    self._mteam_store.mark_cleanup(row["id"], "blocked_outside_watch")
                    continue
                downloader, torrent_hash = row.get("downloader"), str(row.get("torrent_hash") or "").lower()
                if not downloader or not torrent_hash:
                    self._mteam_store.mark_cleanup(row["id"], "blocked_missing_identity")
                    continue
                if downloader not in services:
                    continue
                matches = [(name, t, path) for name, t, path in candidates if src.is_relative_to(path)]
                if not matches:
                    if not src.exists():
                        self._mteam_store.mark_cleanup(row["id"], "gone")
                    continue
                if len(matches) != 1:
                    self._mteam_store.mark_cleanup(row["id"], "blocked_shared_path")
                    continue
                name, torrent, mapped = matches[0]
                if (name != downloader or mapped != src or not src.is_file()
                        or str(getattr(torrent, "hash", "") or "").lower() != torrent_hash):
                    self._mteam_store.mark_cleanup(row["id"], "blocked_identity_mismatch")
                    continue
                if float(getattr(torrent, "progress", 0) or 0) < 0.999:
                    continue
                qb = services[downloader].instance
                try:
                    files = qb.get_files(torrent_hash)
                except Exception:
                    continue
                if not files or len(files) != 1:
                    self._mteam_store.mark_cleanup(row["id"], "blocked_unverified_single_file")
                    continue
                if qb.delete_torrents(delete_file=True, ids=[torrent_hash]):
                    self._mteam_store.mark_cleanup(row["id"], "deleted")
                    deleted += 1
                    logger.info(f"[JavOrganizer] qB [{downloader}] 已删除核验后的单文件任务: {row['number']} ({src_path})")

            return {"success": True, "checked": checked, "deleted": deleted}
        finally:
            self._cleanup_lock.release()

    # ------------------------------------------------------------------
    # REST API endpoints
    # ------------------------------------------------------------------
    def _cached_ai_models(self, provider: str, config: dict) -> List[str]:
        entry = self._ai_model_cache.get(provider)
        saved = provider_settings(config, provider)
        if entry and entry[:2] == (saved["base_url"], saved["api_key"]):
            return entry[2]
        return []

    def api_refresh_ai_models(self):
        if not self._ai_model_lock.acquire(blocking=False):
            return {"success": False, "message": "正在读取模型列表，请稍候"}
        try:
            config = dict(self._config)
            provider = str(config.get("ai_provider") or "gemini")
            saved = provider_settings(config, provider)
            proxy = Translator._resolve_proxy(config.get("proxy"), bool(config.get("use_mp_proxy", True)))
            try:
                models = list_provider_models(provider, saved["base_url"], saved["api_key"], proxy)
            except ModelListError as exc:
                self._ai_model_status_provider = provider
                self._ai_model_status = str(exc)
                return {"success": False, "message": self._ai_model_status}
            self._ai_model_cache[provider] = (saved["base_url"], saved["api_key"], models)
            self._ai_model_status_provider = provider
            self._ai_model_status = f"已读取 {len(models)} 个模型。重新打开设置即可选择，也可继续手填。"
            return {"success": True, "message": self._ai_model_status, "data": models}
        finally:
            self._ai_model_lock.release()

    def api_verify_115_pending(self):
        result = self._verify_115_pending()
        self._115_probe_status = result["message"]
        return result

    def _verify_115_pending(self):
        if not self._watcher:
            return {"success": False, "message": "115 任务数据库尚未初始化"}
        if not self._scan_lock.acquire(blocking=False):
            return {"success": False, "message": "115 任务正在运行，请稍后再核查"}
        try:
            if self._cloud115_retry_remaining():
                return {"success": False, "message": "115 查询暂不可用，已暂停频繁检查"}
            operator = Cloud115Watcher.get_u115_oper(StorageChain())
            if not callable(getattr(operator, "get_item_strict", None)):
                return {"success": False, "message": "MP 的 115 存储未就绪"}
            if remaining := self._cloud115_retry_remaining(operator):
                return {"success": False, "message": f"MP 的 115 存储正在风控冷却，约剩 {remaining} 秒"}
            checked = 0
            with _U115_LOCK:
                plans = sorted(self._watcher.pending_plans(),
                               key=lambda p: (bool(p.get("last_probe")), not bool(p.get("last_error"))))
                for plan in plans[:10]:
                    try:
                        status, message = probe_transfer(operator, plan)
                    except Exception as exc:
                        self._record_cloud_issue(plan, exc, operator)
                        if is_storage_query_error(exc):
                            return {"success": False, "message": f"已核查 {checked} 项，115 查询失败，未继续请求"}
                        continue
                    plan["last_probe"] = message
                    if status == "conflict":
                        plan["last_issue"], plan["last_error"] = status, message
                    if status == "ready" and plan.get("last_issue") == "conflict":
                        plan.pop("last_issue", None)
                        plan.pop("last_error", None)
                    self._watcher.save_plan(plan)
                    checked += 1
            return {"success": True, "message": f"已只读核查 {checked} 项（每次最多 10 项）；未执行移动、复制或删除"}
        finally:
            self._scan_lock.release()

    def api_test_scrape(self, number: str = "START-663", translate: bool = True, force_refresh: bool = False):
        parsed = parse_file(f"{number}.mp4")
        if not parsed:
            return {"success": False, "message": f"未识别到合法番号: {number}"}
        if not self._scraper:
            self.init_plugin(self._config)
        meta = self._scrape_and_translate(parsed, force_refresh=force_refresh)
        try:
            folder_abs, file_abs, _ = self._qb_target_paths(parsed, meta)
        except (ValueError, OSError, RuntimeError) as exc:
            return {"success": False, "message": str(exc)}
        return {
            "success": True,
            "parsed": parsed.to_dict(),
            "target_folder": folder_abs,
            "target_file": file_abs,
            "target_storage": self._target_storage(),
            "metadata": meta.to_dict() if meta else None,
        }

    def api_scan_115(self):
        result = self.run_cloud115_watch()
        return {"success": not result.get("error"), "data": result}

    def _saved_115_paths(self) -> List[str]:
        raw_paths = [self._config.get("target_115_root")]
        watch_paths = str(self._config.get("cloud115_watch_dirs") or "")
        raw_paths.extend(watch_paths.replace("\n", ",").split(","))
        raw_paths.extend(self._config.get(f"cloud115_pair_{key}_{i}")
                         for i in range(1, _MAX_CLOUD_PAIRS + 1) for key in ("src", "dst"))
        paths = {}
        for raw in raw_paths:
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                path = str(safe_cloud_path("/" + raw.strip().strip("/")))
            except ValueError:
                continue
            if path != "/":
                paths[path] = None
        return list(paths)

    def _115_dir_options(self) -> List[str]:
        options = dict.fromkeys(self._saved_115_paths())
        with self._115_dir_cache_lock:
            for parent, (_, children) in reversed(self._115_dir_cache.items()):
                if parent != "/":
                    options[parent] = None
                for child in children:
                    options[child] = None
                    if len(options) >= 400:
                        return list(options)[:400]
        return list(options)

    def _remember_115_dirs(self, parent: str, children: List[str]) -> None:
        with self._115_dir_cache_lock:
            self._115_dir_cache.pop(parent, None)
            self._115_dir_cache[parent] = (time.monotonic(), tuple(children))
            if len(self._115_dir_cache) > _115_DIR_CACHE_SIZE:
                self._115_dir_cache.pop(next(iter(self._115_dir_cache)))

    def _cached_115_dirs(self, parent: str, *, fresh: bool = True) -> Optional[Tuple[str, ...]]:
        with self._115_dir_cache_lock:
            entry = self._115_dir_cache.get(parent)
        if entry and (not fresh or time.monotonic() - entry[0] < _115_DIR_TTL):
            return entry[1]
        return None

    def api_list_115_dirs(self, path: str = "/"):
        return self._list_115_dirs(path)

    def _list_115_dirs(self, path: str, *, use_cache: bool = True):
        try:
            parent = safe_cloud_path(path.strip())
            clean = str(parent)
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        with _U115_LOCK:
            if use_cache and (cached := self._cached_115_dirs(clean)) is not None:
                return {"success": True, "data": list(cached), "cached": True}
            if remaining := self._cloud115_retry_remaining():
                return {"success": False, "message": f"115 查询退避中（约 {remaining} 秒），可先手填完整路径"}
            operator = None
            try:
                sc = StorageChain()
                operator = Cloud115Watcher.get_u115_oper(sc)
                if remaining := self._cloud115_retry_remaining(operator):
                    return {"success": False, "message": f"MP 的 115 存储正在风控冷却（约 {remaining} 秒），可先手填完整路径"}
                if clean == "/":
                    item = FileItem(storage="u115", path="/", type="dir")
                else:
                    strict = getattr(sc, "get_file_item_strict", None)
                    if not callable(strict):
                        return {"success": False, "message": "当前 MP 不支持严格的 115 路径查询"}
                    item = strict("u115", Path(clean))
                if not item or item.type != "dir":
                    with self._115_dir_cache_lock:
                        self._115_dir_cache.pop(clean, None)
                    return {"success": False, "message": f"115 中没有这个目录：{clean}"}
                if clean != "/" and not item.fileid:
                    raise Cloud115Unavailable("115 未返回目录标识")
                children = Cloud115Watcher.list_directory(sc, item)
                paths = set()
                for child in children:
                    if child.type != "dir" or not child.path:
                        continue
                    try:
                        child_path = safe_cloud_path(child.path)
                    except ValueError:
                        continue
                    if child_path != parent and child_path.parent == parent:
                        paths.add(str(child_path))
                dirs = sorted(paths, key=lambda name: (name.casefold(), name))
                self._remember_115_dirs(clean, dirs)
                return {"success": True, "data": dirs}
            except Exception:
                if self._watcher:
                    self._watcher.defer_queries(operator)
                if remaining := self._cloud115_retry_remaining(operator):
                    return {"success": False, "message": f"115 目录读取失败，已暂停查询（约 {remaining} 秒）。可先手填路径。"}
            return {"success": False, "message": "MP 的 115 目录列表读取失败；请检查存储授权、网络和 115 风控日志，可先手填完整路径"}

    def api_browse_115_directory(self, path: str = "/", page: int = 1):
        try:
            path = str(safe_cloud_path(path.strip()))
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        result = self._list_115_dirs(path)
        if result["success"]:
            dirs = result["data"]
            message = ("以下为缓存结果，本次未访问 115。" if result.get("cached")
                       else f"读取成功：{len(dirs)} 个直接子目录。重新打开设置可在下拉中选择。")
        else:
            cached = self._cached_115_dirs(path, fresh=False)
            dirs = cached or ()
            message = result["message"]
            if cached is not None:
                message += " 以下为上次读取的结果，未实时验证。"
        pages = max(1, (len(dirs) + _115_DIR_PAGE_SIZE - 1) // _115_DIR_PAGE_SIZE)
        page = min(max(1, page), pages)
        offset = (page - 1) * _115_DIR_PAGE_SIZE
        self._115_dir_view = {"path": path, "page": page, "pages": pages, "message": message,
                              "dirs": dirs[offset:offset + _115_DIR_PAGE_SIZE], "ok": result["success"]}
        return {"success": result["success"], "message": message}

    def api_check_115_directory(self):
        path = self._default_target_root()
        result = self._list_115_dirs(path, use_cache=False)
        self._115_directory_status = (
            f"115 目录 {path} 可读取，有 {len(result['data'])} 个直接子目录。"
            + (" 根目录仅用于检查，请填写具体的入库目录。" if path == "/" else "")
            if result["success"] else str(result["message"])
        )
        return {"success": result["success"], "message": self._115_directory_status}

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
        font: str = "wqy",
        crack_model: bool = True,
    ):
        from io import BytesIO
        from fastapi.responses import StreamingResponse  # type: ignore

        valid_styles = {s["id"] for s in WATERMARK_STYLES}
        valid_positions = {"top_left", "top_right", "bottom_left", "bottom_right"}
        safe_style = style if style in valid_styles else "pill_row"
        safe_pos = position if position in valid_positions else "top_left"

        preview_fonts = {f["id"] for f in WATERMARK_FONTS if f["id"] != "custom"}
        raw = render_style_preview_bytes(
            style=safe_style,
            position=safe_pos,
            font_id=font if font in preview_fonts else "wqy",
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
        done = self._done_numbers_from_history()
        target_num = number.strip().upper()
        candidates: List[Path] = []
        for wdir in self._watch_local_dirs():
            root = Path(wdir)
            if not root.exists():
                continue
            for f in sorted(root.rglob("*")):
                if not f.is_file() or not is_video_file(f):
                    continue
                p = parse_file(f)
                if not p:
                    continue
                if target_num and p.number.upper() != target_num:
                    continue
                if p.number.upper() in done:
                    continue
                candidates.append(f)

        launched: List[Dict[str, str]] = []
        to_run: List[Path] = []
        for f in candidates:
            sp = str(f)
            with self._rescue_lock:
                if sp in self._rescue_inflight:
                    continue
                self._rescue_inflight.add(sp)
            p = parse_file(f)
            launched.append({"number": p.number if p else f.stem, "path": sp})
            to_run.append(f)

        def _worker(files: List[Path]):
            for fp in files:
                self._direct_transfer_local_file(fp)

        if to_run:
            threading.Thread(target=_worker, args=(to_run,), daemon=True).start()
        return {"success": True, "count": len(launched), "items": launched}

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
        parsed = parse_file(f"{number}.mp4")
        from_stem = parse_file(f"{stem}.mp4") if stem else None
        if from_stem and (not parsed or parsed.number == from_stem.number):
            parsed = from_stem
        if not parsed:
            return {"success": False, "message": f"无法解析番号: {number}"}
        if stem and (stem.strip() in ("", ".", "..") or any(ch in stem for ch in "/\\:")):
            return {"success": False, "message": "视频文件名不可包含路径"}
        meta = self._scraper.scrape(parsed, force_refresh=force_scrape)
        if not meta:
            return {"success": False, "message": f"未找到元数据: {number}"}

        old_title = meta.display_title
        src_title = meta.original_title or meta.title
        if parsed.category != "domestic":
            if src_title:
                meta.title_zh = self._translator.translate_text(src_title, kind="title") or meta.title_zh
            if getattr(self._translator, "plot_translate_mode", "follow_ai") == "off":
                meta.plot_zh = ""
            elif meta.plot:
                meta.plot_zh = self._translator.translate_plot(meta.plot) or meta.plot_zh
        self._scraper.save_cache(meta)

        use_stem = stem or parsed.output_stem
        naming = OutputNaming.from_config(self._config)
        try:
            display_title = naming.display_title(parsed, meta)
        except ValueError:
            display_title = OutputNaming().display_title(parsed, meta)
        folder_clean = "/" + folder_115.strip().strip("/")
        sc = StorageChain()
        u115_oper = Cloud115Watcher.get_u115_oper(sc)
        dir_item = Cloud115Watcher.ensure_u115_folder(sc, folder_clean)

        with tempfile.TemporaryDirectory(prefix="javorg_re_") as td:
            tmp = Path(td)
            nfo_path = write_nfo(tmp, stem=use_stem, meta=meta, parsed=parsed,
                                 display_title=display_title, image_prefix=naming.image_prefix)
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
                    watermark_font=str(self._config.get("watermark_font", "wqy") or "wqy"),
                    watermark_custom_font=str(self._config.get("watermark_custom_font", "") or "").strip(),
                    proxy=str(self._config.get("proxy", "") or "").strip() or None,
                    use_mp_proxy=bool(self._config.get("use_mp_proxy", True)),
                    image_prefix=naming.image_prefix,
                )
                files_to_upload.extend(art_files.values())

            if dir_item:
                existing = {it.name: it for it in (sc.list_files(dir_item, recursion=False) or [])}
                for gf in files_to_upload:
                    if gf.name in existing and u115_oper:
                        try:
                            u115_oper.delete(existing[gf.name])
                        except Exception:
                            pass
                    sc.upload_file(dir_item, gf, gf.name)

            if bool(self._config.get("mirror_local_media", False)) and folder_clean.startswith("/媒体库"):
                local_dir = Path(folder_clean)
                local_dir.mkdir(parents=True, exist_ok=True)
                for gf in files_to_upload:
                    shutil.copy2(gf, local_dir / gf.name)

        # Update latest history row title
        try:
            with closing(sqlite3.connect(self._history_db)) as conn, conn:
                conn.execute(
                    "UPDATE organize_history SET title = ? WHERE id = (SELECT id FROM organize_history WHERE number = ? ORDER BY id DESC LIMIT 1)",
                    (meta.display_title, parsed.number),
                )
                conn.commit()
        except Exception:
            pass

        # Refresh Emby & sync actress portraits
        actors_sync: Dict[str, Any] = {}
        if bool(self._config.get("emby_refresh_enabled", False)):
            self._refresh_emby(
                FileItem(storage="u115", path=f"{folder_clean}/{use_stem}.mp4", name=f"{use_stem}.mp4", type="file"),
                actors=meta.actors,
                meta=meta,
                display_title=display_title,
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

    # ------------------------------------------------------------------
    # Vuetify UI Form & Detail Page
    # ------------------------------------------------------------------
    def _ai_model_form(self) -> List[dict]:
        return [
            {
                "component": "VRow", "props": {"show": f"(model.ai_provider || 'gemini') === '{provider}'"},
                "content": [
                    {"component": "VCol", "props": {"cols": 12}, "content": [
                        {"component": "VCombobox", "props": {
                            "model": f"ai_model_{provider}", "label": f"{title} 模型",
                            "autocomplete": "off", "clearable": True,
                            "items": self._cached_ai_models(provider, self._config),
                            "hint": "可手动输入模型 ID。先保存后，在「查看数据 → 读取 AI 模型」查询服务端列表，再打开设置选择。",
                            "persistentHint": True,
                        }},
                    ]},
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                        {"component": "VTextField", "props": {
                            "model": f"ai_api_key_{provider}", "label": f"{title} API Key",
                            "type": "password", "autocomplete": "new-password",
                        }},
                    ]},
                    {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                        {"component": "VTextField", "props": {
                            "model": f"ai_base_url_{provider}", "label": f"{title} Base URL（可选）",
                            "hint": hint,
                            "persistentHint": True,
                        }},
                    ]},
                ],
            }
            for provider, title, hint in (
                ("gemini", "Gemini", "留空使用 Google Gemini 官方地址。"),
                ("openai", "OpenAI 兼容", "留空使用 DeepSeek；其他服务填完整 API Base URL（如有 /v1 需保留）。"),
            )
        ]

    @staticmethod
    def _115_dir_field(model: str, label: str, options: List[str], hint: str = "") -> dict:
        props = {"model": model, "label": label, "items": options, "autocomplete": "off",
                 "clearable": True, "noDataText": "尚无已读取的目录，可直接填写绝对路径"}
        if hint:
            props.update(hint=hint, persistentHint=True)
        return {"component": "VCombobox", "props": props}

    def _cloud115_pair_form(self, options: List[str]) -> List[dict]:
        nodes = [{
            "component": "VRow", "content": [{
                "component": "VCol", "props": {"cols": 12},
                "content": [{
                    "component": "VSwitch",
                    "props": {
                        "model": "cloud115_paired", "label": "按待整理目录指定入库目录",
                        "hint": "打开后只监控下列配对，文件按对应目录入库；关闭则沿用旧的 115 监控配置。",
                        "persistentHint": True,
                    },
                }],
            }],
        }]
        nodes.append({
            "component": "p", "props": {"show": "cloud115_paired", "class": "text-caption mb-2"},
            "text": "可下拉选择或手填完整路径。要读取新目录，使用「查看数据 → 115 目录浏览」。",
        })
        for index in range(1, _MAX_CLOUD_PAIRS + 1):
            columns = []
            for key, label in (("src", "待整理目录"), ("dst", "入库目录")):
                columns.append({
                    "component": "VCol", "props": {"cols": 12, "md": 5},
                    "content": [self._115_dir_field(f"cloud115_pair_{key}_{index}", f"{index}. {label}", options)],
                })
            remove = (
                f"function () {{ for (let i = {index}; i < {_MAX_CLOUD_PAIRS}; i++) {{ "
                "model['cloud115_pair_src_' + i] = model['cloud115_pair_src_' + (i + 1)] || ''; "
                "model['cloud115_pair_dst_' + i] = model['cloud115_pair_dst_' + (i + 1)] || ''; } "
                f"model.cloud115_pair_src_{_MAX_CLOUD_PAIRS} = ''; "
                f"model.cloud115_pair_dst_{_MAX_CLOUD_PAIRS} = ''; "
                "model.cloud115_pair_rows = Math.max(1, Number(model.cloud115_pair_rows) - 1); }"
            )
            columns.append({
                "component": "VCol", "props": {"cols": 12, "md": 2},
                "content": [{
                    "component": "VBtn", "props": {
                        "type": "button", "variant": "text", "color": "error",
                        "prependIcon": "mdi-delete-outline", "onClick": remove,
                    },
                    "text": "删除",
                }],
            })
            nodes.append({
                "component": "VRow",
                "props": {"show": (
                    f"cloud115_paired && (cloud115_pair_rows >= {index} "
                    f"|| cloud115_pair_src_{index} || cloud115_pair_dst_{index})"
                )},
                "content": columns,
            })
        nodes.append({
            "component": "VRow", "props": {"show": f"cloud115_paired && cloud115_pair_rows < {_MAX_CLOUD_PAIRS}"},
            "content": [{
                "component": "VCol", "props": {"cols": 12},
                "content": [{
                    "component": "VBtn", "props": {
                        "type": "button", "variant": "tonal", "prependIcon": "mdi-plus",
                        "onClick": (
                            "function () { model.cloud115_pair_rows = "
                            f"Math.min({_MAX_CLOUD_PAIRS}, (Number(model.cloud115_pair_rows) || 1) + 1); }}"
                        ),
                    },
                    "text": "添加目录配对",
                }],
            }],
        })
        return nodes

    @staticmethod
    def _output_naming_form() -> List[dict]:
        fields = (
            ("output_folder_template", "目录命名规则", "相对于现有入库根目录；用 / 分层。", "VTextarea", {"rows": 2, "autoGrow": True}),
            ("output_folder_bytes", "目录最大长度", "每级按 UTF-8 字节计算，0 使用 255。", "VTextField", {"type": "number", "min": 0, "max": 255}),
            ("output_title_template", "Emby/Plex 标题", "写入 NFO，不改已有文件名。", "VTextField", {}),
            ("output_video_template", "视频文件名规则", "无需写扩展名。分卷和已启用的特征后缀会保留。", "VTextField", {}),
            ("output_image_style", "图片命名规则", "不加前缀时，同一目录内的影片共用图片名。", "VSelect", {
                "items": [{"title": "添加视频文件名前缀（ABC-123-poster.jpg）", "value": "prefix"},
                          {"title": "不加前缀（poster.jpg）", "value": "plain"}],
            }),
            ("output_actor_limit", "演员显示数量上限", "超限时 {actor} 显示「多人作品」；0 使用默认 3 人。", "VTextField", {"type": "number", "min": 0, "max": 100}),
        )
        help_rows = [
            {"component": "p", "text": "基础：{number}；高级：{{ number }}。支持 if/elif/else、in、and/or 及常用过滤器。缺失值在高级语法中可用 default 回退。"},
            {"component": "code", "props": {"class": "d-block mb-2", "style": {"overflowWrap": "anywhere"}},
             "text": DEFAULT_FOLDER_TEMPLATE},
            {"component": "p", "text": "例如：FC2/FC2-PPV-1234567、素人/TEST-001、有演员目录时为 有码/演员甲/ABC-123。"},
            {"component": "p", "text": "过滤器：default、upper、lower、truncate、split、first、last、replace、trim、length。示例：{{ number | split('-') | first }}。"},
            {"component": "p", "text": "常用变量：category 分类，number 番号，actor 演员列表，first_actor 首位演员，title 标题，originaltitle 原标题，series 系列，year 年份。"},
            {"component": "p", "text": "其他变量：series_name、serial_number、first_letter、director、studio、publisher、runtime、release、source_filename（或 filename）、source_path、subtitle、mosaic、resolution。变量值取自可用的解析或刮削结果。"},
        ]
        return [{
            "component": "VExpansionPanels", "props": {"variant": "accordion", "class": "mb-4"},
            "content": [{
                "component": "VExpansionPanel",
                "content": [
                    {"component": "VExpansionPanelTitle", "text": "查看模板示例和可用变量"},
                    {"component": "VExpansionPanelText", "content": help_rows},
                ],
            }],
        }] + [{
            "component": "VRow", "props": {"align": "center", "class": "mb-1"},
            "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 5, "class": "pb-0"},
                 "content": [
                     {"component": "div", "props": {"class": "font-weight-bold"}, "text": label},
                     {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": hint},
                 ]},
                {"component": "VCol", "props": {"cols": 12, "md": 7},
                 "content": [{"component": component, "props": {"model": model, "aria-label": label,
                               "variant": "outlined", "density": "compact", "hideDetails": True, **props}}]},
            ],
        } for model, label, hint, component, props in fields]

    @staticmethod
    def _config_layout(sections: Dict[str, List[dict]]) -> List[dict]:
        """Compose the native MoviePilot form without a separate frontend bundle."""
        categories = (
            ("general", "基础设置", "mdi-tune-variant", "插件开关、本地镜像、网络代理与 115 设置。"),
            ("qb", "qB 入库", "mdi-folder-move-outline", "配置本地下载入口、入库位置和分流规则。115 默认上传目录见「基础设置」。"),
            ("cloud", "115 网盘", "mdi-cloud-outline", "设置转存监控和目录配对。115 默认上传目录与 Cookie 见「基础设置」，分流规则见「qB 入库」。"),
            ("naming", "输出命名", "mdi-format-letter-case", "设置整理后的相对目录、媒体标题、视频和图片命名。不会重命名已入库的文件。"),
            ("metadata", "刮削与翻译", "mdi-translate", "设置可选数据源、AI 服务和简介翻译策略。"),
            ("artwork", "封面与字幕", "mdi-image-multiple-outline", "设置封面角标、预览样式和字幕来源。"),
            ("integrations", "外部联动", "mdi-connection", "管理 OneSTRM 回调和 Emby 刷新。"),
            ("mteam", "馒头与清理", "mdi-download-box-outline", "配置滚动下载、空间限制和整理后自动删种。"),
        )
        navigation, panels = [], []
        for key, title, icon, description in categories:
            active = f"(model.jav_config_panel || 'general') === '{key}'"
            navigation.append({
                "component": "VCol", "props": {"cols": 6, "sm": 4, "md": 12},
                "content": [{
                    "component": "VBtn", "text": title,
                    "props": {
                        "type": "button", "block": True, "size": "default", "prependIcon": icon,
                        "class": "justify-start px-2 px-lg-3 text-none",
                        "variant": "{{ " + active + " ? 'tonal' : 'text' }}",
                        "color": "{{ " + active + " ? 'primary' : undefined }}",
                        "aria-pressed": "{{ " + active + " }}",
                        "onClick": f"function () {{ model.jav_config_panel = '{key}'; }}",
                    },
                }],
            })
            panels.append({
                "component": "VCard",
                "props": {"show": active, "variant": "outlined", "rounded": "lg"},
                "content": [
                    {"component": "VCardTitle", "props": {"class": "pt-4 text-subtitle-1 font-weight-bold"}, "text": title},
                    {"component": "VCardText", "props": {"class": "pt-0 pb-3 text-medium-emphasis"}, "text": description},
                    {"component": "VDivider"},
                    {"component": "VCardText", "props": {"class": "pt-5"}, "content": sections[key]},
                ],
            })
        return [{
            "component": "VForm",
            "content": [{
                "component": "VRow", "props": {"dense": True},
                "content": [
                    {
                        "component": "VCol", "props": {"cols": 12, "md": 3},
                        "content": [{
                            "component": "VCard",
                            "props": {"variant": "outlined", "rounded": "lg", "class": "pa-2"},
                            "content": [
                                {"component": "div", "props": {"class": "px-2 pt-1 pb-2 text-caption text-medium-emphasis"}, "text": "设置导航"},
                                {"component": "VRow", "props": {"dense": True}, "content": navigation},
                            ],
                        }],
                    },
                    {
                        "component": "VCol", "props": {"cols": 12, "md": 9, "style": {"minWidth": "0"}},
                        "content": panels,
                    },
                ],
            }],
        }]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        dir_options = self._115_dir_options()
        sections = {
            "general": [
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [{"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [{"component": "VSwitch", "props": {"model": "preserve_suffix", "label": "保留特征后缀 (-UC/-C)"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [{"component": "VSwitch", "props": {"model": "mirror_local_media", "label": "镜像写入本地 /媒体库"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [{"component": "VSwitch", "props": {"model": "use_mp_proxy", "label": "复用 MP 系统代理"}}],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "proxy",
                                        "label": "自定义代理地址（关闭“复用 MP 系统代理”时生效）",
                                        "placeholder": "http://127.0.0.1:7890",
                                    },
                                }
                            ],
                        },
                    ],
                },
                {"component": "VDivider", "props": {"class": "my-4"}},
                {"component": "div", "props": {"class": "text-subtitle-2 font-weight-bold mb-3"}, "text": "115 网盘"},
                {
                    "component": "VTextField",
                    "props": {
                        "model": "cloud115_cookie",
                        "label": "115 生活事件 Cookie（手动填写，可选）",
                        "type": "password",
                        "autocomplete": "new-password",
                        "placeholder": "CID=xxx; KID=xxx; SEID=xxx; UID=xxx",
                        "hint": "仅用于检测新增事件；留空仍可定时扫描。此 Cookie 不替代 MP 的 115 存储授权。",
                        "persistentHint": True,
                        "class": "mb-4",
                    },
                },
                self._115_dir_field(
                    "target_115_root", "115 默认上传目录（分流兜底）", dir_options,
                    "可下拉选择或手填完整路径（不要填 /）。在「查看数据 → 115 目录浏览」手动读取下拉选项。",
                ),
            ],
            "qb": [
                {
                    "component": "VSelect",
                    "props": {
                        "model": "qb_downloaders", "label": "qBittorrent 下载器",
                        "items": [{"title": name, "value": name}
                                  for name in dict.fromkeys([*self._qb_services(), *self._qb_selected_names()])],
                        "multiple": True, "chips": True, "closableChips": True, "clearable": True,
                        "hint": "选择 MP 中已启用的 qB，可多选。馒头推种按负载分配，每个种子只发一个下载器；不选则不直接推种或删种。",
                        "persistentHint": True, "class": "mb-4",
                    },
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VPathField",
                                    "props": {
                                        "model": "watch_local_dirs",
                                        "storage": "local",
                                        "label": "qB 下载目录（本地）",
                                        "placeholder": "/downloads/av",
                                        "hint": "可浏览 MP 容器内目录；也可手填，多个目录用逗号分隔",
                                        "persistentHint": True,
                                    },
                                }
                            ],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 4},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "target_storage",
                                        "label": "qB 入库位置",
                                        "items": [
                                            {"title": "115 网盘", "value": "u115"},
                                            {"title": "本地存储", "value": "local"},
                                        ],
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 8, "show": "target_storage === 'local'"},
                            "content": [
                                {
                                    "component": "VPathField",
                                    "props": {
                                        "model": "target_local_root",
                                        "storage": "local",
                                        "label": "本地入库目录",
                                        "placeholder": "/media/av",
                                        "hint": "MP 的整理目标也要设成本地；目标目录需与此相同或是它的上级",
                                        "persistentHint": True,
                                    },
                                }
                            ],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "props": {"show": "target_storage !== 'local' || (cloud115_enabled && !cloud115_paired)"},
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VTextarea",
                                    "props": {
                                        "model": "routing_rules",
                                        "label": "115 特征自动分流规则（每行：条件 => 115目标目录，支持 leak/uncensored/cracked/chinese/fc2/amateur/4k）",
                                        "rows": 3,
                                    },
                                }
                            ],
                        }
                    ],
                },
            ],
            "cloud": [
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [{"component": "VSwitch", "props": {"model": "cloud115_enabled", "label": "启用 115 转存监控"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "cloud115_mode",
                                        "label": "115 转存整理方式",
                                        "items": [
                                            {"title": "云端秒移 (move)", "value": "move"},
                                            {"title": "云端复制 (copy)", "value": "copy"},
                                        ],
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [
                                {
                                    "component": "VTextField",
                                    "props": {"model": "cloud115_interval", "label": "115 监控间隔(分钟)", "type": "number"},
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6},
                            "content": [{"component": "VSwitch", "props": {"model": "cloud115_clean_empty", "label": "移动后清理空目录"}}],
                        },
                    ],
                },
                *self._cloud115_pair_form(dir_options),
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 6, "show": "!cloud115_paired"},
                            "content": [self._115_dir_field(
                                "cloud115_watch_dirs", "115 转存监控目录", dir_options,
                                "可下拉选择单个路径；多个目录请手填，以逗号分隔。",
                            )],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 6},
                            "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "cloud115_exclude_dirs",
                                        "label": "115 监控排除子目录（逗号分隔）",
                                    },
                                }
                            ],
                        },
                    ],
                },
            ],
            "metadata": [
                {"component": "div", "props": {"class": "text-subtitle-2 font-weight-bold mb-2"}, "text": "刮削数据源"},
                {
                    "component": "VTextField",
                    "props": {
                        "model": "javdb_cookie", "label": "JavDB Cookie（可选）",
                        "type": "password", "autocomplete": "new-password",
                        "hint": "仅用于 JavDB 刮削。留空继续使用不需要登录的查询流程。",
                        "persistentHint": True, "class": "mb-4",
                    },
                },
                {
                    "component": "VTextField",
                    "props": {
                        "model": "theporndb_api_key", "label": "ThePornDB API Key（可选）",
                        "type": "password", "autocomplete": "new-password",
                        "hint": "填写后按番号查询 ThePornDB，用来补充原有数据源；留空禁用。不使用翻译 API Key。",
                        "persistentHint": True, "class": "mb-5",
                    },
                },
                {"component": "VDivider", "props": {"class": "mb-4"}},
                {"component": "div", "props": {"class": "text-subtitle-2 font-weight-bold mb-2"}, "text": "AI 与简介翻译"},
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "ai_provider",
                                        "label": "AI 翻译引擎",
                                        "items": [
                                            {"title": "Google Gemini (默认)", "value": "gemini"},
                                            {"title": "OpenAI / DeepSeek 兼容", "value": "openai"},
                                            {"title": "仅免费 Google 翻译", "value": "google"},
                                            {"title": "关闭翻译", "value": "off"},
                                        ],
                                    },
                                }
                            ],
                        },
                    ],
                },
                *self._ai_model_form(),
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "plot_translate_mode",
                                        "label": "影片简介翻译选项",
                                        "items": [
                                            {"title": "跟随 AI 引擎翻译简介（默认）", "value": "follow_ai"},
                                            {"title": "仅用免费 Google 翻译简介（省 AI 额度）", "value": "google"},
                                            {"title": "保留原版简介（不翻译）", "value": "off"},
                                        ],
                                    },
                                }
                            ],
                        },
                    ],
                },
            ],
            "artwork": [
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "watermark_enabled", "label": "封面角标水印"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "watermark_style",
                                        "label": "水印风格",
                                        "items": [
                                            {"title": s["title"], "value": s["id"]}
                                            for s in WATERMARK_STYLES
                                        ],
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "watermark_position",
                                        "label": "水印位置",
                                        "items": [
                                            {"title": "左上角", "value": "top_left"},
                                            {"title": "右上角", "value": "top_right"},
                                            {"title": "左下角", "value": "bottom_left"},
                                            {"title": "右下角", "value": "bottom_right"},
                                        ],
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "watermark_thumb", "label": "缩略图同步打水印"}}],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 4},
                            "content": [
                                {
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "watermark_crack_model",
                                        "label": "启用破解模型角标（开: LTX等，关: 统一「破解」）",
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 4},
                            "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "watermark_font",
                                        "label": "角标字体",
                                        "items": [
                                            {"title": f["title"], "value": f["id"]}
                                            for f in WATERMARK_FONTS
                                        ],
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 4},
                            "content": [
                                {
                                    "component": "VCombobox",
                                    "props": {
                                        "model": "watermark_custom_font",
                                        "label": "自定义字体路径（选择「自定义字体」时生效）",
                                        "items": list_custom_font_files(),
                                        "placeholder": "/config/plugins/JavOrganizer/fonts/myfont.ttf",
                                        "hint": "支持容器内 .ttf/.otf/.ttc 路径；放入 /config/plugins/JavOrganizer/fonts/ 后可从下拉列表选择",
                                        "persistentHint": True,
                                        "clearable": True,
                                    },
                                }
                            ],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VAlert",
                                    "props": {
                                        "type": "info",
                                        "variant": "tonal",
                                        "density": "compact",
                                        "text": "角标实时预览：切换上方水印风格、位置、角标字体或填写自定义字体路径后，下方预览图会实时刷新；点击卡片可直接选中风格。",
                                    },
                                }
                            ],
                        },
                        *[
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
                                                    + "&position=' + encodeURIComponent(model.watermark_position || 'top_left') + '&font=' + encodeURIComponent(model.watermark_font || 'wqy') + '&crack_model=' + (model.watermark_crack_model === false ? '0' : '1') }}",
                                                    "aspectRatio": "2/3",
                                                    "cover": True,
                                                    "class": "rounded mb-1",
                                                },
                                            },
                                            {
                                                "component": "div",
                                                "props": {"class": "text-caption font-weight-medium"},
                                                "text": s["title"],
                                            },
                                        ],
                                    }
                                ],
                            }
                            for s in WATERMARK_STYLES
                        ],
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "sub_enabled", "label": "同步下载中文字幕"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "sub_thunder", "label": "迅雷 CID/番号字幕"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "sub_subtitlecat", "label": "SubtitleCat 字幕"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "sub_translate_foreign", "label": "Gemini 翻译日/英字幕"}}],
                        },
                    ],
                },
            ],
            "integrations": [
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 6},
                            "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "webhook_url",
                                        "label": "OneSTRM Webhook 补发地址",
                                        "placeholder": "http://<OneSTRM_IP>:18003/update_db/moviepilot",
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "emby_refresh_enabled", "label": "自动刷新 Emby"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [
                                {
                                    "component": "VTextField",
                                    "props": {"model": "emby_refresh_delay", "label": "Emby 刷新延迟(秒)", "type": "number"},
                                }
                            ],
                        },
                    ],
                },
            ],
            "naming": self._output_naming_form(),
            "mteam": [
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12},
                            "content": [
                                {
                                    "component": "VAlert",
                                    "props": {
                                        "type": "info",
                                        "variant": "tonal",
                                        "density": "compact",
                                        "text": "馒头 LTX 滚动批量下载与防爆盘自动删种：复用 MP 已配置的馒头 API Key 与 qB，按同时下载上限滚动推种；整理入库 115 后延迟自动删种释放空间（不影响 115 已有旧片重下）。",
                                    },
                                }
                            ],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "mteam_enabled", "label": "启用馒头自动滚动拉取"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "mteam_run_once", "label": "保存后立即拉取一批"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "mteam_only_free", "label": "仅限 Free / 站免种子"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "mteam_only_chinese", "label": "仅限中字标签/标题"}}],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "mteam_keyword", "label": "馒头搜索关键词"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "mteam_max_active", "label": "qB 最大同时下载数", "type": "number"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "mteam_batch_limit", "label": "单轮最多推送部数", "type": "number"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "mteam_min_seeders", "label": "最少做种数", "type": "number"}}],
                        },
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "mteam_max_size_gb", "label": "单部体积上限(GB,0不限)", "type": "number"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "mteam_min_free_gb", "label": "/pt 最低剩余空间(GB)", "type": "number"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VSwitch", "props": {"model": "qb_auto_delete_enabled", "label": "整理完成后自动删种"}}],
                        },
                        {
                            "component": "VCol",
                            "props": {"cols": 12, "md": 3},
                            "content": [{"component": "VTextField", "props": {"model": "qb_auto_delete_delay", "label": "整理后延迟删种(分钟)", "type": "number"}}],
                        },
                    ],
                },
            ],
        }
        return self._config_layout(sections), {
            "jav_config_panel": "general",
            "output_folder_template": DEFAULT_FOLDER_TEMPLATE,
            "output_folder_bytes": 0,
            "output_title_template": DEFAULT_TITLE_TEMPLATE,
            "output_video_template": DEFAULT_VIDEO_TEMPLATE,
            "output_image_style": "prefix",
            "output_actor_limit": 3,
            "enabled": False,
            "preserve_suffix": True,
            "mirror_local_media": False,
            "use_mp_proxy": True,
            "proxy": "",
            "watch_local_dirs": "/pt/小姐姐/",
            "qb_downloaders": [],
            "target_storage": "u115",
            "target_local_root": "",
            "target_115_root": DEFAULT_TARGET_ROOT,
            "routing_rules": DEFAULT_ROUTING_RULES,
            "ai_provider": "gemini",
            **{f"ai_{key}_{provider}": value
               for provider in ("gemini", "openai")
               for key, value in provider_settings(self._config, provider).items()},
            "theporndb_api_key": "",
            "plot_translate_mode": "follow_ai",
            "watermark_enabled": True,
            "watermark_style": "pill_row",
            "watermark_position": "top_left",
            "watermark_thumb": True,
            "watermark_crack_model": True,
            "watermark_font": "wqy",
            "watermark_custom_font": "",
            "sub_enabled": True,
            "sub_thunder": True,
            "sub_subtitlecat": True,
            "sub_translate_foreign": False,
            "sub_auto_badge": True,
            "local_sub_dir": "",
            "cloud115_enabled": False,
            "cloud115_paired": False,
            "cloud115_pair_rows": 1,
            **{f"cloud115_pair_{key}_{i}": ""
               for i in range(1, _MAX_CLOUD_PAIRS + 1) for key in ("src", "dst")},
            "cloud115_mode": "copy",
            "cloud115_interval": 3,
            "cloud115_clean_empty": False,
            "cloud115_watch_dirs": "/云下载",
            "cloud115_exclude_dirs": "remux,4k特效remux,纪录片,种子文件",
            "cloud115_cookie": "",
            "javdb_cookie": "",
            "webhook_url": "",
            "emby_refresh_enabled": False,
            "emby_refresh_delay": 10,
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
            "qb_auto_delete_enabled": False,
            "qb_auto_delete_delay": 5,
        }

    def _115_browser_panel(self) -> dict:
        view = self._115_dir_view

        def browse(label, path, page=1, *, icon="mdi-folder-outline"):
            return {
                "component": "VBtn",
                "props": {"size": "small", "variant": "tonal", "class": "me-2 mb-2", "prependIcon": icon,
                          "style": {"maxWidth": "100%", "overflow": "hidden"}},
                "text": label,
                "events": {"click": {"api": "plugin/JavOrganizer/browse_115_directory", "method": "GET",
                                     "params": {"path": path, "page": page}}},
            }

        nodes = [
            {"component": "p", "props": {"class": "font-weight-bold mb-1"}, "text": "115 目录浏览"},
            {"component": "p", "props": {"class": "text-caption mb-2"},
             "text": "点选需要读取的目录；不会自动扫描。读到的路径会出现在插件设置的下拉框中。"},
            browse("根目录 /", "/"),
        ]
        for path in self._saved_115_paths():
            nodes.append(browse(path, path))
        if view:
            path, page, pages = view["path"], view["page"], view["pages"]
            nodes.append({"component": "p", "props": {"class": "mb-1"}, "text": f"当前目录：{path}"})
            if view["ok"]:
                nodes.append({"component": "p", "props": {"class": "text-caption mb-2"}, "text": view["message"]})
            else:
                nodes.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "class": "mb-2"},
                              "text": view["message"]})
            if path != "/":
                nodes.append(browse("上一级", str(PurePosixPath(path).parent), icon="mdi-arrow-up"))
            for child in view["dirs"]:
                nodes.append(browse(PurePosixPath(child).name, child))
            if pages > 1:
                nodes.append({"component": "p", "props": {"class": "text-caption mb-2"}, "text": f"第 {page} / {pages} 页"})
                if page > 1:
                    nodes.append(browse("上一页", path, page - 1, icon="mdi-chevron-left"))
                if page < pages:
                    nodes.append(browse("下一页", path, page + 1, icon="mdi-chevron-right"))
        return {"component": "div", "props": {"class": "mb-4"}, "content": nodes}

    def get_page(self) -> List[dict]:
        rows = self._get_history(limit=30)
        pending = self._watcher.pending_plans() if self._watcher else []
        review = [plan for plan in pending if plan.get("last_error") or plan.get("last_probe")]
        alerts = []

        def action(label, endpoint):
            return {
                "component": "VBtn",
                "props": {"variant": "tonal", "class": "me-2 mb-2"},
                "text": label,
                "events": {"click": {"api": f"plugin/JavOrganizer/{endpoint}", "method": "POST"}},
            }

        provider = self._config.get("ai_provider") or "gemini"
        if provider in ("gemini", "openai"):
            alerts.append(action("读取当前 AI 模型列表", "refresh_ai_models"))
            if self._ai_model_status_provider == provider and self._ai_model_status:
                alerts.append({"component": "p", "text": self._ai_model_status})
        alerts.append(action("检查默认 115 上传目录", "check_115_directory"))
        if pending:
            alerts.append(action("只读核查 115 待办", "verify_115_pending"))
        if self._115_probe_status:
            alerts.append({"component": "p", "text": self._115_probe_status})
        if self._115_directory_status:
            alerts.append({"component": "p", "text": self._115_directory_status})
        if remaining := self._cloud115_retry_remaining():
            alerts.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal"},
                           "text": f"115 查询暂缓，约剩 {remaining} 秒；未丢弃待办。"})
        alerts.append(self._115_browser_panel())
        try:
            self._cloud115_pairs()
        except ValueError as exc:
            alerts.append({
                "component": "VAlert", "props": {"type": "warning", "variant": "tonal"},
                "text": str(exc),
            })
        if review:
            alerts.append({
                "component": "VAlert", "props": {"type": "warning", "variant": "tonal"},
                "text": f"115 转存待核查：{len(review)} 条源文件任务。同一目标可能对应多条任务，结果不明时不重发。",
            })
            grouped = {}
            for plan in review[:10]:
                video = plan["steps"][0]
                reason = plan.get("last_probe") or plan.get("last_error") or ""
                if reason == "StorageQueryError":
                    reason = "115 查询失败，未确认结果；不重发已发起的操作"
                sub_count = sum(step.get("state") != "confirmed" for step in plan["steps"][1:])
                state = {"confirmed": "影片已确认", "ready": "影片尚未提交"}.get(
                    video.get("state", "ready"), "影片结果待确认")
                state += f" · 待确认字幕 {sub_count} 个" if sub_count else ""
                grouped.setdefault(video["target"], []).append(
                    {"component": "li", "text": f"{video['source']['path']}：{state}。{reason}"})
            for target, details in grouped.items():
                alerts.append({"component": "p", "text": f"目标：{target}"})
                alerts.append({"component": "ul", "props": {"class": "ms-5 mb-2"}, "content": details})
            if len(review) > 10:
                alerts.append({"component": "p", "text": f"仅显示前 10 条，另有 {len(review) - 10} 条保存在任务数据库中。"})
        trs = []
        for r in rows:
            trs.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": r.get("created_at", "")},
                        {"component": "td", "text": r.get("entry_type", "")},
                        {"component": "td", "text": r.get("number", "")},
                        {"component": "td", "text": (r.get("title") or "")[:36]},
                        {"component": "td", "text": r.get("badges", "")},
                        {"component": "td", "text": r.get("subtitle_source", "") or "-"},
                        {"component": "td", "text": r.get("dest_path", "")},
                        {"component": "td", "text": r.get("status", "")},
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
                            "props": {"colspan": 8, "class": "text-center"},
                            "text": "暂无整理记录，等待 qB 下载完成或 115 转存触发...",
                        }
                    ],
                }
            )
        return [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": alerts + [
                            {
                                "component": "VTable",
                                "props": {"hover": True},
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
                            }
                        ],
                    }
                ],
            }
        ]

    def stop_service(self):
        pass
