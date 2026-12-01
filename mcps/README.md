# mcps/

本地 MCP server 集合（零第三方依赖，只用 Python 标准库）。

## utui-images-mcp.py

取 `s.utui.cc` 上的截图（Plane/YouTrack 工单里的 before/after 图），替代已失效的
`https://ai.utui.cc/api/screenshot?url=...` 代理（现在返回 401）。

登录逻辑与 `plugins/youtrack-count.1m.py` 相同：Keycloak realm `ms`
（`https://auth.successfulmatch.com`）→ 用户名 + 密码 + TOTP → 拿到 `s.utui.cc` 的
`session_id` cookie。凭证读仓库根的 `rt-auth.json`（git 忽略）。

### 工具

| 工具 | 作用 |
|---|---|
| `fetch_image` | 下载一张图（`url` 必填，`out_dir`/`name`/`inline` 可选），落盘 + 内联返回图片 |
| `session_status` | 查看缓存的会话（文件、过期时间），不触发登录 |
| `login` | 强制重新登录 |

### 会话缓存

- 路径：`~/.cache/utui-images-mcp/session.json`（0600），命中后**不再重复登录**。
- 失效判定：图片地址返回 HTML 登录页或 401/403 → 自动重登一次再取。
- *TOTP 同一个 30s 窗口重复使用会被 Keycloak 拒绝*，server 会等到下一窗口再提交。
- 没有缓存时，会先用 `config.json` 的 `utui.session_id` 兜底。

### 环境变量

| 变量 | 默认 |
|---|---|
| `UTUI_BASE_URL` | `https://s.utui.cc` |
| `UTUI_AUTH_FILE` | `<repo>/rt-auth.json` |
| `UTUI_SESSION_FILE` | `~/.cache/utui-images-mcp/session.json` |
| `UTUI_OUT_DIR` | `~/.cache/utui-images-mcp/images` |

### 用法

MCP（`.pi/mcp.json` 里已配置，server 名 `utui`）：

```text
mcp({ tool: "utui_fetch_image", args: { url: "https://s.utui.cc/u/2026/11/10/NfS4KHMK", name: "before" } })
```

命令行兜底（同样的登录/缓存逻辑，只输出路径与元信息）：

```bash
python3 mcps/utui-images-mcp.py status
python3 mcps/utui-images-mcp.py fetch "https://s.utui.cc/u/2026/11/10/NfS4KHMK" before
python3 mcps/utui-images-mcp.py login
```
