"""MoviePilot V3: generate eD2k for a video or a folder of videos."""
from __future__ import annotations

import os
import threading
from base64 import b64encode
from datetime import datetime
from json import dumps
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends
from pydantic import BaseModel, Field

from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.schemas.types import MessageType, NotificationChannel
from app.sdk.config import settings
from app.sdk.services import NotificationHelper

from .hashing import VIDEO_EXTENSIONS, absolute_path, checked_path, file_link, matches_extension, matching_root, parse_extensions
from .reports import MIME, Report, read_report, report_names, validate_report

_JOB_LOCK = threading.Lock()
_API = "plugin/Ed2kFileNotify/"
_CHANNEL_NAMES = {
    "wechat": "Wechat", "wechatclawbot": "WechatClawBot", "telegram": "Telegram",
    "feishu": "Feishu", "slack": "Slack", "discord": "Discord", "dingtalk": "DingTalk",
    "synologychat": "SynologyChat", "vocechat": "VoceChat", "qqbot": "QQ",
    "webpush": "WebPush", "apppush": "AppPush",
}
_PAGE_SIZE = 30
_REPORT_PAGE_SIZE = 8
_DIRECTORY_LIMIT = 30_000
_ROOT_FIELDS = tuple(f"local_root_{i}" for i in range(1, 9))
# Reactive in Vue, but omitted from the JSON the host saves.
_ROOT_COUNT_JS = 'model[Symbol.for("ed2kfilenotify.directoryRows")]'
_ROOT_KEYS_JS = dumps(_ROOT_FIELDS)
_DEFAULT_EXTENSIONS = ", ".join(sorted(ext[1:] for ext in VIDEO_EXTENSIONS))
# Computed in MoviePilot FormRender; existing paths stay visible even if an older
# configuration did not save a row count, or has a blank slot between paths.
_COUNT_JS = (
    f"Math.max(1, Math.min({len(_ROOT_FIELDS)}, Number({_ROOT_COUNT_JS}) || 1), "
    f"...{_ROOT_KEYS_JS}.map((key, i) => String(model[key] || '').trim() ? i + 1 : 0))"
)
_ATTACHMENT_CHANNELS = frozenset({"Telegram", "WechatClawBot", "Feishu", "Slack", "Discord"})


def _root_values(config):
    # MoviePilot merges stored settings over get_form defaults. New fields are
    # authoritative once saved, including when the user clears all of them.
    if any(key in config for key in _ROOT_FIELDS):
        return tuple(value.strip() if isinstance(value, str) else ""
                     for value in (config.get(key) for key in _ROOT_FIELDS))
    legacy = config.get("roots")
    return tuple(line.strip() for line in legacy.splitlines()[:len(_ROOT_FIELDS)]) if isinstance(legacy, str) else ()


def _root_editor():
    rows = []
    for index, key in enumerate(_ROOT_FIELDS):
        remove = (
            f"() => {{ const count = {_COUNT_JS}; const keys = {_ROOT_KEYS_JS}; "
            f"for (let i = {index}; i < count - 1; i++) model[keys[i]] = model[keys[i + 1]] || ''; "
            f"model[keys[count - 1]] = ''; {_ROOT_COUNT_JS} = Math.max(1, count - 1); }}"
        )
        # FormRender uses inline display:none; Vuetify's d-flex uses !important.
        # Keep the visibility condition on a plain wrapper, not the flex row.
        rows.append({"component": "div", "props": ({"show": f"{_COUNT_JS} > {index}"} if index else {}),
                     "content": [{"component": "VSheet", "props": {
            "class": "d-flex align-center ga-2 pa-2 mb-2", "border": True, "rounded": "lg",
        }, "content": [
            {"component": "VPathField", "props": {
                "model": key, "storage": "local", "class": "flex-grow-1", "style": {"minWidth": 0},
                "label": f"本地目录 {index + 1}",
                "appendInnerIcon": "mdi-folder-open-outline", "hideDetails": True,
            }},
            {"component": "VBtn", "props": {
                "type": "button", "variant": "tonal", "color": "error", "size": "small",
                "icon": "mdi-trash-can-outline", "title": f"删除本地目录 {index + 1}",
                "aria-label": f"删除本地目录 {index + 1}", "onClick": remove,
                **({"disabled": "{{ " + f"{_COUNT_JS} === 1 && !String(model.{key} || '').trim()" + " }}"}
                   if index == 0 else {}),
            }},
        ]}]})
    return {"component": "div", "content": [
        {"component": "h4", "text": "允许读取的本地目录"},
        {"component": "p", "props": {"class": "text-caption mt-1 mb-2"},
         "text": "可手填容器内的绝对路径，或点击输入框选择本地目录。最多 8 个，保存后生效。"},
        *rows,
        {"component": "VBtn", "props": {
            "type": "button", "variant": "tonal", "color": "info", "size": "small", "prependIcon": "mdi-plus",
            "disabled": "{{ " + f"{_COUNT_JS} >= {len(_ROOT_FIELDS)}" + " }}",
            "onClick": f"() => {{ {_ROOT_COUNT_JS} = Math.min({len(_ROOT_FIELDS)}, {_COUNT_JS} + 1); }}",
        }, "text": "添加目录"},
    ]}


def _readable_directory(raw):
    path = absolute_path(raw)
    if path == path.parent or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("目录不是可用的本地绝对路径。")
    with os.scandir(path):
        pass  # Check read access without scanning the contents.
    return path


class DirectoryTooLarge(ValueError):
    pass


def _directory_entries(path, *, include_dirs, extensions):
    children = []
    with os.scandir(path) as entries:
        for index, entry in enumerate(entries):
            if index >= _DIRECTORY_LIMIT:
                raise DirectoryTooLarge
            if entry.is_symlink():
                continue
            if include_dirs and entry.is_dir(follow_symlinks=False):
                children.append((False, entry.name))
            elif matches_extension(entry.name, extensions) and entry.is_file(follow_symlinks=False):
                children.append((True, entry.name))
    return sorted(children, key=lambda item: (item[0], item[1].casefold(), item[1]))


class Target(BaseModel):
    storage: Literal["local"]
    type: Literal["file"]
    path: str = Field(min_length=1, max_length=4096)


class Directory(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class Browse(Directory):
    page: int = Field(default=1, ge=1, le=1000)


class ReportChoice(BaseModel):
    filename: str | None = Field(default=None, min_length=1, max_length=96)
    page: int = Field(default=1, ge=1)


def _result(success, message, **data):
    return {"success": success, "message": message, "data": data}


def _button(label, endpoint, **params):
    return {
        "component": "VBtn", "props": {"variant": "tonal", "class": "ma-1"},
        "text": label, "events": {"click": {"api": _API + endpoint, "method": "POST", "params": params}},
    }


def _card(title, icon, content):
    return {"component": "VCard", "props": {"variant": "outlined", "rounded": "lg", "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "props": {"class": "d-flex align-center ga-2 text-subtitle-1 font-weight-bold"},
                 "content": [{"component": "VIcon", "props": {"icon": icon, "size": "small", "color": "primary"}},
                             {"component": "span", "text": title}]},
                {"component": "VDivider"},
                {"component": "VCardText", "content": content},
            ]}


def _task_start():
    try:
        return datetime.now(ZoneInfo(settings.TZ))
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return datetime.now().astimezone()


class Ed2kFileNotify(_PluginBase):
    plugin_name = "本地文件 eD2k 通知"
    plugin_desc = "为本地文件生成 eD2k，实时保存 Excel，支持历史下载与通知附件。"
    plugin_icon = "mdi-link-variant"
    plugin_version = "1.3.0"
    plugin_author = "Sunytshine"
    author_url = "https://github.com/Sunytshine"
    plugin_config_prefix = "ed2kfilenotify_"
    plugin_order = 45
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._state_lock = threading.RLock()
        self._epoch = 0
        self._enabled = False
        self._root_config = ()
        self._extensions = VIDEO_EXTENSIONS
        self._selected = ""
        self._view = None
        self._report_choice = (None, 1)
        self._status = "尚未提交计算。"

    def init_plugin(self, config=None):
        config = config or {}
        with self._state_lock:
            self._epoch += 1
            self._enabled = config.get("enabled") is True
            self._root_config = _root_values(config)
            self._extensions = parse_extensions(config.get("extensions"))
            self._selected = str(config.get("notification") or "")
            self._view = None
            self._report_choice = (None, 1)
            self._status = "尚未提交计算。"

    def get_state(self):
        return self._enabled

    def stop_service(self):
        with self._state_lock:
            self._enabled = False
            self._epoch += 1

    def _roots(self):
        result = []
        for line in self._root_config:
            if not line:
                continue
            try:
                path = _readable_directory(line)
            except (ValueError, OSError, RuntimeError):
                continue
            if path not in result:
                result.append(path)
        return tuple(sorted(result, key=lambda path: -len(path.parts)))

    @staticmethod
    def _channels():
        result = {}
        for name, conf in NotificationHelper().get_configs().items():
            kind = str(conf.type or "").lower()
            channel = getattr(NotificationChannel, _CHANNEL_NAMES.get(kind, ""), None)
            if name and conf.enabled and channel:
                result[name] = (channel, MessageType.Plugin.value in (conf.switchs or []))
        return result

    def _active_channel(self, name):
        try:
            return self._channels().get(name)
        except Exception:
            # Treat host unavailability as no channel. Never broadcast as a fallback.
            return None

    def get_form(self):
        try:
            channels = self._channels()
        except Exception:
            channels = {}
        items = [
            {"title": name if ready else f"{name}（未开启「插件」通知）", "value": name}
            for name, (_, ready) in sorted(channels.items())
        ]
        if self._selected and self._selected not in channels:
            items.append({"title": self._selected + "（已停用或已删除）", "value": self._selected})
        controls = [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用 eD2k 通知"}},
            _root_editor(),
            {"component": "VTextField", "props": {
                "model": "extensions", "label": "生成 eD2k 的文件扩展名", "clearable": True,
                "prependInnerIcon": "mdi-file-cog-outline", "persistentHint": True,
                "hint": "用英文逗号分隔，例如 mp4, mkv, iso。可带前导点，不区分大小写；清空恢复默认视频格式。",
            }},
            {"component": "VSelect", "props": {
                "model": "notification", "label": "通知渠道", "items": items, "clearable": True,
                "hint": "所选渠道须启用「插件」通知。批量 Excel 可在查看数据中下载；支持附件的渠道还可直接接收。",
                "persistentHint": True,
            }},
        ]
        with self._state_lock:
            configured = self._root_config
        defaults = {"enabled": False, "notification": "", "extensions": _DEFAULT_EXTENSIONS,
                    **dict.fromkeys(_ROOT_FIELDS, "")}
        defaults.update(zip(_ROOT_FIELDS, configured))  # Prefill fields for legacy multiline settings.
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [control]}
                for control in controls
            ]}
        ]}], defaults

    def get_api(self):
        return [
            {"path": "/status", "endpoint": self.api_status, "methods": ["GET", "POST"], "auth": "bear"},
            {"path": "/browse", "endpoint": self.api_browse, "methods": ["POST"], "auth": "bear"},
            {"path": "/select_report", "endpoint": self.api_select_report, "methods": ["POST"], "auth": "bear"},
            {"path": "/generate", "endpoint": self.api_generate, "methods": ["POST"], "auth": "bear"},
            {"path": "/generate_batch", "endpoint": self.api_generate_batch, "methods": ["POST"], "auth": "bear"},
        ]

    def api_status(self, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            enabled, extensions = self._enabled, sorted(self._extensions)
        # video_extensions is the field used by the optional native file menu.
        return _result(True, "", enabled=enabled, video_extensions=extensions)

    def api_select_report(self, request: ReportChoice, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            selected, _ = self._report_choice
            if request.filename is not None:
                try:
                    validate_report(self.get_data_path(), request.filename)
                except (OSError, ValueError, RuntimeError):
                    return _result(False, "找不到这份报表。")
                selected = request.filename
            self._report_choice = (selected, request.page)
        return _result(True, "")

    def api_browse(self, request: Browse, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            if not self._enabled:
                return _result(False, "插件尚未启用。")
            try:
                path = checked_path(request.path, self._roots(), directory=True)
            except (ValueError, OSError, RuntimeError):
                return _result(False, "目录不可访问或不在允许范围内。")
            self._view = (path, request.page)
        return _result(True, "")

    def api_generate(self, request: Target, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            if not self._enabled:
                return _result(False, "插件尚未启用。")
            extensions = self._extensions
            if not matches_extension(request.path, extensions):
                return _result(False, "文件扩展名不在插件设置的允许列表中。")
            roots = self._roots()
            try:
                path = checked_path(request.path, roots, extensions=extensions)
            except (ValueError, OSError, RuntimeError):
                return _result(False, "只能处理允许目录内可读的普通本地文件。")
            return self._start_job(path, roots, batch=False)

    def api_generate_batch(self, request: Directory, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            if not self._enabled:
                return _result(False, "插件尚未启用。")
            roots = self._roots()
            try:
                path = checked_path(request.path, roots, directory=True)
            except (ValueError, OSError, RuntimeError):
                return _result(False, "目录不可访问或不在允许范围内。")
            return self._start_job(path, roots, batch=True)

    def _start_job(self, path, roots, *, batch):
        if not _JOB_LOCK.acquire(blocking=False):
            return _result(False, "已有 eD2k 任务在运行，请等完成后再试。")
        message = "正在读取当前目录，准备批量计算 eD2k。" if batch else "正在计算文件的 eD2k。"
        self._status = message
        try:
            started = _task_start()
            args = (path, roots, batch, self._selected, self._epoch, self._extensions, started)
            threading.Thread(target=self._generate, args=args, name="ed2k-file-notify", daemon=True).start()
        except (RuntimeError, OSError, OverflowError):
            _JOB_LOCK.release()
            self._status = "无法启动计算。"
            return _result(False, self._status)
        return _result(True, message)

    def _cancelled(self, epoch):
        with self._state_lock:
            return self._epoch != epoch or not self._enabled

    def _generate(self, path, roots, batch, selected, epoch, extensions, started):
        status = "任务未能完成。"
        report, saved, first = None, 0, None
        try:
            if batch:
                directory = checked_path(str(path), roots, directory=True)
                targets = [directory / name for _, name in _directory_entries(
                    directory, include_dirs=False, extensions=extensions)]
            else:
                targets = [path]
            if not targets:
                status = "当前目录没有匹配扩展名的文件（不包含子目录）。"
                return
            for index, target_path in enumerate(targets, 1):
                with self._state_lock:
                    if self._cancelled(epoch):
                        return
                    self._status = f"正在计算 {index}/{len(targets)}，已写入 Excel：{saved} 条。"
                try:
                    row = file_link(str(target_path), roots, cancelled=lambda: self._cancelled(epoch),
                                    extensions=extensions)
                except (OSError, ValueError, RuntimeError):
                    continue
                with self._state_lock:
                    if self._cancelled(epoch):
                        return
                    try:
                        if report is None:
                            report = Report(self.get_data_path(), started)
                        report.append(*row)
                    except Exception:
                        status = f"写入 Excel 失败，任务已停止。此前已保存 {saved} 条，未发送通知。"
                        return
                    saved += 1
                    first = first or row
                    self._status = f"已处理 {index}/{len(targets)}，已写入 Excel：{saved} 条。"
            if batch:
                status = f"批量完成：成功 {saved}，未生成 {len(targets) - saved}。"
            else:
                status = "已生成 eD2k 并保存 Excel。" if saved else "计算失败：文件无法完整读取或正在变化。"
            if not saved:
                return
            with self._state_lock:
                if self._cancelled(epoch):
                    return
                status = self._notify(selected, saved, first, report.path, status, batch)
        except DirectoryTooLarge:
            status = "目录条目过多，请进入更具体的子目录再批量生成。"
        except ImportError:
            status = f"当前环境缺少 MD4 支持，请检查 pycryptodome。已保存 {saved} 条。"
        except (OSError, ValueError, RuntimeError):
            status = f"当前任务无法继续。已保存 {saved} 条。"
        finally:
            with self._state_lock:
                if not self._cancelled(epoch):
                    self._status = status
                _JOB_LOCK.release()

    def _notify(self, selected, count, first, path, status, batch):
        target = self._active_channel(selected)
        if not target or not target[1]:
            return status + " 未配置可用通知渠道，可直接下载 Excel。"
        channel = target[0]
        text = status + " 可在插件的「查看数据」下载 Excel。"
        attachment = {}
        if count == 1:
            name, link = first
            text = (f"{status}\n" if batch else "") + f"文件名：{name}\neD2k：{link}"
        elif channel.name in _ATTACHMENT_CHANNELS:
            attachment = {"file_path": str(path), "file_name": path.name}
        else:
            status += " 所选渠道不支持附件，改发摘要。"
        try:
            self.post_message(channel=channel, source=selected, mtype=MessageType.Plugin,
                              title="eD2k 批量结果" if batch else "eD2k 链接已生成", text=text, parse_mode="plain",
                              save_history=False, **attachment)
        except Exception:
            return status + " 通知提交失败，仍可下载 Excel。"
        return status + f" 已向「{selected}」提交{' Excel 附件' if attachment else '通知'}，实际送达以渠道为准。"

    def get_page(self):
        with self._state_lock:
            enabled, view, status = self._enabled, self._view, self._status
            extensions, choice = self._extensions, self._report_choice
            roots = self._roots() if enabled else ()
        running = enabled and _JOB_LOCK.locked()
        return [
            _card("任务状态", "mdi-progress-clock", [
                {"component": "div", "props": {"class": "d-flex align-center flex-wrap ga-2 mb-2"}, "content": [
                    {"component": "VChip", "props": {"size": "small", "variant": "tonal",
                                                     "color": "warning" if running else "success" if enabled else "grey"},
                     "text": "计算中" if running else "已启用" if enabled else "未启用"},
                    _button("刷新计算状态", "status"),
                ]},
                {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "density": "compact"},
                 "text": status if enabled else "启用插件后可生成新报表；仍可下载已有报表。"},
            ]),
            _card("历史 Excel", "mdi-file-excel-outline", self._history(*choice)),
            _card("本地文件", "mdi-folder-open-outline", self._file_browser(roots, view, extensions, running))
            if enabled else _card("本地文件", "mdi-folder-open-outline", [{"component": "p", "text": "请先启用插件。"}]),
        ]

    def _history(self, selected, page):
        try:
            directory = self.get_data_path()
            names = report_names(directory)
        except (OSError, ValueError, RuntimeError):
            return [{"component": "p", "text": "报表目录暂不可读。"}]
        if not names:
            return [{"component": "p", "text": "还没有报表。生成第一个 eD2k 后，Excel 会自动出现在这里。"}]
        selected = selected if selected in names else names[0]
        pages = (len(names) + _REPORT_PAGE_SIZE - 1) // _REPORT_PAGE_SIZE
        page = min(page, pages)
        result = [{"component": "p", "props": {"class": "text-medium-emphasis mb-2"},
                   "text": f"共 {len(names)} 份 · 第 {page}/{pages} 页。选择报表后点击下载；运行中的任务可下载已写入的记录。"}]
        choices = []
        for filename in names[(page - 1) * _REPORT_PAGE_SIZE:page * _REPORT_PAGE_SIZE]:
            button = _button(filename, "select_report", filename=filename, page=page)
            button["props"].update({"size": "small", "aria-pressed": filename == selected,
                                    "prependIcon": "mdi-check" if filename == selected else "mdi-file-excel-outline"})
            if filename == selected:
                button["props"]["color"] = "primary"
            choices.append(button)
        result.append({"component": "div", "props": {"class": "d-flex flex-wrap"}, "content": choices})
        nav = []
        if page > 1:
            nav.append(_button("上一页报表", "select_report", page=page - 1))
        if page < pages:
            nav.append(_button("下一页报表", "select_report", page=page + 1))
        if nav:
            result.append({"component": "div", "content": nav})
        try:
            payload = b64encode(read_report(directory, selected)).decode("ascii")
        except (OSError, ValueError, RuntimeError):
            return result + [{"component": "p", "text": "所选报表暂不可下载，请刷新或选择其他报表。"}]
        return result + [
            {"component": "VDivider", "props": {"class": "my-3"}},
            {"component": "div", "props": {"class": "d-flex align-center flex-wrap ga-2"}, "content": [
                {"component": "a", "props": {
                    "href": f"data:{MIME};base64,{payload}", "download": selected,
                    "class": "v-btn v-btn--variant-tonal text-primary rounded px-4",
                }, "text": "下载所选 Excel"},
                {"component": "span", "props": {"class": "text-caption", "style": {"overflowWrap": "anywhere"}},
                 "text": selected},
            ]},
        ]

    def _file_browser(self, roots, view, extensions, running):
        if not roots:
            return [{"component": "p", "text": "没有可访问的目录，请检查插件设置和容器挂载。"}]
        result = [
            {"component": "p", "props": {"class": "text-medium-emphasis mb-2"},
             "text": "选择本地目录。仅显示符合设置扩展名的文件；批量处理不进入子目录。"},
            {"component": "div", "props": {"class": "d-flex flex-wrap"},
             "content": [_button(str(root), "browse", path=str(root)) for root in roots]},
        ]
        if not view:
            return result
        path, page = view
        try:
            path = checked_path(str(path), roots, directory=True)
            root = matching_root(path, roots)
            children = _directory_entries(path, include_dirs=True, extensions=extensions)
        except DirectoryTooLarge:
            return result + [{"component": "p", "text": "此目录过大；请配置更具体的子目录后再浏览。"}]
        except (ValueError, OSError, RuntimeError):
            return result + [{"component": "p", "text": "此目录暂不可访问。"}]
        pages = max(1, (len(children) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(page, pages)
        result.append({"component": "VDivider", "props": {"class": "my-3"}})
        result.append({"component": "p", "props": {"class": "text-body-2", "style": {"overflowWrap": "anywhere"}},
                       "text": f"{path} · 第 {page}/{pages} 页"})
        nav = []
        if path != root:
            nav.append(_button("上一级", "browse", path=str(path.parent)))
        file_count = sum(is_file for is_file, _ in children)
        if file_count:
            batch = _button(f"批量生成本目录 eD2k（{file_count} 个文件）", "generate_batch", path=str(path))
            batch["props"].update(color="primary", disabled=running)
            nav.append(batch)
        if page > 1:
            nav.append(_button("上一页", "browse", path=str(path), page=page - 1))
        if page < pages:
            nav.append(_button("下一页", "browse", path=str(path), page=page + 1))
        result.append({"component": "div", "props": {"class": "d-flex flex-wrap mb-2"}, "content": nav})
        if not children:
            result.append({"component": "p", "text": "当前目录没有子目录或匹配扩展名的文件。"})
        for is_file, name in children[(page - 1) * _PAGE_SIZE:page * _PAGE_SIZE]:
            child = str(path / name)
            if is_file:
                action = _button("生成 eD2k", "generate", storage="local", type="file", path=child)
                action["props"].update(disabled=running, size="small")
                result.append({"component": "div", "props": {"class": "d-flex flex-wrap align-center justify-space-between border-b py-1"}, "content": [
                    {"component": "span", "props": {"class": "text-body-2", "style": {"overflowWrap": "anywhere"}},
                     "text": name},
                    action,
                ]})
            else:
                result.append({"component": "div", "content": [_button("📁 " + name, "browse", path=child)]})
        return result
