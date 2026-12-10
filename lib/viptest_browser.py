"""真浏览器传输：启动系统 Edge 并通过 CDP 驱动。

Playwright 自带启动参数会被站点 WAF 判为自动化（captcha）；
直接用 Edge 二进制加 --remote-debugging-port 启动，再用 connect_over_cdp 接入，
WAF 会按普通浏览器放行。遇到人机验证时可让用户在弹出的窗口手动点击。
"""
import json
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

EDGE = '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'
CHALLENGE_TITLES = ('确认您是人类', 'Verify you are human', 'Human verification')
ASSIST_TITLE = 'Site Access 需要人机验证'
ASSIST_MESSAGE = '请在打开的 Edge 窗口完成验证，脚本会自动继续'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Browser:
    def __init__(self, profile, log=None, notify=None):
        if not Path(EDGE).is_file():
            raise RuntimeError('找不到 Microsoft Edge，请先安装')
        self.log = log or (lambda message: None)
        self.notify = notify or (lambda title, message: None)
        self.profile = Path(profile)
        self.profile.mkdir(mode=0o700, exist_ok=True)
        self.port = free_port()
        self.proc = subprocess.Popen(
            [EDGE, f'--remote-debugging-port={self.port}', f'--user-data-dir={self.profile}',
             '--no-first-run', '--no-default-browser-check', '--disable-features=Translate',
             '--disable-blink-features=AutomationControlled', 'about:blank'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pw = self.browser = self.context = self.page = None
        self.assist_seconds = 240
        self.basic_value = None
        self.basic_routed = False
        try:
            self._connect()
        except Exception:
            self.close()
            raise

    def _connect(self):
        from playwright.sync_api import sync_playwright
        deadline = time.time() + 30
        version = {}
        while time.time() < deadline:
            try:
                with urlopen(f'http://127.0.0.1:{self.port}/json/version', timeout=2) as response:
                    version = json.loads(response.read())
                break
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError('浏览器启动失败，可能已有实例占用配置目录')
                time.sleep(0.4)
        else:
            raise RuntimeError('等待浏览器调试端口超时')
        self.log(f'浏览器 {version.get("Browser", "Edge")}，调试端口 {self.port}')
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.connect_over_cdp(f'http://127.0.0.1:{self.port}')
        self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        self.context.set_default_timeout(30000)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def close(self):
        for closer in (lambda: self.browser and self.browser.close(),
                       lambda: self.pw and self.pw.stop()):
            try:
                closer()
            except Exception:
                pass
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def set_basic(self, username, password):
        """只给目标站点加 Authorization，不泄漏给 Keycloak。"""
        import base64
        self.basic_value = 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')
        if self.basic_routed:
            return
        self.basic_routed = True

        def handler(route):
            headers = dict(route.request.headers)
            headers['authorization'] = self.basic_value
            route.continue_(headers=headers)

        target = urlsplit('https://censor.viptest.co/').netloc
        self.context.route(f'https://{target}/**', handler)

    def on_challenge(self):
        try:
            if any(title in self.page.title() for title in CHALLENGE_TITLES):
                return True
            return self.page.locator('#challenge-container, #captcha-container').count() > 0
        except Exception:
            return False

    @staticmethod
    def _as_list(selectors):
        return [selectors] if isinstance(selectors, str) else list(selectors)

    def wait_ready(self, selectors, timeout=90):
        selectors = self._as_list(selectors)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.page.is_closed():
                    raise RuntimeError('浏览器窗口已关闭，脚本停止')
                for selector in selectors:
                    if self.page.locator(selector).count():
                        return self.page
            except Exception as exc:
                self.log(f'页面轮询：{type(exc).__name__}: {str(exc)[:90]}')
            time.sleep(1)
        raise RuntimeError('等待页面超时：可能停在 WAF 验证页或页面结构变更')

    def wait_human(self, config=None):
        self.log('检测到 WAF 人机验证')
        try:
            self.page.bring_to_front()
        except Exception:
            pass
        self.notify(ASSIST_TITLE, ASSIST_MESSAGE)
        seconds = (config or {}).get('site_access_wait', self.assist_seconds)
        seconds = seconds if isinstance(seconds, int) and 10 <= seconds <= 900 else self.assist_seconds
        self.log(f'等待人工完成验证（最多 {seconds} 秒）')
        return seconds

    def goto(self, url, selectors=(), config=None, timeout=90):
        selectors = self._as_list(selectors)
        try:
            self.page.goto(url, wait_until='domcontentloaded', timeout=45000)
        except Exception as exc:
            if type(exc).__name__ != 'TimeoutError':
                raise
            self.log('首次加载超时，继续等待 WAF 验证')
        if self.on_challenge():
            seconds = self.wait_human(config)
            deadline = time.time() + seconds + 60
            while time.time() < deadline:
                if not self.on_challenge():
                    break
                time.sleep(1)
            else:
                raise RuntimeError('等待人工完成人机验证超时')
            self.log('人机验证已通过')
        remaining = [selector for selector in selectors if selector != 'body']
        return self.wait_ready(remaining, 60) if remaining else self.page

    def text(self):
        return self.page.content()

    def fetch(self, url, fields=None, ajax=False):
        body = None if fields is None else urlencode(fields)
        result = self.page.evaluate("""async ({url, body, ajax}) => {
            const init = {credentials: 'same-origin'};
            if (body !== null) {
                init.method = 'POST';
                init.headers = {'Content-Type': 'application/x-www-form-urlencoded'};
                init.body = body;
            }
            if (ajax) {
                init.headers = Object.assign({}, init.headers, {'X-Requested-With': 'XMLHttpRequest'});
            }
            const response = await fetch(url, init);
            return {status: response.status, url: response.url, body: await response.text()};
        }""", {'url': url, 'body': body, 'ajax': ajax})
        self.log(f'{url.split("?")[0]} → HTTP {result["status"]}，{len(result["body"])} bytes')
        return result

    def keycloak_ready(self):
        return self.page.locator('#kc-form-login, #kc-otp-login-form, #otp').count() > 0

    def login_keycloak(self, config, gate=None, mark=None):
        """处理 Keycloak 密码与 OTP；已有 SSO 会话时页面不含表单，直接返回。"""
        self.log(f'Keycloak 页面：{self.page.url} | {self.page.title()}')
        if self.page.locator('#kc-form-login').count():
            self.log('提交 Keycloak 用户名和密码')
            self.page.fill('#username', config['username'])
            self.page.fill('#password', config['password'])
            self.page.locator('#kc-login').click()
            for _ in range(60):
                if self.page.locator('#kc-otp-login-form, #otp, #input-error, #kc-error-message').count():
                    break
                if 'censor.viptest.co' in self.page.url:
                    break
                time.sleep(0.5)
        if not self.page.locator('#kc-otp-login-form, #otp').count():
            self.raise_keycloak_error()
            return
        self.log(f'进入 OTP 页面：{self.page.url}')
        if gate:
            gate()
        self.log('提交 TOTP')
        self.page.fill('#otp', config['totp_code'])
        try:
            self.page.locator('#kc-login').click()
        finally:
            if mark:
                mark()
        self.raise_keycloak_error()

    def raise_keycloak_error(self):
        error = self.page.locator('#input-error, #kc-error-message, .pf-c-alert.pf-m-danger')
        if error.count():
            text = ' '.join(error.first.inner_text().split())[:120]
            raise RuntimeError('Keycloak 登录失败：' + (text or '页面报错，可能是密码或验证码不正确'))
