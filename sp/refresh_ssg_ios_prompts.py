#!/usr/bin/env python3
"""批量重挂 SSG iOS 各 Feature 的 AI 提示词（等价于后台 "Edit configuration" 里三次改选 + Save）。

背景
----
建议系统 (suggestion.utui.cc) 的规则版本里，每个 Feature 有 MINOR / MODERATE / MAJOR 三条
binding，各自记录 sourcePromptId 与当时抓取的 template。当提示词库里的 Prompt 内容被更新后，
binding 里的 template 不会自动刷新；人工做法是在 Edit configuration 里把某一档的 Prompt
先选成别的、再选回原来那个（触发前端重新拉取 template），然后 Save。

Save 实际就是一次：
    PUT /api/suggestion-rules/current
    {"versionId": <当前版本>, "revision": <当前 revision>, "kind": "REVIEWER",
     "featureCode": "...", "level": "MINOR|MODERATE|MAJOR", "reviewed": true,
     "reviewer": {"allLevels": false, "settings": <binding.reviewerSettings>},
     "appealAssignee": null,
     "prompts": [{"level": ..., "sourcePromptId": ..., "template": <提示词库最新 template>}]}

一次 Save 只处理一个 level，服务端若有实际变化就生成一个新版本并置为 ACTIVE；
若没有任何变化则不会新建版本（因此重复执行是安全的）。

用法
----
    # 预演，只打印将要处理的任务（默认不写数据）
    python3 sp/refresh_ssg_ios_prompts.py

    # 真正执行（默认只处理尚未人工审核的 binding）
    python3 sp/refresh_ssg_ios_prompts.py --apply

    # 只处理某些 Feature / 某些等级
    python3 sp/refresh_ssg_ios_prompts.py --apply --features login,registration --levels MINOR

    # 连已人工审核过的 binding 也一起重挂
    python3 sp/refresh_ssg_ios_prompts.py --apply --include-reviewed

cookie
------
默认读取 sp/auth.json 里的 cookie（当前取自 Reqable 抓包记录）：
    {"cookie": "JSESSIONID=...; Admin-Token=..."}
也可用 --cookie-file 指定其他文件，或 --cookie 直接传值。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE = "https://suggestion.utui.cc/api"
DEFAULT_CATEGORY = "SSG iOS"
LEVELS = ("MINOR", "MODERATE", "MAJOR")
HERE = Path(__file__).resolve().parent
DEFAULT_AUTH = HERE / "auth.json"
DEFAULT_LOG = HERE / "run-log.jsonl"


class ApiError(RuntimeError):
    pass


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Client:
    def __init__(self, base: str, cookie: str, timeout: int = 180, retries: int = 3):
        self.base = base.rstrip("/")
        self.cookie = cookie
        self.timeout = timeout
        self.retries = retries

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Cookie": self.cookie,
            "Accept": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
            ),
            "Origin": "https://suggestion.utui.cc",
            "Referer": "https://suggestion.utui.cc/suggestionRuleVersions",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                payload = json.loads(raw.decode("utf-8"))
                if payload.get("code") != 200:
                    raise ApiError(f"{method} {path} -> code={payload.get('code')} message={payload.get('message')}")
                return payload
            except urllib.error.HTTPError as exc:
                detail = exc.read()[:300].decode("utf-8", "replace")
                last_error = ApiError(f"{method} {path} -> HTTP {exc.code}: {detail}")
                if exc.code in (401, 403):
                    raise ApiError(
                        f"{method} {path} -> HTTP {exc.code}，cookie 可能已过期，请更新 sp/auth.json"
                    ) from exc
                if exc.code < 500 or attempt == self.retries:
                    raise last_error from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt == self.retries:
                    raise ApiError(f"{method} {path} 失败: {exc}") from exc
            sleep = min(2 ** attempt, 8) + random.random()
            print(f"  ! 重试 {attempt}/{self.retries - 1}：{last_error}（{sleep:.1f}s 后）", flush=True)
            time.sleep(sleep)
        raise ApiError(str(last_error))

    def get(self, path: str) -> dict:
        return self._request("GET", path)

    def put(self, path: str, body: dict) -> dict:
        return self._request("PUT", path, body)


def load_cookie(path: Path, override: str | None) -> str:
    if override:
        return override.strip()
    if not path.exists():
        raise SystemExit(
            f"找不到 cookie 文件 {path}。请写入 {{\"cookie\": \"JSESSIONID=...; Admin-Token=...\"}}，"
            "或用 --cookie 传入。"
        )
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith("{"):
        cookie = json.loads(text).get("cookie", "").strip()
    else:
        cookie = text
    if not cookie:
        raise SystemExit(f"{path} 中没有 cookie")
    return cookie


def resolve_category(client: Client, name: str) -> int:
    data = client.get("/suggestion-rules/categories")["data"]
    for item in data:
        if item.get("name") == name:
            return int(item["id"])
    available = ", ".join(f"{i['id']}:{i['name']}" for i in data)
    raise SystemExit(f"找不到分类 {name!r}，可选：{available}")


def fetch_snapshot(client: Client, category_id: int) -> dict:
    return client.get(f"/suggestion-rules/current?categoryId={category_id}")["data"]


def fetch_prompts(client: Client) -> dict[int, dict]:
    prompts = client.get("/ai/prompts/all")["data"]
    return {int(p["id"]): p for p in prompts}


def build_plan(
    snapshot: dict,
    prompts: dict[int, dict],
    levels: tuple[str, ...],
    features: set[str] | None,
    include_reviewed: bool,
) -> list[dict]:
    codes = {f["id"]: f for f in snapshot["features"]}
    tasks: list[dict] = []
    for binding in snapshot["bindings"]:
        pid = binding.get("sourcePromptId")
        if not pid:
            continue  # MANUAL_REVIEW 之类的 binding，没有 AI 提示词
        feature = codes.get(binding["featureId"])
        if not feature:
            continue
        level = binding["level"]
        if level not in levels:
            continue
        code = feature["code"]
        if features and code not in features:
            continue
        reviewed = "HUMAN_REVIEWED" in (binding.get("matchBasis") or "")
        if reviewed and not include_reviewed:
            continue
        prompt = prompts.get(int(pid))
        if not prompt:
            print(f"  ! {code} {level}: 提示词 {pid} 不存在，跳过", flush=True)
            continue
        template = prompt.get("template") or ""
        tasks.append(
            {
                "feature": code,
                "feature_name": feature.get("name"),
                "level": level,
                "prompt_id": int(pid),
                "template": template,
                "settings": binding["reviewerSettings"],
                "stale": binding.get("templateSha256") != sha256(template),
                "reviewed": reviewed,
            }
        )
    order = {"MINOR": 0, "MODERATE": 1, "MAJOR": 2}
    tasks.sort(key=lambda t: (t["feature"], order.get(t["level"], 9)))
    return tasks


def save_binding(client: Client, task: dict, version: dict) -> dict:
    payload = {
        "versionId": version["id"],
        "revision": version["revision"],
        "kind": "REVIEWER",
        "featureCode": task["feature"],
        "level": task["level"],
        "reviewed": True,
        "reviewer": {"allLevels": False, "settings": task["settings"]},
        "appealAssignee": None,
        "prompts": [
            {
                "level": task["level"],
                "sourcePromptId": task["prompt_id"],
                "template": task["template"],
            }
        ],
    }
    return client.put("/suggestion-rules/current", payload)["data"]


def verify(snapshot: dict, task: dict) -> dict:
    codes = {f["id"]: f for f in snapshot["features"]}
    for binding in snapshot["bindings"]:
        feature = codes.get(binding["featureId"])
        if not feature or feature["code"] != task["feature"]:
            continue
        if binding["level"] != task["level"]:
            continue
        if binding.get("templateSha256") != sha256(task["template"]):
            raise ApiError(f"{task['feature']} {task['level']}: 保存后 template 校验失败")
        if binding.get("sourcePromptId") != task["prompt_id"]:
            raise ApiError(
                f"{task['feature']} {task['level']}: sourcePromptId 变成 {binding.get('sourcePromptId')}"
            )
        return binding
    raise ApiError(f"{task['feature']} {task['level']}: 新版本里找不到该 binding")


def log_line(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量刷新 SSG iOS 各 Feature 三档 AI 提示词")
    parser.add_argument("--base", default=os.environ.get("SUGGESTION_BASE", DEFAULT_BASE))
    parser.add_argument("--category", default=DEFAULT_CATEGORY, help="规则分类名，默认 SSG iOS")
    parser.add_argument("--cookie", default=None, help="直接传 cookie 字符串（默认读 sp/auth.json）")
    parser.add_argument("--cookie-file", default=str(DEFAULT_AUTH))
    parser.add_argument("--features", default="", help="逗号分隔的 feature code，默认全部")
    parser.add_argument("--levels", default=",".join(LEVELS), help="逗号分隔的等级，默认三档全做")
    parser.add_argument("--include-reviewed", action="store_true", help="已人工审核过的 binding 也重新保存")
    parser.add_argument("--apply", action="store_true", help="真正写入；不加则只预演")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少个 binding（0 表示不限）")
    parser.add_argument("--delay", type=float, default=0.8, help="每个请求之间的间隔秒数，默认 0.8")
    parser.add_argument("--log", default=str(DEFAULT_LOG))
    args = parser.parse_args(argv)

    levels = tuple(x.strip().upper() for x in args.levels.split(",") if x.strip())
    bad = [x for x in levels if x not in LEVELS]
    if bad:
        raise SystemExit(f"未知等级 {bad}，可选 {LEVELS}")
    features = {x.strip() for x in args.features.split(",") if x.strip()} or None

    cookie = load_cookie(Path(args.cookie_file), args.cookie)
    client = Client(args.base, cookie)

    category_id = resolve_category(client, args.category)
    snapshot = fetch_snapshot(client, category_id)
    version = snapshot["version"]
    print(
        f"分类 {args.category}({category_id}) 当前版本 v{version['id']}"
        f"（revision {version['revision']}，状态 {version.get('status')}）"
    )

    prompts = fetch_prompts(client)
    tasks = build_plan(snapshot, prompts, levels, features, args.include_reviewed)
    if args.limit > 0:
        tasks = tasks[: args.limit]

    if not tasks:
        print("没有需要处理的 binding。")
        return 0

    planned_features = {t["feature"] for t in tasks}
    print(f"计划处理 {len(tasks)} 个 binding / {len(planned_features)} 个 Feature：")
    for task in tasks:
        flag = "需刷新" if task["stale"] else "已最新"
        print(f"  - {task['feature']:<38} {task['level']:<9} prompt {task['prompt_id']:<3} {flag}")

    if not args.apply:
        print("\n预演结束，未写入。确认无误后加 --apply 执行。")
        return 0

    log_path = Path(args.log)
    failures: list[str] = []
    changed = 0
    for index, task in enumerate(tasks, 1):
        label = f"[{index}/{len(tasks)}] {task['feature']} {task['level']} prompt {task['prompt_id']}"
        try:
            new_snapshot = save_binding(client, task, version)
            binding = verify(new_snapshot, task)
            old_version_id = version["id"]
            version = new_snapshot["version"]
            created = version["id"] != old_version_id
            changed += 1 if created and task["stale"] else 0
            print(
                f"{label} -> v{version['id']} {binding.get('reviewStatus')}"
                f"{'（已刷新 template）' if task['stale'] else '（无变化）'}",
                flush=True,
            )
            log_line(
                log_path,
                {
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "feature": task["feature"],
                    "level": task["level"],
                    "prompt_id": task["prompt_id"],
                    "stale": task["stale"],
                    "version": version["id"],
                    "version_created": created,
                    "review_status": binding.get("reviewStatus"),
                    "template_sha256": binding.get("templateSha256"),
                },
            )
        except ApiError as exc:
            print(f"{label} 失败：{exc}", flush=True)
            failures.append(f"{task['feature']} {task['level']}: {exc}")
            # 版本号可能已被别人推进，重新拉一次当前快照继续
            try:
                snapshot = fetch_snapshot(client, category_id)
                version = snapshot["version"]
            except ApiError:
                print("无法重新获取当前版本，停止。", flush=True)
                break
        time.sleep(max(args.delay, 0.0))

    print(f"\n完成：处理 {len(tasks) - len(failures)}/{len(tasks)}，刷新 {changed} 个 template，日志 {log_path}")
    if failures:
        print("失败项：")
        for item in failures:
            print(f"  - {item}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
