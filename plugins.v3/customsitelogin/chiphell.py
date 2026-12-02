"""Site-specific identity and reward evidence; no independent MP plugin."""
import re
from datetime import datetime
from urllib.parse import urlsplit, parse_qs
from lxml import html

ORIGIN = 'https://www.chiphell.com/'
OWN_PROFILE_PATH = 'home.php?mod=space&do=profile'
PATHS = ('forum.php', 'home.php?mod=spacecp&ac=credit&op=base',
         'home.php?mod=spacecp&ac=credit&op=log&suboperation=creditrulelog',
         'home.php?mod=spacecp&ac=credit&op=log')
REWARD_REASONS = {
    'daily_rule_missing': '未找到每日登录奖励规则',
    'daily_rule_no_receipt': '每日登录规则未提供可核对的奖励时间',
    'daily_rule_not_today': '站内没有今天的每日登录奖励记录',
    'daily_rule_amount_unverified': '今日记录的奖励金额未核对到邪恶指数 +1',
    'reward_ledger_missing': '已看到今日奖励时间，但缺少同一时点的邪恶指数 +1 流水',
    'reward_pages_unavailable': '已核对登录账号，但未读全站内奖励页面',
}


def has_auth_cookie(cookies):
    """A salt cookie alone cannot authenticate; the site validates the auth cookie."""
    return any(cookie['name'].endswith('_auth') for cookie in cookies)


def profile_uid(href):
    try:
        url = urlsplit(href or '')
        if url.scheme and url.scheme != 'https':
            return None
        if url.netloc and url.hostname not in ('chiphell.com', 'www.chiphell.com'):
            return None
        pretty = re.fullmatch(r'/?space-uid-([1-9]\d*)\.html', url.path)
        if pretty:
            return pretty.group(1)
        if url.path.lstrip('/') != 'home.php':
            return None
        query = parse_qs(url.query)
        values = query.get('uid', [])
        if query.get('mod') == ['space'] and len(values) == 1:
            return values[0] if re.fullmatch(r'[1-9]\d*', values[0]) else None
    except ValueError:
        return None
    return None


def clean(node):
    return ' '.join(node.text_content().split())


def reward_timestamp(value):
    match = re.fullmatch(r'\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*', value)
    if not match:
        return None
    try:
        parts = [int(part or 0) for part in match.groups()]
        return datetime(*parts).isoformat(sep=" ", timespec="seconds" if match[6] else "minutes")
    except ValueError:
        return None


def _table_rows(table, required):
    """Find named columns without relying on their order or all optional columns."""
    rows = [[clean(c) for c in row.xpath('./th|./td')] for row in table.xpath('./thead/tr|./tbody/tr|./tr')]
    for index, row in enumerate(rows):
        names = [re.sub(r'\s+', '', s) for s in row]
        if all(sum(n in labels for n in names) == 1 for labels in required):
            indexes = [next(i for i, name in enumerate(names) if name in labels) for labels in required]
            return [tuple(values[i] for i in indexes) for values in rows[index + 1:] if len(values) > max(indexes)]
    return None


def parse_own_profile_uid(body):
    """Match the profile's UID against the signed-in header on the same page."""
    document = html.fromstring(body.decode('utf-8', 'replace'))
    scripts = ' '.join(document.xpath('//script/text()'))
    script_uids = set(re.findall(r'\bdiscuz_uid\s*=\s*[\'\"]?(\d+)', scripts))
    header_uids = set()
    for header in document.xpath('//*[@id="um"]'):
        links = header.xpath('.//a[@href]')
        if any(re.match(r'^(?:https://(?:www\.)?chiphell\.com/|/)?member\.php\?',
                        a.get('href')) and re.search(r'[?&]action=logout(?:&|$)', a.get('href')) for a in links):
            header_uids.update(uid for a in links if (uid := profile_uid(a.get('href'))))
    if len(header_uids) != 1 or script_uids and script_uids != header_uids:
        return None
    profile_uids = set()
    sections = document.xpath('//*[contains(concat(" ",normalize-space(@class)," "), " u_profile ")]')
    for section in sections:
        for node in section.xpath('.//span[contains(concat(" ",normalize-space(@class)," "), " xw0 ")]'):
            match = re.match(r'^\(?\s*UID\s*[:：]\s*([1-9][0-9]*)\b', clean(node), re.IGNORECASE)
            if match:
                profile_uids.add(match[1])
    if sections and not profile_uids:
        profile_uids = {uid for href in document.xpath('//*[@id="pt"]//a/@href') if (uid := profile_uid(href))}
    return next(iter(profile_uids)) if profile_uids == header_uids else None


def parse_page(body):
    document = html.fromstring(body.decode('utf-8', 'replace'))
    script_uids = set(re.findall(r'\bdiscuz_uid\s*=\s*[\'\"]?(\d+)', body.decode('utf-8', 'replace')))
    for node in document.xpath('//script|//style'):
        node.drop_tree()
    logout = bool(document.xpath('//a[contains(@href,"action=logout")]'))
    uid = next(iter(script_uids)) if len(script_uids) == 1 else None
    links = document.xpath('//a[@href]')
    own_link = bool(uid and any(profile_uid(a.get('href')) == uid for a in links))
    if not script_uids:
        header = document.xpath('//*[@id="um"][.//a[contains(@href,"action=logout")]]//a[@href]')
        own_uids = {profile_uid(a.get('href')) for a in header} - {None}
        if len(own_uids) == 1:
            uid = next(iter(own_uids))
            own_link = True
    text = clean(document)
    logged = bool(logout and uid and uid != '0' and own_link and '您需要先登录' not in text)
    result = {'logged_in': logged, 'uid': uid if logged else None, 'total': None,
              'evil': None, 'reward_time': None, 'reward_amount': None, 'ledger': [],
              'daily_rule_seen': False, 'ledger_seen': False}
    if not logged:
        return result
    for node in document.xpath('//a[contains(@href,"ac=credit")]'):
        match = re.fullmatch(r'积分\s*[:：]\s*([\d,]+)', clean(node))
        if match:
            result['total'] = int(match[1].replace(',', ''))
            break
    area = document.xpath('//*[@id="ct"]')
    area = area[0] if area else document
    match = re.search(r'邪恶指数\s*[:：]\s*([\d,]+)', clean(area))
    if match:
        result['evil'] = int(match[1].replace(',', ''))
    for table in area.xpath('.//table'):
        rules = _table_rows(table, (('动作名称', '动作'), ('邪恶指数',), ('最后奖励时间', '最近奖励时间')))
        for action, amount, timestamp in rules or []:
            if action in ('每天登录', '每日登录'):
                result['daily_rule_seen'] = True
                when = reward_timestamp(timestamp)
                if when and re.fullmatch(r'[+-]?\s*\d+', amount):
                    if result['reward_time'] is None or when > result['reward_time']:
                        result.update(reward_time=when, reward_amount=int(amount.replace(' ', '')))
        ledger = _table_rows(table, (('操作',), ('积分变更',), ('详情', '明细'), ('变更时间', '时间')))
        if ledger is not None:
            result['ledger_seen'] = True
        for action, amount, detail, timestamp in ledger or []:
            if action in ('积分规则', '每天登录', '每日登录'):
                amount = re.fullmatch(r'邪恶指数\s*[:：]?\s*([+-])\s*(\d+)', amount)
                when = reward_timestamp(timestamp)
                if amount and when:
                    result['ledger'].append({'time': when, 'amount': int(amount[1] + amount[2]),
                                             'daily': any(term in (action + ' ' + detail) for term in ('每天登录', '每日登录')),
                                             'generic': action == '积分规则' and detail in ('', '-', '—', '积分规则')})
    return result



def evaluate(pages, ended):
    from .core import stamp
    forum, base, system, ledger = pages
    when = stamp(system['reward_time']) if system['reward_time'] else None
    reason = 'daily_rule_missing'
    if system.get('daily_rule_seen') or when:
        reason = 'daily_rule_no_receipt'
    if when:
        reason = 'daily_rule_not_today'
    if when and when.date() == ended.date() and when <= ended:
        reason = 'daily_rule_amount_unverified'
        if system['reward_amount'] == 1:
            reason = 'reward_ledger_missing'
            for item in ledger['ledger']:
                ledger_time = stamp(item['time'])
                # One page may show minutes while the other shows seconds.
                matched = (ledger_time == when or (
                    len(item['time']) != len(system['reward_time']) and
                    ledger_time.replace(second=0) == when.replace(second=0)))
                if (ledger_time <= ended and matched and item['amount'] == 1 and
                        (item.get('daily') or item.get('generic', 'daily' not in item))):
                    reason = 'confirmed'
                    break
    confirmed = reason == 'confirmed'
    balances = {}
    for key in ('total', 'evil'):
        value = base.get(key) if base.get(key) is not None else forum.get(key)
        if value is not None:
            balances[key] = value
    return dict(balances, reward_time=system['reward_time'], reward_amount=system['reward_amount'],
                reward_confirmed=confirmed, reward_reason=reason, reward_evidence='每日登录规则与同一时点积分流水' if confirmed else None)
