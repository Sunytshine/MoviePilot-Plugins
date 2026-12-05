"""MoviePilot V3: generate eD2k for a video or a folder of videos."""
from __future__ import annotations

import os
import threading
from base64 import b64encode
from json import dumps
from pathlib import Path
from typing import Literal

from fastapi import Depends
from pydantic import BaseModel, Field

from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.schemas.types import MessageType, NotificationChannel
from app.sdk.services import NotificationHelper

from .hashing import VIDEO_EXTENSIONS, absolute_path, checked_path, file_link, is_video, matching_root
from .reports import MIME, make_report, report_filename, save_attachment

_JOB_LOCK = threading.Lock()
_API = "plugin/Ed2kFileNotify/"
_CHANNEL_NAMES = {
    "wechat": "Wechat", "wechatclawbot": "WechatClawBot", "telegram": "Telegram",
    "feishu": "Feishu", "slack": "Slack", "discord": "Discord", "dingtalk": "DingTalk",
    "synologychat": "SynologyChat", "vocechat": "VoceChat", "qqbot": "QQ",
    "webpush": "WebPush", "apppush": "AppPush",
}
_PAGE_SIZE = 30
_DIRECTORY_LIMIT = 30_000
_ROOT_FIELDS = tuple(f"local_root_{i}" for i in range(1, 9))
_ROOT_COUNT = "local_root_count"
_ROOT_KEYS_JS = dumps(_ROOT_FIELDS)
# Computed in MoviePilot FormRender; existing paths stay visible even if an older
# configuration did not save a row count, or has a blank slot between paths.
_COUNT_JS = (
    f"Math.max(1, Math.min({len(_ROOT_FIELDS)}, Math.floor(Number(model.{_ROOT_COUNT})) || 1), "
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
            f"model[keys[count - 1]] = ''; model.{_ROOT_COUNT} = Math.max(1, count - 1); }}"
        )
        rows.append({"component": "VSheet", "props": {
            "class": "d-flex align-center ga-2 pa-2 mb-2", "border": True, "rounded": "lg",
            **({"show": f"{_COUNT_JS} > {index}"} if index else {}),
        }, "content": [
            {"component": "VPathField", "props": {
                "model": key, "storage": "local", "class": "flex-grow-1", "style": {"minWidth": 0},
                "label": f"本地目录 {index + 1}", "placeholder": "/downloads" if index == 0 else "/mpdownloads",
                "appendInnerIcon": "mdi-folder-open-outline", "hideDetails": True,
            }},
            {"component": "VBtn", "props": {
                "type": "button", "variant": "tonal", "color": "error", "size": "small",
                "icon": "mdi-trash-can-outline", "title": f"删除本地目录 {index + 1}",
                "aria-label": f"删除本地目录 {index + 1}", "onClick": remove,
                **({"disabled": "{{ " + f"{_COUNT_JS} === 1 && !String(model.{key} || '').trim()" + " }}"}
                   if index == 0 else {}),
            }},
        ]})
    return {"component": "div", "content": [
        {"component": "h4", "text": "允许读取的本地目录"},
        {"component": "p", "props": {"class": "text-caption mt-1 mb-2"},
         "text": "可手填容器内的绝对路径，或点击输入框选择本地目录。最多 8 个，保存后生效。"},
        *rows,
        {"component": "VBtn", "props": {
            "type": "button", "variant": "tonal", "color": "info", "size": "small", "prependIcon": "mdi-plus",
            "disabled": "{{ " + f"{_COUNT_JS} >= {len(_ROOT_FIELDS)}" + " }}",
            "onClick": f"() => {{ model.{_ROOT_COUNT} = Math.min({len(_ROOT_FIELDS)}, {_COUNT_JS} + 1); }}",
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


def _directory_entries(path, *, include_dirs):
    children = []
    with os.scandir(path) as entries:
        for index, entry in enumerate(entries):
            if index >= _DIRECTORY_LIMIT:
                raise DirectoryTooLarge
            if entry.is_symlink():
                continue
            if include_dirs and entry.is_dir(follow_symlinks=False):
                children.append((False, entry.name))
            elif is_video(entry.name) and entry.is_file(follow_symlinks=False):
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


def _result(success, message, **data):
    return {"success": success, "message": message, "data": data}


def _button(label, endpoint, **params):
    return {
        "component": "VBtn", "props": {"variant": "tonal", "class": "ma-1"},
        "text": label, "events": {"click": {"api": _API + endpoint, "method": "POST", "params": params}},
    }


class Ed2kFileNotify(_PluginBase):
    plugin_name = "本地文件 eD2k 通知"
    plugin_desc = "为单个视频或当前目录批量生成 eD2k，支持 Excel 导出及通知附件。"
    plugin_icon = "mdi-link-variant"
    plugin_version = "1.2.1"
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
        self._selected = ""
        self._view = None
        self._last_report = None
        self._status = "尚未提交计算。"

    def init_plugin(self, config=None):
        config = config or {}
        with self._state_lock:
            self._epoch += 1
            self._enabled = config.get("enabled") is True
            self._root_config = _root_values(config)
            self._selected = str(config.get("notification") or "")
            self._view = None
            self._last_report = None
            self._status = "尚未提交计算。"

    def get_state(self):
        return self._enabled

    def stop_service(self):
        with self._state_lock:
            self._enabled = False
            self._epoch += 1
            self._last_report = None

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
            {"component": "VSelect", "props": {
                "model": "notification", "label": "通知渠道", "items": items, "clearable": True,
                "hint": "所选渠道须启用「插件」通知。批量 Excel 可在查看数据中下载；支持附件的渠道还可直接接收。",
                "persistentHint": True,
            }},
        ]
        with self._state_lock:
            configured = self._root_config
        defaults = {"enabled": False, "notification": "", _ROOT_COUNT: 1, **dict.fromkeys(_ROOT_FIELDS, "")}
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
            {"path": "/generate", "endpoint": self.api_generate, "methods": ["POST"], "auth": "bear"},
            {"path": "/generate_batch", "endpoint": self.api_generate_batch, "methods": ["POST"], "auth": "bear"},
        ]

    def api_status(self, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            enabled = self._enabled
        return _result(True, "", enabled=enabled, video_extensions=sorted(VIDEO_EXTENSIONS))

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
            if not is_video(request.path):
                return _result(False, "仅支持 MP4、MKV、TS 等视频文件，不支持字幕、压缩包或 STRM 文件。")
            selected, roots, epoch = self._selected, self._roots(), self._epoch
            target = self._active_channel(selected)
            if not target or not target[1]:
                return _result(False, "请先选择启用的通知渠道，并打开该渠道的「插件」通知。")
            try:
                path = checked_path(request.path, roots)
            except (ValueError, OSError, RuntimeError):
                return _result(False, "只能处理允许目录内可读的普通本地视频。")
            return self._start_job(self._generate, (str(path), roots, selected, epoch),
                                   "正在计算视频的 eD2k，大文件可能需要一些时间。")

    def api_generate_batch(self, request: Directory, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            if not self._enabled:
                return _result(False, "插件尚未启用。")
            roots = self._roots()
            try:
                path = checked_path(request.path, roots, directory=True)
            except (ValueError, OSError, RuntimeError):
                return _result(False, "目录不可访问或不在允许范围内。")
            return self._start_job(self._generate_batch, (str(path), roots, self._selected, self._epoch),
                                   "正在读取当前目录，准备批量计算 eD2k。")

    def _start_job(self, worker, args, message):
        if not _JOB_LOCK.acquire(blocking=False):
            return _result(False, "已有 eD2k 任务在运行，请等完成后再试。")
        self._status = message
        try:
            threading.Thread(target=worker, args=args, name="ed2k-file-notify", daemon=True).start()
        except RuntimeError:
            _JOB_LOCK.release()
            self._status = "无法启动计算。"
            return _result(False, self._status)
        return _result(True, message)

    def _cancelled(self, epoch):
        with self._state_lock:
            return self._epoch != epoch or not self._enabled

    def _generate(self, path, roots, selected, epoch):
        status = "计算失败：文件不存在、正在变化或无法完整读取。"
        try:
            name, link = file_link(path, roots, cancelled=lambda: self._cancelled(epoch))
            with self._state_lock:
                if self._cancelled(epoch):
                    return
                target = self._active_channel(selected)
                if not target or not target[1]:
                    status = "计算已完成，但所选通知渠道不可用，未发送。"
                else:
                    try:
                        self.post_message(
                            channel=target[0], source=selected, mtype=MessageType.Plugin,
                            title="eD2k 链接已生成", text=f"文件名：{name}\neD2k：{link}",
                            parse_mode="plain", save_history=False,
                        )
                        status = f"已提交给「{selected}」渠道；实际送达以渠道为准。"
                    except Exception:
                        status = "计算已完成，但提交通知失败。请核对 MoviePilot 通知配置。"
        except ImportError:
            status = "当前环境缺少 MD4 支持，请检查 MoviePilot 自带的 pycryptodome。"
        except (OSError, ValueError, RuntimeError, UnicodeError):
            pass
        finally:
            with self._state_lock:
                if not self._cancelled(epoch):
                    self._status = status
                _JOB_LOCK.release()

    def _generate_batch(self, path, roots, selected, epoch):
        status = "批量任务未能完成。"
        try:
            directory = checked_path(path, roots, directory=True)
            videos = _directory_entries(directory, include_dirs=False)
            if not videos:
                status = "当前目录没有可处理的视频（不包含子目录）。"
                return
            rows = []
            for index, (_, filename) in enumerate(videos, 1):
                with self._state_lock:
                    if self._cancelled(epoch):
                        return
                    self._status = f"正在批量计算：{index}/{len(videos)}，已生成 {len(rows)} 个。"
                try:
                    rows.append(file_link(str(directory / filename), roots, cancelled=lambda: self._cancelled(epoch)))
                except (OSError, ValueError, RuntimeError, UnicodeError):
                    if self._cancelled(epoch):
                        return
            status = f"批量完成：成功 {len(rows)}，未生成 {len(videos) - len(rows)}。"
            if not rows:
                return
            if self._cancelled(epoch):
                return
            try:
                payload = make_report(rows)
                filename = report_filename()
                url = f"data:{MIME};base64," + b64encode(payload).decode("ascii")
            except Exception:
                status += " Excel 生成失败，未提交通知。"
                return
            with self._state_lock:
                if self._cancelled(epoch):
                    return
                self._last_report = (directory, filename, url)
                status = self._notify_batch(selected, rows, filename, payload, status)
        except DirectoryTooLarge:
            status = "目录条目过多，请进入更具体的子目录再批量生成。"
        except ImportError:
            status = "当前环境缺少 MD4 支持，请检查 MoviePilot 自带的 pycryptodome。"
        except (OSError, ValueError, RuntimeError):
            status = "当前目录无法读取，未执行批量计算。"
        finally:
            with self._state_lock:
                if not self._cancelled(epoch):
                    self._status = status
                _JOB_LOCK.release()

    def _notify_batch(self, selected, rows, filename, payload, status):
        target = self._active_channel(selected)
        if not target or not target[1]:
            return status + " 未配置可用通知渠道，可直接下载 Excel。"
        channel = target[0]
        text = status + " 可在插件的「查看数据」下载 Excel。"
        attachment = {}
        if len(rows) == 1:
            name, link = rows[0]
            text = f"{status}\n文件名：{name}\neD2k：{link}"
        elif channel.name in _ATTACHMENT_CHANNELS:
            try:
                attachment = {"file_path": str(save_attachment(self.get_data_path(), filename, payload)),
                              "file_name": filename}
            except (OSError, ValueError, RuntimeError):
                status += " 无法暂存通知附件，改发摘要。"
        else:
            status += " 所选渠道不支持附件，改发摘要。"
        try:
            self.post_message(channel=channel, source=selected, mtype=MessageType.Plugin,
                              title="视频 eD2k 批量结果", text=text, parse_mode="plain",
                              save_history=False, **attachment)
        except Exception:
            return status + " 通知提交失败，仍可下载 Excel。"
        return status + f" 已向「{selected}」提交{' Excel 附件' if attachment else '通知'}，实际送达以渠道为准。"

    def get_page(self):
        with self._state_lock:
            enabled, view, status, report = self._enabled, self._view, self._status, self._last_report
            roots = self._roots() if enabled else ()
        result = [
            {"component": "p", "text": "打开目录后，选择视频并生成。这里只显示目录和视频文件；文件不会被上传、移动或删除。"},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "class": "my-2"},
             "text": status if enabled else "请先在插件设置中启用。"},
        ]
        if not enabled:
            return result
        result.append(_button("刷新计算状态", "status"))
        if report:
            directory, filename, url = report
            result.append({"component": "div", "props": {"class": "my-2"}, "content": [
                {"component": "a", "props": {"href": url, "download": filename}, "text": "下载最近一次批量 Excel"},
                {"component": "span", "props": {"class": "ml-2 text-caption"}, "text": str(directory)},
            ]})
        if not roots:
            return result + [{"component": "p", "text": "没有可访问的目录，请检查插件设置和容器挂载。"}]
        result.append({"component": "div", "content": [_button(str(root), "browse", path=str(root)) for root in roots]})
        if not view:
            return result
        path, page = view
        try:
            path = checked_path(str(path), roots, directory=True)
            root = matching_root(path, roots)
            children = _directory_entries(path, include_dirs=True)
        except DirectoryTooLarge:
            return result + [{"component": "p", "text": "此目录过大；请配置更具体的子目录后再浏览。"}]
        except (ValueError, OSError, RuntimeError):
            return result + [{"component": "p", "text": "此目录暂不可访问。"}]
        pages = max(1, (len(children) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(page, pages)
        result.append({"component": "p", "text": f"{path} · {page}/{pages}"})
        nav = []
        if path != root:
            nav.append(_button("上一级", "browse", path=str(path.parent)))
        video_count = sum(is_file for is_file, _ in children)
        if video_count:
            batch = _button(f"批量生成本目录 eD2k（{video_count} 个视频）", "generate_batch", path=str(path))
            batch["props"].update(color="primary", disabled=_JOB_LOCK.locked())
            nav.append(batch)
        if page > 1:
            nav.append(_button("上一页", "browse", path=str(path), page=page - 1))
        if page < pages:
            nav.append(_button("下一页", "browse", path=str(path), page=page + 1))
        result.append({"component": "div", "content": nav})
        for is_file, name in children[(page - 1) * _PAGE_SIZE:page * _PAGE_SIZE]:
            child = str(path / name)
            if is_file:
                result.append({"component": "div", "content": [
                    {"component": "span", "text": name},
                    _button("生成 eD2k 并通知", "generate", storage="local", type="file", path=child),
                ]})
            else:
                result.append({"component": "div", "content": [_button("📁 " + name, "browse", path=child)]})
        return result
