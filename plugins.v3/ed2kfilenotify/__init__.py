"""MoviePilot V3: generate a selected local file's eD2k and send a notification."""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Literal

from fastapi import Depends
from pydantic import BaseModel, Field

from app.api.dependencies.auth import get_current_active_superuser
from app.plugins import _PluginBase
from app.schemas.types import MessageType, NotificationChannel
from app.sdk.services import NotificationHelper

from .hashing import absolute_path, checked_path, file_link, matching_root

_JOB_LOCK = threading.Lock()
_API = "plugin/Ed2kFileNotify/"
_CHANNEL_NAMES = {
    "wechat": "Wechat", "wechatclawbot": "WechatClawBot", "telegram": "Telegram",
    "feishu": "Feishu", "slack": "Slack", "discord": "Discord", "dingtalk": "DingTalk",
    "synologychat": "SynologyChat", "vocechat": "VoceChat", "qqbot": "QQ",
    "webpush": "WebPush", "apppush": "AppPush",
}
_PAGE_SIZE = 30


class Target(BaseModel):
    storage: Literal["local"]
    type: Literal["file"]
    path: str = Field(min_length=1, max_length=4096)


class Browse(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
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
    plugin_desc = "为选定的本地文件生成 eD2k，发到选定的 MoviePilot 通知渠道。"
    plugin_icon = "mdi-link-variant"
    plugin_version = "1.0.0"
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
        self._root_config = ""
        self._selected = ""
        self._view = None
        self._status = "尚未提交计算。"

    def init_plugin(self, config=None):
        config = config or {}
        with self._state_lock:
            self._epoch += 1
            self._enabled = config.get("enabled") is True
            self._root_config = str(config.get("roots") or "")
            self._selected = str(config.get("notification") or "")
            self._view = None
            self._status = "尚未提交计算。"

    def get_state(self):
        return self._enabled

    def stop_service(self):
        with self._state_lock:
            self._enabled = False
            self._epoch += 1

    def _roots(self):
        result = []
        for line in self._root_config.splitlines()[:8]:
            if not line.strip():
                continue
            try:
                path = absolute_path(line.strip())
                if path == path.parent or path.resolve(strict=True) != path or not path.is_dir():
                    continue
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
            {"component": "VTextarea", "props": {
                "model": "roots", "label": "允许读取的本地目录", "rows": 3, "placeholder": "/mp-downloads",
                "hint": "填 MoviePilot 容器内的绝对路径，每行一个，最多 8 个。不允许文件系统根目录。",
                "persistentHint": True,
            }},
            {"component": "VSelect", "props": {
                "model": "notification", "label": "通知渠道", "items": items, "clearable": True,
                "hint": "按 MoviePilot 渠道名称选择。要开启该渠道的「插件」通知；未选或不可用时不会发送。",
                "persistentHint": True,
            }},
        ]
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [control]}
                for control in controls
            ]}
        ]}], {"enabled": False, "roots": "", "notification": ""}

    def get_api(self):
        return [
            {"path": "/status", "endpoint": self.api_status, "methods": ["GET", "POST"], "auth": "bear"},
            {"path": "/browse", "endpoint": self.api_browse, "methods": ["POST"], "auth": "bear"},
            {"path": "/generate", "endpoint": self.api_generate, "methods": ["POST"], "auth": "bear"},
        ]

    def api_status(self, _=Depends(get_current_active_superuser)):
        with self._state_lock:
            enabled = self._enabled
        return _result(True, "", enabled=enabled)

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
            selected, roots, epoch = self._selected, self._roots(), self._epoch
            target = self._active_channel(selected)
            if not target or not target[1]:
                return _result(False, "请先选择启用的通知渠道，并打开该渠道的「插件」通知。")
            try:
                path = checked_path(request.path, roots)
            except (ValueError, OSError, RuntimeError):
                return _result(False, "只能处理允许目录内可读的普通本地文件。")
            if not _JOB_LOCK.acquire(blocking=False):
                return _result(False, "正在计算另一个文件，请等完成后再试。")
            self._status = "正在计算 eD2k，大文件可能需要一些时间。"
            try:
                threading.Thread(target=self._generate, args=(str(path), roots, selected, epoch),
                                 name="ed2k-file-notify", daemon=True).start()
            except RuntimeError:
                _JOB_LOCK.release()
                self._status = "无法启动计算。"
                return _result(False, self._status)
        return _result(True, "已提交 eD2k 计算，完成后交给所选通知渠道发送。")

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

    def get_page(self):
        with self._state_lock:
            enabled, view, status = self._enabled, self._view, self._status
            roots = self._roots() if enabled else ()
        result = [
            {"component": "p", "text": "在下面打开目录，点击文件名并生成。文件不会被上传、移动或删除。"},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "class": "my-2"},
             "text": status if enabled else "请先在插件设置中启用。"},
        ]
        if not enabled:
            return result
        result.append(_button("刷新计算状态", "status"))
        if not roots:
            return result + [{"component": "p", "text": "没有可访问的目录，请检查插件设置和容器挂载。"}]
        result.append({"component": "div", "content": [_button(str(root), "browse", path=str(root)) for root in roots]})
        if not view:
            return result
        path, page = view
        try:
            path = checked_path(str(path), roots, directory=True)
            root = matching_root(path, roots)
            children = []
            with os.scandir(path) as entries:
                for index, entry in enumerate(entries):
                    if index >= 30000:
                        result.append({"component": "p", "text": "此目录过大；请配置更具体的子目录后再浏览。"})
                        return result
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        children.append((False, entry.name))
                    elif entry.is_file(follow_symlinks=False):
                        children.append((True, entry.name))
            children.sort(key=lambda item: (item[0], item[1].casefold(), item[1]))
        except (ValueError, OSError, RuntimeError):
            return result + [{"component": "p", "text": "此目录暂不可访问。"}]
        pages = max(1, (len(children) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(page, pages)
        result.append({"component": "p", "text": f"{path} · {page}/{pages}"})
        nav = []
        if path != root:
            nav.append(_button("上一级", "browse", path=str(path.parent)))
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
