# sp —— SSG iOS 提示词批量重挂

`suggestion.utui.cc` 的规则版本（Suggestion rule versions）里，每个 Feature 的
`MINOR / MODERATE / MAJOR` 三档都会把 Prompt 库的内容**快照**到 binding 里。
Prompt 库更新后 binding 不会自动刷新，人工做法是：`Edit configuration` 里把某档
Prompt 先选成别的编号、再选回原来那个（触发前端重新拉取 template），再 `Save`。

`refresh_ssg_ios_prompts.py` 用抓包还原出的接口把这套操作自动化：

- 一次 Save 只提交一个 level，等价请求：
  `PUT /api/suggestion-rules/current`
  ```json
  {
    "versionId": 369,
    "revision": 1,
    "kind": "REVIEWER",
    "featureCode": "registration",
    "level": "MINOR",
    "reviewed": true,
    "reviewer": { "allLevels": false, "settings": { "...": "binding.reviewerSettings" } },
    "appealAssignee": null,
    "prompts": [{ "level": "MINOR", "sourcePromptId": 72, "template": "提示词库最新 template" }]
  }
  ```
- 服务端只有内容真的变化时才建新版本并置为 ACTIVE；无变化则原版本号不变（重复跑安全）。
- 脚本每个 binding 保存后都会用响应快照校验 `templateSha256` 与 `sourcePromptId`。

## 用法

```bash
cd ~/HBWuChang/code/ytstatus

# 1) 预演：列出要处理的 Feature / 等级 / prompt 编号
python3 sp/refresh_ssg_ios_prompts.py

# 2) 执行（默认只处理尚未人工审核的 binding）
python3 sp/refresh_ssg_ios_prompts.py --apply

# 只做部分
python3 sp/refresh_ssg_ios_prompts.py --apply --features login,registration
python3 sp/refresh_ssg_ios_prompts.py --apply --levels MINOR,MODERATE
python3 sp/refresh_ssg_ios_prompts.py --apply --limit 6 --delay 1.5
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--apply` | 真正写入；不加则只预演 |
| `--category` | 规则分类名，默认 `SSG iOS`（id 1125） |
| `--features` | 逗号分隔的 feature code |
| `--levels` | `MINOR,MODERATE,MAJOR` 的子集 |
| `--include-reviewed` | 连 `matchBasis` 已是 `HUMAN_REVIEWED` 的 binding 也重新保存 |
| `--limit` / `--delay` | 限流，避免连续请求太快 |
| `--log` | 结果追加写入，默认 `sp/run-log.jsonl` |

## cookie

- 默认读 `sp/auth.json`：`{"cookie": "JSESSIONID=...; Admin-Token=..."}`，权限 600，已被 Git 忽略。
- 当前值取自 Reqable 抓包（2026-11-12 16:55），`Admin-Token` 的 `exp` ≈ 2026-11-20。
- 过期后：在浏览器打开 `https://suggestion.utui.cc/suggestionRuleVersions`，从任意
  `/api/...` 请求头里复制 `Cookie`，替换 `sp/auth.json`；或用 `--cookie '...'` 临时传入。
  401/403 时脚本会直接提示更新 cookie。

## 现状（2026-11-12）

- 分类 SSG iOS：45 个 Feature 未处理（133 个 binding 待刷新），login 已完成。
- faq_safety_center 的三档 binding 已是 `HUMAN_REVIEWED`，但 template 与提示词库不一致
  （本地版本更长），默认跳过；如需覆盖用 `--include-reviewed --features faq_safety_center`。
