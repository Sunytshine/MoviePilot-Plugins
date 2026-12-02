# JavOrganizer 1.2.1

基于 [wei9527633/JavOrganizer](https://github.com/wei9527633/MoviePilot-Plugins) 的 MoviePilot V3 插件。保留 qB、115 转存、多源刮削、AI 翻译、字幕、NFO、封面和 Emby 联动。

## 本版设置

- 「基础设置」的 **115 默认上传目录** 下拉仅有 `/云下载`。影片默认归档为 `/云下载/{{ category }}/{{ number }}`。
- 「命名与分类」可编辑 Jinja2 目录、视频、后缀和 NFO 标题模板。支持 `split` 过滤器、自定义分类正则、分类名称、马赛克/字幕/分辨率字段。目录模板只接受相对路径，非法文件名字符会被替换。
- 「刮削与翻译」填写并保存 AI API Key 后，点击 **读取当前 AI 模型列表**，选择接口返回的模型并再次保存。支持 Gemini 与 OpenAI 兼容接口；免费 Google 翻译和关闭翻译不提供模型列表。
- 同一页可以分别启用 **ThePornDB 备用刮削** 和 **FC2 官方备用刮削**。普通来源全部无结果时，FC2 番号依次尝试 FC2 官方站与 ThePornDB；其他番号只尝试 ThePornDB。ThePornDB 需要填写 API Key，留空会跳过；Key 只用于发往 `api.theporndb.net` 的 Bearer 请求。FC2 官方站无需 API Key，可读取标题、简介、发行日期、时长、评分、封面和剧照。已有缓存可用手动重刮刷新。

默认视频文件名由 `{{ number }}` 和 `{{ subtitle }}{{ mosaic }}{{ resolution }}` 组成。默认分类包括 LTX、日本有码、日本无码、素人、FC2、国产、欧美及未知。可用变量与示例在插件的「命名与分类」设置页查看。多分集文件会保留分集后缀。

先用手动工具的「测试番号刮削与翻译」核对目标路径和元数据，再启用自动整理。若监控目录也设为 `/云下载`，默认两级分类目录不会重新进入监控候选；复制模式下产生的目标文件也会记录为已处理。

运行依赖由 MoviePilot V3 提供，包括 Jinja2、requests、BeautifulSoup、Pillow、Google GenAI 与 OpenAI SDK。API Key 不应提交到插件仓库。
