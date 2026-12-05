# 本地文件 eD2k 通知 · v1.1.0

独立的 MoviePilot V3 插件。只在你选中本地视频时计算 eD2k，通知正文只有文件名和 eD2k 链接。不会上传、移动或删除文件，不调用 Windows EXE，不保存链接历史。通知请求交给 MoviePilot，是否送达以渠道为准。

## 从插件市场安装

在 MoviePilot V3.2.6 或更新的 V3 版本中，将 `https://github.com/Sunytshine/MoviePilot-Plugins` 加入插件仓库，刷新插件市场，然后搜索并安装「本地文件 eD2k 通知」。

如已有独立 ZIP，也可解压到容器可见的目录，将包含 `package.v3.json` 和 `plugins.v3/` 的目录加入 `PLUGIN_LOCAL_REPO_PATHS`，再从本地来源安装。

## 使用

1. 插件设置中勾选启用。在「允许读取的本地目录」手填容器内的绝对路径，或点击输入框打开 MoviePilot 本地目录树。每格一个，最多 8 个；填入第二个目录后会继续显示后续输入框。旧版的多行路径会自动填入，清空某个输入框后保存即可移除该目录。
2. 如果容器内 `/mpdownloads` 或 `/downloads` 存在且可读，设置页会显示对应的「添加」按钮，可以两项都加。看不到时先检查 MoviePilot 容器的 `volumes` 和读取权限；按冒号右边的容器路径填写，`/mpdownloads` 和 `/mp-downloads` 是不同路径。禁止选择文件系统根目录，也不要选择配置目录。
3. 按名称选择通知渠道，在该渠道启用「插件」类通知后保存。未选或失效时不会改发给其他渠道。打开插件「查看数据」，进入目录，在视频名后点「生成 eD2k 并通知」。大文件会在后台分块读取；点「刷新计算状态」可查看结果。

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
