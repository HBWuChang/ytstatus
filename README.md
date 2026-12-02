# YouTrack / RT Status for SwiftBar

状态栏每分钟查询一次 YouTrack 或 RT（Plane），显示符合 `config.json` 中搜索条件的 issue 数量。点击展开后可逐条打开未完成 issue，也可一次打开全部。YouTrack 模式额外展示本人当月排名与月榜；RT 模式的月榜已停用（RT 未提供完成时间）。

未完成 issue 按 `Expiration time` 升序排列，并在编号前显示北京时间；未设置过期时间的 issue 排在最后。字段名和时区可通过 `config.json` 的 `expiration_field`、`timezone` 调整。

## 文件

- `plugins/youtrack-count.1m.py`：SwiftBar 插件
- `config.json`：YouTrack 地址、令牌和搜索条件（权限应为 `600`，且不会被 Git 跟踪）
- `rt-auth.json`：RT 模式下的 Keycloak 登录凭据（可复制 `rt-auth.example.json`，权限 `600`，已被忽略）

## 使用

1. 打开 SwiftBar。
2. 首次设置插件目录时选择本目录下的 `plugins` 文件夹。
3. 修改 `config.json` 的 `query` 即可改变搜索条件。
4. `report_id` 指定月榜报表，`ranking_limit` 控制展开菜单显示的人数（1–50）。

脚本文件名中的 `.1m.` 表示每分钟自动刷新。点击菜单中的“立即刷新”可手动刷新。

## 让 AI 协助安装

安装 Skill 位于 `skills/ytstatus-setup/SKILL.md`。在 Codex 中可使用 `$ytstatus-setup`；其他 AI 可直接读取该文件，并按其中流程询问安装位置、协助创建 YouTrack Token、按岗位配置查询及完成 SwiftBar 验收。


## RT（Plane）适配

`https://rt.utui.cc/mason/` 基于 Plane Community Edition。插件改用 **工作区级接口** `GET /api/workspaces/{workspace}/issues/`，该接口只接受 `Cookie: session-id`，不接受个人令牌（`X-API-Key` 访问 `/api/...` 一律 401；v1 API 没有等价端点，且此版本明确拒绝 PQL/filters、工单列表也不返回自定义字段）。会话通过 RT 的 Keycloak 自动登录获得，与 `viptest-vip.1m.py` 是同一个 realm（`auth.successfulmatch.com/realms/ms`，`client_id=rt_system`）。

在本地 `config.json` 增加以下字段即可启用；原 YouTrack 字段及其他插件配置保留：

```json
{
  "provider": "plane",
  "plane": {
    "base_url": "https://rt.utui.cc",
    "workspace": "mason",
    "state_names": ["Todo"],
    "project_ids": []
  }
}
```

登录凭据放在与 `config.json` 同目录的 `rt-auth.json`（首次可复制 `rt-auth.example.json`，并执行 `chmod 600 rt-auth.json`）：

```json
{
  "username": "you@example.com",
  "password": "Keycloak 密码",
  "totp": "otpauth-migration://offline?data=... 或 otpauth://totp/... 或 Base32 密钥"
}
```

- 登录流程：`GET /auth/keycloak/` → Keycloak 密码表单（`kc-form-login`）→ TOTP 表单（`kc-otp-login-form`）→ 回调 `https://rt.utui.cc/auth/keycloak/callback/`，落到 `session-id` cookie（有效期 7 天）。
- `state_names` 精确匹配状态名（不区分大小写），默认只统计分配给当前登录用户的 Todo，不含 UI Todo。插件启动时会用 `/api/workspaces/{workspace}/states/` 把名称解析成状态 id，之后用服务端 `filters` 过滤。
- `project_ids` 为空时统计可见的所有项目；填写项目 UUID 会作为 `project_id__in` 下发；任一项目不可访问时报错而不是显示残缺总数。
- 菜单日期直接取 RT 自定义字段 `Expiration time` 的**当前值**（默认属性 id 为 `customproperty_eae923a5-714e-56a6-bcd9-e079260ff689`，可用 `expiration_property` 覆盖），按时间升序并显示北京时间；空值显示“未设置过期时间”。若该属性值不是带时区的 ISO 时间会直接报错，不会静默当成“无过期时间”。
- 月榜功能已停用：RT 迁移后 `completed_at` 全部为空，`completed_at__gte` 查询始终返回 0，因此不再请求 `members/`，菜单也不再显示排名。原实现保留在 `get_monthly_ranking` 的注释说明里。
- 请求与缓存（每页固定 100 条，与浏览器抓包一致）：

  | 场景 | 请求 | 说明 |
  | --- | --- | --- |
  | 冷启动 / 元数据过期（7 天） | 4 | `users/me` + `projects` + `states` + `issues` |
  | 每轮刷新 | 1 | 仅 `issues?per_page=100&filters=…`，26 条约 140KB |
  | 60 秒内重复刷新 | 0 | 命中 `.rt-cache.json` |
  | `--refresh` | 1 | 跳过数据缓存与互斥，复用登录态 |
  | `--relogin` | 5 | 强制重新登录并重建元数据 |

- 失效兜底：`401/403` 或 `filters` 被拒（400 `invalid_filter_field`）时自动重建会话与元数据并重试一次；登录失败（密码、TOTP、Keycloak 页面变更）会显示可读错误而不是 0 条。
- `.rt-cache.json`（数据，60 秒）与 `.rt-meta.json`（登录态 + 用户/状态/项目映射，7 天）权限均为 `600`，已随 `.rt-*` 加入 Git 忽略；`rt-auth.json` 同样被忽略。
- 切回旧系统：将顶层 `provider` 改为 `youtrack`，原查询和报表配置继续有效。

凭据只存于未跟踪的本地文件（`config.json`、`rt-auth.json`，权限 `600`），不写入插件源码。验证命令：`python3 -m unittest discover -s tests -v`。

## VIPTest 一天会员插件

`plugins/viptest-vip.1m.py` 提供菜单项 **添加一天会员（测试账号）**。依赖 Python 3 标准库，无需 pip 安装。当前 SwiftBar 已使用本仓库 `plugins` 目录时，刷新插件即可出现 `VIP +1`。

配置在仓库根目录 `viptest-config.json`，与 YouTrack 的配置分开。首次安装可复制 `viptest-config.example.json`，并执行 `chmod 600 viptest-config.json`。本次已生成本地配置，填入指定邮箱及 TOTP 信息；只需补全 `password`。

- `username`：Keycloak 登录用户名或邮箱。
- `password`：Keycloak 登录密码。
- `target_email`：要添加会员的账号邮箱，可以与登录账号不同。
- `basic_username`：网关用户名（通常是 `support`）。
- `basic_password`：可选的静态网关密码。留空时插件调用 `viptest-site-access.10m.py` 自动取密；网关返回 401 时会强制刷新一次再重试。
- `site_access_username` / `site_access_password`：Site Access 查询页自身的 HTTP Basic 凭据（打开 `/site-access` 时浏览器弹窗所填，通常也是 `support`）。
- `site_access_site`：要取密的站点名（默认 `VIPTest`），需与查询页列表中的名称一致。
- `site_access_password_ttl`：取到的密码缓存秒数（默认 480，即查询页会话有效期附近）。
- `aws_waf_token`：浏览器 `aws-waf-token` cookie 的原始值。站点已接入 AWS WAF，缺失或过期会返回 `202 x-amzn-waf-action: challenge`，此时重新从 DevTools 复制即可。
- `site_auth`：可选。旧的网关 cookie，浏览器仍有时可填；留空则只依赖 Basic 凭据。
- `totp`：单账号 Google Authenticator 迁移链接、普通 `otpauth://totp/` 链接或 Base32 密钥。多账号迁移链接会拒绝执行。

### Site Access 取密脚本

`plugins/viptest-site-access.10m.py` 用同一套 Keycloak 账号（密码 + TOTP）登录 `https://www.viptest.co/site-access`，列出所有可查 Basic 密码的站点，并对所选站点调用 `POST /site-access/reveal` 取回密码。`plugins/viptest-vip.1m.py` 会自动调用它，也可单独使用：

```sh
python3 plugins/viptest-site-access.10m.py --list              # id<TAB>站点<TAB>账号
python3 plugins/viptest-site-access.10m.py --list --json       # JSON 数组
python3 plugins/viptest-site-access.10m.py --password          # 只输出默认站点密码
python3 plugins/viptest-site-access.10m.py --get VIPTest --json # 指定站点，带账号信息
python3 plugins/viptest-site-access.10m.py --get 1 --copy      # 取密并写入剪贴板
```

- 登录状态缓存：Cookie 罐（含 Keycloak SSO、站点会话和 WAF token）保存在 `.viptest-site-access-cookies.txt`，权限 `600`。Keycloak 会话有效时直接复用，不再输入密码和 TOTP；站点会话过期后由 SSO 静默续期。
- 密码缓存：取到的密码按站点写入 `.viptest-site-access.json`（权限 `600`），`site_access_password_ttl` 秒内直接复用；`--no-cache` 强制重新登录取密。
- 菜单模式（无参数）只读本地缓存，不发起网络请求；点击站点项即取密并复制。首次使用先点 **刷新站点列表**。
- 失败信息写 stderr 并以非 0 退出，便于被 `viptest-vip.1m.py` 捕获。`--debug` 输出阶段、请求方法/路径、HTTP 状态和跳转，不输出密码、OTP 或请求体。
- 共用 TOTP 解析在 `lib/viptest_common.py`，不放 `plugins/`，避免被 SwiftBar 当成插件；脚本运行时自动把 `lib` 加入 `sys.path`。

抓包对应关系（2026-12-02）：`GET /site-access`（Basic）→ 登录表单 `_csrf` → `POST /site-access` → Keycloak `client_id=de4-basic-auth` 密码表单 → OTP 表单 → `GET /site-access/list`（`tr[data-site-id]` 表格）→ `POST /site-access/reveal`（`_csrf` + `id`，`X-Requested-With: XMLHttpRequest`）返回 `{"password":"..."}`。

操作步骤：

1. 点击 **编辑配置**，填写密码并保存。
2. 点击 **检查登录和目标账号**：验证用户名/密码、TOTP、精确邮箱匹配、会员编辑权限和 CSRF，不提交会员修改。
3. 点击 **添加一天会员（测试账号）**：执行一次添加，结果显示在菜单中。

也可在仓库根目录运行：

```sh
python3 plugins/viptest-vip.1m.py --check
python3 plugins/viptest-vip.1m.py --add
```

### 抓包对应关系

依据 2026-10-27 Reqable 当前捕获：

- #2、#7、#13、#19–#23：Censor 登录入口 → Keycloak 密码表单 → OTP 表单 → OIDC 回调建立 Censor Cookie。
- #44、#45：`GET /censor/search/?type=usernameoremail&arg=<邮箱>` 跳转到个人资料。插件从 `email_<用户ID>` 精确确认目标，不使用搜索框回显或固定用户 ID。
- #96：动态读取 `GET /censor/profile/edit?userId=<ID>&type=membership` 表单中的 CSRF、用户名、会员状态。
- #102：POST 同一编辑地址。固定 `Profile[grade]=0`（premium）、`Profile[member_duration]=1`、`Profile[member_type]=1`（天），理由 `Test account / CS account.`；`ret=1` 表示后台返回成功。不会增加金币、Super Like、取消自动续费或设为 guest。

每次操作新建登录会话，Cookie 仅保存在进程内存；密码和 TOTP 留在权限为 600 的本地配置，配置已被 Git 忽略。菜单每分钟刷新只读取本地状态，不访问后台、不增加会员。提交互斥锁避免并发，60 秒内防重复提交。若提交超时、进程中断或响应无法确认，保留“结果待核查”状态并阻止再次提交；先在后台确认是否已到账，再点击 **已核查，解除提交锁**。接口没有已知幂等键，因此不会自动重试提交。

验证：`python3 -m unittest discover -s tests -v`。已用真实抓包表单验证生成的全部提交字段与 #102 一致；已在 2026-10-27 17:13（北京时间）通过插件实际登录并为配置目标添加一次一天会员，后台返回 `ret=1`。服务器成功响应代表请求被接受，最终到期时间仍以后台资料为准。

菜单格式遵循 [SwiftBar 官方插件文档](https://github.com/swiftbar/SwiftBar#creating-plugins)。

诊断日志：添加 `--debug` 可在 stderr 查看执行阶段、请求方法/路径、HTTP 状态、跳转、耗时和异常代码位置。查询参数、密码、OTP、Cookie、请求体及原始响应内容不会输出。例如：

```sh
python3 plugins/viptest-vip.1m.py --add --debug
```

2026-10-27 实际运行在登录入口失败：原插件 User-Agent 得到 HTTP 405 人机验证页；使用浏览器格式请求头后得到 HTTP 401，`WWW-Authenticate` 表示网关要求 HTTP Basic 认证。随后加入用户提供的 HTTP Basic 凭据，完整登录与会员提交成功（后台返回 `ret=1`）。`--debug` 也适用于 `--check`。

## 剪贴板键盘输入插件

`plugins/type-clip.1m.py` 提供菜单 `⌨️`：点菜单项后等待 2 / 3 / 5 秒，再把剪贴板文本当作真实键盘按键打到当前焦点窗口。等待时间用于把焦点切到目标输入框。

- 只用 Python 3 标准库：`pbpaste` 读剪贴板，`ctypes` 直调 CoreGraphics 的 `CGEventCreateKeyboardEvent` / `CGEventSetFlags` / `CGEventPost`，不需要 pyobjc 或 cliclick。
- 按 US 键盘键码逐字发 keydown/keyup；大写和符号额外发真实的 Shift 按下/抬起事件，按键前停 4ms，避免系统把修饰键和字符键合并。每个字符间隔 8ms（约 120 字符/秒）。
- 只支持 ASCII：中文、emoji 等非 ASCII 字符会被跳过并统计提示。菜单会显示剪贴板里有多少字符可输入、多少会被跳过。
- 输入法自动切换：当前是拼音等非 ASCII 输入法时按键会被输入法吃掉，所以打字前临时切到系统 ASCII 布局（一般是 ABC），打完自动还原原输入法。
- 换行 / Tab / 退格映射成 Return(36) / Tab(48) / Delete(51)；只去掉结尾换行（避免误回车提交）。
- 需要 **系统设置 → 隐私与安全性 → 辅助功能** 勾选 SwiftBar，否则系统静默丢弃键盘事件。菜单会显示权限状态，未授权时有授权按钮和设置页跳转。
- 键码映射已用 `UCKeyTranslate` 对 ABC 布局逐个校对（100 个字符全部一致）。

命令行验证（1 秒延迟）：

```sh
printf 'abcABC 中文123 !@#$\tTab' | pbcopy
python3 plugins/type-clip.1m.py --type 1
```
