"""Native MP layouts. Data pages use PageRender events, not FormRender bindings."""
import hashlib
import json
import math
from datetime import datetime, timedelta
from . import core

ENDPOINT = 'plugin/CustomSiteLogin/view'
PAGE_SIZE = 10
MUTED = 'opacity:.68;font-size:12px;line-height:1.6;'
COLORS = {'success':'#2ea87b','failed':'#e46e73','unconfirmed':'#d9a74b','pending':'#8492a6'}
MARKET_URL = 'https://github.com/Sunytshine/MoviePilot-Plugins'
PRIVATE_PATH = '/config/plugins/CustomSiteLogin/sources.json'


def node(component, content=None, text=None, **props):
    result = {'component': component}
    if content is not None:result['content'] = content
    if text is not None:result['text'] = str(text)
    if props:result['props'] = props
    return result


def button(text, params, *, active=False, icon=None, variant=None):
    props = {'variant': variant or ('tonal' if active else 'text'), 'size':'small', 'style':'text-transform:none;letter-spacing:0;'}
    if icon:props['prepend-icon'] = icon
    result = node('VBtn', text=text, **props)
    result['events'] = {'click': {'api': ENDPOINT, 'method':'POST', 'params':params}}
    return result


def badge(label, state):
    return node('span', text=label, style=f'display:inline-block;color:{COLORS.get(state,COLORS["pending"])};font-size:12px;font-weight:600;line-height:1.5;white-space:normal;')


def value(primary, secondary=None, *, tone=None):
    primary = '—' if primary is None else str(primary)
    children = [node('div',text=primary,style='font-weight:600;font-variant-numeric:tabular-nums;'+('color:'+tone+';' if tone else ''))]
    if secondary:children.append(node('div',text=secondary,style=MUTED))
    return node('div',content=children)


def table(headers, rows, *, label):
    def cell(v, tag):
        props={'style':'padding:13px 14px;text-align:left;vertical-align:top;border-bottom:1px solid rgba(var(--v-theme-on-surface),.08);'+('font-weight:500;opacity:.70;font-size:12px;white-space:nowrap;' if tag=='th' else 'font-size:13px;line-height:1.6;')}
        return node(tag,content=[v] if isinstance(v,dict) else None,text=None if isinstance(v,dict) else ('—' if v is None else v),**props)
    body=[node('tr',content=[cell(v,'td') for v in row]) for row in rows]
    if not body:body=[node('tr',content=[node('td',text='此筛选条件下没有记录',colspan=len(headers),style='padding:32px;text-align:center;opacity:.65;')])]
    return node('div',content=[node('table',content=[node('thead',content=[node('tr',content=[cell(h,'th') for h in headers])]),node('tbody',content=body)],style='width:100%;border-collapse:collapse;',**{'aria-label':label})],style='overflow-x:auto;border:1px solid rgba(var(--v-theme-on-surface),.10);border-radius:8px;')


def state_of(row, today=None):
    if not row or (today and row.get('day') != today):return 'pending','今日待执行' if today else '尚未执行'
    if not row.get('logged_in'):
        if row.get('dian_error') == 'NoCookieCloudSession':
            return 'failed','未找到可用 Cookie'
        if any(item.get('status') in ('uid_mismatch', 'AccountMismatch') for item in row.get('attempts', [])):
            return 'failed','UID 不一致'
        return 'failed','登录未通过'
    if row.get('site_id') == 'dian115':
        if row.get('reward_confirmed'):return 'success','签到与所选任务已确认'
        return 'unconfirmed','已登录 · 签到或转盘待完成'
    if row.get('checkin_status')=='failed':
        recognition=row.get('checkin_recognition') or {}
        if recognition and not row.get('checkin_captcha_submissions'):
            if recognition.get('submission_blocked'):return 'unconfirmed','登录成功 · 验证码提交被拦截'
            if recognition.get('accepted') is False and not recognition.get('verification_started'):return 'unconfirmed','登录成功 · 识别不足，未提交签到'
            return 'unconfirmed','登录成功 · 验证码提交未确认'
        return 'unconfirmed','登录成功 · 签到失败'
    if row.get('checkin_reward_confirmed'):return 'success','登录与签到奖励已确认'
    if row.get('checkin_confirmed'):return 'unconfirmed','已签到 · 新增奖励待核验'
    if row.get('reward_confirmed'):return 'success','奖励已确认'
    return 'unconfirmed','登录成功 · 奖励待确认'


def record_id(row):
    return hashlib.sha256(json.dumps(row,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()[:16]


def base_params(view, **updates):
    params={key:view[key] for key in
            ['site_id','account_id','section','days','status','page','day','record_id']
            if key in view}
    params.update(updates)
    return params


def pages(rows, view):
    total=len(rows);last=max(1,math.ceil(total/PAGE_SIZE));page=min(last,max(1,int(view.get('page') or 1)))
    return rows[(page-1)*PAGE_SIZE:page*PAGE_SIZE],page,last,total


def pager(view, page, last, total):
    items=[node('span',text=f'共 {total} 条 · 第 {page}/{last} 页',style=MUTED)]
    if page>1:items.append(button('上一页',base_params(view,page=page-1,record_id='')))
    if page<last:items.append(button('下一页',base_params(view,page=page+1,record_id='')))
    return node('div',content=items,style='display:flex;align-items:center;justify-content:flex-end;gap:8px;padding:12px 0;flex-wrap:wrap;')


def source_cards(sources):
    cards=[]
    for i,source in enumerate(sources):
        okay=source.get('decrypted',False)
        title='来源 A · MP 已有配置' if source['id']=='primary' else '来源 B · 可选备用来源'
        content=[node('div',text=title,style='font-weight:600;margin-bottom:6px;'),badge(source['message'],'success' if okay else 'pending' if source.get('remote') or not source.get('configured') else 'failed'),
                 node('div',text='最近本地上传：'+(source.get('uploaded_at') or '暂无上传'),style=MUTED),
                 node('p',text='自动读取 MP 原有 CookieCloud 配置，无需在这里重复填写。' if source['id']=='primary' else '这份来源由本插件独立保存，只在换 KEY / 加密密码时更新。',style=MUTED)]
        site_cookies = source.get('site_cookies') or {}
        if site_cookies:
            labels = []
            for site_id, name in (('chiphell', 'Chiphell'), ('dian115', '颠影')):
                status = site_cookies.get(site_id) or {}
                labels.append('{}：{}（{} 条）'.format(
                    name, ('找到登录 Cookie，待站点核验' if status.get('complete')
                           else '未找到登录 Cookie'),
                    status.get('count', 0)))
            content.insert(-1, node('div', text='；'.join(labels), style=MUTED))
        cards.append(node('VCol',content=[node('VCard',content=[node('VCardText',content=content)],variant='outlined',style='height:100%;')],cols=12,md=6))
    return node('VRow',content=cards,style='margin-bottom:16px;')


def code_block(title, text):
    """Render a dependency-free code block that is easy to select and copy."""
    return node('div', content=[
        node('div', text=title, style='font-size:12px;font-weight:600;margin:0 0 6px;'),
        node('pre', text=text, style=(
            'margin:0 0 14px;padding:12px 14px;border-radius:8px;overflow-x:auto;'
            'white-space:pre-wrap;overflow-wrap:anywhere;user-select:all;cursor:text;'
            'font:12px/1.65 ui-monospace,SFMono-Regular,Consolas,monospace;'
            'background:rgba(var(--v-theme-on-surface),.06);'
            'border:1px solid rgba(var(--v-theme-on-surface),.10);')),
    ])


def deployment_help():
    """Concise in-product deployment guide; code blocks remain client-copyable."""
    compose = 'environment:\n  PLUGIN_MARKET: ' + MARKET_URL
    backup = (
        "docker exec moviepilot sh -lc '\n"
        "stamp=$(date +%Y%m%d-%H%M%S)\n"
        "src=/config/plugins/CustomSiteLogin/sources.json\n"
        "dst=/config/plugins/CustomSiteLogin/backup-$stamp\n"
        "mkdir -p \"$dst\"\n"
        "[ ! -f \"$src\" ] || cp -a \"$src\" \"$dst/sources.json\"\n"
        "echo \"$dst\"\n'"
    )
    return node('details', content=[
        node('summary', text='安装、升级与备份帮助（代码可复制）',
             style='cursor:pointer;font-size:14px;font-weight:600;padding:12px 0;'),
        node('VAlert', text=(
            '推荐使用插件库安装。v1.8.0 已兼容 MoviePilot 自带的 numpy 2.5.x，'
            '不需要也不应在 /opt/venv 中手工升级 numpy。'),
             type='info', variant='tonal', density='compact',
             style='line-height:1.7;margin:0 0 14px;'),
        code_block('插件库地址', MARKET_URL),
        code_block('Docker Compose', compose),
        node('ol', content=[
            node('li', text='重新创建 MoviePilot 容器，进入插件市场刷新并安装或升级。'),
            node('li', text='首次配置先关闭总开关，填写自己的 Cookie/UID 后再启用。'),
            node('li', text='如需沿用已有凭据，备份后手动将 sources.json 放到以下路径。'),
        ], style='font-size:13px;line-height:1.9;padding-left:22px;margin:0 0 14px;'),
        code_block('凭据文件路径', PRIVATE_PATH),
        code_block('升级前备份', backup),
        node('p', text=(
            '复制提示：单击代码块后按 Ctrl+C；手机端长按复制。sources.json 含 Cookie，'
            '禁止上传到 GitHub、发送给他人或放入普通插件目录。'),
             style=MUTED + 'margin:0 0 8px;'),
    ], style=(
        'margin:4px 0 20px;padding:0 14px 10px;'
        'border:1px solid rgba(var(--v-theme-on-surface),.10);border-radius:8px;'))


def form(plugin):
    def col(child, md=12):
        return node('VCol', content=[child], cols=12, md=md, style='min-width:0;padding-top:16px;padding-bottom:16px;')

    def field(model, label, **extra):
        hint = extra.pop('hint', '')
        children = [node('VTextField', model=model, label=label, variant='outlined',
                         density='comfortable', **{'hide-details': True, **extra})]
        if hint:
            children.append(node('p', text=hint, style=MUTED + 'margin:10px 0 0;'))
        return node('div', content=children, style='padding-top:10px;margin-bottom:20px;')

    def switch(model, label, hint):
        return node('div', content=[
            node('VSwitch', model=model, label=label, color='primary', **{'hide-details': True}),
            node('p', text=hint, style=MUTED + 'margin:8px 0 0;'),
        ], style='margin-bottom:24px;')

    def note(text, kind='info'):
        return node('VAlert', text=text, type=kind, variant='tonal', density='compact',
                    style='line-height:1.7;margin-bottom:16px;')

    def section(title, subtitle, children):
        heading = [node('h3', text=title, style='font-size:17px;margin:0 0 8px;'),
                   node('p', text=subtitle, style='opacity:.75;line-height:1.7;margin:0 0 18px;')]
        return node('VCard', content=[node('VCardText', content=heading + children)],
                    variant='outlined', style='margin-bottom:18px;')

    def schedule(site_id):
        spec = core.SITES[site_id]
        defaults[site_id + '_cron'] = spec['cron']
        defaults[site_id + '_proxy'] = spec['proxy']
        return node('VExpansionPanels', content=[node('VExpansionPanel', content=[
            node('VExpansionPanelTitle', text='检查时间与网络 · 进阶设置'),
            node('VExpansionPanelText', content=[node('VRow', content=[
                col(field(site_id + '_cron', '定时检查周期（北京时间）',
                          hint=spec['cron'] + ' 表示每天 ' + {'sehuatang':'09:43、21:43','chiphell':'09:37、21:37','dian115':'09:17、21:17'}[site_id] + ' 检查。修改时需使用 Cron 表达式。')),
                col(switch(site_id + '_proxy', '通过 MoviePilot 的代理访问',
                           '代理地址沿用 MP 系统设置。色花堂的验证码签到需要可用代理。' if site_id == 'sehuatang' else '开启后沿用 MP 系统代理；关闭时直接连接本站。')),
            ])]),
        ], value=site_id)], style='margin-top:12px;')

    defaults = {'enabled': False, 'enabled_sites': list(core.SITES), 'notify': False,
                'mac_key': '', 'mac_password': '', 'sehuatang_checkin': False, 'dian115_wheel': False,
                'dian115_signin_mode': 'normal',
                'sehuatang_manual_id': '', 'sehuatang_manual_name': '',
                'sehuatang_manual_uid': '', 'sehuatang_manual_cookie': '',
                'chiphell_source_mode': 'mp', 'chiphell_manual_uid': '',
                'chiphell_manual_cookie': '', 'dian115_source_mode': 'mp',
                'dian115_manual_uid': '', 'dian115_manual_cookie': ''}
    uids = getattr(plugin, '_uids', {})
    sehuatang_accounts = getattr(plugin, '_sehuatang_accounts', [])
    manual_status = plugin.get_data('manual_account_update_status_v1') or {}
    manual_feedback = note(
        str(manual_status.get('message') or '') +
        ((' · ' + str(manual_status.get('at'))) if manual_status.get('at') else ''),
        'success' if manual_status.get('success') else 'error') if manual_status else node('div')

    account_panels = []
    for account in sehuatang_accounts:
        if not account.get('enabled') or account.get('legacy'):
            continue
        prefix = 'sehuatang_edit_' + account['id'] + '_'
        defaults.update({prefix + 'name': '', prefix + 'uid': '', prefix + 'cookie': '',
                         prefix + 'delete': False, prefix + 'delete_confirm': ''})
        account_panels.append(node('VExpansionPanel', content=[
            node('VExpansionPanelTitle', content=[
                node('VChip', text='已绑定账号：' + account['name'] +
                     '（UID ' + account['expected_uid'] + '）', variant='tonal', size='small'),
                node('span', text='编辑', style='margin-left:10px;color:rgb(var(--v-theme-primary));font-size:13px;font-weight:600;'),
            ], **{'hide-actions':True}, style='min-height:52px;'),
            node('VExpansionPanelText', content=[
                note('只填写需要修改的项目，留空会保留现有值。出于安全考虑，原 Cookie 永不回显。'),
                node('VRow', content=[
                    col(field(prefix + 'name', '新的显示名称（可留空）', autocomplete='off',
                              hint='当前：' + account['name'])),
                    col(field(prefix + 'uid', '新的数字 UID（可留空）', autocomplete='off',
                              hint='当前：' + account['expected_uid'])),
                ]),
                col(field(prefix + 'cookie', '新的完整 Cookie（可留空）', type='password',
                          autocomplete='new-password',
                          hint='Cookie 留空即继续使用已保存的值；填写后会覆盖旧 Cookie。')),
                node('p', text='修改后点击插件设置页底部的“保存”。保存成功会自动执行一次登录核验；开启验证码签到时继续尝试签到。',
                     style=MUTED),
                node('VDivider', style='margin:18px 0;'),
                node('VCheckbox', model=prefix + 'delete', label='删除这个账号',
                     color='error', **{'hide-details':True}),
                field(prefix + 'delete_confirm', '输入账号标识以确认删除：' + account['id'],
                      autocomplete='off', hint='勾选删除后，必须准确填写上面的账号标识再保存。Cookie 会移除，历史记录暂时保留。'),
            ]),
        ]))
    account_editor = node(
        'VExpansionPanels', content=account_panels, multiple=True,
        style='display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;margin-bottom:16px;align-items:start;') if account_panels else node(
            'VChip', text='尚未绑定色花堂账号', variant='tonal', size='small',
            style='margin-bottom:16px;')

    def site_credential_panel(site_id, cookie_hint):
        chiphell = site_id == 'chiphell'
        status = plugin.get_data(site_id + '_manual_update_status_v1') or {}
        feedback = note(
            str(status.get('message') or '') +
            ((' · ' + str(status.get('at'))) if status.get('at') else ''),
            'success' if status.get('success') else 'error') if status else node('div')
        return node('VExpansionPanels', content=[node('VExpansionPanel', content=[
            node('VExpansionPanelTitle', text='登录来源与手动凭据'),
            node('VExpansionPanelText', content=[
                node('VSelect', model=site_id + '_source_mode', label='Cookie 来源',
                     items=[{'title':'从 MoviePilot CookieCloud 读取','value':'mp'},
                            {'title':'手动输入 Cookie','value':'manual'}],
                     variant='outlined', density='comfortable',
                     **{'hide-details':True}, style='margin-bottom:16px;'),
                node('VRow', content=[
                    col(field(site_id + '_manual_uid', '数字 UID' if chiphell else '数字 UID（MP 来源可留空）', autocomplete='off',
                              hint=('不知道 UID 可先留空并保存 Cookie，再到「查看数据 → Chiphell」从个人主页读取。'
                                    if chiphell else 'MP CookieCloud 模式可留空，首次登录成功后从站点响应自动识别并绑定；手动 Cookie 模式必须填写。'))),
                    col(field(site_id + '_manual_cookie', '完整 Cookie（手动模式必填）',
                              type='password', autocomplete='new-password', hint=cookie_hint)),
                ]),
                note('保存后凭据只写入私密 sources.json。' + ('手动 Cookie 尚未绑定 UID 时，不会自动执行。' if chiphell else '总开关开启且站点已选中时，约 5 秒后自动执行一次。')),
                *([note('默认从 MoviePilot CookieCloud 读取。已绑定 UID 时只接受该账号；旧登录态失效后，只有同 UID 的新 Cookie 验证成功才会替换。手动模式单独保存。')]
                  if chiphell else []),
                feedback,
            ]),
        ], value=site_id + '-credential')], style='margin-bottom:16px;')
    site_select = node('VSelect', model='enabled_sites', label='要自动执行的网站',
                       multiple=True, chips=True,
                       items=[{'title': site['name'], 'value': key} for key, site in core.SITES.items()],
                       variant='outlined', style='margin-top:10px;',
                       **{'closable-chips': True, 'hide-details': True})
    basic = section('1 · 开启任务与选择网站', '操作顺序：同步浏览器 Cookie → 选择网站 → 开启任务 → 保存。', [
        switch('enabled', '开启自动任务（总开关）', '保存后生效。开启时运行所选网站的定时检查；关闭时停止自动任务。'),
        site_select,
        node('p', text='选中后，再按下方对应站点的设置执行。', style=MUTED + 'margin:12px 0 0;'),
        note('如果插件在当天第一个计划时间之后才启动，且该站点当天没有任何执行记录，会自动安排一次启动补跑；不会补跑未选择的网站。'),
    ])
    sehuatang = section('2 · 色花堂', '登录检查和验证码签到是两个步骤，奖励会分别核验。', [
        account_editor,
        note('色花堂只使用手动 UID/Cookie，不读取 MP CookieCloud。多账号通过 /accounts、/login、/status API 分别核验。'),
        node('VExpansionPanels', content=[node('VExpansionPanel', content=[
            node('VExpansionPanelTitle', text='手动添加或更新色花堂账号'),
            node('VExpansionPanelText', content=[
                node('VRow', content=[
                    col(field('sehuatang_manual_id', '账号标识', autocomplete='off',
                              hint='例如 main、account_2；用于 API 路径，保存后不能包含中文或空格。')),
                    col(field('sehuatang_manual_name', '显示名称', autocomplete='off',
                              hint='例如 主账号；仅用于界面和日志标签。')),
                ]),
                node('VRow', content=[
                    col(field('sehuatang_manual_uid', '数字 UID', autocomplete='off',
                              hint='填写个人资料链接 uid= 后面的数字。')),
                    col(field('sehuatang_manual_cookie', '完整 Cookie', type='password',
                              autocomplete='new-password',
                              hint='从已登录浏览器复制 Cookie 请求头，例如 xxx_saltkey=...; xxx_auth=...')),
                ]),
                note('四项填写后保存即写入 /config/plugins/CustomSiteLogin/sources.json；Cookie 字段不会保存在普通插件配置，也不会回显。相同账号标识会安全更新。'),
                manual_feedback,
            ]),
        ], value='manual-account')], style='margin-bottom:16px;'),
        note('① 登录检查：使用手动 Cookie 访问网站，核对账号与每日登录奖励。保存后会自动执行一次；开启下方签到开关时继续完成验证码签到。'),
        switch('sehuatang_checkin', '开启验证码签到', '开启后，在登录检查通过时继续进入签到页，识别验证码、提交签到并核对金钱到账。关闭时仅检查登录与每日登录奖励。'),
        node('p', text='当天已签到就跳过提交。失败后随机等待 60–120 分钟，每天最多 5 轮；最终以账号一致、签到状态和奖励证据判断结果。', style=MUTED),
        note('余额示例：上次 116 → 登录后 117（每日登录 +1）→ 签到后 119（签到 +2）。通知中的签到前后余额为 117 → 119，实际奖励以站点为准。'),
        schedule('sehuatang'),
    ])
    chiphell = section('3 · Chiphell', '访问网站领取每日登录奖励，并查询奖励记录确认是否到账。', [
        node('VChip', text='已绑定 UID ' + uids['chiphell'] if uids.get('chiphell') not in (None, '0') else '尚未绑定 UID',
             variant='tonal', size='small', style='margin-bottom:16px;'),
        site_credential_panel('chiphell', '从浏览器请求头复制；需要包含匹配的 *_saltkey 和 *_auth。选择 MP 来源时 Cookie 可留空。'),
        note('默认从 MP CookieCloud 读取；UID 可留空，首次登录成功后自动识别并绑定。也可切换为手动 Cookie。'),
        node('p', text='窗口内每天最多 5 轮，失败后随机等待 60–120 分钟；确认奖励到账后停止当天检查。页面没有独立的验证码签到开关。', style=MUTED),
        schedule('chiphell'),
    ])
    dian = section('4 · 颠影 MADREEL', '按所选模式签到，并按站点当天已完成次数补足转盘，最多 20 次。', [
        node('VChip', text='已绑定 UID ' + uids['dian115'] if uids.get('dian115') else '尚未绑定 UID',
             variant='tonal', size='small', style='margin-bottom:16px;'),
        site_credential_panel('dian115', '从浏览器请求头复制；手动模式必须包含 portal_token。选择 MP 来源时 Cookie 可留空。'),
        note('默认从 MP CookieCloud 读取；UID 可留空，首次访问 /api/portal/me 登录成功后自动识别并绑定。缺少 Cookie 或登录态失效时会即时同步一次 CookieCloud 后重试。也可切换为手动 Cookie。'),
        node('VSelect', model='dian115_signin_mode', label='签到模式',
             items=[{'title':'普通签到','value':'normal'},{'title':'幸运签到','value':'lucky'}],
             variant='outlined', density='comfortable', **{'hide-details':True},
             style='margin-top:12px;margin-bottom:20px;'),
        node('p', text='幸运签到使用站点现有的幸运奖励规则；不另行假设中奖概率或保底奖励。', style=MUTED),
        switch('dian115_wheel', '每日转盘补足 20 次', '每次消耗 5 积分，每天最多提交 20 次、消耗 100 积分。已有次数计入当天上限；余额不足、价格改变或提交结果不明时停止。'),
        node('p', text='09:17 执行，21:17 补查。转盘未满 20 次且不是积分不足等明确停止状态时，10 分钟后自动重试，当天最多补跑 20 轮；每轮都会先重新读取站点次数。关闭转盘只执行所选模式签到。', style=MUTED),
        schedule('dian115'),
    ])
    channel_options = plugin.notification_channel_options()
    notifications = section('5 · 结果通知', '色花堂合并同批多账号签到结果；Chiphell 和颠影发送各自登录、签到与奖励结果。', [
        switch('notify', '推送执行结果', '通过 MoviePilot 统一通知发送结果。'),
        node('VSelect', model='notification_channels', label='通知渠道（可多选）',
             items=channel_options, multiple=True, chips=True,
             variant='outlined', density='comfortable', style='margin:12px 0 16px;',
             **{'closable-chips':True, 'hide-details':True,
                'no-data-text':'未读取到已启用的 MoviePilot 通知渠道'}),
        note('留空：按 MoviePilot 默认规则发送到所有允许「站点」消息的渠道；选中：仅发送到这些名称对应的渠道。为兼容旧版 MP，选择按渠道类型和名称保存；渠道改名后需重新选择。'),
        note('接收平台及「站点」消息开关仍在「MP 设定 → 通知」中管理。插件不会读取或显示渠道 Token。'),
        note('这里选择的通知渠道对色花堂、Chiphell、颠影全部生效。色花堂定时批量执行时，同批成功账号合并为一条消息。'),
        node('p', text='色花堂每天成功后发送一条签到结果，包含签到奖励、签到前后余额和核验依据。失败进入重试时，可能另有待重试提醒。', style=MUTED),
    ])
    defaults['notification_channels'] = list(
        getattr(plugin, '_notification_channel_ids', []))
    return [node('VContainer', content=[basic, sehuatang, chiphell, dian, notifications],
                 fluid=True, style='padding:4px 2px;max-width:100%;')], defaults


def page(plugin):
    view=plugin.view_state();now=plugin._now();today=now.date().isoformat();sources=plugin.source_health()

    def newest(rows):
        valid=[]
        for row in rows:
            if not isinstance(row,dict):continue
            try:valid.append((core.stamp(row.get('checked_at')),core.normalise(row)))
            except (ValueError,TypeError):continue
        return max(valid,key=lambda pair:pair[0])[1] if valid else {}

    summaries=[]
    for key,spec in core.SITES.items():
        accounts_view=[]
        if key=='sehuatang':
            configured=[account for account in getattr(plugin,'_sehuatang_accounts',[])
                        if account.get('enabled') and not account.get('legacy')]
            for account in configured:
                prefix='sehuatang_account_'+account['id']+'_'
                account_history=plugin.get_data(prefix+'history_v1') or []
                account_last=core.normalise(plugin.get_data(prefix+'last_v1')) or {}
                account_balance=core.normalise(plugin.get_data(prefix+'balance_v1')) or {}
                accounts_view.append({'id':account['id'],'name':account['name'],
                                      'uid':account['expected_uid'],'last':account_last,
                                      'history':account_history,'balance':account_balance})
            if accounts_view:
                history=[row for account in accounts_view for row in account['history']]
                last=newest([account['last'] for account in accounts_view])
                balance=newest([account['balance'] for account in accounts_view])
            else:
                last=core.normalise(plugin.get_data(key+'_last_v1')) or {}
                history=plugin.get_data(key+'_history_v1') or []
                balance=plugin.get_data(key+'_balance_v1') or {}
        else:
            last=core.normalise(plugin.get_data(key+'_last_v1')) or {}
            history=plugin.get_data(key+'_history_v1') or []
            balance=plugin.get_data(key+'_balance_v1') or {}
        status,label=state_of(last,today)
        summaries.append({'id':key,'spec':spec,'last':last,'history':history,
                          'status':status,'label':label,'balance':balance,
                          'accounts':accounts_view,
                          'latest_account_name':last.get('account_name') or ''})
    metrics=[('已接入站点',len(summaries)),('今日登录成功',sum(x['status'] in ['success','unconfirmed'] for x in summaries)),('今日奖励确认',sum(x['status']=='success' for x in summaries)),('今日登录异常',sum(x['status']=='failed' for x in summaries))]
    header=node('div',content=[node('div',text='自定义网站 · 登录监控',style='font-size:22px;font-weight:650;letter-spacing:-.3px;'),node('div',text='北京时间 · '+now.strftime('%Y-%m-%d %H:%M:%S'),style=MUTED)],style='margin:0 0 18px;')
    counters=node('VRow',content=[node('VCol',content=[node('VCard',content=[node('VCardText',content=[node('div',text=title,style=MUTED),node('div',text=number,style='font-size:26px;font-weight:650;font-variant-numeric:tabular-nums;margin-top:4px;')])],variant='tonal')],cols=6,md=3) for title,number in metrics],style='margin-bottom:18px;')
    children=[header,counters]
    update=plugin.get_data('source_update_status_v1')
    if update:children.append(node('VAlert',text=update.get('at','')+' · '+update.get('message',''),type='success' if update.get('success') else 'warning',variant='tonal',density='compact',style='margin:0 0 18px;'))
    source_status = ('远程来源 · 执行时核验' if any(s.get('remote') for s in sources) else
                     f'{sum(s.get("decrypted", False) for s in sources)}/{len(sources)} 份本地快照可解密')
    source_detail=node('details',content=[node('summary',text='MP CookieCloud 状态 · '+source_status,style='cursor:pointer;font-size:13px;font-weight:500;padding:12px 0;'),source_cards(sources)],style='margin:4px 0 20px;')
    if not view['site_id']:
        children+=[source_detail,deployment_help(),node('h3',text='站点总览',style='font-size:16px;margin:12px 0;'),filters(view,overview=True)]
        rows=[]
        for summary in summaries:
            if summary['id']=='sehuatang' and summary['accounts']:
                for account in summary['accounts']:
                    account_status,account_label=state_of(account['last'],today)
                    rows.append(dict(summary,last=account['last'],history=account['history'],
                                     balance=account['balance'],status=account_status,
                                     label=account_label,account_id=account['id'],
                                     account_uid=account['uid'],
                                     latest_account_name=account['name']))
            else:
                rows.append(dict(summary,account_id='',account_uid=''))
        rows=sorted(rows,key=lambda x:(0 if x['status']=='failed' else 1,
                                      x['spec']['name'],x.get('latest_account_name','')))
        if view['status']!='all':rows=[x for x in rows if matches(x['status'],view['status'])]
        display,p,last,total=pages(rows,view);table_rows=[]
        for item in display:
            spec=item['spec'];latest=item['last'];balance=item['balance']
            enabled_label='已启用' if item['id'] in plugin._sites else '未启用'
            cookie_ready=any((source.get('site_cookies') or {}).get(item['id'],{}).get('complete')
                             for source in sources)
            if item['id'] not in plugin._sites and cookie_ready:
                enabled_label='Cookie 已就绪 · 任务未启用'
            if item['latest_account_name']:
                enabled_label=item['latest_account_name']+' · UID '+str(item.get('account_uid') or '未知')+' · '+enabled_label
            source_label='来源：'+latest.get('source_label','未取得有效 Cookie')
            if not latest and cookie_ready:
                source_label='CookieCloud 已找到完整登录 Cookie；尚未执行'
            elif item['id'] == 'chiphell' and not latest:
                source_label='尚未执行；首次检查后显示登录结果'
            table_rows.append([value(spec['name'],enabled_label),badge(item['label'],item['status']),
                value(balance.get(spec['balance_field']),spec['currency']+' · '+balance.get('day','暂无有效记录')),
                value(latest.get('checked_at'),source_label),
                button('查看记录',base_params(view,site_id=item['id'],account_id=item.get('account_id',''),
                       section='daily',page=1,status='all',day='',record_id=''),icon='mdi-arrow-right')])
        children += [table(['站点','今日状态','最近有效余额','最近检查',''],table_rows,label='站点总览'),pager(view,p,last,total)]
    else:
        item=next(x for x in summaries if x['id']==view['site_id']);spec=item['spec']
        selected_account=None
        if item['id']=='sehuatang' and view.get('account_id'):
            selected_account=next((account for account in item['accounts']
                                   if account['id']==view['account_id']),None)
            if selected_account:
                account_status,account_label=state_of(selected_account['last'],today)
                item=dict(item,last=selected_account['last'],history=selected_account['history'],
                          balance=selected_account['balance'],status=account_status,
                          label=account_label,accounts=[selected_account])
        history=item['history'];balance=item['balance']
        page_title=spec['name']+(' · '+selected_account['name'] if selected_account else '')
        back=button('所有站点',{'site_id':'','account_id':'','section':'overview','page':1,'status':'all','record_id':'','day':''},icon='mdi-arrow-left')
        children += [node('div',content=[back,node('h2',text=page_title,style='font-size:20px;margin:0;'),badge(item['label'],item['status'])],style='display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin:8px 0 18px;'),
                     node('div',text=f'最近有效余额：积分 {balance.get("total", "—")} · {spec["currency"]} {balance.get(spec["balance_field"], "—")}（{balance.get("day", "暂无记录")}）',style=MUTED+'margin:0 0 14px;'),
                     node('div',content=[button('每日变化',base_params(view,section='daily',page=1,day='',record_id=''),active=view['section']=='daily',icon='mdi-chart-timeline-variant'),button('执行日志',base_params(view,section='runs',page=1,day='',record_id=''),active=view['section']=='runs',icon='mdi-format-list-bulleted')],style='display:flex;gap:8px;border-bottom:1px solid rgba(var(--v-theme-on-surface),.12);padding:0 0 12px;margin-bottom:12px;'),filters(view)]
        if item['id'] == 'chiphell':
            lookup = getattr(plugin, '_chiphell_profile_result', None)
            controls = [button('从个人主页读取 UID', base_params(view, action='read_chiphell_profile'),
                               icon='mdi-account-search-outline', variant='tonal')]
            if lookup:
                controls.append(node('span', text=lookup['message'],
                                     style='user-select:text;color:'+COLORS['success' if lookup['ok'] else 'failed']+';'))
            children.append(node('div', content=controls, style='display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:0 0 16px;'))
        if item['id'] in ('chiphell','sehuatang'):
            budget_key=(f'sehuatang_account_{selected_account["id"]}_retry_v1'
                        if selected_account else item['id']+'_retry_v1')
            budget_uid=selected_account['uid'] if selected_account else plugin._uids.get(item['id'])
            budget=plugin.get_data(budget_key) or {}
            if budget.get('day')==today and budget.get('uid')==budget_uid:
                labels={'done':'已成功，今日停止','waiting':'等待重试','waiting_reward':'登录成功，等待奖励','waiting_window':'未到预计领取窗口，不消耗次数','running':'正在执行','exhausted':'已达上限，次日再试','blocked':'今日停止','ready':'待执行'}
                text=f'今日尝试 {budget.get("attempts",0)}/5 · '+labels.get(budget.get('status'),'待核验')
                if budget.get('last_error'):text+='；上次原因：'+budget['last_error']
                elif budget.get('last_reason'):text+='；说明：'+budget['last_reason']
                if budget.get('next_retry_at'):text+='；下次尝试：'+budget['next_retry_at']
                if item['id']=='chiphell' and budget.get('reward_window_estimate'):text+='（领取窗口依据历史记录保守估算）'
                children.append(node('VAlert',text=text,type='success' if budget.get('status')=='done' else 'info',variant='tonal',style='margin-bottom:16px;line-height:1.7;'))
        cutoff=(now.date()-timedelta(days=view['days']-1)).isoformat() if view['days'] else ''
        if view['section']=='daily':
            if item['id']=='sehuatang' and item['accounts']:
                daily=[]
                for account in item['accounts']:
                    account_daily=core.daily_history(
                        account['history'],'sehuatang',account['uid'])
                    for row in account_daily:
                        row.update(account_id=account['id'],account_name=account['name'],uid=account['uid'])
                    daily.extend(account_daily)
                daily.sort(key=lambda row:str(row.get('checked_at') or row.get('day') or ''),reverse=True)
            else:
                daily=core.daily_history(history,item['id'],plugin._uids.get(item['id']))
            rows=[r for r in daily if (not cutoff or r['day']>=cutoff) and (view['status']=='all' or matches('failed' if not r['logged_in'] else 'success' if r['reward_status'].startswith('已确认') else 'unconfirmed',view['status']))]
            display,p,last,total=pages(rows,view);rendered=[]
            for row in display:
                def delta(number, previous):
                    if not isinstance(number,int):return '尚无比较基准'
                    label='变化 '+f'{number:+d}'
                    if previous:
                        gap=(datetime.fromisoformat(row['day'])-datetime.fromisoformat(previous)).days
                        label+=' · 较 '+previous+('（跨日累计）' if gap>1 else '')
                    return label
                st='failed' if not row['logged_in'] else 'success' if row['reward_status'].startswith('已确认') else 'unconfirmed'
                day_secondary=f'{row["attempts_count"]} 次执行'
                if row.get('account_name'):day_secondary=row['account_name']+' · '+day_secondary
                rendered.append([value(row['day'],day_secondary),value(row['total'],delta(row['total_change'],row.get('previous_total_observed_day'))),value(row['balance'],delta(row['balance_change'],row.get('previous_observed_day'))),
                    badge('曾登录，最近未通过' if row['logged_in'] and row['latest_failed'] else '登录成功' if row['logged_in'] else '登录未通过','failed' if row['latest_failed'] else st),
                    badge(row['reward_status'],'success' if st=='success' else 'pending'),button('查看当天',base_params(view,section='runs',day=row['day'],page=1,status='all',record_id=''))])
            headers=['日期','总积分',spec['currency'],'登录','登录奖励','']
            if item['id']=='dian115':
                headers=['日期','积分余额','登录','签到与转盘','']
                for rendered_row in rendered:rendered_row.pop(1)
            if item['id']=='sehuatang':
                headers.insert(-1,'签到奖励')
                for rendered_row,day_row in zip(rendered,display):
                    events=[r for r in history if r.get('day')==day_row['day']
                            and r.get('uid')==day_row.get('uid',plugin._uids.get('sehuatang'))
                            and (not day_row.get('account_id') or r.get('account_id')==day_row['account_id'])
                            and r.get('checkin_status')]
                    confirmed=[r for r in events if r.get('checkin_reward_confirmed')]
                    signed=[r for r in events if r.get('checkin_confirmed')]
                    label='已确认 +'+str(confirmed[-1]['checkin_reward_amount']) if confirmed else '已签到，金额待核验' if signed else '签到失败' if events else '尚无签到记录'
                    rendered_row.insert(-1,badge(label,'success' if confirmed else 'unconfirmed' if signed else 'failed' if events else 'pending'))
            children += [table(headers,rendered,label='每日积分变化'),pager(view,p,last,total),
                node('p',text=('变化按相邻有效观测日计算；签到和转盘完成状态以站点返回为准。本次积分变化可能包含其他操作，不等同于转盘净收益。' if item['id']=='dian115' else '变化按相邻有效观测日计算；缺测日期不记作 0。余额变化可能包含其他操作，登录 +1 单独以站点奖励记录核验。'),style=MUTED)]
        else:
            def when(row):
                try:return core.stamp(row.get('checked_at'))
                except (TypeError,ValueError):return datetime.min.replace(tzinfo=core.TZ)
            ordered=sorted(history,key=when,reverse=True)
            rows=[r for r in ordered if (not cutoff or str(r.get('checked_at',''))[:10]>=cutoff) and (not view['day'] or str(r.get('checked_at',''))[:10]==view['day']) and (view['status']=='all' or matches(state_of(r)[0],view['status']))]
            display,p,last,total=pages(rows,view);rendered=[]
            if view['day']:children.append(node('div',content=[node('span',text='正在查看 '+view['day'],style=MUTED),button('清除日期',base_params(view,day='',page=1,record_id=''))],style='display:flex;align-items:center;gap:8px;'))
            for row in display:
                st,label=state_of(row);normal=core.normalise(row)
                rendered.append([normal.get('checked_at'),badge(label,st),value(row.get('source_label','未取得有效来源'),normal.get('source_update')),
                                 value(row.get(spec['balance_field']),spec['currency']),button('详情',base_params(view,record_id=record_id(row)),icon='mdi-text-box-search-outline')])
            children += [table(['检查时间','结果','Cookie 来源','观测余额',''],rendered,label='执行日志'),pager(view,p,last,total)]
            selected=next((r for r in rows if record_id(r)==view['record_id']),None)
            if selected:
                normal=core.normalise(selected);st,label=state_of(selected)
                details=[node('div',content=[node('h3',text='执行详情',style='font-size:16px;margin:0;'),button('收起',base_params(view,record_id=''))],style='display:flex;justify-content:space-between;align-items:center;'),
                         node('div',text=normal.get('checked_at',''),style=MUTED),badge(label,st),node('p',text='奖励核验：'+(('签到与所选任务已确认' if item['id']=='dian115' else '已确认 +1，'+(normal.get('reward_time') or '')) if selected.get('reward_confirmed') else '尚未取得当天奖励的完整证据'),style='font-size:13px;line-height:1.7;'),
                         node('p',text='执行路径：'+plugin._details(selected),style='font-size:13px;line-height:1.8;overflow-wrap:anywhere;')]
                if item['id'] == 'chiphell' and not selected.get('reward_confirmed'):
                    reason = core.SITES['chiphell']['adapter'].REWARD_REASONS.get(selected.get('reward_reason'))
                    if reason:
                        details.append(node('p', text=reason + '；站内最近奖励时间：' + (normal.get('reward_time') or '未取得'), style=MUTED))
                if item['id'] == 'dian115':
                    details += [node('p', text='签到：'+('今日已确认' if selected.get('signin_confirmed') else '未确认')+
                        '；转盘：'+str(selected.get('wheel_used','未知'))+'/'+str(selected.get('wheel_limit',20))+
                        '；本轮完成：'+str(selected.get('wheel_completed_this_run',0))+' 次', style='font-size:13px;line-height:1.8;'),
                        node('p', text='本轮积分：'+str(selected.get('points_before','未知'))+' → '+str(selected.get('points','未知'))+
                        '；转盘状态：'+{'complete':'今日次数已完成','ready':'待执行','insufficient_points':'积分不足，已停止','price_changed':'价格变化，已停止','submission_uncertain':'上次提交结果不明，已停止','attempt_limit':'已达本地提交上限','invalid_status':'站点次数未通过核验'}.get(selected.get('wheel_status'),'未确认')+
                        ('；只读核验，未提交签到或抽奖' if selected.get('read_only') else ''), style=MUTED)]
                    if selected.get('dian_error'):
                        details.append(node('p', text='未完成原因：'+selected['dian_error'], style=MUTED))
                    if selected.get('dian_retry_status'):
                        retry_text = ('今日补跑：{}/{} 轮；状态：{}'.format(
                            selected.get('dian_retry_attempt', 0),
                            selected.get('dian_retry_limit', 20),
                            {'waiting':'等待 10 分钟后重试', 'running':'正在补跑',
                             'done':'已完成', 'blocked':'今日停止',
                             'exhausted':'已达补跑上限'}.get(
                                 selected.get('dian_retry_status'), '未确认')))
                        if selected.get('dian_next_retry_at'):
                            retry_text += '；下次：' + selected['dian_next_retry_at']
                        details.append(node('p', text=retry_text,
                                            style=MUTED+'line-height:1.8;'))
                if selected.get('checkin_status'):
                    label='已确认签到金钱 +'+str(selected.get('checkin_reward_amount')) if selected.get('checkin_reward_confirmed') else '站点显示已签到，新增奖励待核验' if selected.get('checkin_confirmed') else '签到失败：'+str(selected.get('checkin_failure_reason') or selected.get('checkin_error_type','未取得完整证据'))
                    details += [node('p',text='签到：'+label,style='font-size:13px;line-height:1.8;'),node('p',text='签到前后金钱：'+str(selected.get('checkin_money_before','—'))+' → '+str(selected.get('checkin_money_after','—'))+'；累计签到 '+str(selected.get('checkin_days','—'))+' 天；验证码：'+', '.join(selected.get('checkin_captcha_types') or []),style=MUTED)]
                if selected.get('checkin_retry_attempt'):
                    text=f'本日第 {selected["checkin_retry_attempt"]}/5 次'
                    if selected.get('checkin_failure_reason'):text+='；失败原因：'+selected['checkin_failure_reason']
                    text+='；下次尝试：'+(selected.get('checkin_next_retry_at') or '今日停止')
                    details.append(node('p',text=text,style=MUTED+'line-height:1.8;'))
                recognition=selected.get('checkin_recognition') or {}
                if recognition:
                    text=f'图形识别：提示目标 {recognition.get("target_count","未知")} 个，背景候选 {recognition.get("candidate_count","未知")} 个；'+('已提交校验' if selected.get('checkin_captcha_submissions') else '未提交校验')
                    details.append(node('p',text=text,style=MUTED+'line-height:1.8;'))
                if selected.get('login_retry_attempt'):
                    text=f'本日第 {selected["login_retry_attempt"]}/5 次；'+str(selected.get('login_retry_reason') or '')+'；下次检查：'+(selected.get('login_next_retry_at') or '今日停止')
                    details.append(node('p',text=text,style=MUTED+'line-height:1.8;'))
                children.append(node('VCard',content=[node('VCardText',content=details)],variant='outlined',style='margin-top:18px;'))
    children.append(node('div',text='记录保留：每站最近 180 天，最多 240 次执行。切换视图和筛选不会修改历史。',style=MUTED+'margin-top:16px;'))
    return [node('VContainer',content=children,fluid=True,style='padding:6px 0;max-width:100%;')]


def matches(state, selected):
    return (state in ['success','unconfirmed']) if selected=='success' else state==selected


def filters(view, overview=False):
    controls=[]
    if not overview:
        controls += [button(label,base_params(view,days=days,page=1,day='',record_id=''),active=view['days']==days) for label,days in [('近 7 天',7),('近 30 天',30),('全部日期',0)]]
        controls.append(node('span',text='·',style='opacity:.35;padding:0 4px;'))
    controls += [button(label,base_params(view,status=status,page=1,record_id=''),active=view['status']==status) for label,status in [('全部','all'),('登录成功','success'),('登录失败','failed'),('奖励待确认','unconfirmed')]]
    return node('div',content=controls,style='display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin:10px 0 16px;')
