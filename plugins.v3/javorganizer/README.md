# JavOrganizer 1.2.5

基于 [wei9527633/JavOrganizer](https://github.com/wei9527633/MoviePilot-Plugins) 的 MoviePilot V3 插件。保留 qB、115 转存、多源刮削、AI 翻译、字幕、NFO、封面和 Emby 联动。

## 本版设置

- 「基础设置」的 **媒体库目录** 是整理后影片的根目录。可选择 `/云下载`，也可手动输入。使用本地入库时，请在「qB 与本地入库」选择本地存储，并填写 MoviePilot 能访问的绝对路径。
- 「命名与分类」可编辑 Jinja2 模板，并点击 **预览命名** 查看当前设置生成的路径。默认 FC2 和素人使用「分类/番号」，其他类型使用「分类/演员/番号」。没有演员时使用「未知演员」。设置了特征分流规则的影片会使用该规则指定的目标根目录。
- 「qB 与本地入库」可开启 **qB ED2K 收集**。保存后插件每两分钟检查一次 qB 的已完成任务，也可点 **立即扫描 ED2K**。点击 **下载 ED2K Excel** 导出已收集记录，第一列「番号」，第二列「ED2K」。下载后移动或删除原文件不会移除已有记录。Docker 部署时，请将 qB 的下载目录挂载进 MoviePilot，路径应与 qB API 返回的一致，并纳入「qB / 本地待整理目录」；插件需要读到视频文件才能计算链接。
- 「刮削与翻译」填写并保存 AI API Key 后，点击 **读取当前 AI 模型列表**，选择接口返回的模型并再次保存。支持 Gemini 与 OpenAI 兼容接口；免费 Google 翻译和关闭翻译不提供模型列表。
- 同一页可以分别启用 **ThePornDB 备用刮削** 和 **FC2 官方备用刮削**。普通来源全部无结果时，FC2 番号依次尝试 FC2 官方站与 ThePornDB；其他番号只尝试 ThePornDB。ThePornDB 需要填写 API Key，留空会跳过；Key 只用于发往 `api.theporndb.net` 的 Bearer 请求。FC2 官方站无需 API Key，可读取标题、简介、发行日期、时长、评分、封面和剧照。已有缓存可用手动重刮刷新。

默认视频文件名由 `{{ number }}` 和 `{{ subtitle }}{{ mosaic }}{{ resolution }}` 组成。默认分类包括 LTX、日本有码、日本无码、素人、FC2、国产、欧美及未知。可用变量与示例在插件的「命名与分类」设置页查看。多分集文件会保留分集后缀。

本版同步上游 1.2.4 的本地硬链接、移动和复制入库，本地扫描及滞留补救，BluRay/BDRip 番号识别、素人封面、海报 2:3 和馒头分页恢复与限流处理。可先用「测试番号刮削与翻译」核对路径和元数据，再启用自动整理。

运行依赖由 MoviePilot V3 提供，包括 Jinja2、requests、BeautifulSoup、Pillow、PyCryptodome、Google GenAI 与 OpenAI SDK。
