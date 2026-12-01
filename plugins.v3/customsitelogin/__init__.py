"""One MoviePilot plugin for custom website login and per-site reward history."""
import json
import threading
import re
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from app.plugins import _PluginBase
from app.schemas.types import NotificationChannel, NotificationType
from app.sdk.services import NotificationHelper
from app.log import logger
from app.runtime.settings import get_runtime_setting
from app.foundation.crypto import CryptoJsUtils, HashUtils
from . import accounts, core, ui, checkin, retry, dian115, notification
from fastapi import Body

_LOCKS = {key: threading.Lock() for key in core.SITES}
_ACCOUNT_LOCKS = {}
_STATE_LOCK = threading.RLock()


class CustomSiteLogin(_PluginBase):
    plugin_name = '自定义网站自动登录'
    plugin_desc = '集中管理自定义网站登录、每日奖励与分站点日志，支持 CookieCloud 和手动账号 Cookie。'
    plugin_version = '1.8.2'
    plugin_author = 'Sunytshine'
    author_url = 'https://github.com/Sunytshine'
    plugin_icon = 'mdi-web-check'
    plugin_config_prefix = 'customsitelogin_'
    plugin_order = 99
    auth_level = 2

    def init_plugin(self, config=None):
        with _STATE_LOCK:
            self.stop_service()
            self._prepare_private_storage()
            config = dict(config or {})
            mac_key = str(config.pop('mac_key', '') or '').strip()
            mac_password = config.pop('mac_password', '') or ''
            manual_id = str(config.pop('sehuatang_manual_id', '') or '').strip()
            manual_name = str(config.pop('sehuatang_manual_name', '') or '').strip()
            manual_uid = str(config.pop('sehuatang_manual_uid', '') or '').strip()
            manual_cookie = str(config.pop('sehuatang_manual_cookie', '') or '').strip()
            site_credentials = {}
            for site_id in ('chiphell', 'dian115'):
                site_credentials[site_id] = {
                    'uid': str(config.pop(site_id + '_manual_uid', '') or '').strip(),
                    'cookie': str(config.pop(site_id + '_manual_cookie', '') or '').strip(),
                }
            account_edits = {}
            account_edit_fields_present = False
            for key in list(config):
                matched = re.fullmatch(
                    r'sehuatang_edit_([a-z][a-z0-9_-]{0,31})_'
                    r'(name|uid|cookie|delete|delete_confirm)', key)
                if not matched:
                    continue
                account_edit_fields_present = True
                account_id, field = matched.groups()
                raw = config.pop(key, '')
                account_edits.setdefault(account_id, {})[field] = (
                    raw is True or str(raw).strip().lower() in ('1', 'true', 'yes', 'on')
                    if field == 'delete' else str(raw or '').strip())
            self._pending_save_runs = []
            if mac_key or mac_password:
                try:
                    self._apply_local_source(mac_key, mac_password)
                    self.save_data('source_update_status_v1', {'success': True, 'message': '本机 CookieCloud 解密信息已验证并更新', 'at': core.display_time(self._now().isoformat())})
                except ValueError as exc:
                    self.save_data('source_update_status_v1', {'success': False, 'message': str(exc), 'at': core.display_time(self._now().isoformat())})
            if manual_id or manual_name or manual_uid or manual_cookie:
                try:
                    self._apply_manual_account(manual_id, manual_name, manual_uid, manual_cookie)
                    self.save_data('manual_account_update_status_v1', {
                        'success': True, 'message': '色花堂手动账号已安全写入私密配置',
                        'at': core.display_time(self._now().isoformat())})
                    self._pending_save_runs.append(('sehuatang_account', manual_id.lower()))
                except ValueError as exc:
                    self.save_data('manual_account_update_status_v1', {
                        'success': False, 'message': str(exc),
                        'at': core.display_time(self._now().isoformat())})
            for account_id, edit in account_edits.items():
                if not any(edit.values()):
                    continue
                try:
                    if edit.get('delete'):
                        if edit.get('delete_confirm') != account_id:
                            raise ValueError('删除账号前必须准确填写账号标识：' + account_id)
                        self._delete_manual_account(account_id)
                        self.save_data('manual_account_update_status_v1', {
                            'success': True,
                            'message': '色花堂账号 ' + account_id +
                            ' 已删除；历史记录暂时保留，Cookie 已从私密配置移除',
                            'at': core.display_time(self._now().isoformat())})
                        continue
                    self._update_manual_account(
                        account_id, edit.get('name'), edit.get('uid'), edit.get('cookie'))
                    self.save_data('manual_account_update_status_v1', {
                        'success': True, 'message': '色花堂账号已更新；未填写的字段保持原值',
                        'at': core.display_time(self._now().isoformat())})
                    self._pending_save_runs.append(('sehuatang_account', account_id))
                except ValueError as exc:
                    self.save_data('manual_account_update_status_v1', {
                        'success': False, 'message': str(exc),
                        'at': core.display_time(self._now().isoformat())})
            for site_id, credential in site_credentials.items():
                if credential['uid'] or credential['cookie']:
                    try:
                        mode = config.get(site_id + '_source_mode', 'mp')
                        saved_uid = self._apply_site_credential(
                            site_id, credential['uid'], credential['cookie'], mode)
                        self.save_data(site_id + '_manual_update_status_v1', {
                            'success': True,
                            'message': core.SITES[site_id]['name'] +
                            (' 手动 Cookie 已保存；可在「查看数据 → Chiphell」读取 UID'
                             if mode == 'manual' and site_id == 'chiphell' and not saved_uid
                             else ' 手动 UID/Cookie 已写入私密配置' if mode == 'manual'
                             else ' UID 已保存，将使用 MP CookieCloud'),
                            'at': core.display_time(self._now().isoformat())})
                        if not (site_id == 'chiphell' and mode == 'manual' and not saved_uid):
                            self._pending_save_runs.append(('site', site_id))
                    except ValueError as exc:
                        self.save_data(site_id + '_manual_update_status_v1', {
                            'success': False, 'message': str(exc),
                            'at': core.display_time(self._now().isoformat())})
            transient_site_values = any(
                item['uid'] or item['cookie'] for item in site_credentials.values())
            if (mac_key or mac_password or manual_id or manual_name or manual_uid
                    or manual_cookie or transient_site_values or account_edit_fields_present):
                # Never retain transient credential fields in public MP plugin config.
                self.update_config(config)
            self._enabled = bool(config.get('enabled', False))
            self._notify = bool(config.get('notify', False))
            self._notification_channel_ids = notification.selected_ids(
                config.get('notification_channels', []))
            self._checkin_enabled = bool(config.get('sehuatang_checkin', False))
            self._dian_wheel = bool(config.get('dian115_wheel', False))
            self._dian_signin_mode = config.get('dian115_signin_mode', 'normal')
            if self._dian_signin_mode not in ('normal', 'lucky'):
                raise ValueError('颠影签到模式必须为普通或幸运')
            self._source_modes = {
                key: config.get(key + '_source_mode', 'mp')
                for key in ('chiphell', 'dian115')
            }
            if any(value not in ('mp', 'manual') for value in self._source_modes.values()):
                raise ValueError('登录来源必须为 MP CookieCloud 或手动 Cookie')
            chosen = config.get('enabled_sites', list(core.SITES))
            self._sites = [key for key in core.SITES if key in chosen]
            self._crons = {key: config.get(key + '_cron') or site['cron'] for key, site in core.SITES.items()}
            self._proxies = {key: bool(config.get(key + '_proxy', site['proxy'])) for key, site in core.SITES.items()}
            for value in self._crons.values():
                CronTrigger.from_crontab(value, timezone=core.TZ)
            self._uids = {}
            self._sehuatang_accounts = []
            self._sehuatang_accounts_error = ''
            private = self._private_path()
            if private.exists():
                data = json.loads(private.read_text())
                self._uids = {
                    key: str((data.get('sites', {}).get(key) or {}).get('expected_uid'))
                    for key in core.SITES
                    if str((data.get('sites', {}).get(key) or {}).get(
                        'expected_uid') or '').isdigit()
                    and str((data.get('sites', {}).get(key) or {}).get(
                        'expected_uid')) != '0'
                }
                try:
                    self._sehuatang_accounts = accounts.load_sehuatang_accounts(data)
                except ValueError as exc:
                    self._sehuatang_accounts_error = str(exc)
                if self._enabled:
                    self._migrate_once()

    def get_state(self):
        return self._enabled

    @staticmethod
    def _notification_configs():
        """Read enabled MP channels through the stable V3 service SDK."""
        return NotificationHelper().get_configs()

    def notification_channel_options(self):
        """Return names and stable IDs only; never expose channel credentials."""
        try:
            return notification.channel_options(self._notification_configs())
        except Exception as exc:
            logger.warning('读取 MoviePilot 通知渠道失败：' + type(exc).__name__)
            return []

    def _selected_notification_targets(self):
        try:
            targets, missing = notification.resolve_targets(
                self._notification_configs(), self._notification_channel_ids)
        except Exception as exc:
            logger.warning('解析 MoviePilot 通知渠道失败：' + type(exc).__name__)
            return [], list(self._notification_channel_ids)
        if missing:
            logger.warning('已选择的通知渠道当前不可用，已跳过：' + '、'.join(missing))
        return targets, missing

    def stop_service(self):
        with _STATE_LOCK:
            self._enabled = False
            self._generation = getattr(self, '_generation', 0) + 1
            self._chiphell_profile_result = None

    @staticmethod
    def _now():
        return datetime.now(core.TZ)

    def _migrate_once(self):
        if self.get_data('migration_v1'):
            return
        pending = {}
        for key, site in core.SITES.items():
            if not site.get('legacy'):
                continue
            for kind in ('last', 'success', 'balance', 'history'):
                dest = key + '_' + kind + '_v1'
                old = self.get_data(kind + '_v1', plugin_id=site['legacy'])
                if old is None:
                    continue
                if kind == 'history':
                    if not isinstance(old, list) or any(not isinstance(row, dict) for row in old):
                        raise ValueError('invalid legacy history')
                    value = [core.normalise(row) for row in old]
                else:
                    if not isinstance(old, dict):
                        raise ValueError('invalid legacy record')
                    value = core.normalise(old)
                existing = self.get_data(dest)
                if existing is not None and existing != value:
                    raise ValueError('migration destination conflict')
                pending[dest] = value
        for dest, value in pending.items():
            self.save_data(dest, value)
        self.save_data('migration_v1', {'completed_at': core.display_time(self._now().isoformat()), 'sites': list(core.SITES)})

    def _source_specs(self, site_id, *, profile_probe=False):
        mode = 'manual' if site_id == 'sehuatang' else self._source_modes.get(site_id, 'mp')
        private = self._private_path()
        data = json.loads(private.read_text()) if private.exists() else {}
        site_private = (data.get('sites', {}).get(site_id) or {})
        uid = str(site_private.get('expected_uid') or '').strip()
        valid_uid = uid.isdigit() and uid != '0' and uid == self._uids.get(site_id)
        if mode == 'manual':
            if not valid_uid and not (site_id == 'chiphell' and profile_probe):
                raise ValueError('manual source requires an account UID')
            cookie = str(site_private.get('manual_cookie') or '').strip()
            accounts.parse_site_cookie(cookie, site_id)
            sources = [{'label': core.SITES[site_id]['name'] + ' 手动 Cookie',
                        'manual_cookie': cookie}]
        else:
            if site_id != 'chiphell' and not get_runtime_setting('COOKIECLOUD_ENABLE_LOCAL'):
                raise ValueError('local cookie service disabled')
            sources = [{
                'label': 'MP 默认 CookieCloud 来源',
                'key': get_runtime_setting('COOKIECLOUD_KEY') or '',
                'password': get_runtime_setting('COOKIECLOUD_PASSWORD') or '',
            }]
        # MP CookieCloud contains browser cookies, not a portable UID field.
        # When no pin exists, the authenticated site response supplies the UID.
        if site_id == 'chiphell' and mode == 'mp' and not get_runtime_setting('COOKIECLOUD_ENABLE_LOCAL'):
            sources = []  # Fetch through MoviePilot's configured remote CookieCloud.
        return uid if valid_uid else None, sources

    def _load_site_candidates(self, site_id, specs, now):
        cloud_specs = [spec for spec in specs if not spec.get('manual_cookie')]
        manual_specs = [spec for spec in specs if spec.get('manual_cookie')]
        candidates, errors = core.load_candidates(
            cloud_specs, Path(get_runtime_setting('COOKIE_PATH')), self._decrypt,
            now, core.SITES[site_id]['domains'])
        for spec in manual_specs:
            try:
                candidates.append(accounts.manual_candidate(spec, now, site_id))
            except Exception as exc:
                errors.append({'source': spec['label'], 'reason': type(exc).__name__})
        candidates.sort(key=lambda row: core.stamp(row['updated_at']), reverse=True)
        return candidates, errors

    def _refresh_cookiecloud_candidates(self, site_id, now):
        """Download the latest MP CookieCloud snapshot once, without persisting secrets."""
        if self._source_modes.get(site_id) != 'mp':
            return [], {'attempted': False, 'found': False}
        try:
            if not all(get_runtime_setting(key) for key in ('COOKIECLOUD_KEY', 'COOKIECLOUD_PASSWORD')):
                return [], {'attempted': False, 'found': False, 'reason': 'cloud_not_configured'}
            if site_id == 'chiphell':
                if get_runtime_setting('COOKIECLOUD_ENABLE_LOCAL'):
                    # Re-read the snapshot with its original domain, expiry and path metadata.
                    _, specs = self._source_specs(site_id)
                    candidates, errors = self._load_site_candidates(site_id, specs, now)
                    status = {'attempted': True, 'found': bool(candidates)}
                    if errors:
                        status['reason'] = errors[0]['reason']
                    return candidates, status
                if not get_runtime_setting('COOKIECLOUD_HOST'):
                    return [], {'attempted': False, 'found': False, 'reason': 'cloud_not_configured'}
            try:
                from app.sdk._legacy.cookiecloud import CookieCloudHelper
            except ImportError:
                from app.helper.cookiecloud import CookieCloudHelper
            downloaded, _ = CookieCloudHelper().download()
            candidates = accounts.cookiecloud_candidates(
                downloaded, core.SITES[site_id]['domains'], site_id, now)
            logger.info('自定义网站自动登录 [{}]：已请求 MP CookieCloud 即时同步，{}'.format(
                core.SITES[site_id]['name'], '找到可用登录态' if candidates else '未找到可用登录态'))
            status = {'attempted': True, 'found': bool(candidates)}
            if site_id == 'chiphell' and not candidates:
                status['reason'] = 'chiphell_cloud_missing_auth' if downloaded else 'cloud_download_empty'
            return candidates, status
        except Exception as exc:
            logger.warning('自定义网站自动登录 [{}]：MP CookieCloud 即时同步未完成 {}'.format(
                core.SITES[site_id]['name'], type(exc).__name__))
            return [], {'attempted': True, 'found': False,
                        'error_type': type(exc).__name__}

    def _apply_local_source(self, key, password):
        """Validate a new local upload before replacing only the local source secret."""
        if not get_runtime_setting('COOKIECLOUD_ENABLE_LOCAL'):
            raise ValueError('MP 本地 CookieCloud 服务未启用')
        if key and not re.fullmatch(r'[a-zA-Z0-9]{5,128}', key):
            raise ValueError('KEY 格式不正确，请填写 CookieCloud 使用的完整 KEY')
        if key and key == get_runtime_setting('COOKIECLOUD_KEY'):
            raise ValueError('本机 KEY 不能与MP 默认 CookieCloud 来源共用')
        if not isinstance(password, str) or not password:
            raise ValueError('请同时填写本机 CookieCloud 的端对端加密密码')
        private = self._private_path()
        try:
            data = json.loads(private.read_text())
            key = key or data['mac']['key']
            if not re.fullmatch(r'[a-zA-Z0-9]{5,128}', key) or key == get_runtime_setting('COOKIECLOUD_KEY'):
                raise ValueError('invalid source key')
            path = Path(get_runtime_setting('COOKIE_PATH')) / (key + '.json')
            container = json.loads(path.read_text())
            payload = self._decrypt(container['encrypted'], key, password)
            if not isinstance(payload, dict) or not isinstance(payload.get('cookie_data'), dict):
                raise ValueError('invalid decrypted upload')
        except Exception:
            raise ValueError('新 KEY 或密码无法解开当前上传；请核对后在扩展中重新上传，再保存') from None
        data['mac'] = {'key': key, 'password': password}
        self._write_private(data)

    def _private_path(self):
        """Return MoviePilot's dedicated data path for this plugin instance."""
        return self.get_data_path() / 'sources.json'

    def _chiphell_cached_candidate(self, uid, now):
        if not uid:
            return None
        private = self._private_path()
        if not private.is_file():
            return None
        chiphell_config = (json.loads(private.read_text()).get('sites') or {}).get('chiphell') or {}
        saved = chiphell_config.get('cookiecloud_verified')
        if not isinstance(saved, dict) or saved.get('uid') != uid:
            return None
        updated_at = saved.get('updated_at')
        if core.display_time(updated_at) is None:
            return None
        cookies = core.snapshot_cookies({'cookie_data': {'chiphell': saved.get('cookies')}},
                                        now, core.SITES['chiphell']['domains'])
        if not core.cookies_complete(cookies, core.SITES['chiphell']['domains']):
            return None
        return {'label': 'Chiphell 上次验证通过的 CookieCloud 凭据',
                'updated_at': updated_at, 'cookies': cookies, 'from_cache': True}

    def _remember_chiphell_cookie(self, uid, candidate):
        expected = self._uids.get('chiphell')
        if not uid or expected and expected != uid:
            raise ValueError('authenticated UID differs from the pinned account')
        if candidate.get('from_cache'):
            return
        private = self._private_path()
        data = json.loads(private.read_text()) if private.is_file() else {}
        site = data.setdefault('sites', {}).setdefault('chiphell', {})
        if str(site.get('expected_uid') or '0') not in ('0', uid):
            raise ValueError('authenticated UID differs from the saved account')
        site['expected_uid'] = uid
        site['cookiecloud_verified'] = {
            'uid': uid, 'updated_at': candidate['updated_at'], 'cookies': candidate['cookies'],
        }
        self._write_private(data)
        self._uids['chiphell'] = uid

    def _check_chiphell_cookiecloud(self, candidates, uid, now, run, cancelled):
        """Verify the cached account first and try each distinct session at most once."""
        cached = self._chiphell_cached_candidate(uid, now)
        if cached:
            candidates.insert(0, cached)
        seen = set()

        def distinct(rows):
            output = []
            for row in rows:
                signature = frozenset(
                    (c['name'], c['value'], c['domain'].lstrip('.').lower(), c.get('path') or '/')
                    for c in row['cookies'])
                if signature not in seen:
                    seen.add(signature)
                    output.append(row)
            return output

        candidates = distinct(candidates)
        status = {'attempted': False, 'found': False}
        result = run(candidates)
        if not result.get('logged_in') and not cancelled():
            fresh, status = self._refresh_cookiecloud_candidates('chiphell', self._now())
            if fresh:
                fresh = distinct(fresh)
                if fresh:
                    retried = run(fresh)
                    retried['attempts'] = result['attempts'] + retried['attempts']
                    result, candidates = retried, fresh
                else:
                    status['reason'] = 'cloud_same_cookies'
        selected = result.pop('_candidate_index', None)
        return result, status, candidates[selected] if selected is not None else None

    def _read_chiphell_profile(self):
        """One explicit profile lookup. Never changes bindings, credentials, or task history."""
        site_id = 'chiphell'
        lock = _LOCKS[site_id]
        if not lock.acquire(blocking=False):
            return {'success': False, 'message': 'Chiphell 正在执行任务，请稍后再读取'}
        try:
            with _STATE_LOCK:
                generation = self._generation
                self._chiphell_profile_result = None
                mode = self._source_modes[site_id]
                use_proxy = self._proxies[site_id]
            cancelled = lambda: self._generation != generation
            proxy = get_runtime_setting('PROXY_HOST') if use_proxy else None
            if use_proxy and not proxy:
                display = {'ok': False, 'message': '已为 Chiphell 开启代理，但 MoviePilot 未配置代理地址'}
            else:
                try:
                    uid, specs = self._source_specs(site_id, profile_probe=True)
                    candidates, errors = self._load_site_candidates(site_id, specs, self._now())

                    def run(rows):
                        return core.check_chiphell_profile(rows, uid, should_stop=cancelled,
                                                          proxies={'http': proxy, 'https': proxy} if proxy else None)

                    if mode == 'mp':
                        result, refresh, _ = self._check_chiphell_cookiecloud(candidates, uid, self._now(), run, cancelled)
                    else:
                        result, refresh = run(candidates), {}
                    if result.get('logged_in'):
                        display = {'ok': True, 'message': f'已读取 UID：{result["uid"]}（{result["source_label"]}）'}
                    else:
                        display = {'ok': False, 'message': self._details(dict(result, source_errors=errors,
                                                                             cookiecloud_refresh=refresh))}
                        if display['message'] == '无额外错误':
                            display['message'] = '没有可用于访问个人主页的 Chiphell Cookie'
                except Exception:
                    display = {'ok': False, 'message': '无法读取 Chiphell 凭据，请先保存所选的 Cookie 来源'}
            with _STATE_LOCK:
                if cancelled():
                    return {'success': False, 'message': '设置已变更，请重新读取'}
                self._chiphell_profile_result = display
            return {'success': True, 'message': '', 'data': display}
        finally:
            lock.release()

    def _prepare_private_storage(self):
        """Set permissions for the plugin's private credential storage."""
        private = self._private_path()
        private.parent.mkdir(parents=True, exist_ok=True)
        private.parent.chmod(0o700)
        if private.exists():
            private.chmod(0o600)

    def _write_private(self, data):
        private = self._private_path()
        private.parent.mkdir(parents=True, exist_ok=True)
        private.parent.chmod(0o700)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=private.parent, prefix='.source-', delete=False) as handle:
                temporary = Path(handle.name)
                os.chmod(handle.name, 0o600)
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, private)
            private.chmod(0o600)
        except Exception:
            raise ValueError('凭据文件保存失败，原有配置未主动替换') from None
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

    def _apply_manual_account(self, account_id, name, uid, cookie):
        account_id = str(account_id or '').strip().lower()
        uid = str(uid or '').strip()
        cookie = str(cookie or '').strip()
        if not accounts.ACCOUNT_ID.fullmatch(account_id):
            raise ValueError('账号标识只能使用小写字母、数字、下划线或短横线，并以字母开头')
        if not uid.isdigit() or uid == '0':
            raise ValueError('请填写正确的色花堂数字 UID')
        accounts.parse_manual_cookie(cookie)
        try:
            private = self._private_path()
            data = json.loads(private.read_text()) if private.exists() else {}
        except Exception:
            raise ValueError('现有私密配置无法读取，未覆盖原文件') from None
        data.setdefault('mac', {'key': '', 'password': ''})
        sites = data.setdefault('sites', {})
        site = sites.setdefault('sehuatang', {'expected_uid': '0'})
        configured = site.get('accounts')
        if not isinstance(configured, list):
            configured = []
        entry = {
            'id': account_id, 'name': name or account_id,
            'expected_uid': uid, 'enabled': True,
            'sources': [{
                'type': 'manual', 'label': (name or account_id) + ' 手动 Cookie',
                'cookie': cookie,
            }],
        }
        replaced = False
        updated = []
        for current in configured:
            if isinstance(current, dict) and str(current.get('id') or '').lower() == account_id:
                updated.append(entry)
                replaced = True
            else:
                updated.append(current)
        if not replaced:
            updated.append(entry)
        site['accounts'] = updated
        accounts.load_sehuatang_accounts(data)
        self._write_private(data)

    def _apply_site_credential(self, site_id, uid, cookie, mode):
        if site_id not in ('chiphell', 'dian115'):
            raise ValueError('不支持的手动登录站点')
        if mode not in ('mp', 'manual'):
            raise ValueError('登录来源必须为 MP CookieCloud 或手动 Cookie')
        uid = str(uid or '').strip()
        cookie = str(cookie or '').strip()
        if mode == 'manual' and site_id != 'chiphell' and (not uid.isdigit() or uid == '0'):
            raise ValueError('手动 Cookie 模式必须填写正确的数字 UID')
        if uid and (not uid.isdigit() or uid == '0'):
            raise ValueError('UID 留空可自动识别；手动填写时必须是正确的数字 UID')
        try:
            private = self._private_path()
            data = json.loads(private.read_text()) if private.exists() else {}
        except Exception:
            raise ValueError('现有私密配置无法读取，未覆盖原文件') from None
        data.setdefault('mac', {'key': '', 'password': ''})
        sites = data.setdefault('sites', {})
        site = sites.setdefault(site_id, {})
        if mode == 'manual':
            if site_id == 'chiphell' and not cookie:
                cookie = str(site.get('manual_cookie') or '')
            accounts.parse_site_cookie(cookie, site_id)
        if uid:
            if site_id == 'chiphell' and uid != str(site.get('expected_uid') or ''):
                site.pop('cookiecloud_verified', None)
            site['expected_uid'] = uid
        if mode == 'manual':
            site['manual_cookie'] = cookie
        self._write_private(data)
        return site.get('expected_uid')

    def _bind_discovered_uid(self, site_id, uid):
        """Persist an identity proven by the authenticated site response."""
        uid = str(uid or '').strip()
        if site_id not in ('chiphell', 'dian115') or not uid.isdigit() or uid == '0':
            raise ValueError('site did not return a valid UID')
        current = self._uids.get(site_id)
        if current:
            if current != uid:
                raise ValueError('authenticated UID differs from the pinned account')
            return False
        private = self._private_path()
        data = json.loads(private.read_text()) if private.exists() else {}
        data.setdefault('mac', {'key': '', 'password': ''})
        site = data.setdefault('sites', {}).setdefault(site_id, {})
        site['expected_uid'] = uid
        self._write_private(data)
        self._uids[site_id] = uid
        logger.info(core.SITES[site_id]['name'] + '：已从登录成功的站点响应自动绑定 UID ' + uid)
        return True

    def _update_manual_account(self, account_id, name='', uid='', cookie=''):
        """Update one saved Sehuatang account without ever reading its Cookie into the UI."""
        account_id = str(account_id or '').strip().lower()
        if not accounts.ACCOUNT_ID.fullmatch(account_id):
            raise ValueError('账号标识格式错误')
        try:
            data = json.loads(self._private_path().read_text())
            catalog = accounts.load_sehuatang_accounts(data)
        except Exception:
            raise ValueError('现有私密配置无法读取，未覆盖原文件') from None
        current = next((item for item in catalog if item['id'] == account_id), None)
        if current is None:
            raise ValueError('要编辑的色花堂账号不存在')
        if current.get('legacy') or len(current.get('sources') or []) != 1 \
                or current['sources'][0].get('type') != 'manual':
            raise ValueError('该账号不是手动 Cookie 账号，请重新添加')
        new_name = str(name or '').strip() or current['name']
        new_uid = str(uid or '').strip() or current['expected_uid']
        new_cookie = str(cookie or '').strip() or current['sources'][0]['cookie']
        if not new_uid.isdigit() or new_uid == '0':
            raise ValueError('请填写正确的色花堂数字 UID')
        accounts.parse_manual_cookie(new_cookie)
        replacement = {
            'id': account_id, 'name': new_name, 'expected_uid': new_uid,
            'enabled': current['enabled'],
            'sources': [{
                'type': 'manual', 'label': new_name + ' 手动 Cookie',
                'cookie': new_cookie,
            }],
        }
        site = data['sites']['sehuatang']
        configured = site.get('accounts') or []
        site['accounts'] = [
            replacement if isinstance(item, dict)
            and str(item.get('id') or '').lower() == account_id else item
            for item in configured
        ]
        accounts.load_sehuatang_accounts(data)
        self._write_private(data)

    def _delete_manual_account(self, account_id):
        """Remove one manual account and its Cookie; retain audit history."""
        account_id = str(account_id or '').strip().lower()
        if not accounts.ACCOUNT_ID.fullmatch(account_id):
            raise ValueError('账号标识格式错误')
        try:
            data = json.loads(self._private_path().read_text())
            catalog = accounts.load_sehuatang_accounts(data)
        except Exception:
            raise ValueError('现有私密配置无法读取，未删除账号') from None
        try:
            data = accounts.remove_sehuatang_account(data, account_id)
        except ValueError as exc:
            messages = {
                'account not found': '要删除的色花堂账号不存在',
                'legacy account cannot be removed here': '旧版默认账号不能在这里删除，请先迁移为手动账号',
                'invalid account list': '账号列表格式错误，未删除账号',
            }
            raise ValueError(messages.get(str(exc), '账号配置校验失败，未删除账号')) from None
        self._write_private(data)
        _ACCOUNT_LOCKS.pop(account_id, None)

    @staticmethod
    def _decrypt(encrypted, key, password):
        derived = str(HashUtils.md5(key + '-' + password))[:16].encode()
        return json.loads(CryptoJsUtils.decrypt(encrypted, derived).decode('utf-8'))

    @staticmethod
    def _account_state_key(account_id, kind):
        if account_id == 'default':
            return f'sehuatang_{kind}_v1'
        return f'sehuatang_account_{account_id}_{kind}_v1'

    @staticmethod
    def _account_lock(account_id):
        with _STATE_LOCK:
            return _ACCOUNT_LOCKS.setdefault(account_id, threading.Lock())

    def _account_catalog(self):
        private = self._private_path()
        if not private.exists():
            raise ValueError('private account configuration missing')
        data = json.loads(private.read_text())
        catalog = accounts.load_sehuatang_accounts(data)
        if not catalog:
            raise ValueError('no Sehuatang account configured')
        mp_key = str(get_runtime_setting('COOKIECLOUD_KEY') or '').strip()
        owners = {}
        for account in catalog:
            if account.get('legacy'):
                continue
            for source in account['sources']:
                if source['type'] == 'manual':
                    continue
                key = mp_key if source['type'] == 'mp' else source['key']
                if key and key in owners:
                    raise ValueError('CookieCloud source is shared by multiple accounts')
                if key:
                    owners[key] = account['id']
        return data, catalog

    def _legacy_sources(self, private):
        result = []
        secondary = private.get('mac') or {}
        if secondary.get('key') and secondary.get('password'):
            result.append(dict(secondary, label='备用 CookieCloud 来源'))
        result.append({
            'label': 'MP 默认 CookieCloud 来源',
            'key': get_runtime_setting('COOKIECLOUD_KEY') or '',
            'password': get_runtime_setting('COOKIECLOUD_PASSWORD') or '',
        })
        return result

    def _find_sehuatang_account(self, account_id):
        private, catalog = self._account_catalog()
        account = next((item for item in catalog if item['id'] == account_id), None)
        if account is None:
            raise ValueError('unknown Sehuatang account')
        if not account['enabled']:
            raise ValueError('Sehuatang account disabled')
        if account.get('legacy') or any(
                source.get('type') != 'manual' for source in account['sources']):
            raise ValueError('Sehuatang accounts require manual Cookie')
        specs = accounts.resolve_sources(
            account,
            mp_key=get_runtime_setting('COOKIECLOUD_KEY') or '',
            mp_password=get_runtime_setting('COOKIECLOUD_PASSWORD') or '',
            legacy_sources=self._legacy_sources(private),
        )
        if (any(not spec.get('manual_cookie') for spec in specs)
                and not get_runtime_setting('COOKIECLOUD_ENABLE_LOCAL')):
            raise ValueError('MoviePilot local CookieCloud is disabled')
        return account, specs

    def sehuatang_accounts(self):
        """List account metadata without keys, passwords or cookies."""
        try:
            _, catalog = self._account_catalog()
            data = []
            for account in catalog:
                row = accounts.public_account(account)
                row['last'] = core.normalise(self.get_data(
                    self._account_state_key(account['id'], 'last')))
                data.append(row)
            return {'success': True, 'data': data}
        except Exception as exc:
            return {'success': False, 'message': '账号配置不可用：' + type(exc).__name__, 'data': []}

    def _record_sehuatang_account(self, account_id, result, now):
        result = core.normalise(result)
        history_key = self._account_state_key(account_id, 'history')
        history = self.get_data(history_key) or []
        retained = []
        for row in history:
            try:
                if core.stamp(row['checked_at']) >= now - timedelta(days=180):
                    retained.append(core.normalise(row))
            except (ValueError, TypeError, KeyError):
                pass
        retained.append(result)
        self.save_data(history_key, retained[-240:])
        self.save_data(self._account_state_key(account_id, 'last'), result)
        if result.get('logged_in') and isinstance(result.get('money'), int):
            self.save_data(self._account_state_key(account_id, 'balance'), result)
        if result.get('reward_confirmed'):
            self.save_data(self._account_state_key(account_id, 'success'), result)
        if result.get('checkin_confirmed'):
            self.save_data(self._account_state_key(account_id, 'checkin_success'), result)

    def login_sehuatang_account(self, account_id: str):
        """Verify one configured account without CAPTCHA or check-in submission."""
        return self._run_sehuatang_account(account_id, submit_checkin=False)

    def _run_sehuatang_account(self, account_id: str, submit_checkin=False,
                                notify=True):
        account_id = str(account_id or '').strip().lower()
        if not accounts.ACCOUNT_ID.fullmatch(account_id):
            return {'success': False, 'message': '账号标识格式错误'}
        with _STATE_LOCK:
            generation = self._generation
        lock = self._account_lock(account_id)
        if not lock.acquire(blocking=False):
            return {'success': False, 'message': '该账号已有登录核验正在执行'}
        now = self._now()
        try:
            account, specs = self._find_sehuatang_account(account_id)
            cloud_specs = [spec for spec in specs if not spec.get('manual_cookie')]
            manual_specs = [spec for spec in specs if spec.get('manual_cookie')]
            candidates, errors = core.load_candidates(
                cloud_specs, Path(get_runtime_setting('COOKIE_PATH')), self._decrypt,
                now, core.SITES['sehuatang']['domains'])
            for spec in manual_specs:
                try:
                    candidates.append(accounts.manual_candidate(spec, now))
                except Exception as exc:
                    errors.append({'source': spec['label'], 'reason': type(exc).__name__})
            candidates.sort(key=lambda row: core.stamp(row['updated_at']), reverse=True)
            proxy = get_runtime_setting('PROXY_HOST') if self._proxies.get('sehuatang', True) else None
            if self._proxies.get('sehuatang', True) and not proxy:
                raise ValueError('configured proxy missing')
            cancelled = lambda: self._generation != generation
            result = core.run_check(
                'sehuatang', candidates, account['expected_uid'], now,
                self.get_data(self._account_state_key(account_id, 'balance')),
                should_stop=cancelled, clock=self._now,
                proxies={'http': proxy, 'https': proxy} if proxy else None)
            if submit_checkin and result.get('logged_in') and not cancelled():
                existing = self.get_data(self._account_state_key(account_id, 'checkin_success'))
                if checkin.done_today(existing, self._now(), account['expected_uid']):
                    result.update({key: value for key, value in existing.items()
                                   if key.startswith('checkin_')})
                    result['checkin_confirmed'] = True
                else:
                    retry_key = self._account_state_key(account_id, 'retry')
                    state = self.get_data(retry_key) or {}
                    decision = retry.gate(state, self._now(), account['expected_uid'])
                    if decision == 'ready':
                        budget = retry.reserve(state, self._now(), account['expected_uid'])
                        self.save_data(retry_key, budget)
                        try:
                            chosen = next(c for c in candidates
                                          if c['label'] == result.get('source_label'))
                            addition = checkin.run_worker(
                                chosen, account['expected_uid'], proxy,
                                should_stop=cancelled, read_only=False,
                                retry_permit=retry.permit(budget))
                            if (addition.get('day') != result.get('day')
                                    or addition.get('uid') != account['expected_uid']):
                                addition = {
                                    'checkin_confirmed': False,
                                    'checkin_reward_confirmed': False,
                                    'checkin_status': 'failed',
                                    'checkin_error_type': 'AccountOrDayMismatch',
                                }
                        except Exception as exc:
                            addition = {
                                'checkin_confirmed': False,
                                'checkin_reward_confirmed': False,
                                'checkin_status': 'failed',
                                'checkin_error_type': type(exc).__name__,
                            }
                        result.update({key: value for key, value in addition.items()
                                       if key.startswith('checkin_')})
                        if isinstance(addition.get('checkin_money_after'), int):
                            result['money'] = addition['checkin_money_after']
                        succeeded = bool(result.get('checkin_confirmed'))
                        state = retry.finish(
                            budget, self._now(), succeeded,
                            '' if succeeded else retry.failure_reason(result),
                            stop_for_day=bool(result.get('checkin_stop_for_day')))
                        self.save_data(retry_key, state)
                        result.update(
                            checkin_retry_attempt=state['attempts'],
                            checkin_retry_limit=5,
                            checkin_next_retry_at=state['next_retry_at'],
                            checkin_retry_status=state['status'])
                    else:
                        result.update(
                            checkin_confirmed=False,
                            checkin_status='skipped_retry_' + decision,
                            checkin_retry_status=decision,
                            checkin_next_retry_at=state.get('next_retry_at'))
            if cancelled() or result.get('status') == 'cancelled':
                return {'success': False, 'message': '设置已变更，本次核验已停止'}
            result.update(
                site_id='sehuatang', account_id=account_id,
                account_name=account['name'], source_errors=errors,
                checkin_requested=bool(submit_checkin))
            with _STATE_LOCK:
                self._record_sehuatang_account(account_id, result, self._now())
            if submit_checkin and notify:
                self._notify_sehuatang_account(account, result)
            logger.info('自定义网站自动登录 [色花堂/' + account['name'] + ']：' + self._result_text(result))
            if submit_checkin:
                if result.get('checkin_confirmed'):
                    logger.info('自定义网站自动登录 [色花堂/' + account['name'] +
                                ']：验证码签到成功' +
                                (('，金钱 +' + str(result.get('checkin_reward_amount')))
                                 if result.get('checkin_reward_confirmed') else '，奖励待核验'))
                elif str(result.get('checkin_status') or '').startswith('skipped_retry_'):
                    logger.info('自定义网站自动登录 [色花堂/' + account['name'] +
                                ']：本次未提交验证码签到，重试状态=' +
                                str(result.get('checkin_retry_status') or '未知'))
                else:
                    logger.info('自定义网站自动登录 [色花堂/' + account['name'] +
                                ']：验证码签到未成功，原因=' +
                                str(result.get('checkin_failure_reason') or
                                    result.get('checkin_error_type') or '未取得完整证据'))
            success = bool(result.get('logged_in')) and (
                not submit_checkin or bool(result.get('checkin_confirmed')))
            return {'success': success, 'data': core.normalise(result)}
        except Exception as exc:
            failed = {
                'site_id': 'sehuatang', 'account_id': account_id,
                'day': now.date().isoformat(), 'checked_at': now.isoformat(),
                'logged_in': False, 'reward_confirmed': False,
                'status': 'failed', 'error_type': type(exc).__name__,
                'checkin_requested': bool(submit_checkin),
            }
            with _STATE_LOCK:
                self._record_sehuatang_account(account_id, failed, now)
            logger.warning('自定义网站自动登录 [色花堂/' + account_id + ']：账号核验未完成 ' + type(exc).__name__)
            return {'success': False, 'message': '账号核验未完成：' + type(exc).__name__}
        finally:
            lock.release()

    def _run_saved_credential(self, kind, target):
        if kind == 'sehuatang_account':
            return self._run_sehuatang_account(
                target, submit_checkin=bool(self._checkin_enabled))
        if kind == 'site':
            return self.run_site(target)
        return {'success': False, 'message': '未知的保存后任务'}

    def sehuatang_account_status(self, account_id: str):
        account_id = str(account_id or '').strip().lower()
        try:
            _, catalog = self._account_catalog()
            account = next(item for item in catalog if item['id'] == account_id)
        except (ValueError, StopIteration, json.JSONDecodeError):
            return {'success': False, 'message': '未知账号'}
        history = [core.normalise(row) for row in
                   self.get_data(self._account_state_key(account_id, 'history')) or []]
        return {'success': True, 'data': {
            'account': accounts.public_account(account),
            'last': core.normalise(self.get_data(self._account_state_key(account_id, 'last'))),
            'daily': core.daily_history(history, 'sehuatang', account['expected_uid']),
            'history': history,
        }}

    def run_site(self, site_id: str, verify_only=False):
        if site_id not in core.SITES:
            return {'success': False, 'message': '未知站点'}
        if site_id == 'dian115':
            return self._run_dian115(verify_only=verify_only)
        with _STATE_LOCK:
            if not self._enabled or site_id not in self._sites:
                return {'success': False, 'message': '插件或站点未启用'}
            if site_id == 'chiphell' and self._source_modes.get(site_id) == 'manual' and not self._uids.get(site_id):
                return {'success': False, 'message': '请先在查看数据中读取 Chiphell UID，再保存到插件设置'}
            generation = self._generation
        lock = _LOCKS[site_id]
        if not lock.acquire(blocking=False):
            return {'success': False, 'message': '该站点已有检查正在执行'}
        cancelled = lambda: not self._enabled or self._generation != generation
        site = core.SITES[site_id]
        budget = None
        try:
            success = self.get_data(site_id + '_success_v1')
            pending_checkin = verify_only or site_id == 'sehuatang' and self._checkin_enabled and not checkin.done_today(self.get_data('sehuatang_checkin_success_v1'), self._now(), self._uids.get(site_id))
            if core.done_today(success, self._now(), self._uids.get(site_id)) and not pending_checkin:
                with _STATE_LOCK:
                    if cancelled():
                        return {'success': False, 'message': '设置已变更，本次检查已停止'}
                    self._notify_login(site_id, success)
                    if site_id == 'sehuatang' and (self._checkin_enabled or verify_only):
                        self._notify_checkin(self.get_data('sehuatang_checkin_success_v1') or {})
                return {'success': True, 'data': {'site_id': site_id, 'skipped': True, 'message': '今日登录奖励已确认，跳过重复检查'}}
            if site_id == 'chiphell' or site_id == 'sehuatang' and self._checkin_enabled and not verify_only:
                now = self._now()
                state = self.get_data(site_id + '_retry_v1') or {}
                if site_id=='chiphell':
                    planned=retry.plan_chiphell(state,now,self._uids.get(site_id),self._chiphell_reward_records())
                    if planned!=state:self.save_data('chiphell_retry_v1',planned)
                    state=planned
                decision = retry.gate(state, now, self._uids.get(site_id))
                if decision == 'stale':
                    state = retry.finish(state, now, False, '上次任务中断，保留已用次数并延后重试')
                    self.save_data(site_id + '_retry_v1', state)
                    decision = retry.gate(state, now, self._uids.get(site_id))
                if decision != 'ready':
                    return {'success': True, 'data': {'site_id':site_id, 'skipped':True, 'retry_state':decision, 'next_retry_at':state.get('next_retry_at'), 'attempts':state.get('attempts',0), 'message':'未到下次检查时间或今日已停止'}}
                budget = retry.reserve(state, now, self._uids.get(site_id))
                self.save_data(site_id + '_retry_v1', budget)
            uid, specs = self._source_specs(site_id)
            candidates, errors = self._load_site_candidates(site_id, specs, self._now())
            refresh_status = {'attempted': False, 'found': False}
            verified_candidate = None
            proxy = get_runtime_setting('PROXY_HOST') if self._proxies[site_id] else None
            if self._proxies[site_id] and not proxy:
                raise ValueError('configured proxy missing')

            def run(rows):
                return core.run_check(site_id, rows, uid, self._now(), self.get_data(site_id + '_balance_v1'),
                                      should_stop=cancelled, clock=self._now,
                                      proxies={'http': proxy, 'https': proxy} if proxy else None)

            if site_id == 'chiphell' and self._source_modes.get(site_id) == 'mp':
                result, refresh_status, verified_candidate = self._check_chiphell_cookiecloud(
                    candidates, uid, self._now(), run, cancelled)
            else:
                result = run(candidates)
                result.pop('_candidate_index', None)
            if site_id == 'sehuatang' and (self._checkin_enabled or verify_only) and result.get('logged_in') and not cancelled():
                try:
                    chosen = next(c for c in candidates if c['label'] == result.get('source_label'))
                    addition = checkin.run_worker(chosen, uid, proxy, should_stop=cancelled, read_only=verify_only, retry_permit=retry.permit(budget) if budget else None)
                    # Browser failures never discard the independently verified login.
                    if addition.get('day') != result.get('day') or addition.get('uid') != uid or result.get('day') != self._now().date().isoformat():
                        addition = {'checkin_confirmed':False, 'checkin_reward_confirmed':False, 'checkin_status':'failed', 'checkin_error_type':'AccountOrDayMismatch'}
                    result.update({k:v for k,v in addition.items() if k.startswith('checkin_')})
                    if isinstance(addition.get('checkin_money_after'), int):
                        result['money'] = addition['checkin_money_after']
                        old = self.get_data(site_id + '_balance_v1') or {}
                        if isinstance(old.get('money'), int) and not isinstance(old.get('money'), bool) and old.get('uid') in (None, uid):
                            result['money_change'] = result['balance_change'] = result['money'] - old['money']
                    if result.get('day') == self._now().date().isoformat():
                        result['checked_at'] = self._now().isoformat()
                except InterruptedError:
                    return {'success': False, 'message': '设置已变更，本次检查已停止'}
                except Exception as exc:
                    result.update(checkin_confirmed=False, checkin_reward_confirmed=False, checkin_status='failed', checkin_error_type=type(exc).__name__)
            if site_id == 'sehuatang' and (self._checkin_enabled or verify_only) and not result.get('logged_in'):
                result.update(checkin_confirmed=False, checkin_reward_confirmed=False, checkin_status='skipped_login_unverified', checkin_error_stage='login')
            with _STATE_LOCK:
                if cancelled() or result.get('status') == 'cancelled':
                    return {'success': False, 'message': '设置已变更，本次检查已停止'}
                if verified_candidate is not None:
                    self._remember_chiphell_cookie(result['uid'], verified_candidate)
                    if budget is not None and not budget.get('uid'):
                        budget['uid'] = result['uid']
                result.update(site_id=site_id, source_errors=errors,
                              cookiecloud_refresh=refresh_status)
                if budget is not None:
                    (self._finish_chiphell_attempt if site_id == 'chiphell' else self._finish_checkin_attempt)(budget, result)
                    budget = None
                result = core.normalise(result)
                self._record(site_id, result, self._now())
                self._notify_login(site_id, result)
                if site_id == 'sehuatang' and (self._checkin_enabled or verify_only):
                    self._notify_checkin(result)
            if result.get('checkin_status'):
                logger.info('自定义网站自动签到 [色花堂]：' + json.dumps({k:v for k,v in result.items() if k.startswith('checkin_')}, ensure_ascii=False))
            logger.info(f'自定义网站自动登录 [{site["name"]}]：{self._result_text(result)}；检查时间={result["checked_at"]}；来源={result.get("source_label", "无有效来源")}；{site["currency"]}={result.get(site["balance_field"], "未知")}；奖励时间={result.get("reward_time") or "未确认"}')
            return {'success': bool(result.get('logged_in')) and (not (site_id == 'sehuatang' and (self._checkin_enabled or verify_only)) or bool(result.get('checkin_confirmed'))), 'data': result}
        except Exception as exc:
            with _STATE_LOCK:
                if cancelled():
                    return {'success': False, 'message': '设置已变更，本次检查已停止'}
                now = self._now()
                result = {'site_id': site_id, 'day': now.date().isoformat(), 'checked_at': core.display_time(now.isoformat()),
                          'logged_in': False, 'reward_confirmed': False, 'status': 'failed', 'error_type': type(exc).__name__}
                if budget is not None:
                    (self._finish_chiphell_attempt if site_id == 'chiphell' else self._finish_checkin_attempt)(budget, result)
                self._record(site_id, result, now)
            logger.warning(f'自定义网站自动登录 [{site["name"]}]：检查未完成 {type(exc).__name__}')
            return {'success': False, 'message': '检查未完成：' + type(exc).__name__}
        finally:
            lock.release()

    def _run_dian115(self, verify_only=False):
        with _STATE_LOCK:
            if not self._enabled or 'dian115' not in self._sites:
                return {'success': False, 'message': '颠影未启用'}
            generation = self._generation
        lock = _LOCKS['dian115']
        if not lock.acquire(blocking=False):
            return {'success': False, 'message': '颠影已有任务正在执行'}
        cancelled = lambda: not self._enabled or self._generation != generation
        try:
            uid, specs = self._source_specs('dian115')
            old = self.get_data('dian115_success_v1') or {}
            complete = (core.done_today(old, self._now(), uid) and old.get('signin_confirmed')
                        and (not self._dian_wheel or old.get('wheel_used', 0) >= 20))
            if complete and not verify_only:
                state = dian115.update_retry_state(
                    self.get_data('dian115_retry_v1') or {}, old,
                    self._now(), uid)
                self.save_data('dian115_retry_v1', state)
                self._notify_dian115(dict(old, read_only=False))
                return {'success': True, 'data': {'site_id':'dian115', 'skipped':True,
                                                'message':'今日签到与所选任务已完成'}}
            candidates, errors = self._load_site_candidates('dian115', specs, self._now())
            refreshed = False
            refresh_status = {'attempted': False, 'found': False}
            if self._source_modes.get('dian115') == 'mp' and not candidates:
                candidates, refresh_status = self._refresh_cookiecloud_candidates(
                    'dian115', self._now())
                refreshed = True
            proxy = get_runtime_setting('PROXY_HOST') if self._proxies['dian115'] else None
            if self._proxies['dian115'] and not proxy:
                raise ValueError('configured proxy missing')
            result = None
            attempts = []
            for candidate in candidates:
                if cancelled():
                    raise InterruptedError('cancelled')
                result = dian115.run_worker(candidate, uid, proxy, should_stop=cancelled,
                                           read_only=verify_only, wheel=self._dian_wheel,
                                           signin_mode=self._dian_signin_mode)
                attempts.append({'source':candidate['label'], 'status':result.get('status','failed')})
                # Never repeat a mutation against another CookieCloud source after login succeeded.
                if result.get('logged_in'):
                    if self._source_modes.get('dian115') == 'mp':
                        self._bind_discovered_uid('dian115', result.get('uid'))
                        uid = self._uids.get('dian115')
                    break
            if (result is not None and not result.get('logged_in')
                    and self._source_modes.get('dian115') == 'mp'
                    and not refreshed and not cancelled()):
                fresh, refresh_status = self._refresh_cookiecloud_candidates(
                    'dian115', self._now())
                refreshed = True
                if fresh:
                    candidate = fresh[0]
                    result = dian115.run_worker(
                        candidate, uid, proxy, should_stop=cancelled,
                        read_only=verify_only, wheel=self._dian_wheel,
                        signin_mode=self._dian_signin_mode)
                    attempts.append({'source': candidate['label'],
                                     'status': result.get('status', 'failed')})
                    candidates = fresh
                    if result.get('logged_in'):
                        self._bind_discovered_uid('dian115', result.get('uid'))
                        uid = self._uids.get('dian115')
            if result is None:
                result = dict(site_id='dian115', uid=uid, day=self._now().date().isoformat(),
                    checked_at=self._now().isoformat(), logged_in=False, reward_confirmed=False,
                    status='failed', dian_error='NoCookieCloudSession')
            result.update(source_errors=errors, attempts=attempts,
                          cookiecloud_refresh=refresh_status)
            with _STATE_LOCK:
                if cancelled():
                    raise InterruptedError('cancelled')
                now = self._now()
                state = dian115.update_retry_state(
                    self.get_data('dian115_retry_v1') or {}, result, now, uid)
                self.save_data('dian115_retry_v1', state)
                result.update(dian_retry_attempt=state.get('attempts', 0),
                              dian_retry_limit=dian115.RETRY_LIMIT,
                              dian_retry_status=state.get('status'),
                              dian_next_retry_at=state.get('next_retry_at'),
                              dian_retry_reason=state.get('last_reason'))
                self._record('dian115', result, now)
                if not verify_only:
                    self._notify_dian115(result)
            logger.info('自定义网站自动登录 [颠影]：' + self._result_text(result) +
                '；转盘=' + str(result.get('wheel_used','未知')) + '/20；积分=' + str(result.get('points','未知')))
            return {'success':bool(result.get('reward_confirmed')), 'data':core.normalise(result)}
        except Exception as exc:
            with _STATE_LOCK:
                if not cancelled() and not verify_only:
                    now = self._now()
                    uid = self._uids.get('dian115')
                    failed = {
                        'site_id': 'dian115', 'uid': uid,
                        'day': now.date().isoformat(),
                        'checked_at': now.isoformat(), 'logged_in': False,
                        'reward_confirmed': False, 'status': 'failed',
                        'dian_error': ('PageUnavailable' if isinstance(exc, TimeoutError)
                                       else type(exc).__name__),
                    }
                    state = dian115.update_retry_state(
                        self.get_data('dian115_retry_v1') or {}, failed,
                        now, uid)
                    self.save_data('dian115_retry_v1', state)
                    failed.update(dian_retry_attempt=state.get('attempts', 0),
                                  dian_retry_limit=dian115.RETRY_LIMIT,
                                  dian_retry_status=state.get('status'),
                                  dian_next_retry_at=state.get('next_retry_at'))
                    self._record('dian115', failed, now)
            logger.warning('颠影任务未完成：' + type(exc).__name__)
            return {'success':False, 'message':'颠影任务未完成：' + type(exc).__name__}
        finally:
            lock.release()

    def _notify_dian115(self, result):
        """One verified daily summary via MP; keep submission separate from delivery."""
        uid = self._uids.get('dian115')
        if not (self._enabled and self._notify and result.get('logged_in')
                and not result.get('read_only') and result.get('uid') == uid
                and result.get('day') == self._now().date().isoformat()):
            return
        complete = bool(result.get('reward_confirmed'))
        key = 'dian115_notified_v1'
        old = self.get_data(key) or {}
        fingerprint = [bool(result.get('signin_confirmed')), result.get('wheel_used'),
                       complete, result.get('dian_error')]
        if old.get('day') == result['day'] and old.get('uid') == uid:
            if old.get('complete') or old.get('fingerprint') == fingerprint or not complete:
                return
        history = [r for r in (self.get_data('dian115_history_v1') or [])
                   if r.get('uid') == uid and r.get('day') == result['day']
                   and r.get('logged_in') and not r.get('read_only')]
        reward = result.get('signin_reward_amount')
        if not isinstance(reward, int):
            reward = next((r['signin_reward_amount'] for r in history
                           if type(r.get('signin_reward_amount')) is int), None)
        sign = ('已确认' + (f'，本轮 +{reward} 积分' if isinstance(reward, int) else '，今日已完成')) if result.get('signin_confirmed') else '未确认'
        body = ['签到：' + sign,
                '检查时间：' + (core.display_time(result.get('checked_at')) or '未知')]
        if result.get('wheel_enabled'):
            body.append('今日抽奖：{}/{} 次；本轮完成 {} 次'.format(result.get('wheel_used', '未知'),
                result.get('wheel_limit', 20), result.get('wheel_completed_this_run', 0)))
            if type(result.get('wheel_used')) is int:
                body.append('今日抽奖消耗：{} 积分'.format(result['wheel_used'] * 5))
            if type(result.get('wheel_award_today')) is int:
                body.append('今日抽奖奖励：{} 积分'.format(result['wheel_award_today']))
        before, after = result.get('points_before'), result.get('points')
        baseline = next((r['points_before'] for r in history if type(r.get('points_before')) is int), None)
        if baseline is not None:
            before = baseline
        change = f'（净变化 {after-before:+d}）' if type(before) is int and type(after) is int else ''
        body.extend(['积分余额：{} → {}{}'.format(before if before is not None else '未知',
                     after if after is not None else '未知', change),
                     'Cookie 来源：' + str(result.get('source_label') or '未知')])
        if not complete:
            body.append('未完成原因：' + str(result.get('dian_error') or result.get('wheel_status') or '等待核验'))
            if result.get('dian_next_retry_at'):
                body.append('下次重试：' + str(result['dian_next_retry_at']) + '（10 分钟后）')
        try:
            title = '【颠影】签到与抽奖' + ('完成' if complete else '待处理')
            event_key = 'customsitelogin:dian115:{}:{}:{}'.format(
                uid, result['day'], 'complete' if complete else 'pending')
            if not self._send_checkin_chat(title, '\n'.join(body), event_key=event_key):
                return
            self.save_data(key, {'day': result['day'], 'uid': uid, 'complete': complete,
                'fingerprint': fingerprint, 'status': 'confirmed',
                'submitted_at': core.display_time(self._now().isoformat()), 'reward_confirmed': complete})
            logger.info('颠影签到抽奖汇总：已提交所选 MP 通知渠道')
        except Exception as exc:
            logger.warning('颠影通知提交失败，任务结果已保留：' + type(exc).__name__)

    def verify_dian115(self):
        return self.run_site('dian115', verify_only=True)

    def _finish_chiphell_attempt(self,budget,result):
        state=retry.finish_chiphell(budget,self._now(),result)
        self.save_data('chiphell_retry_v1',state)
        result.update(login_retry_attempt=state['attempts'],login_retry_limit=5,login_next_retry_at=state['next_retry_at'],login_retry_status=state['status'],login_retry_reason=state['last_reason'])
        if state.get('last_error'):result['login_failure_reason']=state['last_error']
        if state.get('reward_window_estimate'):result.update(login_reward_window_estimate=state['reward_window_estimate'],login_reward_window_basis=state['reward_window_basis'])
        logger.info(f'Chiphell 第 {state["attempts"]}/5 次：'+state['last_reason']+'；下次：'+(state['next_retry_at'] or '今日停止'))

    def _chiphell_reward_records(self):
        return [self.get_data('chiphell_'+kind+'_v1') for kind in ('success','balance','last')]

    def retry_chiphell(self):
        if not (self.get_state() and 'chiphell' in self._sites):return {'success':True,'data':{'skipped':True,'reason':'disabled'}}
        now=self._now();state=self.get_data('chiphell_retry_v1') or {};uid=self._uids.get('chiphell')
        if self._source_modes.get('chiphell') == 'manual' and not uid:
            return {'success': True, 'data': {'skipped': True, 'reason': 'uid_required'}}
        if core.done_today(self.get_data('chiphell_success_v1'),now,uid):return {'success':True,'data':{'skipped':True,'reason':'already_done'}}
        if state.get('day')!=now.date().isoformat() or state.get('uid')!=uid:
            records=self._chiphell_reward_records()
            if not any(isinstance(row,dict) and row.get('uid')==uid and row.get('logged_in') for row in records):return {'success':True,'data':{'skipped':True,'reason':'no_pending_retry'}}
        response=self.run_site('chiphell')
        data=response.get('data') or {}
        if data.get('retry_state'):data['reason']=data['retry_state']
        return response

    def _notify_chiphell_reward(self,result):
        now=self._now();uid=self._uids.get('chiphell');old=self.get_data('chiphell_reward_notified_v1') or {}
        if not (self._enabled and self._notify and core.done_today(result,now,uid)):return
        if old.get('day')==now.date().isoformat() and old.get('uid')==uid:return
        body='\n'.join(['登录奖励：已确认 邪恶指数 +1','核验时间：'+core.display_time(now.isoformat()),'站内奖励时间：'+(core.display_time(result.get('reward_time')) or '未知'),'邪恶指数：'+str(result.get('evil','未知')),'总积分：'+str(result.get('total','未知')),'今日奖励已确认，停止当天检查。'])
        try:
            if self._send_checkin_chat('【自定义网站奖励到账】Chiphell',body):self.save_data('chiphell_reward_notified_v1',{'day':now.date().isoformat(),'uid':uid,'status':'submitted','at':core.display_time(now.isoformat())})
        except Exception as exc:logger.warning('Chiphell 奖励通知未确认接收：'+type(exc).__name__)

    def _finish_checkin_attempt(self, budget, result):
        success = bool(result.get('checkin_confirmed'))
        reason = '' if success else retry.failure_reason(result)
        state = retry.finish(budget, self._now(), success, reason, stop_for_day=bool(result.get('checkin_stop_for_day')))
        self.save_data('sehuatang_retry_v1', state)
        result.update(checkin_retry_attempt=state['attempts'], checkin_retry_limit=5,
                      checkin_next_retry_at=state['next_retry_at'], checkin_retry_status=state['status'])
        if not success:result['checkin_failure_reason']=reason
        logger.info(f'色花堂签到第 {state["attempts"]}/5 次：'+('成功，停止当天重试' if success else reason)+'；下次：'+(state['next_retry_at'] or '今日停止'))
        if not success and self._notify:
            body='\n'.join(['检查时间：'+core.display_time(self._now().isoformat()), f'本日尝试：{state["attempts"]}/5', '失败原因：'+reason, '下次尝试：'+(state['next_retry_at'] or '今日停止，次日再检查')])
            try:
                if self._send_checkin_chat('【自定义网站签到待重试】色花堂',body):
                    self.save_data('sehuatang_retry_notice_v1',{'attempt_id':state.get('attempt_id'),'status':'submitted','at':core.display_time(self._now().isoformat())})
            except Exception as exc:logger.warning('色花堂失败通知未确认接收：'+type(exc).__name__)

    def retry_sehuatang(self):
        if not (self.get_state() and self._checkin_enabled and 'sehuatang' in self._sites):
            return {'success':True, 'data':{'skipped':True,'reason':'disabled'}}
        manual = [account for account in self._sehuatang_accounts
                  if account.get('enabled') and not account.get('legacy')]
        if manual:
            now = self._now()
            results = {}
            for account in manual:
                retry_key = self._account_state_key(account['id'], 'retry')
                state = self.get_data(retry_key) or {}
                if (state.get('day') != now.date().isoformat()
                        or state.get('uid') != account['expected_uid']):
                    results[account['id']] = {'success': True, 'data': {
                        'skipped': True, 'reason': 'no_pending_retry'}}
                    continue
                if checkin.done_today(
                        self.get_data(self._account_state_key(account['id'], 'checkin_success')),
                        now, account['expected_uid']):
                    results[account['id']] = {'success': True, 'data': {
                        'skipped': True, 'reason': 'already_done'}}
                    continue
                decision = retry.gate(state, now, account['expected_uid'])
                if decision not in ('ready', 'stale'):
                    results[account['id']] = {'success': True, 'data': {
                        'skipped': True, 'reason': decision,
                        'next_retry_at': state.get('next_retry_at')}}
                    continue
                results[account['id']] = self._run_sehuatang_account(
                    account['id'], submit_checkin=True, notify=False)
            self._notify_sehuatang_batch(manual, results)
            return {'success': all(row.get('success') for row in results.values()),
                    'data': results}
        now=self._now();state=self.get_data('sehuatang_retry_v1') or {}
        if state.get('day')!=now.date().isoformat() or state.get('uid')!=self._uids.get('sehuatang'):
            return {'success':True,'data':{'skipped':True,'reason':'no_pending_retry'}}
        if checkin.done_today(self.get_data('sehuatang_checkin_success_v1'),now,self._uids.get('sehuatang')):
            return {'success':True,'data':{'skipped':True,'reason':'already_done'}}
        decision=retry.gate(state,now,self._uids.get('sehuatang'))
        if decision not in ('ready','stale'):
            return {'success':True,'data':{'skipped':True,'reason':decision,'next_retry_at':state.get('next_retry_at')}}
        return self.run_site('sehuatang')

    def run_sehuatang_accounts(self):
        """Run every enabled manual account while keeping account state isolated."""
        if not (self.get_state() and 'sehuatang' in self._sites):
            return {'success': True, 'data': {'skipped': True, 'reason': 'disabled'}}
        configured = [account for account in self._sehuatang_accounts
                      if account.get('enabled') and not account.get('legacy')]
        if not configured:
            return self.run_site('sehuatang')
        results = {
            account['id']: self._run_sehuatang_account(
                account['id'], submit_checkin=bool(self._checkin_enabled),
                notify=False)
            for account in configured
        }
        if self._checkin_enabled:
            self._notify_sehuatang_batch(configured, results)
        return {'success': all(row.get('success') for row in results.values()),
                'data': results}

    def retry_enabled_sites(self):
        """Single scheduler entry for all one-minute retry state machines."""
        results = {}
        if 'chiphell' in self._sites:
            results['chiphell'] = self.retry_chiphell()
        if self._checkin_enabled and 'sehuatang' in self._sites:
            results['sehuatang'] = self.retry_sehuatang()
        if 'dian115' in self._sites:
            results['dian115'] = self.retry_dian115()
        return {'success': all(row.get('success') for row in results.values()),
                'data': results}

    def retry_dian115(self):
        """Run one due 颠影 retry; the scheduler calls this once per minute."""
        if not (self.get_state() and 'dian115' in self._sites):
            return {'success': True, 'data': {'skipped': True, 'reason': 'disabled'}}
        now = self._now()
        uid = self._uids.get('dian115')
        state = self.get_data('dian115_retry_v1') or {}
        if (state.get('day') != now.date().isoformat()
                or state.get('uid') != str(uid or '')
                or state.get('status') not in ('waiting', 'running')):
            return {'success': True, 'data': {
                'skipped': True, 'reason': 'no_pending_retry'}}
        decision = dian115.retry_due(state, now, uid)
        if decision != 'ready':
            return {'success': True, 'data': {
                'skipped': True, 'reason': decision,
                'next_retry_at': state.get('next_retry_at')}}
        reserved = dian115.reserve_retry(state, now, uid)
        self.save_data('dian115_retry_v1', reserved)
        return self._run_dian115()

    def verify_sehuatang(self):
        return self.run_site('sehuatang', verify_only=True)

    def run_all(self):
        results = {
            key: self.run_sehuatang_accounts() if key == 'sehuatang' else self.run_site(key)
            for key in self._sites
        }
        return {'success': self._enabled and all(x['success'] for x in results.values()), 'data': results}

    def _record(self, site_id, result, now):
        prefix = site_id + '_'
        result = core.normalise(result)
        history = self.get_data(prefix + 'history_v1') or []
        retained = []
        for row in history:
            try:
                if core.stamp(row['checked_at']) >= now - timedelta(days=180):
                    retained.append(core.normalise(row))
            except (ValueError, TypeError, KeyError):
                pass
        retained.append(result)
        self.save_data(prefix + 'history_v1', retained[-240:])
        self.save_data(prefix + 'last_v1', result)
        if result.get('logged_in') and isinstance(result.get(core.SITES[site_id]['balance_field']), int):
            self.save_data(prefix + 'balance_v1', result)
        if result.get('reward_confirmed'):
            self.save_data(prefix + 'success_v1', result)
        if site_id == 'sehuatang' and result.get('checkin_confirmed'):
            self.save_data('sehuatang_checkin_success_v1', result)

    def _send_checkin_chat(self, title, body, event_key=None):
        """Submit to the chosen MP channel instances, or use normal MP broadcast."""
        if not self._notify:
            return False
        selected = list(getattr(self, '_notification_channel_ids', []))
        if not selected:
            if event_key:
                from app.schemas.message import Message
                self.chain.post_message_strict(
                    Message(mtype=NotificationType.SiteMessage, title=title, text=body),
                    event_key=event_key)
            else:
                self.post_message(
                    mtype=NotificationType.SiteMessage, title=title, text=body)
            return True
        targets, _ = self._selected_notification_targets()
        if not targets:
            logger.warning('通知未发送：所选 MoviePilot 通知渠道均不存在、已停用或类型不受支持')
            return False
        for target in targets:
            channel = getattr(NotificationChannel, target['enum_name'])
            if event_key:
                from app.schemas.message import Message
                self.chain.post_message_strict(
                    Message(channel=channel, source=target['name'],
                            mtype=NotificationType.SiteMessage, title=title, text=body),
                    event_key=event_key + ':' + target['id'])
            else:
                self.post_message(
                    channel=channel, source=target['name'],
                    mtype=NotificationType.SiteMessage, title=title, text=body)
        return True

    def _notify_sehuatang_account(self, account, result):
        """Queue one verified check-in notice per manual account and Beijing day."""
        uid = str(account.get('expected_uid') or '')
        if not (self._enabled and self._notify and result.get('checkin_confirmed')
                and result.get('uid') == uid
                and result.get('day') == self._now().date().isoformat()):
            return
        key = self._account_state_key(account['id'], 'checkin_notified')
        old = self.get_data(key) or {}
        if (old.get('day'), old.get('uid')) == (result['day'], uid):
            return
        amount = result.get('checkin_reward_amount')
        reward = ('已核验 金钱 +' + str(amount)
                  if result.get('checkin_reward_confirmed') and isinstance(amount, int)
                  else '已签到，新增奖励待核验')
        body = '\n'.join([
            '账号：' + account['name'] + '（UID ' + uid + '）',
            '签到：成功',
            '检查时间：' + str(result.get('checkin_checked_at') or
                              core.display_time(result.get('checked_at')) or '未知'),
            '签到奖励：' + reward,
            '金钱余额：{} → {}'.format(
                result.get('checkin_money_before', '未知'),
                result.get('checkin_money_after', '未知')),
            'Cookie 来源：' + str(result.get('checkin_source') or
                                  result.get('source_label') or '未知'),
        ])
        try:
            if not self._send_checkin_chat('【自定义网站签到】色花堂 · ' + account['name'], body):
                return
            self.save_data(key, {
                'day': result['day'], 'uid': uid, 'status': 'queued',
                'submitted_at': core.display_time(self._now().isoformat()),
            })
            logger.info('色花堂账号 [' + account['name'] + ']：签到通知已提交 MP 通知队列')
        except Exception as exc:
            logger.warning('色花堂账号 [' + account['name'] +
                           ']：通知提交失败 ' + type(exc).__name__)

    def _notify_sehuatang_batch(self, configured, results):
        """Send one combined success notice for a multi-account batch."""
        if not (self._enabled and self._notify):
            return
        today = self._now().date().isoformat()
        notified = set()
        for account in configured:
            uid = str(account.get('expected_uid') or '')
            key = self._account_state_key(account['id'], 'checkin_notified')
            old = self.get_data(key) or {}
            if (old.get('day'), old.get('uid')) == (today, uid):
                notified.add((account['id'], uid))
        entries = notification.sehuatang_batch_entries(
            configured, results, today, notified)
        if not entries:
            return
        body = '\n'.join([
            '本次完成账号：{} 个'.format(len(entries)),
            *[entry['line'] for entry in entries],
        ])
        try:
            if not self._send_checkin_chat(
                    '【自定义网站签到】色花堂 · {} 个账号'.format(len(entries)), body):
                return
            submitted = core.display_time(self._now().isoformat())
            for entry in entries:
                self.save_data(self._account_state_key(
                    entry['account_id'], 'checkin_notified'), {
                    'day': today,
                    'uid': entry['uid'],
                    'status': 'queued_batch',
                    'submitted_at': submitted,
                })
            logger.info('色花堂多账号签到：已合并提交 {} 个账号的通知'.format(len(entries)))
        except Exception as exc:
            logger.warning('色花堂多账号合并通知提交失败：' + type(exc).__name__)

    def _notify_checkin(self, result):
        if not (self._notify and result.get('checkin_confirmed')
                and result.get('uid') == self._uids.get('sehuatang')
                and result.get('day') == self._now().date().isoformat()):
            return
        old = self.get_data('sehuatang_checkin_notified_v1') or {}
        if (old.get('day'), old.get('uid')) == (result['day'], result['uid']):
            return
        amount = result.get('checkin_reward_amount')
        reward = f'已核验 金钱 +{amount}' if result.get('checkin_reward_confirmed') else '已签到，新增奖励待核验'
        body = '\n'.join([
            '签到：成功', '检查时间：' + result.get('checkin_checked_at', ''),
            '签到奖励：' + reward,
            f'金钱余额：{result.get("checkin_money_before", "未知")} → {result.get("checkin_money_after", "未知")}',
            f'累计签到：{result.get("checkin_days") if result.get("checkin_days") is not None else "未知"} 天；累计签到奖励：{result.get("checkin_reward_total") if result.get("checkin_reward_total") is not None else "未知"}',
            'Cookie 来源：' + result.get('checkin_source', '未知'),
            '奖励证据：' + result.get('checkin_evidence', '')])
        try:
            if not self._send_checkin_chat('【自定义网站签到】色花堂', body):
                logger.warning('色花堂签到结果已保留，但通知未提交到 MP 队列，通知标记未写入')
                return
            self.save_data('sehuatang_checkin_notified_v1', {'day':result['day'], 'uid':result['uid'], 'status':'submitted', 'at':core.display_time(self._now().isoformat())})
            logger.info('色花堂签到结果：已提交 MP 统一通知队列')
        except Exception as exc:
            logger.warning('色花堂签到通知提交失败：' + type(exc).__name__)

    def _notify_login(self, site_id, result):
        """Submit once per Beijing day/account to the existing notification route.

        Host post_message is asynchronous: marker means submitted, not delivered.
        Notification failures must never replace the independently verified login result.
        """
        if site_id == 'sehuatang':
            return
        if not self._enabled or not self._notify:
            return
        now = self._now()
        uid = self._uids.get(site_id)
        if not (result and result.get('logged_in') and uid and result.get('uid') == uid
                and result.get('day') == now.date().isoformat()):
            return
        key = site_id + '_notified_v1'
        old = self.get_data(key) or {}
        if (old.get('day'), old.get('uid')) == (result['day'], uid):
            if site_id=='chiphell' and result.get('reward_confirmed') and not old.get('reward_confirmed'):self._notify_chiphell_reward(result)
            return
        spec = core.SITES[site_id]
        row = core.normalise(result)
        reward = '已确认 +1（' + spec['currency'] + '）' if row.get('reward_confirmed') else '未确认（登录已成功，本次未确认奖励到账）'
        delta = row.get('balance_change')
        suffix = f'（较上次 {delta:+d}）' if isinstance(delta, int) else ''
        body = '\n'.join([
            '登录：成功',
            '检查时间：' + (row.get('checked_at') or '未知'),
            '每日登录奖励：' + reward,
            '积分：' + str(row.get('total', '未知')),
            spec['currency'] + '：' + str(row.get(spec['balance_field'], '未知')) + suffix,
            '奖励时间：' + (row.get('reward_time') or '未确认'),
            'Cookie 来源：' + (row.get('source_label') or '未知'),
        ])
        try:
            if not self._send_checkin_chat('【自定义网站登录成功】' + spec['name'], body):
                return
            self.save_data(key, {'day': result['day'], 'uid': uid,
                                 'submitted_at': core.display_time(now.isoformat()), 'status': 'submitted', 'reward_confirmed':bool(result.get('reward_confirmed'))})
            logger.info(f'自定义网站自动登录 [{spec["name"]}]：已向通知渠道提交今日登录成功通知')
        except Exception as exc:
            logger.warning(f'自定义网站自动登录 [{spec["name"]}]：通知提交失败 {type(exc).__name__}，登录记录已保留')

    def get_service(self):
        if not self.get_state():
            return []
        jobs = []
        scheduled_sites = []
        for key in self._sites:
            if key == 'chiphell' and self._source_modes.get(key) == 'manual' and not self._uids.get(key):
                continue
            if (key == 'sehuatang'
                    and not any(account.get('enabled') for account in self._sehuatang_accounts)
                    and self._uids.get('sehuatang') in (None, '0')):
                continue
            job = {'id': key, 'name': core.SITES[key]['name'] + ' 自动登录与奖励检查',
                   'trigger': CronTrigger.from_crontab(self._crons[key], timezone=core.TZ)}
            if key == 'sehuatang':
                job['func'] = self.run_sehuatang_accounts
            else:
                job.update(func=self.run_site, func_kwargs={'site_id': key})
            jobs.append(job)
            scheduled_sites.append(key)
        now = self._now()
        today = now.date().isoformat()
        catchup = self.get_data('startup_catchup_v1') or {}
        catchup_changed = False
        for index, key in enumerate(scheduled_sites):
            if catchup.get(key) == today or self._site_ran_today(key, today):
                continue
            trigger = CronTrigger.from_crontab(self._crons[key], timezone=core.TZ)
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            first_fire = trigger.get_next_fire_time(
                None, midnight - timedelta(microseconds=1))
            if not first_fire or first_fire > now:
                continue
            job = {
                'id': 'startup_catchup_' + key,
                'name': core.SITES[key]['name'] + ' 当天首次启动补跑',
                'trigger': DateTrigger(run_date=now + timedelta(seconds=10 + index * 3)),
            }
            if key == 'sehuatang':
                job['func'] = self.run_sehuatang_accounts
            else:
                job.update(func=self.run_site, func_kwargs={'site_id': key})
            jobs.append(job)
            catchup[key] = today
            catchup_changed = True
        if catchup_changed:
            self.save_data('startup_catchup_v1', catchup)
        if ('chiphell' in scheduled_sites or 'dian115' in self._sites
                or (self._checkin_enabled and 'sehuatang' in self._sites)):
            jobs.append({
                'id': 'site_retry_checks',
                'name': '站点失败与奖励重试检查',
                'trigger': CronTrigger.from_crontab('* * * * *', timezone=core.TZ),
                'func': self.retry_enabled_sites,
            })
        pending = list(getattr(self, '_pending_save_runs', []))
        self._pending_save_runs = []
        for index, (kind, target) in enumerate(pending):
            jobs.append({
                'id': f'after_save_{index}_{target}',
                'name': '保存后立即执行 · ' + target,
                'trigger': DateTrigger(run_date=self._now() + timedelta(seconds=5)),
                'func': self._run_saved_credential,
                'func_kwargs': {'kind': kind, 'target': target},
            })
        return jobs

    def _site_ran_today(self, site_id, today):
        """Whether every configured identity has at least one record today."""
        if site_id == 'sehuatang':
            configured = [account for account in self._sehuatang_accounts
                          if account.get('enabled') and not account.get('legacy')]
            if configured:
                return core.all_histories_ran_today((
                    self.get_data(self._account_state_key(account['id'], 'history')) or []
                    for account in configured), today)
        return any(row.get('day') == today for row in (
            self.get_data(site_id + '_history_v1') or []))

    def get_api(self):
        return [{'path':'/accounts/sehuatang','endpoint':self.sehuatang_accounts,'methods':['GET'],'auth':'apikey','summary':'列出已配置的色花堂账号，不返回 CookieCloud 凭据'},
                {'path':'/login/sehuatang/{account_id}','endpoint':self.login_sehuatang_account,'methods':['POST'],'auth':'apikey','summary':'核验指定色花堂账号登录与每日登录奖励，不提交验证码签到'},
                {'path':'/status/sehuatang/{account_id}','endpoint':self.sehuatang_account_status,'methods':['GET'],'auth':'apikey','summary':'读取指定色花堂账号的独立登录历史'},
                {'path':'/verify/dian115','endpoint':self.verify_dian115,'methods':['POST'],'auth':'apikey','summary':'只读核验颠影账号、签到和转盘次数，不消耗积分'},
                {'path':'/retry/chiphell','endpoint':self.retry_chiphell,'methods':['POST'],'auth':'apikey','summary':'按持久冷却与5次上限检查 Chiphell 登录及奖励'},
                {'path':'/retry/sehuatang','endpoint':self.retry_sehuatang,'methods':['POST'],'auth':'apikey','summary':'按持久冷却与5次上限检查待重试任务'},
                {'path': '/verify/sehuatang', 'endpoint': self.verify_sehuatang, 'methods':['POST'], 'auth':'apikey', 'summary':'只读核验色花堂签到，禁止请求或提交验证码'},
                {'path': '/run', 'endpoint': self.run_all, 'methods': ['POST'], 'auth': 'apikey', 'summary': '检查所有已启用站点'},
                {'path': '/run/{site_id}', 'endpoint': self.run_site, 'methods': ['POST'], 'auth': 'apikey', 'summary': '检查指定站点'},
                {'path': '/view', 'endpoint': self.set_view, 'methods': ['POST'], 'auth': 'bear', 'summary': '切换站点、日志视图与筛选'},
                {'path': '/status', 'endpoint': self.status, 'methods': ['GET'], 'auth': 'apikey', 'summary': '读取分站点历史'}]

    def status(self):
        sites = []
        for key, spec in core.SITES.items():
            sites.append({'id': key, 'name': spec['name'], 'enabled': self._enabled and key in self._sites,
                          'currency': spec['currency'], 'daily': core.daily_history(self.get_data(key + '_history_v1') or [], key, self._uids.get(key)), 'notification': self.get_data(key + '_notified_v1'), 'last': core.normalise(self.get_data(key + '_last_v1')),
                          'history': [core.normalise(row) for row in self.get_data(key + '_history_v1') or []]})
        return {'success': True, 'data': {'timezone': 'Asia/Shanghai', 'sites': sites}}

    @staticmethod
    def _result_text(row):
        if row and row.get('site_id') == 'dian115':
            if row.get('reward_confirmed'):
                return '签到与所选任务已确认'
            return '已登录，签到或转盘待完成' if row.get('logged_in') else '登录未确认'
        if row.get('reward_confirmed'):
            return '登录奖励已确认 +1'
        if row.get('logged_in'):
            return '已登录，奖励未确认'
        return '登录失败' if row else '尚未执行'

    def source_health(self):
        """Local read/decrypt diagnostics, never returns keys, passwords or cookies."""
        try:
            specs = [{'id': 'primary', 'key': get_runtime_setting('COOKIECLOUD_KEY') or '',
                      'password': get_runtime_setting('COOKIECLOUD_PASSWORD') or ''}]
            if not get_runtime_setting('COOKIECLOUD_ENABLE_LOCAL') and get_runtime_setting('COOKIECLOUD_HOST'):
                configured = bool(specs[0]['key'] and specs[0]['password'])
                return [{'id': 'primary', 'configured': configured, 'decrypted': False,
                         'remote': True, 'message': '远程来源 · 执行时读取' if configured else '远程来源凭据未配置'}]
        except Exception:
            specs = [{'id': 'primary', 'key': '', 'password': ''}]
        results = []
        for spec in specs:
            row = {'id': spec['id'], 'configured': bool(spec.get('key') and spec.get('password')),
                   'decrypted': False, 'uploaded_at': None, 'snapshot_at': None, 'message': '尚未配置'}
            if row['configured']:
                try:
                    key = spec['key']
                    if not re.fullmatch(r'[a-zA-Z0-9]{5,128}', key):
                        raise ValueError('invalid key')
                    path = Path(get_runtime_setting('COOKIE_PATH')) / (key + '.json')
                    if not path.exists():
                        row['message'] = '已配置，尚未收到上传'
                    else:
                        row['uploaded_at'] = datetime.fromtimestamp(path.stat().st_mtime, core.TZ).strftime('%Y-%m-%d %H:%M:%S')
                        envelope = json.loads(path.read_text())
                        data = self._decrypt(envelope['encrypted'], key, spec['password'])
                        if not isinstance(data, dict) or not isinstance(data.get('cookie_data'), dict):
                            raise ValueError('invalid upload')
                        site_cookies = {}
                        for site_id in ('chiphell', 'dian115'):
                            domains = core.SITES[site_id]['domains']
                            cookies = core.snapshot_cookies(data, self._now(), domains)
                            site_cookies[site_id] = {
                                'count': len(cookies),
                                'complete': core.cookies_complete(cookies, domains),
                            }
                        row.update(decrypted=True, message='已接入 · 解密正常',
                                   snapshot_at=core.display_time(data.get('update_time')),
                                   site_cookies=site_cookies)
                except Exception:
                    row['message'] = '上传存在，解密失败；请核对这份来源的 KEY / 密码' if row['uploaded_at'] else '来源读取失败，请核对配置'
            results.append(row)
        return results

    def view_state(self):
        raw = self.get_data('view_v1') or {}
        state = {'site_id': '', 'account_id': '', 'section': 'overview', 'days': 7,
                 'status': 'all', 'page': 1, 'day': '', 'record_id': ''}
        if isinstance(raw, dict):
            state.update({key: raw[key] for key in state if key in raw})
        if state['site_id'] not in core.SITES:
            state.update(site_id='', account_id='', section='overview')
        if state['account_id'] and not accounts.ACCOUNT_ID.fullmatch(state['account_id']):
            state['account_id'] = ''
        if state['section'] not in ['overview', 'daily', 'runs']:
            state['section'] = 'overview'
        if not state['site_id']:
            state['section'] = 'overview'
        if state['status'] not in ['all', 'success', 'failed', 'unconfirmed']:
            state['status'] = 'all'
        if state['days'] not in [0, 7, 30]:
            state['days'] = 7
        try:
            state['page'] = min(9999, max(1, int(state['page'])))
        except (TypeError, ValueError):
            state['page'] = 1
        return state

    def set_view(self, selection: dict = Body(...)):
        if not isinstance(selection, dict):
            return {'success': False, 'message': '视图参数格式错误', 'data': None}
        state = self.view_state()
        for key in state:
            if key in selection:
                state[key] = selection[key]
        if any(not isinstance(state[k],str) for k in
               ['site_id','account_id','section','status','day','record_id']):
            return {'success': False, 'message': '视图标识格式错误', 'data': None}
        if (state['site_id'] and state['site_id'] not in core.SITES) or state['section'] not in ['overview', 'daily', 'runs']:
            return {'success': False, 'message': '未知站点或视图', 'data': None}
        if state['status'] not in ['all', 'success', 'failed', 'unconfirmed'] or state['days'] not in [0, 7, 30]:
            return {'success': False, 'message': '未知筛选条件', 'data': None}
        if not isinstance(state['record_id'], str) or (state['record_id'] and not re.fullmatch(r'[0-9a-f]{16}', state['record_id'])):
            return {'success': False, 'message': '记录标识格式错误', 'data': None}
        try:
            if state['day']:
                datetime.strptime(state['day'], '%Y-%m-%d')
            state['page'] = min(9999, max(1, int(state['page'])))
        except (TypeError, ValueError):
            return {'success': False, 'message': '日期或页码格式错误', 'data': None}
        if not state['site_id'] or state['section'] == 'overview':
            state.update(site_id='', account_id='', section='overview')
        with _STATE_LOCK:
            self.save_data('view_v1', state)
        if state['site_id'] == 'chiphell' and selection.get('action') == 'read_chiphell_profile':
            return self._read_chiphell_profile()
        return {'success': True, 'message': '', 'data': state}

    def get_form(self):
        return ui.form(self)

    def get_page(self):
        return ui.page(self)

    @staticmethod
    def _details(row):
        labels = {'confirmed': '奖励已确认', 'unconfirmed': '已登录，奖励未确认', 'account_not_verified': '站点未确认登录，Cookie 可能已失效',
                  'profile_not_verified': '个人资料页未返回可核对的登录 UID，请检查 Cookie 是否有效',
                  'uid_mismatch': '站点返回的 UID 与绑定账号不符',
                  'snapshot_missing': '未收到本地 CookieCloud 快照',
                  'chiphell_no_cookies': '快照里没有未过期的 Chiphell Cookie',
                  'chiphell_auth_missing': '快照里有 Chiphell Cookie，但缺少登录凭据',
                  'chiphell_cloud_missing_auth': '即时同步结果中没有 Chiphell 登录凭据',
                  'cloud_download_empty': 'MoviePilot 未返回可用的 CookieCloud 数据',
                  'cloud_not_configured': 'MoviePilot CookieCloud 配置不完整，请核对 Key、加密密码和远程地址（如使用远程）',
                  'cloud_same_cookies': '即时同步没有取得不同的 Chiphell 登录凭据',
                  'ReadTimeout': '读取超时', 'ConnectTimeout': '连接超时', 'ConnectionError': '连接失败',
                  'UnicodeDecodeError': 'CookieCloud 解密失败，请核对本机 KEY 与加密密码',
                  'JSONDecodeError': 'CookieCloud 数据解密或解析失败', 'ValueError': '未找到完整有效的本站登录 Cookie，或数据未通过校验'}
        parts = [x.get('source', '') + '：' + labels.get(x.get('status'), '站点请求未完成') for x in row.get('attempts', [])]
        if row.get('error_type'):
            parts.append('检查未完成：' + labels.get(row['error_type'], '检查异常'))
        parts.extend(x.get('source', '') + '：' + labels.get(x.get('reason'), '来源暂不可用') for x in row.get('source_errors', []))
        refresh = row.get('cookiecloud_refresh') or {}
        if refresh.get('reason'):
            parts.append('CookieCloud：' + labels.get(refresh['reason'], '即时同步未完成'))
        if refresh.get('error_type'):
            parts.append('CookieCloud：' + labels.get(refresh['error_type'], '即时同步未完成'))
        return '；'.join(parts) or '无额外错误'
