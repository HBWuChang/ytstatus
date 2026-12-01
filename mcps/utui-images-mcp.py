#!/usr/bin/env python3
"""utui-images MCP server: 取 s.utui.cc 上的截图（Plane/YouTrack 工单里的 before/after 图）。

背景：旧的 `https://ai.utui.cc/api/screenshot?url=...` 截图代理已不可用（返回 401），
`https://s.utui.cc/u/...` 现在需要 Keycloak 登录。本 server 复用
`plugins/youtrack-count.1m.py` 里的登录逻辑（同一 realm `ms`：用户名 + 密码 + TOTP），
登录拿到 `session_id` cookie 后直接下载图片，并把图片作为 image content 返回给模型。

零依赖：只用 Python 标准库（urllib + http.cookiejar），手写 MCP stdio JSON-RPC。

凭证：默认读仓库根的 `rt-auth.json`（git 忽略，字段 username/password/totp）。
可用环境变量覆盖：

  UTUI_BASE_URL     默认 https://s.utui.cc
  UTUI_AUTH_FILE    默认 <repo>/rt-auth.json
  UTUI_SESSION_FILE 默认 ~/.cache/utui-images-mcp/session.json（0600）
  UTUI_OUT_DIR      默认 ~/.cache/utui-images-mcp/images

工具：
  fetch_image   下载一张图（自动登录 / 会话过期自动重登一次），落盘并返回 image
  session_status 查看当前缓存的会话与过期时间
  login         强制重新登录（TOTP 同窗口会等待下一个 30s 窗口）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path

SERVER_NAME = "utui-images"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "https://s.utui.cc"
DEFAULT_AUTH_FILE = REPO_ROOT / "rt-auth.json"
DEFAULT_SESSION_FILE = Path.home() / ".cache" / "utui-images-mcp" / "session.json"
DEFAULT_OUT_DIR = Path.home() / ".cache" / "utui-images-mcp" / "images"

KC_HOST = "auth.successfulmatch.com"
KC_AUTH = f"https://{KC_HOST}"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
MAX_INLINE_BYTES = 6 * 1024 * 1024
TIMEOUT = 30

EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
}


def log(message: str) -> None:
    """stdio 传输下 stdout 只能出现协议报文，日志一律走 stderr。"""
    print(f"[{SERVER_NAME}] {message}", file=sys.stderr, flush=True)


class UtuiError(Exception):
    """对外暴露的失败原因。"""


# --------------------------------------------------------------------------- 配置


def env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else default


def base_url() -> str:
    return os.environ.get("UTUI_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")


def session_file() -> Path:
    return env_path("UTUI_SESSION_FILE", DEFAULT_SESSION_FILE)


def out_dir() -> Path:
    return env_path("UTUI_OUT_DIR", DEFAULT_OUT_DIR)


def load_credentials() -> dict:
    path = env_path("UTUI_AUTH_FILE", DEFAULT_AUTH_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise UtuiError(f"无法读取登录配置 {path}: {error.strerror}") from error
    except ValueError as error:
        raise UtuiError(f"登录配置 {path} 不是合法 JSON") from error
    missing = [key for key in ("username", "password", "totp")
               if not str(data.get(key, "")).strip()]
    if missing:
        raise UtuiError(f"{path.name} 缺少字段: {', '.join(missing)}")
    return {key: str(data[key]).strip() for key in ("username", "password", "totp")}


# ------------------------------------------------------------------- Keycloak 登录

# 以下 Keycloak 相关实现与 plugins/youtrack-count.1m.py 保持一致（同一 realm `ms`）。


class FormParser(HTMLParser):
    """收集 Keycloak 登录页表单的 action 与隐藏字段。"""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.forms: dict[str, dict] = {}
        self.current: dict | None = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form":
            self.current = {"action": values.get("action") or "", "fields": {}}
            self.forms[values.get("id") or ""] = self.current
        elif tag == "input" and self.current is not None:
            name = values.get("name")
            if not name or "disabled" in values:
                return
            kind = str(values.get("type") or "text").lower()
            if kind in ("submit", "button"):
                return
            if kind in ("radio", "checkbox") and "checked" not in values:
                return
            self.current["fields"][name] = values.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


def protobuf_varint(data: bytes, index: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[index]
        index += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, index
        shift += 7
        if shift > 63:
            raise UtuiError("TOTP 迁移链接格式异常")


def protobuf_fields(data: bytes):
    index = 0
    while index < len(data):
        key, index = protobuf_varint(data, index)
        field, kind = key >> 3, key & 7
        if kind == 0:
            value, index = protobuf_varint(data, index)
            yield field, value
        elif kind == 2:
            length, index = protobuf_varint(data, index)
            yield field, data[index:index + length]
            index += length
        else:
            raise UtuiError("不支持的 TOTP 迁移编码")


def otp_parameters(value: str) -> tuple[bytes, str, int, int]:
    """支持 otpauth-migration://、otpauth://totp/ 与裸 Base32 密钥。"""
    if value.startswith("otpauth-migration://"):
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(value).query.replace("+", "%2B"))
        raw = query["data"][0]
        payload = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        entries = [dict(protobuf_fields(item))
                   for field, item in protobuf_fields(payload) if field == 1]
        if len(entries) != 1:
            raise UtuiError("TOTP 迁移链接必须只包含一个账号")
        entry = entries[0]
        if entry.get(6) != 2 or entry.get(4, 1) not in (1, 2, 3) or entry.get(5, 1) not in (1, 2):
            raise UtuiError("不支持的 OTP 类型、算法或位数")
        secret = entry[1]
        return (secret,
                {1: "sha1", 2: "sha256", 3: "sha512"}[entry.get(4, 1)],
                {1: 6, 2: 8}[entry.get(5, 1)], 30)
    if value.startswith("otpauth://totp/"):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(value).query)
        secret = query["secret"][0]
        algorithm = query.get("algorithm", ["SHA1"])[0].lower()
        digits = int(query.get("digits", ["6"])[0])
        period = int(query.get("period", ["30"])[0])
    else:
        secret, algorithm, digits, period = value, "sha1", 6, 30
    if algorithm not in ("sha1", "sha256", "sha512") or digits not in (6, 8) or period <= 0:
        raise UtuiError("不支持的 TOTP 参数")
    secret = secret.replace(" ", "").upper()
    return (base64.b32decode(secret + "=" * (-len(secret) % 8)),
            algorithm, digits, period)


def otp_code(value: str, now: float | None = None) -> str:
    secret, algorithm, digits, period = otp_parameters(value)
    counter = struct.pack(">Q", int(time.time() if now is None else now) // period)
    digest = hmac.new(secret, counter, algorithm).digest()
    offset = digest[-1] & 15
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10 ** digits).zfill(digits)


class StopRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http_call(opener, url: str, fields: dict | None = None, referer: str | None = None):
    """返回 (status, 最终 URL, 响应文本, 响应头)；不跟随重定向时 3xx 也作为返回值。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if fields is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if referer:
        headers["Referer"] = referer
    data = None if fields is None else urllib.parse.urlencode(fields).encode()
    try:
        with opener.open(urllib.request.Request(url, data=data, headers=headers),
                         timeout=TIMEOUT) as response:
            return (response.status, response.geturl(),
                    response.read().decode("utf-8", "replace"), dict(response.headers))
    except urllib.error.HTTPError as error:
        with error:
            body = error.read().decode("utf-8", "replace")
        if error.code in (301, 302, 303, 307, 308):
            return error.code, error.headers.get("Location") or "", body, dict(error.headers)
        raise UtuiError(f"登录流程 HTTP {error.code}: {body[:200]}") from error


_LAST_OTP: dict[str, float | str] = {}


def fresh_otp(totp: str) -> str:
    """同一 30s 窗口内复用同一个 TOTP 会被 Keycloak 拒绝，所以换窗口再算。"""
    period = otp_parameters(totp)[3]
    code = otp_code(totp)
    if _LAST_OTP.get("code") == code:
        wait = period - time.time() % period + 0.5
        log(f"TOTP 同一窗口已使用过，等待 {wait:.1f}s 后重试")
        time.sleep(wait)
        code = otp_code(totp)
    remaining = period - time.time() % period
    if remaining < 3:
        time.sleep(remaining + 0.5)
        code = otp_code(totp)
    _LAST_OTP["code"] = code
    return code


def keycloak_login(base: str, credentials: dict) -> tuple[str, float | None]:
    """走 /auth/login → Keycloak 密码 → TOTP，返回 (session_id, expires_at)。"""
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https":
        raise UtuiError("UTUI_BASE_URL 必须使用 HTTPS")
    host = parts.netloc

    def allowed(url: str) -> str:
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https" or target.netloc not in (host, KC_HOST):
            raise UtuiError(f"登录跳转到了非预期地址，已停止: {target.netloc}")
        return url

    for attempt in (1, 2):
        jar = CookieJar()
        direct = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar), StopRedirect())
        follow = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        entry = allowed(f"{base}/auth/login")
        status, location, _, _ = http_call(direct, entry)
        if status not in (301, 302, 303, 307, 308):
            raise UtuiError(f"入口未跳转到 Keycloak（HTTP {status}），页面可能已变更")
        location = urllib.parse.urljoin(entry, location)
        if not location.startswith(KC_AUTH + "/realms/"):
            raise UtuiError("登录未跳转到预期的 Keycloak realm")

        _, url, html, _ = http_call(follow, allowed(location))
        form = FormParser(html).forms.get("kc-form-login")
        if not form:
            raise UtuiError("未找到 Keycloak 密码表单，请检查登录权限或页面变更")
        _, url, html, _ = http_call(
            follow, allowed(urllib.parse.urljoin(url, form["action"])),
            dict(form["fields"], username=credentials["username"],
                 password=credentials["password"]), referer=url)

        form = FormParser(html).forms.get("kc-otp-login-form")
        if form:
            _, url, html, _ = http_call(
                follow, allowed(urllib.parse.urljoin(url, form["action"])),
                dict(form["fields"], otp=fresh_otp(credentials["totp"]),
                     login="Sign In"), referer=url)

        cookie = next((c for c in jar if c.name == "session_id" and c.value), None)
        if cookie is not None and urllib.parse.urlsplit(url).netloc == host:
            return cookie.value, (float(cookie.expires) if cookie.expires else None)

        if attempt == 1:
            log("登录未拿到 session_id，等下一个 TOTP 窗口后重试一次")
            period = otp_parameters(credentials["totp"])[3]
            time.sleep(period - time.time() % period + 0.5)
            continue
        raise UtuiError(
            "Keycloak 登录失败（用户名、密码或 TOTP 可能不正确，或 TOTP 已被使用）")
    raise UtuiError("Keycloak 登录失败")


# --------------------------------------------------------------------- 会话缓存


def save_session(session_id: str, expires_at: float | None) -> dict:
    meta = {
        "base_url": base_url(),
        "session_id": session_id,
        "expires_at": expires_at,
        "at": time.time(),
        "host": urllib.parse.urlsplit(base_url()).netloc,
    }
    path = session_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
        json.dump(meta, stream)
    temp.replace(path)
    return meta


def read_session() -> dict | None:
    try:
        meta = json.loads(session_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not meta.get("session_id"):
        return None
    if meta.get("base_url") != base_url():
        return None
    expires_at = meta.get("expires_at")
    if expires_at and float(expires_at) <= time.time() + 60:
        return None
    return meta


def config_session() -> str | None:
    """兼容 adb-shot.py 里手工维护的 config.json → utui.session_id。"""
    for candidate in (REPO_ROOT / "config.json",):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        value = str((data.get("utui") or {}).get("session_id") or "").strip()
        if value:
            return value
    return None


def current_session(force_login: bool = False) -> str:
    """会话缓存优先：命中缓存直接复用，只有失效/强制时才重新登录。"""
    if not force_login:
        cached = read_session()
        if cached:
            log("使用缓存的 session_id")
            return str(cached["session_id"])
        seeded = config_session()
        if seeded:
            save_session(seeded, None)
            log("沿用 config.json 里的 utui.session_id 并缓存")
            return seeded
    session_id, expires_at = keycloak_login(base_url(), load_credentials())
    save_session(session_id, expires_at)
    log("Keycloak 登录成功，session_id 已缓存")
    return session_id


# ------------------------------------------------------------------ 图片下载


def resolve_url(value: str) -> str:
    """只允许取 s.utui.cc（UTUI_BASE_URL）下的资源，避免 cookie 外泄。"""
    raw = (value or "").strip()
    if not raw:
        raise UtuiError("url 不能为空")
    base = base_url()
    host = urllib.parse.urlsplit(base).netloc
    if raw.startswith("/"):
        return base + raw
    if "://" not in raw:
        return base + ("/" if not raw.startswith("/") else "") + raw.lstrip("/")
    target = urllib.parse.urlsplit(raw)
    if target.scheme != "https":
        raise UtuiError("只支持 https 图片地址")
    if target.netloc != host:
        raise UtuiError(f"只允许 {host} 的地址，收到 {target.netloc}")
    return urllib.parse.urlunsplit(("https", host, target.path, target.query, ""))


def image_size(data: bytes) -> tuple[int | None, int | None]:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return width, height
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return width, height
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return width, height
        if chunk == b"VP8 ":
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
            return width, height
    if data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = struct.unpack(">H", data[index + 2:index + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height, width = struct.unpack(">HH", data[index + 5:index + 9])
                return width, height
            index += 2 + length
    return None, None


def looks_like_login_page(content_type: str, url: str) -> bool:
    """图片地址返回 HTML 一定是登录页（会话失效时 Keycloak 直接回 200 + 登录页）。"""
    if "html" in (content_type or "").lower():
        return True
    return "/auth/" in urllib.parse.urlsplit(url).path


def download(url: str, session_id: str) -> tuple[bytes, str, str]:
    """带 session_id 下载；会话失效时重新登录并重试一次。"""

    def attempt(target: str, cookie: str) -> tuple[bytes, str, str]:
        request = urllib.request.Request(target, headers={
            "Cookie": f"session_id={cookie}",
            "Accept": "image/*,*/*;q=0.8",
            "User-Agent": USER_AGENT,
            "Referer": base_url() + "/",
        })
        opener = urllib.request.build_opener()
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                body = response.read()
                return (body, response.headers.get("Content-Type") or "",
                        response.geturl())
        except urllib.error.HTTPError as error:
            with error:
                body = error.read(4096)
            if error.code in (401, 403):
                raise UtuiError("__SESSION_EXPIRED__") from error
            if error.code in (301, 302, 303, 307, 308) and "/auth/login" in (
                    error.headers.get("Location") or ""):
                raise UtuiError("__SESSION_EXPIRED__") from error
            raise UtuiError(f"下载失败 HTTP {error.code}: {body[:200]!r}") from error
        except urllib.error.URLError as error:
            raise UtuiError(f"下载失败: {error.reason}") from error

    try:
        body, content_type, final_url = attempt(url, session_id)
    except UtuiError as error:
        if "__SESSION_EXPIRED__" not in str(error):
            raise
        log("会话失效，重新登录")
        session_id = current_session(force_login=True)
        body, content_type, final_url = attempt(url, session_id)

    if looks_like_login_page(content_type, final_url):
        log("拿到的是登录页而不是图片，重新登录后重试")
        session_id = current_session(force_login=True)
        body, content_type, final_url = attempt(url, session_id)
        if looks_like_login_page(content_type, final_url):
            raise UtuiError("重新登录后仍然返回登录页，无法取图")
    if "image" not in (content_type or "").lower() and not body[:4] in (
            b"\xff\xd8\xff\xe0", b"\x89PNG", b"RIFF", b"GIF8"):
        hint = body[:120].decode("utf-8", "replace")
        raise UtuiError(f"返回的不是图片（Content-Type: {content_type or '未知'}）: {hint}")
    return body, content_type, final_url


def fetch(url_value: str, out_dir_value: str | None = None,
          name: str | None = None, inline: bool = True) -> dict:
    url = resolve_url(url_value)
    body, content_type, final_url = download(url, current_session())
    mime = (content_type or "application/octet-stream").split(";")[0].strip().lower()
    if mime not in EXTENSIONS and body[:2] == b"\xff\xd8":
        mime = "image/jpeg"
    suffix = EXTENSIONS.get(mime, ".bin")
    stem = (name or urllib.parse.urlsplit(final_url).path.rstrip("/").split("/")[-1]
            or "image")
    stem = "".join(ch for ch in stem if ch.isalnum() or ch in "-_")[:80] or "image"
    directory = Path(out_dir_value).expanduser() if out_dir_value else out_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stem}{suffix}"
    path.write_bytes(body)
    width, height = image_size(body)
    result = {
        "path": str(path),
        "bytes": len(body),
        "content_type": mime,
        "width": width,
        "height": height,
        "source": url,
        "final_url": final_url,
        "sha256": hashlib.sha256(body).hexdigest()[:16],
        "inline": bool(inline and len(body) <= MAX_INLINE_BYTES),
    }
    result["_data"] = body if result["inline"] else None
    return result


# ------------------------------------------------------------------------- 工具


TOOLS = [
    {
        "name": "fetch_image",
        "description": (
            "用已登录的 Keycloak 会话下载 s.utui.cc 上的图片（工单 before/after 截图），"
            "落盘后把图片本身返回给模型。会话过期会自动重新登录（密码+TOTP）。"
            "参数 url 支持完整链接 https://s.utui.cc/u/2026/11/10/NfS4KHMK 或路径 /u/2026/11/10/NfS4KHMK。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "s.utui.cc 图片链接或路径"},
                "out_dir": {"type": "string",
                            "description": "保存目录，默认 ~/.cache/utui-images-mcp/images"},
                "name": {"type": "string",
                         "description": "保存文件名（不含扩展名），默认取链接最后一段"},
                "inline": {"type": "boolean",
                           "description": "是否把图片内容内联返回（默认 true，>6MB 自动只给路径）"},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "session_status",
        "description": "查看缓存的 s.utui.cc 会话（是否存在、过期时间、来源），不会发起登录。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "login",
        "description": "强制重新登录 s.utui.cc（Keycloak 用户名+密码+TOTP），返回新的会话过期时间。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


def tool_fetch_image(arguments: dict) -> tuple[list, bool]:
    result = fetch(
        str(arguments.get("url") or ""),
        out_dir_value=(str(arguments["out_dir"]) if arguments.get("out_dir") else None),
        name=(str(arguments["name"]) if arguments.get("name") else None),
        inline=bool(arguments.get("inline", True)),
    )
    data = result.pop("_data", None)
    text = json.dumps(result, ensure_ascii=False)
    content = [{"type": "text", "text": text}]
    if data:
        content.append({
            "type": "image",
            "data": base64.b64encode(data).decode("ascii"),
            "mimeType": result["content_type"],
        })
    return content, False


def iso(seconds: float | None) -> str | None:
    if not seconds:
        return None
    return datetime.fromtimestamp(float(seconds), tz=timezone.utc).astimezone().isoformat(
        timespec="seconds")


def tool_session_status(_arguments: dict) -> tuple[list, bool]:
    meta = read_session()
    payload: dict = {"base_url": base_url(), "session_file": str(session_file())}
    if meta:
        payload.update(
            logged_in=True,
            source="cache",
            at=iso(meta.get("at")),
            expires_at=iso(meta.get("expires_at")),
            session_id_tail=str(meta["session_id"])[-6:],
        )
    else:
        seeded = config_session()
        payload.update(logged_in=False, source="config.json" if seeded else None,
                       hint="调用 fetch_image 或 login 会自动登录并缓存")
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], False


def tool_login(_arguments: dict) -> tuple[list, bool]:
    session_id = current_session(force_login=True)
    meta = read_session() or {}
    payload = {
        "logged_in": True,
        "base_url": base_url(),
        "expires_at": iso(meta.get("expires_at")) or "session cookie（无显式过期）",
        "session_id_tail": session_id[-6:],
    }
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], False


HANDLERS = {
    "fetch_image": tool_fetch_image,
    "session_status": tool_session_status,
    "login": tool_login,
}


def call_tool(name: str, arguments: dict) -> dict:
    handler = HANDLERS.get(name)
    if handler is None:
        raise UtuiError(f"未知工具: {name}")
    try:
        content, is_error = handler(arguments or {})
    except UtuiError as error:
        return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    except Exception as error:  # noqa: BLE001 - 兜底避免进程崩溃
        log(f"{name} 未预期错误: {error!r}")
        return {"content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}],
                "isError": True}
    return {"content": content, "isError": is_error}


# ------------------------------------------------------------------- MCP 传输


def respond(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(message: dict) -> None:
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        respond({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }})
        return
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return
    if method == "ping":
        respond({"jsonrpc": "2.0", "id": request_id, "result": {}})
        return
    if method == "tools/list":
        respond({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        return
    if method == "tools/call":
        name = params.get("name") or ""
        arguments = params.get("arguments") or {}
        respond({"jsonrpc": "2.0", "id": request_id,
                 "result": call_tool(name, arguments)})
        return
    if method in ("resources/list", "resources/templates/list", "prompts/list"):
        key = {"resources/list": "resources",
               "resources/templates/list": "resourceTemplates",
               "prompts/list": "prompts"}[method]
        respond({"jsonrpc": "2.0", "id": request_id, "result": {key: []}})
        return
    if request_id is None:
        return
    respond({"jsonrpc": "2.0", "id": request_id,
             "error": {"code": -32601, "message": f"Method not found: {method}"}})


def serve() -> None:
    log(f"ready (base_url={base_url()}, auth={env_path('UTUI_AUTH_FILE', DEFAULT_AUTH_FILE)})")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            respond({"jsonrpc": "2.0", "id": None,
                     "error": {"code": -32700, "message": "Parse error"}})
            continue
        if isinstance(message, list):
            for item in message:
                handle(item)
            continue
        try:
            handle(message)
        except Exception as error:  # noqa: BLE001
            log(f"处理 {message.get('method')} 失败: {error!r}")
            if message.get("id") is not None:
                respond({"jsonrpc": "2.0", "id": message["id"], "error": {
                    "code": -32603, "message": f"{type(error).__name__}: {error}"}})


def selftest(argv: list[str]) -> int:
    """调试入口：`utui-images-mcp.py fetch <url>`，不经过 MCP 传输。"""
    command = argv[0]
    if command == "fetch":
        result = fetch(argv[1] if len(argv) > 1 else "",
                       name=(argv[2] if len(argv) > 2 else None))
        result.pop("_data", None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if command == "status":
        print(session_file().read_text(encoding="utf-8")
              if session_file().exists() else "{}")
        return 0
    if command == "login":
        current_session(force_login=True)
        print(session_file().read_text(encoding="utf-8"))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(selftest(sys.argv[1:]))
    serve()
