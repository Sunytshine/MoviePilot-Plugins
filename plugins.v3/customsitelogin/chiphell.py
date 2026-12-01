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
              'evil': None, 'reward_time': None, 'reward_amount': None, 'ledger': []}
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
        rows = [[clean(c) for c in row.xpath('./th|./td')] for row in table.xpath('.//tr')]
        if not rows:
            continue
        if rows[0] == ['动作名称', '总次数', '周期次数', '邪恶指数', '门户文章', '最后奖励时间']:
            for row in rows[1:]:
                if len(row) == 6 and row[0] == '每天登录' and re.fullmatch(r'[+-]?\d+', row[3]):
                    try:
                        datetime.strptime(row[5], '%Y-%m-%d %H:%M')
                    except ValueError:
                        continue
                    result.update(reward_time=row[5], reward_amount=int(row[3]))
        if rows[0] == ['操作', '积分变更', '详情', '变更时间']:
            for row in rows[1:]:
                if len(row) == 4 and row[0] == '积分规则':
                    amount = re.fullmatch(r'邪恶指数\s*([+-]\d+)', row[1])
                    if amount and re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', row[3]):
                        result['ledger'].append({'time': row[3], 'amount': int(amount[1])})
    return result



def evaluate(pages, ended):
    from .core import stamp
    forum, base, system, ledger = pages
    if forum['total'] is None or base['total'] is None or base['evil'] is None:
        raise ValueError('credit fields missing')
    when = stamp(system['reward_time']) if system['reward_time'] else None
    confirmed = bool(when and when.date() == ended.date() and when <= ended
                     and system['reward_amount'] == 1 and any(
                         x['time'] == system['reward_time'] and x['amount'] == 1 for x in ledger['ledger']))
    return {'total': base['total'], 'evil': base['evil'], 'reward_time': system['reward_time'],
            'reward_amount': system['reward_amount'], 'reward_confirmed': confirmed,
            'reward_evidence': '系统奖励及积分流水' if confirmed else None}
