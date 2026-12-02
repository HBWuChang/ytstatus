#!/usr/bin/env python3
"""<xbar.title>SAP</xbar.title>
<xbar.desc>登录 Keycloak 后列出可查询的站点，并复制所选站点的 HTTP Basic 密码</xbar.desc>
"""
import base64
import fcntl
import json
import os
import re
import ssl
import subprocess
import sys
import time
import traceback
from html.parser import HTMLParser
from http.cookiejar import Cookie, LWPCookieJar, LoadError
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import BaseHandler, HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True  # Keep the repo free of __pycache__
sys.path.insert(0, str(ROOT / 'lib'))
from viptest_common import PluginError, otp_settings, totp

CONFIG = ROOT / 'viptest-config.json'
CACHE = ROOT / '.viptest-site-access.json'
SESSION = ROOT / '.viptest-site-access-cookies.txt'
LOCK = ROOT / '.viptest-site-access.lock'
BASE = 'https://www.viptest.co'
AUTH = 'https://auth.successfulmatch.com'
LIST_PATH = '/site-access/list'
DEFAULT_SITE = 'VIPTest'
USER_AGENT = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'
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


def safe_url(url):
    p = urlsplit(url)
    return f'{p.scheme}://{p.hostname}{p.path}'  # Never log query credentials/codes.


def describe_error(exc):
    if isinstance(exc, PluginError):
        return str(exc)
    if isinstance(exc, HTTPError):
        detail = getattr(exc, 'diagnostic', '')
        return f'HTTP {exc.code}，地址 {safe_url(exc.url)}' + (f'；{detail}' if detail else '')
    if isinstance(exc, URLError):
        return '连接失败：' + describe_error(exc.reason)
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f'TLS 证书验证失败（verify_code={exc.verify_code}），请检查 Python CA 证书及代理证书信任'
    if isinstance(exc, ssl.SSLError):
        return f'TLS 错误（{exc.reason}）'
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return type(exc).__name__ + '：连接超时或中断'
    if isinstance(exc, json.JSONDecodeError):
        return f'JSON 格式错误：第 {exc.lineno} 行，第 {exc.colno} 列'
    if isinstance(exc, OSError):
        return f'{type(exc).__name__}（errno={exc.errno}）'
    # Arbitrary exception text can contain passwords, response bodies or tokens.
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


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.forms, self.links, self.rows = {}, [], []
        self.current, self.row, self.field, self.muted = None, None, None, False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'a' and a.get('href'):
            self.links.append(a['href'])
        if tag == 'form':
            self.current = {'id': a.get('id', ''), 'action': a.get('action', ''), 'fields': {}}
            self.forms[self.current['id'] or self.current['action']] = self.current
        if tag == 'input' and self.current is not None and a.get('name'):
            kind = (a.get('type') or 'text').lower()
            if 'disabled' not in a and kind not in ('submit', 'button') and (kind not in ('radio', 'checkbox') or 'checked' in a):
                self.current['fields'][a['name']] = a.get('value', '')
                if self.row is not None and a['name'] == '_csrf':
                    self.row['csrf'] = a.get('value', '')
        if tag == 'tr' and 'data-site-id' in a:
            self.row, self.field = {'id': a['data-site-id'], 'name': '', 'account': '', 'csrf': ''}, None
        elif tag == 'th' and self.row is not None and 'lookup-row-site' in (a.get('class') or ''):
            self.field = 'name'
        elif tag == 'td' and self.row is not None:
            cls = a.get('class') or ''
            self.field = None if 'lookup-updated' in cls or 'lookup-row-action' in cls else 'account'
        elif tag == 'span' and self.row is not None and a.get('aria-hidden') == 'true':
            self.muted = True

    def handle_data(self, data):
        if self.row is not None and self.field and not self.muted:
            self.row[self.field] += data

    def handle_endtag(self, tag):
        if tag == 'form':
            self.current = None
        if tag == 'span':
            self.muted = False
        if tag in ('th', 'td'):
            self.field = None
        if tag == 'tr' and self.row is not None:
            self.row['name'] = ' '.join(self.row['name'].split())
            self.row['account'] = ' '.join(self.row['account'].split())
            self.rows.append(self.row)
            self.row, self.field = None, None

    def form(self, name):
        if name not in self.forms:
            raise PluginError('未找到预期表单：' + name + '；请检查登录权限或页面变更')
        return self.forms[name]

    def form_for(self, suffix):
        for form in self.forms.values():
            if urlsplit(urljoin(BASE, form['action'])).path.endswith(suffix):
                return form
        raise PluginError('未找到预期表单：' + suffix + '；请检查页面变更')


def checked_url(url):
    p = urlsplit(url)
    if p.scheme != 'https' or p.netloc not in ('www.viptest.co', 'auth.successfulmatch.com'):
        raise PluginError('服务跳转到了非预期地址，已停止')
    return url


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        log(f'HTTP {code} 跳转 → {safe_url(newurl)}')
        checked_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class GatewayAuth(BaseHandler):
    def __init__(self, config):
        username = config['site_access_username']
        password = config['site_access_password']
        self.value = 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')

    def https_request(self, req):
        # Applied anew to each redirect, never copied to the Keycloak host.
        if urlsplit(req.full_url).netloc == 'www.viptest.co':
            req.add_unredirected_header('Authorization', self.value)
        return req


class Client:
    def __init__(self, config):
        # Keycloak SSO 与站点会话都放在同一个 Cookie 罐里，跨进程复用，避免每次输入 TOTP。
        self.jar = LWPCookieJar(str(SESSION))
        try:
            self.jar.load(ignore_discard=True, ignore_expires=False)
            log(f'已载入登录会话缓存（{len(self.jar)} 条 Cookie）')
        except (OSError, LoadError):
            log('没有可用的登录会话缓存')
        if config.get('aws_waf_token'):
            # Config wins: the WAF token cannot be refreshed without a browser challenge.
            self.jar.set_cookie(Cookie(0, 'aws-waf-token', config['aws_waf_token'], None, False, 'www.viptest.co',
                                       True, False, '/', True, True, None, False, None, None, {}))
        self.opener = build_opener(HTTPCookieProcessor(self.jar), SafeRedirect(), GatewayAuth(config))

    def save_session(self):
        tmp = SESSION.with_name(SESSION.name + '.tmp')
        try:
            self.jar.save(str(tmp), ignore_discard=True, ignore_expires=True)
            os.chmod(tmp, 0o600)
            tmp.replace(SESSION)
        except (OSError, LoadError):
            log('保存登录会话缓存失败')

    def request(self, url, fields=None, ajax=False, referer=None):
        headers = {'User-Agent': USER_AGENT,
                   'Accept': 'application/json, text/javascript, */*; q=0.01' if ajax else 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                   'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'}
        if fields is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
            headers['Origin'] = BASE if urlsplit(url).netloc == urlsplit(BASE).netloc else 'null'
        if ajax:
            headers['X-Requested-With'] = 'XMLHttpRequest'
        if referer:
            headers['Referer'] = referer
        req = Request(checked_url(url), data=None if fields is None else urlencode(fields).encode(), headers=headers)
        started = time.monotonic()
        log(f'{req.get_method()} {safe_url(url)}')
        try:
            response = self.opener.open(req, timeout=30)
        except HTTPError as exc:
            # Classify known gateway responses, never print raw HTML or headers.
            body = exc.read(65536).lower()
            if (exc.headers.get('x-amzn-waf-action') or '').lower() in ('challenge', 'captcha'):
                exc.diagnostic = '站点 WAF 要求人机验证；请从浏览器复制 aws-waf-token cookie 到 aws_waf_token'
            elif exc.headers.get('WWW-Authenticate', '').lower().startswith('basic'):
                exc.diagnostic = 'Site Access 网关要求认证；请更新 site_access_username / site_access_password'
            elif b'human verification' in body or b'captcha' in body:
                exc.diagnostic = '站点网关要求人机验证，尚未完成当前请求'
            log(f'HTTP {exc.code}，{time.monotonic() - started:.2f}s')
            exc.close()
            raise
        with response:
            body = response.read()
            if (response.headers.get('x-amzn-waf-action') or '').lower() in ('challenge', 'captcha'):
                raise PluginError('站点 WAF 要求人机验证；请从浏览器复制 aws-waf-token cookie 到 aws_waf_token')
            log(f'HTTP {response.status}，{len(body)} bytes，{time.monotonic() - started:.2f}s，{safe_url(response.geturl())}')
            self.save_session()
            return response.geturl(), body.decode('utf-8')

    @staticmethod
    def on_list(url, html):
        return urlsplit(url).netloc == 'www.viptest.co' and urlsplit(url).path.endswith(LIST_PATH) and bool(Page(html).rows)

    def login(self, config):
        stage('打开 Site Access 查询页')
        url, html = self.request(BASE + '/site-access')
        if self.on_list(url, html):
            log('站点会话缓存仍有效，无需重新登录')
            return url, html
        form = Page(html).form_for('/site-access')
        stage('提交查询页表单，跳转 Keycloak')
        url, html = self.request(BASE + '/site-access', dict(form['fields']), referer=BASE + '/site-access')
        if self.on_list(url, html):
            stage('复用 Keycloak 会话，跳过密码和 TOTP')
            return url, html
        page = Page(html)
        if 'kc-form-login' in page.forms:
            stage('提交用户名和密码，等待 TOTP 表单')
            form = page.form('kc-form-login')
            fields = dict(form['fields'], username=config['username'], password=config['password'])
            url, html = self.request(urljoin(url, form['action']), fields, referer=url)
            if self.on_list(url, html):
                return url, html
            page = Page(html)
        if 'kc-otp-login-form' not in page.forms:
            raise PluginError('Keycloak 登录页结构已变化，未找到密码或 OTP 表单')
        form = page.form('kc-otp-login-form')
        period = otp_settings(config['totp'])[3]
        remaining = period - time.time() % period
        if remaining < 3:
            time.sleep(remaining + 0.2)
        fields = dict(form['fields'], otp=totp(config['totp']), login='Sign In')
        stage('提交 TOTP，读取站点列表')
        url, html = self.request(urljoin(url, form['action']), fields, referer=url)
        if not self.on_list(url, html):
            raise PluginError('Keycloak/TOTP 登录未回到站点列表')
        return url, html

    def reveal(self, row):
        stage('请求所选站点的密码')
        _, body = self.request(BASE + '/site-access/reveal',
                               {'_csrf': row['csrf'], 'id': row['id']}, ajax=True, referer=BASE + LIST_PATH)
        try:
            data = json.loads(body)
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
    if not isinstance(password, str) or not password or re.search(r'[\r\n]', password):
        raise PluginError('请配置 site_access_password（Site Access 查询页的网关密码）')
    config['site_access_username'] = username.strip()
    config['site'] = config.get('site_access_site') or DEFAULT_SITE
    token = config.get('aws_waf_token')
    if token and (not isinstance(token, str) or not re.fullmatch(r'[\x21-\x7e]+', token)):
        raise PluginError('aws_waf_token 必须是浏览器 cookie 的原始值（不含空格、分号或换行）')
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
    client = Client(config)
    _, html = client.login(config)
    rows = Page(html).rows
    if not rows:
        raise PluginError('站点列表为空或页面结构已变化')
    save_cache(dict(cache, list={'at': time.time(), 'sites': rows}))
    return client, rows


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
        notify('SAP', f"{row['name']}（{row['account']}）已复制到剪贴板")
    if options['json']:
        print(json.dumps({'id': row['id'], 'site': row['name'], 'account': row['account'], 'password': password},
                         ensure_ascii=False))
    else:
        print(password)


def run(options):
    config = read_config()
    cache = read_cache()
    sites = (cache.get('list') or {}).get('sites') or []
    now = time.time()

    if options['list']:
        ttl = config['ttl'] if options['max_age'] is None else options['max_age']
        if not options['force'] and sites and now - (cache.get('list') or {}).get('at', 0) < ttl:
            return emit_rows(sites, options)
        _, rows = load_rows(config, cache)
        return emit_rows(rows, options)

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

    client, rows = load_rows(config, cache)
    stage('核对目标站点')
    row = resolve(rows, target)
    password = client.reveal(row)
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
        if SESSION.exists():
            print('登录会话：已缓存（' + time.strftime('%m-%d %H:%M', time.localtime(SESSION.stat().st_mtime)) + '）| size=11 color=gray')
        else:
            print('登录会话：未缓存 | size=11 color=gray')
        action('获取并复制 ' + clean(config['site']), ['--password', '--copy'])
    except Exception as exc:
        print(clean(str(exc) if isinstance(exc, PluginError) else '请先填写 viptest-config.json') + ' | color=orange')
    cache = read_cache()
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
