# MoviePilot V3 自用插件集合

由大水群大佬们及个人ai维护的 MoviePilot V3 插件仓库，采用 `plugins.v3/ + package.v3.json` 标准结构。

## 添加到 MoviePilot

在 MoviePilot V3 的插件市场设置中添加：

```text
https://github.com/Sunytshine/MoviePilot-Plugins
```

或在 Docker Compose 中设置：

```yaml
environment:
  PLUGIN_MARKET: https://github.com/Sunytshine/MoviePilot-Plugins
```

如果还要保留其他插件市场，多个地址按 MoviePilot 当前版本要求使用英文逗号分隔。

## 插件列表

| 插件 | 版本 | 说明 |
| --- | --- | --- |
| [自定义网站自动登录](plugins.v3/customsitelogin) | v1.8.3 | 色花堂多账号、Chiphell 奖励核验、颠影签到与转盘 |
| [成人电影刮削整理](plugins.v3/javorganizer) | v1.0.6 | qB 本地或 115 入库、独立浏览 115 目录、可选 ThePornDB 数据源 |

## 目录结构

```text
MoviePilot-Plugins/
├── package.v3.json
└── plugins.v3/
    ├── customsitelogin/
    │   ├── __init__.py
    │   ├── pyproject.toml
    │   ├── README.md
    │   └── models/
    └── javorganizer/
        ├── __init__.py
        ├── README.md
        └── scrapers/
```

刷新插件市场后直接安装或升级“自定义网站自动登录”，以后无需再下载 ZIP 或配置
`PLUGIN_LOCAL_REPO_PATHS`。私密 Cookie、UID 和 CookieCloud 凭据只保存在用户自己的
`/config/plugins/CustomSiteLogin/sources.json`，不会进入本仓库或普通插件配置。

v1.8.0 已修复 MoviePilot 自带 `numpy 2.5.2` 与旧版精确依赖要求的冲突；不要在容器中
手工修改 `/opt/venv`。插件“查看数据”窗口内置精简部署帮助，命令块可直接选择复制。

本仓库不保存 Cookie、UID、CookieCloud KEY/密码、通知 Token、执行历史、检查点、数据库
或本机绝对路径。安装后请使用自己的凭据，禁止上传或分享 `sources.json`。

安装「成人电影刮削整理」后，先按 [JavOrganizer 安装与配置说明](plugins.v3/javorganizer/README.md)
填写路径，并用测试目录试跑，再开启 115 监控或其他自动化。
