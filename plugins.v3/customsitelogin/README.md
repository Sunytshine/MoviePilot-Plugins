# 自定义网站自动登录

MoviePilot V3 插件，集中管理以下站点：

- 色花堂：仅使用手动 UID/Cookie，支持多个独立账号、登录核验和验证码签到。
- Chiphell：支持 MP CookieCloud 或手动 Cookie，核验每日登录奖励。
- 颠影：支持 MP CookieCloud 或手动 Cookie、普通/幸运签到以及每日转盘。

## v1.7.8

- 颠影转盘未满 20 次且属于可恢复状态时，10 分钟后自动补跑，当天最多补跑 20 轮。
- Chiphell、颠影在 MP Cookie 缺失或登录态失效时，即时下载一次 CookieCloud 最新快照并重试。
- 色花堂多账号分别保存凭据和历史，同批定时结果合并通知。
- 可以选择 MoviePilot 中已启用的通知渠道；留空时沿用 MP 默认广播规则。

## 安装

将本仓库地址加入 MoviePilot V3 的 `PLUGIN_MARKET`，在插件市场安装“自定义网站自动登录”。
本插件要求 MoviePilot `>=3.2.6,<4`，额外 Python 依赖由 V3 插件安装流程根据
`pyproject.toml` 处理。

首次安装时请保持插件总开关关闭，进入插件设置填写自己的 UID/Cookie，再选择需要执行
的站点并启用。不要导入或分享他人的 Cookie、CookieCloud 密钥或 `sources.json`。

## Cookie 规则

- 色花堂、Chiphell Cookie 必须包含匹配的一组 `*_saltkey` 与 `*_auth`。
- 颠影 Cookie 必须包含 `portal_token`。
- Chiphell、颠影选择 MP CookieCloud 时 UID 可以留空，首次登录成功后自动绑定。
- CookieCloud 即时同步只能下载服务器上已有的最新快照，不能强制浏览器扩展上传。

插件私密配置保存在 `/config/custom-site-login/sources.json`，不会提交到本仓库，也不会通过
插件 API 返回。

## 免责声明

仅供个人账号自动化管理和学习使用。站点规则、人机验证和接口可能变化；请遵守目标站点
规则，并自行承担使用风险。
