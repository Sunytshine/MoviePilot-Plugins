# JavOrganizer · 成人电影刮削整理

MoviePilot V3 插件，支持 qB 本地入口、115 转存整理、多源元数据、字幕和封面角标。OneSTRM、Emby 与 M-Team 可按需启用。

## 安装

将 `https://github.com/Sunytshine/MoviePilot-Plugins` 加入 MoviePilot V3 的插件仓库。刷新插件市场，搜索「成人电影刮削整理」并安装。已有本仓库无需重复添加，也不需要解压 ZIP 或编辑 Compose。

## 首次配置

1. 在 MoviePilot「设定 → 存储」配置并验证 `u115`。保持插件关闭，先填写专用的 qB 下载目录、115 监控目录和目标目录。路径使用 MoviePilot 容器内路径，目标目录不要放在监控目录下。
2. 需要 115 转存时，再开启监控；建议用测试目录和一份备份文件验收。初始模式为「复制」，不会清理源空目录。115 Cookie 不是必填；填写后可使用生活事件检测，不填仍可定时扫描。
3. 确认路径及分流规则后再启用插件。M-Team 批量下载、qB 自动清理、Emby 自动刷新均默认关闭；开启 qB 自动清理后会删除匹配的种子**及对应本地文件**。
4. 翻译、OneSTRM、Emby 按需配置。AI 翻译会将标题、简介等元数据发送给所选服务。使用 OneSTRM 时填入自己的 Webhook，确认双方容器的媒体路径能对应；需要镜像写入时再打开「镜像写入本地媒体库」。

## 字体与凭据

- GitHub 版不附带原包中未核实再分发许可的字体。可使用容器系统字体，或将自己有权使用的字体放到 `/config/plugins/JavOrganizer/fonts/` 后选择「自定义字体」。卡片预览使用预设字体，不读取自定义文件路径。
- 只在自己的 MoviePilot 中填写 Cookie、API Key 和 Webhook。不要分享 MoviePilot 数据库、插件配置或 `/config/plugins/JavOrganizer/` 下的历史数据库。
- 若容器没有可显示中文的字体，请配置合法的中文字体后再开启封面角标。使用此插件须遵守各站与下载器的使用规则。
