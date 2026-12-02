"""MADREEL worker boundary and conservative daily quota policy."""
import json
import os
import signal
import subprocess
import sys
import time
import copy
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ORIGIN = 'https://m.dian115.com'
DOMAINS = ('m.dian115.com', 'dian115.com')
TZ = ZoneInfo('Asia/Shanghai')
RETRY_LIMIT = 20
RETRY_DELAY_MINUTES = 10
TERMINAL_WHEEL_STATES = {
    'complete', 'insufficient_points', 'price_changed', 'attempt_limit',
    'invalid_status',
}


def is_portal_token(cookie):
    if cookie.get('name') != 'portal_token' or not cookie.get('value'):
        return False
    domain = str(cookie.get('domain') or '').lower()
    if domain not in ('m.dian115.com', '.m.dian115.com', '.dian115.com'):
        return False
    path = str(cookie.get('path') or '/')
    return path == '/' or '/api/portal/me' == path or '/api/portal/me'.startswith(path.rstrip('/') + '/')


def wheel_plan(status, points, checkpoint):
    used, maximum, cost = (status.get(k) for k in ('used_today', 'max_plays', 'cost'))
    if any(type(x) is not int for x in (used, maximum, cost, points)) or used < 0 or maximum < 0:
        return 'invalid_status'
    if used >= min(20, maximum):
        return 'complete'
    if cost != 5:
        return 'price_changed'
    if checkpoint.get('pending_before') is not None and used <= checkpoint['pending_before']:
        return 'submission_uncertain'
    if checkpoint.get('attempts', 0) >= 20:
        return 'attempt_limit'
    if points < cost:
        return 'insufficient_points'
    return 'ready'

def reconcile_rate_limit(checkpoint, used, now):
    state = dict(checkpoint)
    rejection = state.get('last_rejection') or {}
    pending = state.get('pending_before')
    if (type(pending) is not int or type(used) is not int
            or rejection.get('http') != 429 or rejection.get('code') != 'rate_limited'
            or rejection.get('used_before') != pending
            or now < float(rejection.get('retry_after_at') or 0)):
        return state, False
    if used == pending:
        state['attempts'] = max(0, int(state.get('attempts', 0)) - 1)
        state['rejected_requests'] = state.get('rejected_requests', 0) + 1
    elif used != pending + 1:
        return state, False
    state['pending_before'] = None
    state.pop('last_rejection', None)
    return state, True


def should_retry(result):
    """Whether a non-read-only run may safely be checked again later."""
    if not isinstance(result, dict) or result.get('read_only'):
        return False
    if result.get('reward_confirmed'):
        return False
    status = result.get('wheel_status')
    if status in TERMINAL_WHEEL_STATES:
        return False
    used = result.get('wheel_used')
    limit = result.get('wheel_limit', 20)
    if (result.get('wheel_enabled') and type(used) is int and type(limit) is int
            and 0 <= used < min(20, limit)):
        return True
    # A missing/expired Cookie may still fail after one on-demand refresh. Keep
    # a bounded retry pending so a later browser CookieCloud upload can recover.
    return (not result.get('logged_in') and result.get('dian_error') in (
        'NoCookieCloudSession', 'LoginOrBrowserChallenge', 'PageUnavailable'))


def state_for(state, now, uid):
    uid = str(uid or '')
    if (not isinstance(state, dict) or state.get('day') != now.date().isoformat()
            or state.get('uid') not in ((uid, '') if uid else ('',))):
        return {'day': now.date().isoformat(), 'uid': uid, 'attempts': 0,
                'status': 'ready', 'in_progress': False,
                'next_retry_at': None}
    value = copy.deepcopy(state)
    # Learning the first UID from a verified CookieCloud login is not an
    # account switch, so preserve the already reserved retry count.
    value['uid'] = uid
    attempts = value.get('attempts')
    if type(attempts) is not int or not 0 <= attempts <= RETRY_LIMIT:
        value.update(attempts=RETRY_LIMIT, status='blocked',
                     in_progress=False, next_retry_at=None,
                     last_reason='重试计数异常，停止当天补跑')
    return value


def retry_due(state, now, uid):
    value = state_for(state, now, uid)
    if value.get('status') in ('done', 'blocked', 'exhausted'):
        return value['status']
    if value.get('in_progress'):
        try:
            started = datetime.fromisoformat(value['last_started_at'])
            started = started.replace(tzinfo=TZ) if started.tzinfo is None else started.astimezone(TZ)
            return 'ready' if now - started > timedelta(minutes=30) else 'running'
        except (KeyError, TypeError, ValueError):
            return 'blocked'
    if value.get('next_retry_at'):
        try:
            due = datetime.fromisoformat(value['next_retry_at'])
            due = due.replace(tzinfo=TZ) if due.tzinfo is None else due.astimezone(TZ)
            if now < due:
                return 'cooldown'
        except (TypeError, ValueError):
            return 'blocked'
    return 'ready' if value.get('status') in ('ready', 'waiting', 'running') else 'blocked'


def reserve_retry(state, now, uid):
    if retry_due(state, now, uid) != 'ready':
        raise ValueError('dian115 retry not due')
    value = state_for(state, now, uid)
    if value['attempts'] >= RETRY_LIMIT:
        value.update(status='exhausted', in_progress=False, next_retry_at=None)
        return value
    value['attempts'] += 1
    value.update(status='running', in_progress=True,
                 last_started_at=now.strftime('%Y-%m-%d %H:%M:%S'),
                 next_retry_at=None)
    return value


def update_retry_state(previous, result, now, uid,
                       delay_minutes=RETRY_DELAY_MINUTES):
    """Persist one bounded, UID/day-isolated 10-minute retry decision."""
    value = state_for(previous, now, uid)
    value.update(in_progress=False,
                 last_finished_at=now.strftime('%Y-%m-%d %H:%M:%S'))
    value['last_reason'] = str(result.get('dian_error') or
                               result.get('wheel_status') or
                               result.get('status') or '未完成')[:120]
    if result.get('reward_confirmed') or result.get('wheel_status') == 'complete':
        value.update(status='done', next_retry_at=None)
    elif result.get('wheel_status') in TERMINAL_WHEEL_STATES:
        value.update(status='blocked', next_retry_at=None)
    elif should_retry(result) and value['attempts'] < RETRY_LIMIT:
        value.update(status='waiting', next_retry_at=(now + timedelta(
            minutes=delay_minutes)).strftime('%Y-%m-%d %H:%M:%S'))
    elif should_retry(result):
        value.update(status='exhausted', next_retry_at=None)
    else:
        value.update(status='blocked', next_retry_at=None)
    return value


def run_worker(candidate, uid, proxy, should_stop=None, read_only=False, wheel=True, timeout=600, signin_mode='normal'):
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name('dian115_worker.py'))],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    expected_uid = str(uid or '')
    payload = json.dumps(dict(candidate=candidate, uid=expected_uid, proxy=proxy,
                              read_only=read_only, wheel=wheel, signin_mode=signin_mode))
    deadline = time.monotonic() + timeout
    try:
        while True:
            if should_stop and should_stop():
                raise InterruptedError('cancelled')
            if time.monotonic() >= deadline:
                raise TimeoutError('dian115 worker deadline')
            try:
                output, _ = proc.communicate(input=payload, timeout=.5)
                break
            except subprocess.TimeoutExpired:
                payload = None
        if proc.returncode or len(output) > 65536:
            raise RuntimeError('dian115 worker failed')
        result = json.loads(output)
        if expected_uid and result.get('uid') != expected_uid:
            raise ValueError('account mismatch')
        return result
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)

