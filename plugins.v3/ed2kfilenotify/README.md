# 本地文件 eD2k 通知 · v1.3.0

独立的 MoviePilot V3 插件。为单个本地文件或整个当前目录生成 eD2k，边生成边保存 Excel，可下载历史记录并按需发送通知。不会上传、移动或删除源文件，不调用 Windows EXE。

## 从插件市场安装

在 MoviePilot V3.2.6 或更新的 V3 版本中，将 `https://github.com/Sunytshine/MoviePilot-Plugins` 加入插件仓库，刷新插件市场，然后搜索并安装「本地文件 eD2k 通知」。

如已有独立 ZIP，也可解压到容器可见的目录，将包含 `package.v3.json` 和 `plugins.v3/` 的目录加入 `PLUGIN_LOCAL_REPO_PATHS`，再从本地来源安装。

## 使用

1. 在插件设置中启用，手填或选择容器里的本地目录。没有配置时只显示一行，点「添加目录」每次增加一行，最多 8 个；已有路径会带入。容器路径以 Compose 的 `volumes` 冒号右侧为准。不要选择文件系统根目录或配置目录。
2. 「生成 eD2k 的文件扩展名」默认填入常见视频格式。需要其他格式时用英文逗号编辑，例如 `mp4, mkv, iso`；可带前导点，不区分大小写，清空恢复默认视频格式。
3. 打开「查看数据 → 本地文件」，进入目录，在文件名后点「生成 eD2k」，或点「批量生成本目录 eD2k」。批量覆盖当前目录的所有页，不进入子目录。点「刷新计算状态」查看进度和已写入的条数。

## 历史 Excel 和通知

- 每个任务（包括单文件）生成一份 Excel，按 MoviePilot 时区的任务开始时间命名，如 `ed2k-2026-12-06_21-23-39.xlsx`；同秒重名时自动加序号。首个链接生成后创建报表，随后每完成一个立即写入。只记录文件名和 eD2k，不包含源文件的完整路径。
- 在「查看数据 → 历史 Excel」选择报表，点「下载所选 Excel」。刷新后可下载运行中已保存的记录。文件保存在 `/config/plugins/Ed2kFileNotify/ed2k-reports/`，重启后仍在，插件不自动清理。
- 未选可用通知渠道也会保存 Excel。选好渠道并启用该渠道的「插件」通知后，成功一条发文件名和 eD2k；成功多条时，Telegram、飞书、Slack、Discord、微信 ClawBot 可接收 Excel 附件，其他渠道发摘要。是否实际送达以渠道为准。

仅管理员可操作。目录不是计算目标；符号链接和云盘条目不支持。未能完整读取或计算中被替换的文件会跳过。每次按顺序只读一个文件；大文件耗时取决于实际读盘速度。当前 MoviePilot V3 自带 `pycryptodome`，供未启用系统 MD4 的环境使用。

## 可选：添加到原生文件管理的「⋯」

MoviePilot V3 的插件 SDK 目前没有提供文件行菜单注册点。**只安装插件不会改文件管理的「⋯」。** [FileList-ed2k.patch](optional-frontend/FileList-ed2k.patch) 是单独的宿主前端源码补丁，基线是 `jxxghp/MoviePilot-Frontend` 的 V3 提交 `850313a772e36d7545ab171db24dc2730eb8d04a`。不建议在已构建的 JavaScript 上直接替换字符串。

在匹配的前端源码仓库运行：

```sh
git apply --check /path/to/FileList-ed2k.patch
git apply /path/to/FileList-ed2k.patch
yarn install --frozen-lockfile
yarn build
```

按你的部署方式发布前端构建产物后，管理员刷新文件管理页面。已有补丁会继续读取插件公布的扩展名列表，显示符合条件的文件菜单。其他 V3 构建若补丁不匹配，请使用插件页入口，不要强行应用。
