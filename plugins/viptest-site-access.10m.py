#!/usr/bin/env python3
"""<xbar.title>SAP</xbar.title>
<xbar.desc>用真浏览器登录 Keycloak，列出可查询的站点，并复制所选站点的 HTTP Basic 密码</xbar.desc>
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True  # Keep the repo free of __pycache__
sys.path.insert(0, str(ROOT / 'lib'))
from viptest_common import PluginError, otp_gate, otp_mark, otp_settings, totp
from viptest_browser import Browser

CONFIG = ROOT / 'viptest-config.json'
CACHE = ROOT / '.viptest-site-access.json'
PROFILE = ROOT / '.viptest-browser-profile'
OTP_STATE = ROOT / '.viptest-otp.json'
LOCK = ROOT / '.viptest-site-access.lock'
BASE = 'https://censor.viptest.co'
LIST_PATH = '/site-access/list'
DEFAULT_SITE = 'VIPTest'
USAGE = """用法:
  viptest-site-access.10m.py                     显示 SwiftBar 菜单（只读本地缓存）
  viptest-site-access.10m.py --list [--json]     登录后列出可查询密码的站点
  viptest-site-access.10m.py --password [--json] 取默认站点（site_access_site）密码，仅输出密码
  viptest-site-access.10m.py --get 站点名|ID     取指定站点密码，仅输出密码
  viptest-site-access.10m.py --copy              取密码并写入剪贴板
选项: --site 名称|ID  --max-age 秒  --no-cache  --debug"""
DEBUG = False
STAGE = '启动'


def log(message):
    if DEBUG:
        print(f'[{time.strftime("%H:%M:%S")}] {message}', file=sys.stderr, flush=True)


def stage(message):
    global STAGE
    STAGE = message
    log(message)


def describe_error(exc):
    if isinstance(exc, PluginError):
        return str(exc)
    if type(exc).__name__ == 'TimeoutError':
        return '等待页面元素超时（可能卡在 WAF 验证或页面结构变更）'
    if isinstance(exc, RuntimeError) and str(exc):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        return f'找不到文件：{exc.filename}'
    if isinstance(exc, OSError):
        return f'{type(exc).__name__}（errno={exc.errno}）'
    # Arbitrary exception text can contain passwords or page content.
    return f'{type(exc).__name__}（--debug 可查看代码位置）'


def log_exception(exc):
    log(describe_error(exc))
    for frame in traceback.extract_tb(exc.__traceback__):
        log(f'  {Path(frame.filename).name}:{frame.lineno} in {frame.name}')


def notify(title, message):
    script = [
        '-e', 'on run argv',
        '-e', 'display notification (item 1 of argv) with title (item 2 of argv) sound name "default"',
        '-e', 'end run',
    ]
    try:
        subprocess.run(['/usr/bin/osascript', *script, message[:400], title],
                       check=False, timeout=10, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


ROWS_JS = """() => Array.from(document.querySelectorAll('#basic-auth-sites tbody tr')).map(tr => {
    const csrf = tr.querySelector('input[name="_csrf"]');
    const cell = tr.querySelector('td');
    return {
        id: tr.dataset.siteId,
        name: (tr.querySelector('.lookup-row-site')?.textContent || '').trim(),
        account: (cell?.textContent || '').replace('Account', '').trim(),
        csrf: csrf ? csrf.value : ''
    };
})"""


def login(browser, config):
    username = config.get('site_access_username')
    password = config.get('site_access_password')
    if username and password:
        # 预注入 Basic，避免浏览器弹出原生登录框。
        browser.set_basic(username, password)
    stage('打开 Site Access 查询页')
    browser.goto(BASE + '/site-access',
                 selectors=('form[action^="/site-access"]', '#basic-auth-sites'), config=config)
    if '401 Authorization Required' in browser.text():
        if username and password:
            raise PluginError('Site Access 网关拒绝了 site_access_username / site_access_password')
        raise PluginError('Site Access 网关要求 Basic 认证，请配置 site_access_username / site_access_password')
    if browser.page.locator('#basic-auth-sites').count():
        log('站点会话缓存仍有效，无需重新登录')
        return
    stage('提交登录表单，跳转 Keycloak')
    browser.page.locator('form[action^="/site-access"] button[type="submit"]').click()
    browser.wait_ready(('#kc-form-login', '#kc-otp-login-form', '#otp', '#basic-auth-sites'), 90)
    period = otp_settings(config['totp'])[3]

    def gate():
        remaining = period - time.time() % period
        if remaining < 3:
            time.sleep(remaining + 0.2)
        otp_gate(OTP_STATE, period)
        config['totp_code'] = totp(config['totp'])

    browser.login_keycloak(config, gate=gate, mark=lambda: otp_mark(OTP_STATE))
    stage('确认站点列表')
    try:
        browser.page.wait_for_url(lambda url: 'censor.viptest.co' in url, timeout=90000)
    except Exception:
        raise PluginError('Keycloak/TOTP 登录失败') from None
    browser.goto(BASE + LIST_PATH, selectors=('#basic-auth-sites',), config=config)
    if not browser.page.locator('#basic-auth-sites').count():
        raise PluginError('Keycloak/TOTP 登录未回到站点列表')


def extract_rows(browser):
    return browser.page.evaluate(ROWS_JS)


def reveal(browser, row):
    stage('请求所选站点的密码')
    result = browser.page.evaluate("""async ({csrf, id}) => {
        const data = new FormData();
        data.append('_csrf', csrf);
        data.append('id', id);
        const response = await fetch('/site-access/reveal', {
            method: 'POST',
            headers: {'X-Requested-With': 'XMLHttpRequest'},
            body: data,
            credentials: 'same-origin'
        });
        return {status: response.status, body: await response.text()};
    }""", {'csrf': row['csrf'], 'id': row['id']})
    if result.get('status') != 200:
        raise PluginError(f'密码接口返回 HTTP {result.get("status")}，登录状态可能已过期')
    try:
        data = json.loads(result['body'])
    except ValueError:
        raise PluginError('密码接口没有返回 JSON，可能登录状态已过期') from None
    password = data.get('password')
    if not isinstance(password, str) or not password:
        raise PluginError('密码接口没有返回密码')
    return password


def read_config():
    try:
        config = json.loads(CONFIG.read_text())
    except FileNotFoundError:
        raise PluginError('缺少 viptest-config.json，请复制 viptest-config.example.json') from None
    except ValueError:
        raise PluginError('viptest-config.json 不是有效 JSON') from None
    if CONFIG.stat().st_mode & 0o077:
        raise PluginError('请先执行 chmod 600 viptest-config.json')
    for key in ('username', 'password', 'totp'):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise PluginError('请配置 ' + key)
    username = config.get('site_access_username') or config.get('basic_username') or 'support'
    if not isinstance(username, str) or ':' in username or not username.strip():
        raise PluginError('site_access_username 不能为空或包含冒号')
    password = config.get('site_access_password')
    if password is not None and (not isinstance(password, str) or re.search(r'[\r\n]', password)):
        raise PluginError('site_access_password 必须是单行字符串')
    config['site_access_username'] = username.strip()
    config['site'] = config.get('site_access_site') or DEFAULT_SITE
    wait = config.get('site_access_wait', 240)
    config['site_access_wait'] = wait if isinstance(wait, int) and 10 <= wait <= 900 else 240
    ttl = config.get('site_access_password_ttl', 480)
    config['ttl'] = ttl if isinstance(ttl, int) and 0 < ttl <= 3600 else 480
    otp_settings(config['totp'])
    return config


def read_cache():
    try:
        value = json.loads(CACHE.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_cache(value):
    tmp = CACHE.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(CACHE)


def resolve(rows, target):
    target = (target or '').strip()
    if not target:
        raise PluginError('请指定站点名或 ID')
    matches = [row for row in rows if row['id'] == target] if target.isdigit() else \
        [row for row in rows if row['name'].casefold() == target.casefold()]
    if len(matches) != 1:
        names = '、'.join(row['name'] for row in rows)
        raise PluginError(f'站点“{target}”不存在或不唯一；可用：{names}')
    return matches[0]


def load_rows(config, cache):
    browser = Browser(PROFILE, log=log, notify=notify)
    try:
        login(browser, config)
        rows = extract_rows(browser)
    finally:
        browser.close()
    if not rows:
        raise PluginError('站点列表为空或页面结构已变化')
    save_cache(dict(cache, base=BASE, list={'at': time.time(), 'sites': rows}))
    return rows


def copy_password(password):
    result = subprocess.run(['/usr/bin/pbcopy'], input=password.encode(), capture_output=True, timeout=10)
    if result.returncode != 0:
        raise PluginError('写入剪贴板失败')


def emit_rows(rows, options):
    if options['json']:
        print(json.dumps([{'id': row['id'], 'name': row['name'], 'account': row['account']} for row in rows],
                         ensure_ascii=False))
        return
    for row in rows:
        print(f"{row['id']}\t{row['name']}\t{row['account']}")


def emit_password(row, password, options):
    if options['copy']:
        copy_password(password)
        notify('Site Access 密码', f"{row['name']}（{row['account']}）已复制到剪贴板")
    if options['json']:
        print(json.dumps({'id': row['id'], 'site': row['name'], 'account': row['account'], 'password': password},
                         ensure_ascii=False))
    else:
        print(password)


def run(options):
    config = read_config()
    cache = read_cache()
    if cache.get('base') != BASE:
        # Old host cache: site ids are host-specific, never reuse them.
        cache = {'base': BASE}
    sites = (cache.get('list') or {}).get('sites') or []
    now = time.time()

    if options['list']:
        ttl = config['ttl'] if options['max_age'] is None else options['max_age']
        if not options['force'] and sites and now - (cache.get('list') or {}).get('at', 0) < ttl:
            return emit_rows(sites, options)
        return emit_rows(load_rows(config, cache), options)

    target = options['site'] or config['site']
    ttl = config['ttl'] if options['max_age'] is None else options['max_age']
    row = None
    if sites:
        try:
            row = resolve(sites, target)
        except PluginError:
            row = None
    cached = ((cache.get('passwords') or {}).get(row['id']) if row else None) or {}
    if not options['force'] and cached.get('password') and now - cached.get('at', 0) < ttl:
        log(f'使用 {ttl} 秒内的密码缓存（{row["name"]}）')
        return emit_password(row, cached['password'], options)

    browser = Browser(PROFILE, log=log, notify=notify)
    try:
        login(browser, config)
        rows = extract_rows(browser)
        if not rows:
            raise PluginError('站点列表为空或页面结构已变化')
        save_cache(dict(cache, base=BASE, list={'at': time.time(), 'sites': rows}))
        stage('核对目标站点')
        row = resolve(rows, target)
        password = reveal(browser, row)
    finally:
        browser.close()
    latest = read_cache()
    passwords = dict(latest.get('passwords') or {})
    passwords[row['id']] = {'at': time.time(), 'name': row['name'], 'password': password}
    save_cache(dict(latest, passwords=passwords))
    emit_password(row, password, options)


def parse_args(argv):
    options = {'list': False, 'get': False, 'json': False, 'copy': False, 'force': False,
               'max_age': None, 'site': None, 'debug': False}
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == '--list':
            options['list'] = True
        elif arg in ('--get', '--site', '--max-age'):
            index += 1
            if index >= len(argv):
                raise PluginError('缺少参数：' + arg)
            if arg == '--site':
                options['site'] = argv[index]
            elif arg == '--get':
                options['get'] = True
                options['site'] = argv[index]
            else:
                try:
                    options['max_age'] = int(argv[index])
                except ValueError:
                    raise PluginError('--max-age 需要整数秒') from None
        elif arg == '--password':
            options['get'] = True
        elif arg == '--json':
            options['json'] = True
        elif arg == '--copy':
            options['copy'] = True
        elif arg == '--no-cache':
            options['force'] = True
        elif arg == '--debug':
            options['debug'] = True
        elif arg in ('-h', '--help'):
            print(USAGE)
            sys.exit(0)
        else:
            raise PluginError('未知参数：' + arg)
        index += 1
    if not options['list'] and not options['get']:
        raise PluginError('请指定 --list 或 --password / --get')
    return options


def clean(value):
    return re.sub(r'[\r\n|]', ' ', str(value))


def quote(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def action(label, args, refresh=False):
    parts = ['shell=' + quote(sys.executable)]
    values = [str(Path(__file__).resolve()), *args]
    parts += [f'param{index}={quote(value)}' for index, value in enumerate(values, start=1)]
    parts.append('terminal=false')
    if refresh:
        parts.append('refresh=true')
    print(f'{label} | ' + ' '.join(parts))


def menu(error=None):
    print('SAP')
    print('---')
    try:
        config = read_config()
        print('默认站点：' + clean(config['site']))
        if (PROFILE / 'Default').is_dir():
            print('登录会话：浏览器配置已缓存 | size=11 color=gray')
        else:
            print('登录会话：未缓存 | size=11 color=gray')
        action('获取并复制 ' + clean(config['site']), ['--password', '--copy'])
    except Exception as exc:
        print(clean(str(exc) if isinstance(exc, PluginError) else '请先填写 viptest-config.json') + ' | color=orange')
    cache = read_cache()
    if cache.get('base') != BASE:
        cache = {}
    sites = (cache.get('list') or {}).get('sites') or []
    ago = (cache.get('list') or {}).get('at')
    print('---')
    if sites:
        label = f'站点列表（{time.strftime("%m-%d %H:%M", time.localtime(ago))}）' if ago else '站点列表'
        print(clean(label) + ' | size=11 color=gray')
        for row in sites:
            action(f"{clean(row['name'])}（{clean(row['account'])}）", ['--get', row['id'], '--copy'])
    else:
        print('尚无站点列表缓存 | size=11 color=gray')
    action('刷新站点列表（登录 Keycloak）', ['--list', '--no-cache'], refresh=True)
    if error:
        print('---')
        print(clean(error) + ' | color=red')
    print('---')
    print('打开 Site Access | href=' + BASE + '/site-access')
    print(f'编辑配置 | shell=/usr/bin/open param1=-e param2={quote(str(CONFIG))} terminal=false')
    print('刷新菜单 | refresh=true')


if __name__ == '__main__':
    os.umask(0o077)
    argv = sys.argv[1:]
    error, options = None, None
    try:
        if not argv:
            menu()
            sys.exit(0)
        options = parse_args(argv)
        DEBUG = options['debug']
        with LOCK.open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PluginError('已有查询正在进行')
            run(options)
    except Exception as exc:
        log_exception(exc)
        error = f'{STAGE}失败：{describe_error(exc)}'
        print(clean(error), file=sys.stderr, flush=True)
        if options and (options.get('copy') or options.get('list')):
            notify('Site Access 操作失败', error)
        sys.exit(1)
