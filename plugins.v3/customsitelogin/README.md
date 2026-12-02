# 自定义网站自动登录

MoviePilot V3 插件：管理色花堂多账号、Chiphell 每日奖励和颠影签到/转盘。

## v1.8.3

- Chiphell：登录只代表 Cookie 和 UID 通过；当天的每日登录规则记录与同一时点的邪恶指数 +1 流水都匹配，才算奖励到账。余额的跨日差额不作为奖励证据。到「查看数据 → Chiphell → 查看记录 → 详情」核对站内最近奖励时间和未确认原因。
- 颠影：MP 来源同时支持本地和远程 CookieCloud。本地模式重读最新快照，远程模式按 MP 的地址及加密配置下载。Cookie 必须包含适用于 m.dian115.com 的 portal_token；相同的无效凭据不会重复试。若未找到，请在已登录的浏览器里同步该站点后再检查，或继续使用手动 Cookie。

## v1.8.2

在「查看数据 → Chiphell → 从个人主页读取 UID」，可以用已保存的 Cookie 来源查询当前账号的 UID。插件会对照资料页与登录账号，已有绑定但不一致时会提示。查询不会更新凭据、修改绑定或提交签到。

首次使用手动 Cookie 时，可以先不填 UID；读取后，回到插件设置填入 UID 并保存，无需再粘贴同一份 Cookie。未绑定 UID 的手动模式不会安排自动任务。

## v1.8.1

- Chiphell 默认读取 MoviePilot CookieCloud。已手动选择 Cookie 的用户可以在插件设置中切换来源。
- 首次登录成功后自动绑定站点返回的 UID。已有绑定时，只有同 UID 的新 Cookie 登录成功后才会替换插件中的旧 CookieCloud 凭据。
- 「查看数据 → Chiphell → 查看记录」区分快照缺少登录 Cookie、站点未确认登录和 UID 不匹配。CookieCloud 显示可解密只表示快照可读。

## v1.8.0

- 修复安装时 `numpy 当前为 2.5.2，插件要求 ==2.5.4` 的主程序依赖冲突。
- 依赖要求改为兼容 MoviePilot V3 的范围：`numpy>=2.5,<3`，不再强制覆盖宿主版本。
- “查看数据”窗口加入精简的安装、升级和备份帮助；命令块可直接选择复制。
- 插件市场元数据增加 README 地址，可从插件详情直接查看本说明。

## 快速安装

插件库地址：

```text
https://github.com/Sunytshine/MoviePilot-Plugins
```

Docker Compose：

```yaml
environment:
  PLUGIN_MARKET: https://github.com/Sunytshine/MoviePilot-Plugins
  COOKIECLOUD_ENABLE_LOCAL: "true"
```

重新创建容器：

```bash
docker compose up -d --force-recreate moviepilot
```

然后在 MoviePilot 插件市场刷新并安装“自定义网站自动登录”。以后升级只需刷新插件市场，
不再下载 ZIP，也不需要 `PLUGIN_LOCAL_REPO_PATHS`。

要求：MoviePilot `>=3.2.6,<4`、Linux x64。插件依赖由 MoviePilot V3 安装流程处理，禁止向
`/opt/venv` 手工执行 `pip install` 或强制升级 `numpy`。

## 解决 numpy 安装冲突

旧版把 `numpy` 精确锁定为 `2.5.4`，而 MoviePilot 当前主程序使用 `2.5.2`。MoviePilot 为保护
共享运行环境会拒绝覆盖主程序依赖，因此出现报错是依赖门禁正常工作，不是 Docker 权限问题。

处理方法：

1. 刷新插件市场，确认待安装版本是 `v1.8.0` 或更高；
2. 重新点击安装或升级；
3. 如果仍显示旧要求，重新创建 MoviePilot 容器后再次刷新插件市场；
4. 不要进入容器升级或降级 `numpy`。

## 升级前备份

先关闭插件总开关，再执行：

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

`sources.json` 包含 Cookie，禁止上传或分享。

## 凭据目录

当前私密凭据位置：

```text
/config/plugins/CustomSiteLogin/sources.json
```

如需沿用已有凭据，先关闭插件并备份，再手动将 `sources.json` 放到上述位置。

## 首次配置

1. 首次打开设置时先关闭总开关；
2. 选择要执行的网站；
3. 填写自己的凭据并保存；
4. 确认账号状态正常后开启总开关和通知。

站点规则：

- 色花堂：只使用手动 UID/Cookie，支持多个账号；Cookie 需包含匹配的 `*_saltkey` 和 `*_auth`。
- Chiphell：默认使用 MP CookieCloud，也可选手动 Cookie。首次配置可留空 UID；如浏览器里切换了账号，请在插件设置中填写新账号的数字 UID 并保存。
- 颠影：支持 MP CookieCloud 或手动 Cookie；手动 Cookie 必须包含 `portal_token`。

保存新凭据后，已启用的网站约 5 秒后执行一次。色花堂开启验证码签到时会继续签到；关闭时
只核验登录。Cookie 字段不会写入普通插件配置，也不会在页面、日志、通知或 API 中回显。

## 重试与通知

- Chiphell 和色花堂失败后按持久化冷却重试，每天最多 5 轮。
- 颠影转盘未满 20 次且仍可继续时，10 分钟后补跑；明确积分不足或达到次数后停止。
- Chiphell、颠影使用 MP 来源且 Cookie 缺失/失效时，会重读本地快照或下载远程 CookieCloud 一次，只对不同的凭据重新核验。
- 通知渠道在 MoviePilot“设定 → 通知”中创建；插件设置可选择一个或多个渠道名称。
- 色花堂同批多个账号合并为一条签到通知。

## 常见问题

- `manual cookie lacks a complete login session`：Cookie 缺少必需字段或复制了 `Set-Cookie`。
- `account_not_verified`：站点没有返回可核实的登录身份，可能是 Cookie 已过期或站点返回了异常页面。
- `uid_mismatch`：Chiphell 返回的账号不是当前绑定的 UID，插件不会采用这份 Cookie。若你有多个 Chiphell 账号，可预先填写目标 UID。
- `configured proxy missing`：站点启用了代理，但 MoviePilot 没有配置 `PROXY_HOST`。
- CookieCloud 有 Cookie 但显示未启用：还需在插件顶部选中网站并开启总开关。
- 保存后没有执行：确认总开关、网站选择和插件日志中的“保存后立即执行”。
- 通知日志显示已提交但没收到：检查通知渠道是否启用并允许“站点”消息类型。

## 安全与回退

插件数据目录权限为 `700`，`sources.json` 权限为 `600`。仓库和分享包不得包含真实 Cookie、
UID、CookieCloud 密钥、通知 Token、执行历史或数据库。

回退前先关闭插件，再从插件市场安装目标版本并按需恢复备份。

## 免责声明

仅供个人账号自动化管理和学习使用。请遵守目标站点规则并自行承担使用风险。
