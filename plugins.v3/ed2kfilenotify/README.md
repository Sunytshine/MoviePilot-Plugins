# 本地文件 eD2k 通知 · v1.0.0

独立的 MoviePilot V3 插件。只在你选中文件时计算 eD2k，通知正文只有文件名和 eD2k 链接。不会上传、移动或删除文件，不调用 Windows EXE，不保存链接历史。通知请求交给 MoviePilot，是否送达以渠道为准。

## 从插件市场安装

在 MoviePilot V3.2.6 或更新的 V3 版本中，将 `https://github.com/Sunytshine/MoviePilot-Plugins` 加入插件仓库，刷新插件市场，然后搜索并安装「本地文件 eD2k 通知」。

如已有独立 ZIP，也可解压到容器可见的目录，将包含 `package.v3.json` 和 `plugins.v3/` 的目录加入 `PLUGIN_LOCAL_REPO_PATHS`，再从本地来源安装。

## 使用

1. 插件设置中勾选启用。填容器里的本地下载或媒体目录，例如 `/mp-downloads`，每行一个；不要填 `/` 或配置目录。按名称选择已在 MoviePilot 配置的通知渠道，并在该渠道启用「插件」类通知。留空或渠道失效时，不会改发给其他渠道。
2. 无需修改前端：打开插件「查看数据」，进入目录，在文件名后点击「生成 eD2k 并通知」。大文件会在后台分块读取；点「刷新计算状态」查看提交结果。

仅管理员可操作。支持普通本地文件（不限扩展名），不接受目录、符号链接或 MP 云盘条目。正在写入或计算中被替换的文件不会发送结果。每次计算只读一个文件；大文件耗时取决于实际读盘速度。当前 MoviePilot V3 自带 `pycryptodome`，供未启用系统 MD4 的环境使用。

## 可选：添加到原生文件管理的「⋯」

MoviePilot V3 的插件 SDK 目前没有提供文件行菜单注册点。**只安装插件不会改文件管理的「⋯」。** [FileList-ed2k.patch](optional-frontend/FileList-ed2k.patch) 是单独的宿主前端源码补丁，基线是 `jxxghp/MoviePilot-Frontend` 的 V3 提交 `850313a772e36d7545ab171db24dc2730eb8d04a`。不建议在已构建的 JavaScript 上直接替换字符串。

在匹配的前端源码仓库运行：

```sh
git apply --check /path/to/FileList-ed2k.patch
git apply /path/to/FileList-ed2k.patch
yarn install --frozen-lockfile
yarn build
```

按你的部署方式发布前端构建产物后，管理员刷新文件管理页面。在插件已启用时，桌面网页的本地文件「⋯」会显示「生成 eD2k 并通知」；前端原生卡片菜单也接入了同一动作。目录和云盘文件不显示。其他 V3 构建若补丁不匹配，请不要强行应用，仍可使用插件页入口。恢复官方前端即可移除菜单，不影响独立插件。
