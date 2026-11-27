"""Safe notification-channel projections for the MoviePilot settings UI."""

TYPE_ENUM_NAMES = {
    'wechat': 'Wechat', 'feishu': 'Feishu',
    'wechatclawbot': 'WechatClawBot', 'telegram': 'Telegram',
    'slack': 'Slack', 'discord': 'Discord', 'dingtalk': 'DingTalk',
    'synologychat': 'SynologyChat', 'vocechat': 'VoceChat',
    'webpush': 'WebPush', 'apppush': 'AppPush', 'qqbot': 'QQ',
}

TYPE_LABELS = {
    'wechat': '微信', 'feishu': '飞书', 'wechatclawbot': '微信 ClawBot',
    'telegram': 'Telegram', 'slack': 'Slack', 'discord': 'Discord',
    'dingtalk': '钉钉', 'synologychat': 'SynologyChat',
    'vocechat': 'VoceChat', 'webpush': '浏览器推送',
    'apppush': 'App 推送', 'qqbot': 'QQ',
}


def _value(conf, name, default=None):
    if isinstance(conf, dict):
        return conf.get(name, default)
    return getattr(conf, name, default)


def selected_ids(value):
    """Normalize persisted multi-select values without accepting mappings."""
    if not isinstance(value, (list, tuple, set)):
        return []
    return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


def channel_key(conf):
    """Compatibility key for MP releases whose NotificationConf.id is ephemeral."""
    kind = str(_value(conf, 'type', '') or '').strip().lower()
    name = str(_value(conf, 'name', '') or '').strip()
    return 'channel:{}:{}'.format(kind, name) if kind and name else ''


def channel_options(configs):
    """Project enabled host configs to non-sensitive UI options."""
    result = []
    for conf in (configs or {}).values():
        name = str(_value(conf, 'name', '') or '').strip()
        kind = str(_value(conf, 'type', '') or '').strip().lower()
        selector = channel_key(conf)
        if not selector or not name or not _value(conf, 'enabled', False):
            continue
        if kind not in TYPE_ENUM_NAMES:
            continue
        result.append({
            'title': '{}（{}）'.format(name, TYPE_LABELS.get(kind, kind)),
            'value': selector,
        })
    return sorted(result, key=lambda item: item['title'].casefold())


def resolve_targets(configs, wanted_ids):
    """Resolve stable IDs to current names/types; names may change over time."""
    wanted = set(selected_ids(wanted_ids))
    targets = []
    found = set()
    for conf in (configs or {}).values():
        conf_id = str(_value(conf, 'id', '') or '').strip()
        kind = str(_value(conf, 'type', '') or '').strip().lower()
        name = str(_value(conf, 'name', '') or '').strip()
        selector = channel_key(conf)
        # Keep ID matching for MP releases that already persist it, while the
        # name/type key supports older V3 releases that regenerate IDs on read.
        if ((selector not in wanted and conf_id not in wanted)
                or not name or not _value(conf, 'enabled', False)
                or kind not in TYPE_ENUM_NAMES):
            continue
        found.update(value for value in (selector, conf_id) if value in wanted)
        targets.append({
            'id': selector, 'name': name, 'type': kind,
            'enum_name': TYPE_ENUM_NAMES[kind],
        })
    return targets, [conf_id for conf_id in selected_ids(wanted_ids) if conf_id not in found]


def sehuatang_batch_entries(configured, results, today, notified=None):
    """Build non-secret summary rows for newly successful account check-ins."""
    notified = set(notified or [])
    entries = []
    for account in configured:
        account_id = str(account.get('id') or '')
        uid = str(account.get('expected_uid') or '')
        result = (results.get(account_id) or {}).get('data') or {}
        if ((account_id, uid) in notified
                or not result.get('checkin_confirmed')
                or result.get('uid') != uid or result.get('day') != today):
            continue
        amount = result.get('checkin_reward_amount')
        reward = ('金钱 +' + str(amount)
                  if result.get('checkin_reward_confirmed')
                  and isinstance(amount, int) else '奖励待核验')
        checked = (result.get('checkin_checked_at')
                   or result.get('checked_at') or '未知')
        entries.append({
            'account_id': account_id,
            'name': str(account.get('name') or account_id),
            'uid': uid,
            'result': result,
            'line': '• {}（UID {}）：签到成功，{}，余额 {} → {}，{}'.format(
                account.get('name') or account_id, uid, reward,
                result.get('checkin_money_before', '未知'),
                result.get('checkin_money_after', '未知'), checked),
        })
    return entries
