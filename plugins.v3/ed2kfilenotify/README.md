# 本地文件 eD2k 通知 · v1.2.1

独立的 MoviePilot V3 插件。可选择一个本地视频生成 eD2k，也可批量处理当前目录并导出 Excel。不会上传、移动或删除视频，不调用 Windows EXE。通知请求交给 MoviePilot，是否送达以渠道为准。

## 从插件市场安装

在 MoviePilot V3.2.6 或更新的 V3 版本中，将 `https://github.com/Sunytshine/MoviePilot-Plugins` 加入插件仓库，刷新插件市场，然后搜索并安装「本地文件 eD2k 通知」。

如已有独立 ZIP，也可解压到容器可见的目录，将包含 `package.v3.json` 和 `plugins.v3/` 的目录加入 `PLUGIN_LOCAL_REPO_PATHS`，再从本地来源安装。

## 使用

1. 插件设置中勾选启用。「允许读取的本地目录」默认显示一行，可手填容器内的绝对路径，或点击输入框打开 MoviePilot 本地目录树。点「添加目录」逐行增加（最多 8 个），点行末的垃圾桶移除该配置。已保存的路径会自动带入；添加和删除均在保存后生效，不会删除磁盘上的目录或视频。
2. 可同时填写 `/mpdownloads`、`/downloads` 或其他实际挂载的路径。以 Compose 的 `volumes` 冒号右侧为准，`/mpdownloads` 和 `/mp-downloads` 不同。禁止选择文件系统根目录，也不要选择配置目录。
3. 打开插件「查看数据」，进入目录，在视频名后点「生成 eD2k 并通知」，或点击「批量生成本目录 eD2k」。批量覆盖当前目录的所有页，不进入子目录。点「刷新计算状态」可查看进度、成功数和未生成数；部分视频读取失败不会阻止其他结果导出。

## 批量 Excel 和通知

- 批量完成后，点击「下载最近一次批量 Excel」。表格只包含文件名和 eD2k 链接，不含完整路径。数据页保留本次运行中最近一份成功导出的结果；重启或重新保存设置后需重新生成。
- 发通知前，在设置中按名称选择渠道，并在该渠道启用「插件」通知。批量成功 1 个时发文字；成功多个时，Telegram、飞书、Slack、Discord、微信 ClawBot 可按 MoviePilot 的配置接收 `.xlsx` 附件。其他渠道只发摘要，Excel 仍可下载；未选渠道也能批量导出。
- 通知附件会暂存在 `/config/plugins/Ed2kFileNotify/ed2k-reports/`，供 MoviePilot 的发送队列读取。下次暂存附件时会清理超过 24 小时的旧附件；不上传视频本身。

仅管理员可操作。按扩展名识别普通本地视频（如 MP4、MKV、AVI、MOV、TS、M2TS、WEBM，大小写均可）。字幕、图片、压缩包和 `.strm` 不会显示为可计算文件；目录、符号链接和云盘条目不能生成。正在写入或计算中被替换的文件不会发送结果。每次计算只读一个文件；大文件耗时取决于实际读盘速度。当前 MoviePilot V3 自带 `pycryptodome`，供未启用系统 MD4 的环境使用。

## 可选：添加到原生文件管理的「⋯」

MoviePilot V3 的插件 SDK 目前没有提供文件行菜单注册点。**只安装插件不会改文件管理的「⋯」。** [FileList-ed2k.patch](optional-frontend/FileList-ed2k.patch) 是单独的宿主前端源码补丁，基线是 `jxxghp/MoviePilot-Frontend` 的 V3 提交 `850313a772e36d7545ab171db24dc2730eb8d04a`。不建议在已构建的 JavaScript 上直接替换字符串。

在匹配的前端源码仓库运行：

```sh
git apply --check /path/to/FileList-ed2k.patch
git apply /path/to/FileList-ed2k.patch
yarn install --frozen-lockfile
yarn build
```

按你的部署方式发布前端构建产物后，管理员刷新文件管理页面。搭配已启用的 v1.1.0 插件时，本地视频的「⋯」才会显示「生成 eD2k 并通知」；前端原生卡片菜单也用同一规则。若仍在使用旧补丁，后端会拒绝非视频；想让旧菜单也隐藏非视频，请重新应用本版补丁并构建前端。其他 V3 构建若补丁不匹配，请使用插件页入口，不要强行应用。
