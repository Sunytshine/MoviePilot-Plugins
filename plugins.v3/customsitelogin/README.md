# 自定义网站自动登录

MoviePilot V3 插件，集中管理以下站点：

- 色花堂：仅使用手动 UID/Cookie，支持多个独立账号、登录核验和验证码签到。
- Chiphell：支持 MP CookieCloud 或手动 Cookie，核验每日登录奖励。
- 颠影：支持 MP CookieCloud 或手动 Cookie、普通/幸运签到以及每日转盘。

## v1.7.9

- 私密 Cookie、UID 和 CookieCloud 凭据改存 MoviePilot 官方插件数据目录：
  `/config/plugins/CustomSiteLogin/sources.json`。
- 首次升级会验证并自动迁移旧的 `/config/custom-site-login/sources.json`；确认新文件内容一致
  后删除旧凭据文件，其他旧目录中的运行依赖和检查点不受影响。
- 增加插件库地址安装、升级、备份和安全检查说明，以后无需手工部署 ZIP。

## v1.7.8

- 颠影转盘未满 20 次且属于可恢复状态时，10 分钟后自动补跑，当天最多补跑 20 轮。
- Chiphell、颠影在 MP Cookie 缺失或登录态失效时，即时下载一次 CookieCloud 最新快照并重试。
- 色花堂多账号分别保存凭据和历史，同批定时结果合并通知。
- 可以选择 MoviePilot 中已启用的通知渠道；留空时沿用 MP 默认广播规则。

## 使用插件库安装（推荐）

插件库地址：

```text
https://github.com/Sunytshine/MoviePilot-Plugins
```

Docker Compose 中设置：

```yaml
environment:
  PLUGIN_MARKET: https://github.com/Sunytshine/MoviePilot-Plugins
```

如果还要保留其他插件市场，按当前 MoviePilot 版本要求使用英文逗号分隔多个地址。保存
Compose 后执行 `docker compose up -d --force-recreate`，进入 MoviePilot 插件市场刷新并安装
“自定义网站自动登录”。以后发布新版本时只需刷新插件市场并点击升级，不再下载 ZIP，也不再
配置 `PLUGIN_LOCAL_REPO_PATHS`。

本插件要求 MoviePilot `>=3.2.6,<4`。额外 Python 依赖由 V3 插件安装流程根据
`pyproject.toml` 自动处理，不要向 MoviePilot 的 `/opt/venv` 手工安装依赖。

首次安装时请保持插件总开关关闭，进入插件设置填写自己的 UID/Cookie，再选择需要执行
的站点并启用。不要导入或分享他人的 Cookie、CookieCloud 密钥或 `sources.json`。

## 升级前备份

先关闭插件总开关，再备份私密文件：

```bash
docker exec moviepilot sh -lc '
stamp=$(date +%Y%m%d-%H%M%S)
src=/config/plugins/CustomSiteLogin/sources.json
dst=/config/plugins/CustomSiteLogin/backup-$stamp
mkdir -p "$dst"
[ ! -f "$src" ] || cp -a "$src" "$dst/sources.json"
echo "$dst"
'
```

从 v1.7.8 或更早版本首次升级时，插件会把旧的
`/config/custom-site-login/sources.json` 自动迁移到新目录。如果新旧位置同时存在且内容
不同，插件优先使用新目录并在日志中提示人工核对，不会静默覆盖。

## Cookie 规则

- 色花堂、Chiphell Cookie 必须包含匹配的一组 `*_saltkey` 与 `*_auth`。
- 颠影 Cookie 必须包含 `portal_token`。
- Chiphell、颠影选择 MP CookieCloud 时 UID 可以留空，首次登录成功后自动绑定。
- CookieCloud 即时同步只能下载服务器上已有的最新快照，不能强制浏览器扩展上传。

插件私密配置保存在 `/config/plugins/CustomSiteLogin/sources.json`：目录权限为 `700`，文件
权限为 `600`。Cookie 不会写入普通插件配置、日志、通知或插件 API，也不会回显到设置页面。

## 安全与分享

本插件库只包含程序源码、图标、依赖声明和验证码识别模型，不应包含真实 Cookie、UID、
CookieCloud KEY/密码、通知 Token、Webhook、本机绝对路径、执行历史或数据库。分享前不要
复制以下文件：

```text
/config/plugins/CustomSiteLogin/sources.json
/config/custom-site-login/sources.json
```

如怀疑 Cookie 已泄露，应立即在对应网站退出全部会话或重新登录使旧 Cookie 失效，然后在
插件设置中更新凭据。仓库中的 `.gitignore` 已排除 `sources.json`、数据库、检查点和 Python
缓存，但发布前仍应再次进行敏感信息扫描。

## 回退

需要回退时先关闭插件，再从插件市场安装旧版本或恢复升级前备份。v1.7.9 之后的凭据文件位于
`/config/plugins/CustomSiteLogin/sources.json`；旧版如果只识别旧路径，可在确认权限为 `600`
后临时复制回 `/config/custom-site-login/sources.json`。不要删除 MoviePilot 数据库。

## 免责声明

仅供个人账号自动化管理和学习使用。站点规则、人机验证和接口可能变化；请遵守目标站点
规则，并自行承担使用风险。
