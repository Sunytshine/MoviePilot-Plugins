"""Validation and source resolution for independent Sehuatang accounts."""
import hashlib
import re
from copy import deepcopy


ACCOUNT_ID = re.compile(r'[a-z][a-z0-9_-]{0,31}')
COOKIE_KEY = re.compile(r'[a-zA-Z0-9]{5,128}')


def _clean_name(value, fallback):
    name = str(value or fallback).strip()
    if not name or len(name) > 40:
        raise ValueError('invalid account name')
    return name


def load_sehuatang_accounts(private):
    """Return validated account definitions without resolving runtime secrets.

    An explicit ``accounts`` list enables the multi-account API.  When it is
    absent, the historical expected_uid + MP/default-source model is exposed as
    a single legacy account so existing installations keep working.
    """
    if not isinstance(private, dict):
        raise ValueError('invalid private configuration')
    sites = private.get('sites') or {}
    site = sites.get('sehuatang') or {}
    raw_accounts = site.get('accounts')
    if raw_accounts is None or raw_accounts == []:
        uid = str(site.get('expected_uid') or '0').strip()
        if not uid.isdigit() or uid == '0':
            return []
        return [{
            'id': 'default', 'name': '默认账号', 'expected_uid': uid,
            'enabled': True, 'legacy': True,
            'sources': [{'type': 'legacy'}],
        }]
    if not isinstance(raw_accounts, list):
        raise ValueError('sehuatang accounts must be a list')

    result, seen_ids = [], set()
    for raw in raw_accounts:
        if not isinstance(raw, dict):
            raise ValueError('invalid sehuatang account')
        account_id = str(raw.get('id') or '').strip().lower()
        if not ACCOUNT_ID.fullmatch(account_id) or account_id in seen_ids:
            raise ValueError('invalid or duplicate sehuatang account id')
        uid = str(raw.get('expected_uid') or '').strip()
        if not uid.isdigit() or uid == '0':
            raise ValueError('invalid sehuatang account uid')
        sources = raw.get('sources')
        if not isinstance(sources, list) or not sources:
            raise ValueError('sehuatang account requires sources')
        normalised_sources = []
        for index, source in enumerate(sources):
            if not isinstance(source, dict):
                raise ValueError('invalid sehuatang account source')
            source_type = str(source.get('type') or 'custom').strip().lower()
            label = _clean_name(source.get('label'), f'{account_id} 来源 {index + 1}')
            if source_type == 'mp':
                normalised_sources.append({'type': 'mp', 'label': label})
            elif source_type == 'manual':
                cookie = str(source.get('cookie') or '').strip()
                parse_manual_cookie(cookie)
                normalised_sources.append({
                    'type': 'manual', 'label': label, 'cookie': cookie,
                })
            elif source_type == 'custom':
                key = str(source.get('key') or '').strip()
                password = source.get('password')
                if not COOKIE_KEY.fullmatch(key) or not isinstance(password, str) or not password:
                    raise ValueError('invalid custom CookieCloud source')
                normalised_sources.append({
                    'type': 'custom', 'label': label, 'key': key,
                    'password': password,
                })
            else:
                raise ValueError('unknown CookieCloud source type')
        result.append({
            'id': account_id,
            'name': _clean_name(raw.get('name'), account_id),
            'expected_uid': uid,
            'enabled': bool(raw.get('enabled', True)),
            'legacy': False,
            'sources': normalised_sources,
        })
        seen_ids.add(account_id)
    used_sources = set()
    for account in result:
        for source in account['sources']:
            if source['type'] == 'mp':
                identity = 'mp'
            elif source['type'] == 'manual':
                identity = 'manual:' + hashlib.sha256(source['cookie'].encode()).hexdigest()
            else:
                identity = 'custom:' + source['key']
            if identity in used_sources:
                raise ValueError('CookieCloud source cannot be shared by Sehuatang accounts')
            used_sources.add(identity)
    return result


def remove_sehuatang_account(private, account_id):
    """Return a copy without one non-legacy account, including its secret."""
    account_id = str(account_id or '').strip().lower()
    if not ACCOUNT_ID.fullmatch(account_id):
        raise ValueError('invalid account id')
    catalog = load_sehuatang_accounts(private)
    current = next((item for item in catalog if item['id'] == account_id), None)
    if current is None:
        raise ValueError('account not found')
    if current.get('legacy'):
        raise ValueError('legacy account cannot be removed here')
    updated = deepcopy(private)
    site = (updated.get('sites') or {}).get('sehuatang') or {}
    configured = site.get('accounts')
    if not isinstance(configured, list):
        raise ValueError('invalid account list')
    retained = [item for item in configured if not (
        isinstance(item, dict)
        and str(item.get('id') or '').strip().lower() == account_id)]
    if len(retained) == len(configured):
        raise ValueError('account not found')
    site['accounts'] = retained
    if not retained:
        # An explicit deletion of the final multi-account entry must not
        # resurrect a historical single-account pin as a legacy account.
        site['expected_uid'] = '0'
        site.pop('manual_cookie', None)
    return updated


def resolve_sources(account, *, mp_key, mp_password, legacy_sources=None):
    """Resolve one account to concrete source specs and reject shared keys."""
    if account.get('legacy'):
        result = list(legacy_sources or [])
    else:
        result = []
        for source in account['sources']:
            if source['type'] == 'mp':
                result.append({
                    'label': source['label'], 'key': str(mp_key or '').strip(),
                    'password': mp_password or '',
                })
            elif source['type'] == 'manual':
                result.append({
                    'label': source['label'], 'manual_cookie': source['cookie'],
                })
            else:
                result.append({
                    'label': source['label'], 'key': source['key'],
                    'password': source['password'],
                })
    if not result or any(
            not spec.get('manual_cookie') and
            (not spec.get('key') or not spec.get('password')) for spec in result):
        raise ValueError('account CookieCloud source is incomplete')
    keys = [spec['key'] for spec in result if spec.get('key')]
    if len(keys) != len(set(keys)):
        raise ValueError('duplicate CookieCloud source in account')
    return result


def parse_site_cookie(value, site_id='sehuatang'):
    """Parse a site Cookie header without logging or returning the raw text."""
    if not isinstance(value, str) or not value.strip() or len(value) > 16384:
        raise ValueError('invalid manual cookie')
    cookies = []
    for part in value.split(';'):
        part = part.strip()
        if not part:
            continue
        name, separator, cookie_value = part.partition('=')
        name, cookie_value = name.strip(), cookie_value.strip()
        if (not separator or not re.fullmatch(r'[!#$%&\'*+\-.^_`|~0-9A-Za-z]+', name)
                or not cookie_value or any(ch in cookie_value for ch in '\r\n;')):
            raise ValueError('invalid manual cookie')
        domains = {
            'sehuatang': '.sehuatang.org', 'chiphell': '.chiphell.com',
            'dian115': 'm.dian115.com',
        }
        if site_id not in domains:
            raise ValueError('unknown manual cookie site')
        cookies.append({
            'name': name, 'value': cookie_value, 'domain': domains[site_id],
            'path': '/', 'secure': True, 'httpOnly': False,
        })
    names = {item['name'] for item in cookies}
    if site_id == 'chiphell':
        from .chiphell import has_auth_cookie
        complete = has_auth_cookie(cookies)
    else:
        complete = ('portal_token' in names if site_id == 'dian115' else
                    any(name.endswith('_auth') and name[:-5] + '_saltkey' in names for name in names))
    if not complete:
        raise ValueError('manual cookie lacks a complete login session')
    return cookies


def parse_manual_cookie(value):
    """Backward-compatible Sehuatang manual Cookie parser."""
    return parse_site_cookie(value, 'sehuatang')


def manual_candidate(spec, now, site_id='sehuatang'):
    return {
        'label': spec['label'], 'updated_at': now.isoformat(),
        'cookies': parse_site_cookie(spec['manual_cookie'], site_id),
    }


def cookiecloud_candidates(downloaded, domains, site_id, now):
    """Convert only exact target-domain CookieCloud headers to safe candidates."""
    if not isinstance(downloaded, dict):
        return []
    allowed = {str(domain).lstrip('.').lower() for domain in domains}
    result = []
    for raw_domain, header in downloaded.items():
        domain = str(raw_domain or '').lstrip('.').lower()
        if domain not in allowed or not isinstance(header, str):
            continue
        try:
            cookies = parse_site_cookie(header, site_id)
        except ValueError:
            continue
        result.append({
            'label': 'MP CookieCloud 即时同步',
            'updated_at': now.isoformat(),
            'cookies': cookies,
        })
    return result


def public_account(account):
    """Return account metadata without CookieCloud credentials."""
    return {
        'id': account['id'], 'name': account['name'],
        'expected_uid': account['expected_uid'],
        'enabled': account['enabled'], 'legacy': account['legacy'],
        'source_count': len(account['sources']),
    }
