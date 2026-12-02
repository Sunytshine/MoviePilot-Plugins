"""Shared CookieCloud selection, fixed-site HTTP checks and Beijing-time records."""
import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from . import chiphell, sehuatang, dian115
TZ = ZoneInfo('Asia/Shanghai')
SITES = {
    'dian115': {'name': '颠影 MADREEL', 'adapter': dian115, 'domains': dian115.DOMAINS,
                'balance_field': 'points', 'currency': '积分', 'cron': '17 9,21 * * *', 'proxy': True,
                'legacy': None},
    'chiphell': {'name': 'Chiphell', 'adapter': chiphell, 'domains': ('chiphell.com', 'www.chiphell.com'),
                 'balance_field': 'evil', 'currency': '邪恶指数', 'cron': '37 9,21 * * *', 'proxy': False,
                 'legacy': 'ChiphellAutoLogin'},
    'sehuatang': {'name': '色花堂', 'adapter': sehuatang, 'domains': ('sehuatang.org', 'www.sehuatang.org'),
                  'balance_field': 'money', 'currency': '金钱', 'cron': '43 9,21 * * *', 'proxy': True,
                  'legacy': 'SehuatangAutoLogin'},
}

def stamp(value):
    if not isinstance(value, str):
        raise ValueError('invalid timestamp')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)


def snapshot_cookies(data, now, domains):
    """Return unexpired cookies for exact target domains from one decrypted upload."""
    cookies = {}
    for items in (data.get('cookie_data') or {}).values():
        if not isinstance(items, list):
            continue
        for c in items:
            if not isinstance(c, dict):
                continue
            raw_domain = c.get('domain')
            if not isinstance(raw_domain, str) or raw_domain.lstrip('.').lower() not in domains:
                continue
            if not all(isinstance(c.get(key), str) and c[key] for key in ('name', 'value')):
                continue
            expires = c.get('expirationDate')
            try:
                if expires not in (None, '', 0, -1) and not float(expires) > now.timestamp():
                    continue
            except (ValueError, TypeError, OverflowError):
                continue
            domain = raw_domain.lower()
            if c.get('hostOnly') is True:
                domain = domain.lstrip('.')
            elif c.get('hostOnly') is False:
                domain = '.' + domain.lstrip('.')
            cookies[(c['name'], domain, c.get('path') or '/')] = dict(c, domain=domain)
    return list(cookies.values())


def cookies_complete(cookies, domains):
    if domains == SITES['chiphell']['domains']:
        return chiphell.has_auth_cookie(cookies)
    if domains == dian115.DOMAINS:
        return any(dian115.is_portal_token(c) for c in cookies)
    names = {c['name'] for c in cookies}
    return any(n.endswith('_auth') and n[:-5] + '_saltkey' in names for n in names)


def distinct_dian_candidates(rows, seen):
    """Do not run the browser again for the same MADREEL login token."""
    for row in rows:
        token = frozenset(c['value'] for c in row['cookies'] if dian115.is_portal_token(c))
        if token and token not in seen:
            seen.add(token)
            yield row


def load_candidates(specs, cookie_root, decrypt, now, domains):
    candidates, errors = [], []
    for spec in specs:
        label = spec['label']
        try:
            key = spec['key']
            if not re.fullmatch(r'[a-zA-Z0-9]{5,128}', key):
                raise ValueError('invalid key')
            path = cookie_root / (key + '.json')
            if not path.is_file():
                errors.append({'source': label, 'reason': 'snapshot_missing'})
                continue
            container = json.loads(path.read_text())
            data = decrypt(container['encrypted'], key, spec['password'])
            when = stamp(data['update_time']) if data.get('update_time') else datetime.fromtimestamp(path.stat().st_mtime, TZ)
            if when > now + timedelta(minutes=10):
                raise ValueError('future timestamp')
            cookies = snapshot_cookies(data, now, domains)
            if not cookies_complete(cookies, domains):
                if domains == SITES['chiphell']['domains']:
                    errors.append({'source': label, 'reason': 'chiphell_auth_missing' if cookies else 'chiphell_no_cookies'})
                    continue
                if domains == dian115.DOMAINS:
                    errors.append({'source': label, 'reason': 'dian_missing_portal_token' if cookies else 'dian_no_cookies'})
                    continue
                raise ValueError('missing complete login cookies')
            candidates.append({'label': label, 'updated_at': when.isoformat(), 'cookies': cookies})
        except Exception as exc:
            errors.append({'source': label, 'reason': type(exc).__name__})
    candidates.sort(key=lambda c: stamp(c['updated_at']), reverse=True)
    return candidates, errors



def display_time(value):
    if value is None or value == '':
        return None
    try:
        return stamp(value).strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError):
        return None


def normalise(record):
    if not isinstance(record, dict):
        return None
    result = dict(record)
    for key in ('checked_at', 'source_update', 'reward_time'):
        if key in result:
            result[key] = display_time(result[key])
    return result

def done_today(record, now, expected_uid):
    return bool(record and record.get('reward_confirmed') and record.get('day') == now.date().isoformat()
                and record.get('uid') == str(expected_uid))


def all_histories_ran_today(histories, today):
    """True only when every configured identity has a record for today."""
    histories = list(histories)
    return bool(histories) and all(any(
        isinstance(row, dict) and row.get('day') == today for row in history)
        for history in histories)


class _Cancelled(RuntimeError):
    pass


class _AccountRejected(RuntimeError):
    pass


class _UidMismatch(_AccountRejected):
    pass


class _ResponseRejected(RuntimeError):
    """A response already recorded using a sanitized HTTP/category code."""
    pass


def _site_session(session, origin, cookies, proxies):
    session.trust_env = False
    session.proxies.update(proxies or {})
    session.headers.update({'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36',
                            'Accept-Language': 'zh-CN,zh;q=0.9', 'Referer': origin})
    for c in cookies:
        session.cookies.set(c['name'], c['value'], domain=c['domain'], path=c.get('path') or '/', secure=bool(c.get('secure')))


def check_chiphell_profile(candidates, expected_uid, *, session_factory=requests.Session, should_stop=lambda: False, proxies=None):
    attempts = []
    for index, candidate in enumerate(candidates):
        if should_stop():
            return {'status': 'cancelled', 'attempts': attempts}
        try:
            with session_factory() as session:
                _site_session(session, chiphell.ORIGIN, candidate['cookies'], proxies)
                response = session.get(chiphell.ORIGIN + chiphell.OWN_PROFILE_PATH, timeout=(5, 10), allow_redirects=False)
                if should_stop():
                    return {'status': 'cancelled', 'attempts': attempts}
                if response.status_code != 200:
                    reason = f'HTTP_{response.status_code}'
                elif len(response.content) > 2 * 1024 * 1024:
                    reason = 'ResponseTooLarge'
                elif not (uid := chiphell.parse_own_profile_uid(response.content)):
                    reason = 'profile_not_verified'
                elif expected_uid and uid != expected_uid:
                    reason = 'uid_mismatch'
                else:
                    return {'status': 'profile_verified', 'logged_in': True, 'uid': uid,
                            'source_label': candidate['label'], 'attempts': attempts, '_candidate_index': index}
        except Exception as exc:
            reason = type(exc).__name__
        attempts.append({'source': candidate['label'], 'status': reason})
    return {'status': 'failed', 'attempts': attempts}


def run_check(site_id, candidates, expected_uid, now, previous=None, session_factory=requests.Session,
              should_stop=None, clock=None, proxies=None):
    adapter = SITES[site_id]["adapter"]
    paths = adapter.PATHS
    attempts, partial = [], None

    def fresh(instant=None):
        instant = instant if instant is not None else (clock() if clock else now)
        return {'day': instant.date().isoformat(), 'checked_at': instant.isoformat(),
                'logged_in': False, 'reward_confirmed': False, 'reward_check_complete':False, 'status': 'failed', 'attempts': attempts}

    def check_running():
        if should_stop and should_stop():
            raise _Cancelled()

    pinned_uid = str(expected_uid or '')
    if not pinned_uid.isdigit() or pinned_uid == '0':
        pinned_uid = None

    def balance_change(value, field=None, actual_uid=None):
        old = previous or {}
        field = field or SITES[site_id]['balance_field']
        if old.get('uid') not in (None, actual_uid or pinned_uid):
            return None
        return value - old[field] if isinstance(value, int) and isinstance(old.get(field), int) else None

    for index, candidate in enumerate(candidates):
        origin = adapter.ORIGIN
        if site_id == 'sehuatang':
            origin = adapter.origin_for_cookies(candidate['cookies'])
        verified = {}
        candidate_uid = pinned_uid
        try:
            check_running()
            with session_factory() as session:
                _site_session(session, origin, candidate['cookies'], proxies)
                pages = []
                for path in paths:
                    check_running()
                    response = session.get(origin + path, timeout=(8, 20), allow_redirects=False)
                    check_running()
                    if response.status_code != 200 or len(response.content) > 2 * 1024 * 1024:
                        if site_id=='sehuatang':
                            failure={'source':candidate['label'],'status':'HTTP_'+str(response.status_code) if response.status_code!=200 else 'ResponseTooLarge'}
                            kind=adapter.response_error(response.status_code,response.content)
                            if kind:failure['response_error']=kind
                            attempts.append(failure)
                            raise _ResponseRejected()
                        if site_id == 'chiphell':
                            attempts.append({'source': candidate['label'], 'status': 'HTTP_' + str(response.status_code) if response.status_code != 200 else 'ResponseTooLarge'})
                            raise _ResponseRejected()
                        raise ValueError('invalid HTTP response')
                    parsed = adapter.parse_page(response.content)
                    parsed_uid = str(parsed.get('uid') or '')
                    if not parsed['logged_in'] or not parsed_uid.isdigit() or parsed_uid == '0':
                        raise _AccountRejected()
                    if candidate_uid and parsed_uid != candidate_uid:
                        raise _UidMismatch()
                    candidate_uid = candidate_uid or parsed_uid
                    verified.update(logged_in=True, uid=candidate_uid, source_label=candidate['label'],
                                    source_update=candidate['updated_at'], status='unconfirmed')
                    for field in ('total', SITES[site_id]['balance_field']):
                        if parsed[field] is not None:
                            verified[field] = parsed[field]
                    pages.append(parsed)
                ended = clock() if clock else now
                evidence = adapter.evaluate(pages, ended)
                check_running()
                result = fresh(ended)
                result.update(verified, **evidence)
                result['reward_check_complete'] = True
                if site_id == 'chiphell':
                    result['_candidate_index'] = index
                field = SITES[site_id]['balance_field']
                result['balance_change'] = balance_change(result.get(field), actual_uid=candidate_uid)
                result['total_change'] = balance_change(result.get('total'), 'total', candidate_uid)
                if site_id == 'sehuatang':
                    result['money_change'] = result['balance_change']
                result['status'] = 'confirmed' if result['reward_confirmed'] else 'unconfirmed'
                attempts.append({'source': candidate['label'], 'status': result['status']})
                return result
        except _Cancelled:
            return dict(fresh(), status='cancelled')
        except _AccountRejected as exc:
            mismatch = isinstance(exc, _UidMismatch)
            status = 'uid_mismatch' if mismatch else 'reward_page_unverified' if site_id == 'chiphell' and verified else 'account_not_verified'
            if mismatch or site_id != 'chiphell':
                verified = {}
            attempts.append({'source': candidate['label'], 'status': status})
        except _ResponseRejected:
            pass
        except Exception as exc:
            attempts.append({'source': candidate['label'], 'status': type(exc).__name__})
        if verified and partial is None:
            partial = verified
            if site_id == 'chiphell':
                partial['_candidate_index'] = index
                break
    result = fresh()
    if partial:
        result.update(partial, balance_change=balance_change(
            partial.get(SITES[site_id]['balance_field']), actual_uid=partial.get('uid')),
            total_change=balance_change(partial.get('total'), 'total', partial.get('uid')))
        if site_id == 'chiphell':
            result['reward_reason'] = 'reward_pages_unavailable'
        if site_id == 'sehuatang':
            result['money_change'] = result['balance_change']
    return result


def daily_history(history, site_id, expected_uid):
    """Daily closing observations; gaps/failed checks never become zero balances."""
    groups = {}
    for raw in history or []:
        if not isinstance(raw, dict):
            continue
        try:
            when = stamp(raw.get('checked_at'))
        except (ValueError, TypeError):
            continue
        groups.setdefault(when.date().isoformat(), []).append((when, normalise(raw)))
    previous = None
    previous_total = None
    daily = []
    field = SITES[site_id]['balance_field']
    is_number = lambda value: isinstance(value, int) and not isinstance(value, bool)
    for day in sorted(groups):
        entries = sorted(groups[day], key=lambda pair: pair[0])
        latest = entries[-1][1]
        valid = [row for _, row in entries if row.get('logged_in') and row.get('uid') == str(expected_uid)]
        # A later failed/incomplete check does not erase an earlier measured balance.
        balances = [row for row in valid if is_number(row.get(field))]
        observed = balances[-1] if balances else {}
        totals = [row for row in valid if is_number(row.get('total'))]
        total_observed = totals[-1] if totals else {}
        confirmed = [row for row in valid if row.get('reward_confirmed') and row.get('day') == day]
        balance = observed.get(field)
        total = total_observed.get('total')
        old = previous or {}
        balance_change = balance - old['balance'] if is_number(balance) and is_number(old.get('balance')) else None
        old_total = previous_total or {}
        total_change = total - old_total['total'] if is_number(total) and is_number(old_total.get('total')) else None
        latest_failed = not (latest.get('logged_in') and latest.get('uid') == str(expected_uid))
        row = {'day': day, 'logged_in': bool(valid), 'latest_failed': latest_failed,
               'total': total, 'balance': balance, 'total_change': total_change,
               'balance_change': balance_change, 'previous_observed_day': old.get('day') if is_number(balance) else None,
               'previous_total_observed_day': old_total.get('day') if is_number(total) else None,
               'reward_status': ('已确认签到与转盘' if site_id == 'dian115' else '已确认 +1') if confirmed else '未确认',
               'reward_time': confirmed[-1].get('reward_time') if confirmed else None,
               'attempts_count': len(entries), 'checked_at': latest.get('checked_at'),
               'observed_at': observed.get('checked_at'), 'latest': latest}
        daily.append(row)
        if is_number(balance):
            previous = {'day': day, 'balance': balance}
        if is_number(total):
            previous_total = {'day': day, 'total': total}
    return list(reversed(daily))
