#!/usr/bin/env python3
"""SwiftBar issue counts for YouTrack and the Plane-based RT deployment.

RT list uses the workspace-level endpoint `/api/workspaces/{slug}/issues/`, which
only accepts a `session-id` cookie. That cookie is obtained by logging into the
Keycloak realm shared with viptest (username/password + TOTP); credentials live
in the ignored `rt-auth.json` next to `config.json`. PAT (`X-API-Key`) cannot be
used: `/api/...` rejects it, and the v1 API has no workspace-level issue list.
"""

from __future__ import annotations

import base64
import hmac
import json
import fcntl
import hashlib
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from zoneinfo import ZoneInfo


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"
PAGE_SIZE = 100
RT_REFRESH_SECONDS = 60
RT_CACHE_VERSION = 5
RT_DUE_PROJECT_IDS = (
    "7229e05c-e4e2-5e0b-bb2f-77fc426e1e12",  # DE4
    "9fc01e0a-e544-548f-8811-50a5629c22d3",  # Engineer
)
RT_META_VERSION = 1
RT_META_TTL = 7 * 86400
RT_KEYCLOAK_HOST = "auth.successfulmatch.com"
RT_KEYCLOAK_AUTH = f"https://{RT_KEYCLOAK_HOST}"
RT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)


def load_config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as config_file:
        config = json.load(config_file)

    config["provider"] = str(config.get("provider", "youtrack")).lower()
    if config["provider"] not in {"youtrack", "plane"}:
        raise ValueError("provider 必须为 youtrack 或 plane")
    if config["provider"] == "plane":
        plane = config.get("plane", {})
        config = {**config, **plane, "plane": plane}
    required = ("base_url", "workspace") if config["provider"] == "plane" else ("base_url", "token", "query", "report_id")
    missing = [key for key in required if not str(config.get(key, "")).strip()]
    if missing:
        raise ValueError(f"config.json 缺少字段: {', '.join(missing)}")
    for key in required:
        config[key] = str(config[key]).strip()
    config["ranking_limit"] = max(1, min(int(config.get("ranking_limit", 10)), 50))
    config["expiration_field"] = str(
        config.get("expiration_field", "Expiration time")
    ).strip()
    config["timezone"] = str(config.get("timezone", "Asia/Shanghai")).strip()
    if config["provider"] == "plane":
        config["base_url"] = config["base_url"].rstrip("/")
        if urllib.parse.urlsplit(config["base_url"]).scheme != "https":
            raise ValueError("RT base_url 必须使用 HTTPS")
        config.setdefault("state_names", ["Todo"])
        config.setdefault("project_ids", [])
        for key in ("state_names", "project_ids"):
            if not isinstance(config[key], list) or not all(isinstance(v, str) for v in config[key]):
                raise ValueError(f"{key} 必须为字符串数组")
        if not config["state_names"]:
            raise ValueError("state_names 不能为空")
        auth_file = Path(config.get("auth_file") or CONFIG_PATH.parent / "rt-auth.json")
        config["auth_file"] = str(auth_file if auth_file.is_absolute()
                                  else CONFIG_PATH.parent / auth_file)
        config["query"] = "分配给我 · " + ", ".join(config["state_names"])
    return config


def api_get(config: dict, path: str, parameters: dict | None = None):
    url = f"{config['base_url'].rstrip('/')}{path}"
    if parameters:
        url += "?" + urllib.parse.urlencode(parameters)
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {config['token']}",
            "Accept": "application/json",
            "User-Agent": "SwiftBar-YouTrack-Status/3.0",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


class RtError(Exception):
    """RT 侧错误基类。"""


class RtSessionExpired(RtError):
    """session-id 失效，需要重新登录。"""


class RtBadFilter(RtError):
    """服务端拒绝 filters（例如状态 id 变了），需要重建元数据。"""


class RtFormParser(HTMLParser):
    """只收集 Keycloak 登录页表单的 action 与隐藏字段。"""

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
            raise ValueError("TOTP 迁移链接格式异常")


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
            raise ValueError("不支持的 TOTP 迁移编码")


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
            raise ValueError("TOTP 迁移链接必须只包含一个账号")
        entry = entries[0]
        if entry.get(6) != 2 or entry.get(4, 1) not in (1, 2, 3) or entry.get(5, 1) not in (1, 2):
            raise ValueError("不支持的 OTP 类型、算法或位数")
        # 迁移链接里的 secret 已经是原始二进制密钥，不是 Base32，不能解码。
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
        raise ValueError("不支持的 TOTP 参数")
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


def http_call(opener, url: str, fields: dict | None = None, referer: str | None = None):
    """返回 (status, 最终 URL, 响应文本, 响应头)；不跟随重定向时 3xx 也作为返回值。"""
    headers = {
        "User-Agent": RT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if fields is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if referer:
        headers["Referer"] = referer
    data = None if fields is None else urllib.parse.urlencode(fields).encode()
    try:
        with opener.open(urllib.request.Request(url, data=data, headers=headers), timeout=30) as response:
            return response.status, response.geturl(), response.read().decode("utf-8", "replace"), dict(response.headers)
    except urllib.error.HTTPError as error:
        with error:
            body = error.read().decode("utf-8", "replace")
        if error.code in (301, 302, 303, 307, 308):
            return error.code, error.headers.get("Location") or "", body, dict(error.headers)
        raise


class StopRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def rt_login(base_url: str, auth: dict) -> dict:
    """登录 RT 的 Keycloak（与 viptest 同一 realm），返回 session-id 与过期时间。"""
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme != "https":
        raise ValueError("RT base_url 必须使用 HTTPS")
    host = parts.netloc

    def allowed(url: str) -> str:
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https" or target.netloc not in (host, RT_KEYCLOAK_HOST):
            raise ValueError("RT 登录跳转到了非预期地址，已停止")
        return url

    jar = CookieJar()
    direct = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), StopRedirect())
    follow = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    entry = allowed(base_url.rstrip("/") + "/auth/keycloak/")
    status, location, _, _ = http_call(direct, entry)
    if status not in (301, 302, 303, 307, 308) or not location.startswith(RT_KEYCLOAK_AUTH + "/realms/"):
        raise ValueError("RT 未跳转到预期的 Keycloak 登录页")

    status, url, html, _ = http_call(follow, allowed(location))
    forms = RtFormParser(html).forms
    form = forms.get("kc-form-login")
    if not form:
        raise ValueError("未找到 Keycloak 密码表单，请检查登录权限或页面变更")
    status, url, html, _ = http_call(
        follow, allowed(urllib.parse.urljoin(url, form["action"])),
        dict(form["fields"], username=auth["username"], password=auth["password"]), referer=url)

    forms = RtFormParser(html).forms
    form = forms.get("kc-otp-login-form")
    if form:
        period = otp_parameters(auth["totp"])[3]
        remaining = period - time.time() % period
        if remaining < 3:
            time.sleep(remaining + 0.2)
        status, url, html, _ = http_call(
            follow, allowed(urllib.parse.urljoin(url, form["action"])),
            dict(form["fields"], otp=otp_code(auth["totp"]), login="Sign In"), referer=url)

    if urllib.parse.urlsplit(url).netloc != host:
        raise ValueError("Keycloak 登录未回到 RT，用户名、密码或 TOTP 可能不正确")
    cookie = next((c for c in jar if c.name == "session-id" and c.value), None)
    if cookie is None:
        raise ValueError("登录成功但没有拿到 session-id")
    return {"session_id": cookie.value,
            "session_expires_at": float(cookie.expires or time.time() + RT_META_TTL)}


def load_rt_auth(config: dict) -> dict:
    path = Path(config["auth_file"])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"无法读取登录配置 {path.name}: {error.strerror}") from error
    except ValueError as error:
        raise ValueError(f"登录配置 {path.name} 不是合法 JSON") from error
    missing = [key for key in ("username", "password", "totp")
               if not str(data.get(key, "")).strip()]
    if missing:
        raise ValueError(f"{path.name} 缺少字段: {', '.join(missing)}")
    return {key: str(data[key]).strip() for key in ("username", "password", "totp")}


def rt_request(config: dict, meta: dict, path: str, parameters: dict | None = None):
    """RT workspace API：只发 session-id，不发 csrftoken（同时发会 401）。"""
    url = f"{config['base_url'].rstrip('/')}{path}"
    if parameters:
        url += "?" + urllib.parse.urlencode(parameters)
    request = urllib.request.Request(url, headers={
        "Cookie": f"session-id={meta['session_id']}",
        "Accept": "application/json",
        "User-Agent": RT_USER_AGENT,
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            body = error.read(4096).decode("utf-8", "replace")
        if error.code in (401, 403):
            raise RtSessionExpired("RT 会话已过期") from error
        if error.code == 400 and "invalid_filter" in body:
            raise RtBadFilter("RT 拒绝了 filters，正在重建元数据") from error
        raise


def rt_meta_path(config: dict) -> Path:
    return Path(config.get("meta_file") or CONFIG_PATH.parent / ".rt-meta.json")


def save_rt_meta(config: dict, meta: dict) -> None:
    path = rt_meta_path(config)
    temp = path.with_suffix(".tmp")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
        json.dump(meta, stream)
    temp.replace(path)


def read_rt_meta(config: dict) -> dict | None:
    try:
        meta = json.loads(rt_meta_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (meta.get("version") != RT_META_VERSION
            or meta.get("workspace") != config["workspace"]
            or meta.get("state_names") != config["state_names"]
            or not meta.get("session_id")
            or time.time() - float(meta.get("at") or 0) >= RT_META_TTL):
        return None
    return meta


def rebuild_rt_meta(config: dict) -> dict:
    """冷启动/过期/失效时：登录 + 拉一次用户、项目、状态，然后缓存 7 天。"""
    base = config["base_url"].rstrip("/")
    workspace = urllib.parse.quote(config["workspace"], safe="")
    meta = {"version": RT_META_VERSION, "workspace": config["workspace"],
            "state_names": list(config["state_names"]), "at": time.time()}
    meta.update(rt_login(base, load_rt_auth(config)))
    user = rt_request(config, meta, "/api/users/me/")
    projects = rt_request(config, meta, f"/api/workspaces/{workspace}/projects/", {"per_page": 1000})
    states = rt_request(config, meta, f"/api/workspaces/{workspace}/states/", {"per_page": 1000})
    wanted = {name.casefold() for name in config["state_names"]}
    picked = [state for state in states if str(state.get("name") or "").casefold() in wanted]
    missing = sorted(wanted - {str(state.get("name") or "").casefold() for state in picked})
    if missing:
        raise ValueError("RT 未找到状态: " + ", ".join(missing))
    meta.update(
        user_id=user["id"],
        state_ids={str(state["name"]): state["id"] for state in picked},
        state_id_list=[state["id"] for state in picked],
        identifiers={project["id"]: project.get("identifier") or project["id"]
                     for project in projects},
    )
    save_rt_meta(config, meta)
    return meta


def rt_meta(config: dict, force: bool = False) -> dict:
    if not force:
        meta = read_rt_meta(config)
        if meta:
            return meta
    return rebuild_rt_meta(config)


def rt_filters(config: dict, meta: dict) -> str:
    clauses = [{"assignee_id__in": meta["user_id"]},
               {"state_id__in": ",".join(meta["state_id_list"])}]
    if config["project_ids"]:
        clauses.append({"project_id__in": ",".join(config["project_ids"])})
    return json.dumps({"and": clauses}, separators=(",", ":"))


def rt_issue_rows(config: dict, meta: dict) -> list[dict]:
    """按抓包参数每页 100 条拉取；服务端已过滤负责人与状态。"""
    workspace = urllib.parse.quote(config["workspace"], safe="")
    parameters = {"per_page": PAGE_SIZE, "filters": rt_filters(config, meta)}
    return rt_paginated_rows(config, meta, f"/api/workspaces/{workspace}/issues/", parameters)


def rt_project_issue_rows(config: dict, meta: dict) -> list[dict]:
    workspace = urllib.parse.quote(config["workspace"], safe="")
    filters = rt_filters({**config, "project_ids": []}, meta)
    rows = {}
    for project_id in RT_DUE_PROJECT_IDS:
        path = f"/api/workspaces/{workspace}/projects/{project_id}/issues/"
        parameters = {"order_by": "-created_at", "sub_issue": "true", "filters": filters,
                      "layout": "list", "cursor": "100:0:0", "per_page": PAGE_SIZE}
        for row in rt_paginated_rows(config, meta, path, parameters):
            rows.setdefault(row["id"], {**row, "project_id": project_id})
    return list(rows.values())


def rt_paginated_rows(config: dict, meta: dict, path: str, parameters: dict) -> list[dict]:
    rows, ids = [], set()
    cursors = {parameters["cursor"]} if "cursor" in parameters else set()
    while True:
        data = rt_request(config, meta, path, parameters)
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("RT 返回了非预期的数据格式")
        for row in data["results"]:
            if row.get("archived_at") or row.get("deleted_at") or row.get("is_draft"):
                continue
            if row["id"] in ids:
                continue
            ids.add(row["id"])
            rows.append(row)
        if not data.get("next_page_results"):
            return rows
        cursor = data.get("next_cursor")
        if not cursor or cursor in cursors:
            raise ValueError("RT 分页不完整，请刷新重试")
        cursors.add(cursor)
        parameters["cursor"] = cursor


def rt_due_date_ms(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        due_date = date.fromisoformat(value)
        if due_date.isoformat() != value:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise ValueError("RT 截止日期必须为 YYYY-MM-DD") from error
    return int(datetime(due_date.year, due_date.month, due_date.day,
                        tzinfo=timezone.utc).timestamp() * 1000)


def rt_due_at_ms(value: object) -> int | None:
    if value is None:
        return None
    try:
        if not isinstance(value, str):
            raise ValueError
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            raise ValueError
    except ValueError as error:
        raise ValueError("RT due_at 必须为带时区的 ISO 时间") from error
    return int(deadline.timestamp() * 1000)


def plane_snapshot(config: dict) -> dict:
    if "_plane_snapshot" in config:
        return config["_plane_snapshot"]
    cache_path = CONFIG_PATH.parent / ".rt-cache.json"
    key = hashlib.sha256(json.dumps({k: v for k, v in config.items()
                                    if not k.startswith("_")}, sort_keys=True).encode()).hexdigest()
    def read_cache():
        try:
            cache = json.loads(cache_path.read_text())
            if cache["key"] == key and cache.get("version") == RT_CACHE_VERSION:
                return cache
        except (OSError, ValueError, KeyError):
            pass
        return None
    cache = read_cache()
    if cache and time.time() - cache["at"] < RT_REFRESH_SECONDS and "--refresh" not in sys.argv:
        if "--relogin" not in sys.argv:
            config["_plane_snapshot"] = cache["data"]
            return cache["data"]
    with os.fdopen(os.open(CONFIG_PATH.parent / ".rt-cache.lock", os.O_CREAT | os.O_RDWR, 0o600), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("RT 正在同步，请稍后刷新")
        started_at = time.time()
        data = fetch_plane_snapshot(config)
        data["synced_at"] = datetime.now(ZoneInfo(config["timezone"])).strftime("%m-%d %H:%M")
        temp = cache_path.with_suffix(".tmp")
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
            json.dump({"key": key, "at": started_at, "version": RT_CACHE_VERSION, "data": data}, stream)
        temp.replace(cache_path)
        return data


def fetch_plane_snapshot(config: dict) -> dict:
    # One snapshot per invocation: menu and open-all share the exact same filter.
    if "_plane_snapshot" in config:
        return config["_plane_snapshot"]
    force = "--relogin" in sys.argv
    try:
        meta = rt_meta(config, force=force)
        rows = rt_project_issue_rows(config, meta)
    except (RtSessionExpired, RtBadFilter):
        meta = rt_meta(config, force=True)
        rows = rt_project_issue_rows(config, meta)
    issues = []
    for row in rows:
        identifier = meta["identifiers"].get(row.get("project_id"))
        readable = f"{identifier}-{row['sequence_id']}" if identifier and row.get("sequence_id") else row["id"]
        if "due_at" not in row:
            raise ValueError("RT 项目响应缺少 due_at")
        expiration = rt_due_at_ms(row["due_at"])
        issues.append({
            "id": row["id"],
            "idReadable": readable,
            "summary": row.get("name"),
            "project": row.get("project_id"),
            "state": row.get("state_id") or row.get("state"),
            "expiration_ms": expiration,
        })
    issues.sort(key=lambda issue: issue_expiration_sort_key(config, issue))
    snapshot = {"issues": issues}
    config["_plane_snapshot"] = snapshot
    return snapshot


def request_page(config: dict, skip: int) -> list[dict]:
    result = api_get(
        config,
        "/api/issues",
        {
            "query": config["query"],
            "fields": "id,idReadable,summary,customFields(name,value)",
            "$skip": skip,
            "$top": PAGE_SIZE,
        },
    )
    if not isinstance(result, list):
        raise ValueError("YouTrack 返回了非预期的数据格式")
    return result


def get_incomplete_issues(config: dict) -> list[dict]:
    if config.get("provider") == "plane":
        return plane_snapshot(config)["issues"]
    issues = []
    while True:
        page = request_page(config, len(issues))
        issues.extend(page)
        if len(page) < PAGE_SIZE:
            return sorted(issues, key=lambda issue: issue_expiration_sort_key(config, issue))


def issue_expiration(config: dict, issue: dict) -> int | None:
    if config.get("provider") == "plane":
        return issue.get("expiration_ms")
    field_name = config["expiration_field"].casefold()
    for field in issue.get("customFields") or []:
        if str(field.get("name") or "").casefold() != field_name:
            continue
        value = field.get("value")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    return None


def issue_expiration_sort_key(config: dict, issue: dict) -> tuple:
    expiration = issue_expiration(config, issue)
    issue_id = str(issue.get("idReadable") or issue.get("id") or "")
    return (expiration is None, expiration or 0, issue_id)


def format_issue_expiration(config: dict, issue: dict) -> str:
    expiration = issue_expiration(config, issue)
    if expiration is None:
        return "未设置截止日期" if config.get("provider") == "plane" else "无过期时间"
    timezone = ZoneInfo(config["timezone"])
    return datetime.fromtimestamp(expiration / 1000, timezone).strftime("%Y-%m-%d %H:%M")


def get_monthly_ranking(config: dict) -> tuple[list[dict], int | None, int]:
    # 月榜功能已停用：RT 的 completed_at 全部为空，completed_at__gte 查询始终返回 0，
    # 因此不再发 members 请求，也不再渲染排名。原实现（完成时间 + 负责人去重统计）
    # 与 YouTrack 报表口径不完全等价，恢复前需确认 RT 已回填完成时间。
    if config.get("provider") == "plane":
        raise ValueError("RT 月榜功能已停用（未提供完成时间）")
    current_user = api_get(
        config, "/api/users/me", {"fields": "id,login,fullName"}
    )
    report = api_get(
        config,
        f"/api/reports/{urllib.parse.quote(config['report_id'], safe='-')}",
        {
            "$top": -1,
            "fields": (
                "id,name,data(total(value,presentation),"
                "columns(name,size(value,presentation),queryUrl,issuesQuery))"
            ),
        },
    )
    report_data = report.get("data") or {}
    columns = report_data.get("columns") or []
    if not isinstance(columns, list):
        raise ValueError("月度排行返回了非预期的数据格式")

    ranking = []
    for column in columns:
        name = str(column.get("name") or "未知用户")
        size = column.get("size") or {}
        value = int(size.get("value") or 0)
        query_url = str(column.get("queryUrl") or "")
        ranking.append({"name": name, "value": value, "query_url": query_url})

    identities = {
        str(current_user.get(key) or "").casefold()
        for key in ("login", "fullName")
        if current_user.get(key)
    }
    my_rank = next(
        (
            index
            for index, row in enumerate(ranking, 1)
            if row["name"].casefold() in identities
        ),
        None,
    )
    total = int((report_data.get("total") or {}).get("value") or 0)
    return ranking, my_rank, total


def safe_menu_text(value: object) -> str:
    return str(value).replace("|", "-").replace("\n", " ").strip()


def absolute_url(base_url: str, relative_url: str) -> str:
    return urllib.parse.urljoin(base_url.rstrip("/") + "/", relative_url)


def issue_url(config: dict, issue: dict) -> str:
    if config.get("provider") == "plane":
        return f"{config['base_url']}/{urllib.parse.quote(config['workspace'], safe='')}/projects/{issue['project']}/issues/{issue['id']}"
    issue_id = urllib.parse.quote(str(issue.get("idReadable") or issue["id"]), safe="-")
    return f"{config['base_url'].rstrip('/')}/issue/{issue_id}"


def open_all_incomplete() -> int:
    try:
        config = load_config()
        issues = get_incomplete_issues(config)
        urls = [issue_url(config, issue) for issue in issues]
        if urls:
            subprocess.run(["/usr/bin/open", *urls], check=True)
        return 0
    except Exception as error:
        print(f"打开失败: {safe_menu_text(error)}", file=sys.stderr)
        return 1


def current_provider() -> str:
    try:
        return str(load_config().get("provider", "youtrack"))
    except Exception:
        return "youtrack"


def main() -> int:
    label = "Tracker"
    try:
        config = load_config()
        label = "RT" if config.get("provider") == "plane" else "YT"
        issues = get_incomplete_issues(config)
        count = len(issues)
        ranking_error = None
        ranking, my_rank, monthly_total = [], None, 0
        if label == "RT":
            # 月榜已停用（RT 未提供完成时间），不再发请求。
            pass
        else:
            try:
                ranking, my_rank, monthly_total = get_monthly_ranking(config)
            except Exception as error:
                ranking_error = safe_menu_text(error)
        search_url = (
            f"{config['base_url'].rstrip('/')}/issues?"
            + urllib.parse.urlencode({"q": config["query"]})
        )
        if label == "RT":
            search_url = f"{config['base_url']}/{urllib.parse.quote(config['workspace'], safe='')}/"
        title = f"{label}: {count}"
        if my_rank is not None:
            title += f" · 月榜 #{my_rank}"
        print(f"{title} | sfimage=checklist")
        print("---")
        print(f"搜索条件: {safe_menu_text(config['query'])}")
        link_label = "打开 RT 工作区" if label == "RT" else "在 YouTrack 中查看筛选结果"
        print(f'{link_label} | href="{search_url}"')
        if label == "RT":
            print("截止时间取自 DE4 和 Engineer 的 due_at · 月榜已停用")
            print(f"同步时间: {plane_snapshot(config).get('synced_at', '')} · 自动同步间隔 1 分钟")
        if issues:
            plugin_path = str(Path(__file__).resolve())
            print(
                f'打开全部未完成 Issue（{count}）'
                f' | bash="{plugin_path}" param1=--open-all terminal=false'
            )
            for issue in issues:
                expiration = format_issue_expiration(config, issue)
                readable_id = safe_menu_text(issue.get("idReadable") or issue.get("id"))
                summary = safe_menu_text(issue.get("summary") or "无标题")
                print(
                    f'{expiration} · {readable_id} · {summary}'
                    f' | href="{issue_url(config, issue)}"'
                )
        else:
            print("打开全部未完成 Issue（0） | color=#8E8E93")
            print("当前没有符合条件的未完成 Issue | color=#8E8E93")
        print("---")
        # 月榜渲染已停用（RT）：仅 YouTrack 分支保留原排行展示。
        if label != "RT":
            if ranking_error:
                print(f"月度排行加载失败: {ranking_error} | color=red")
            else:
                if my_rank is not None:
                    mine = ranking[my_rank - 1]
                    print(f"我的当月排名: #{my_rank} · {mine['value']} 条 | color=#007AFF")
                print(f"当月完成排行 Top {min(config['ranking_limit'], len(ranking))} · 共 {monthly_total} 条")
                medals = {1: "🥇", 2: "🥈", 3: "🥉"}
                for rank, row in enumerate(ranking[: config["ranking_limit"]], 1):
                    prefix = medals.get(rank, f"{rank}.")
                    row_url = absolute_url(config["base_url"], row["query_url"])
                    print(
                        f'{prefix} {safe_menu_text(row["name"])} · {row["value"]} 条'
                        f' | href="{row_url}"'
                    )
        if label == "RT":
            print(f'立即同步 RT | bash="{Path(__file__).resolve()}" param1=--refresh terminal=false refresh=true')
        else:
            print("立即刷新 | refresh=true")
        return 0
    except urllib.error.HTTPError as error:
        print(f"{label}: ! | color=red sfimage=exclamationmark.triangle")
        print("---")
        print(f"{label} HTTP 错误: {error.code}")
        if current_provider() == "plane":
            print(f'重新登录 RT | bash="{Path(__file__).resolve()}" param1=--relogin terminal=false refresh=true')
        print("立即刷新 | refresh=true")
    except Exception as error:
        print(f"{label}: ! | color=red sfimage=exclamationmark.triangle")
        print("---")
        print(f"错误: {safe_menu_text(error)}")
        if current_provider() == "plane":
            print(f'重新登录 RT | bash="{Path(__file__).resolve()}" param1=--relogin terminal=false refresh=true')
        print("立即刷新 | refresh=true")
    return 1


if __name__ == "__main__":
    if "--open-all" in sys.argv[1:]:
        sys.exit(open_all_incomplete())
    sys.exit(main())
