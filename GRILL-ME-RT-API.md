# Grill Me Results

Generated: 2026-11-11T06:03:34.583Z

## Plan

查看/Users/cd022/HBWuChang/code/ytstatus/未命名文件夹/（配置token后删除括号部分）config.json,能否改为使用该接口,且一次只请求100条

## Shared Understanding

方案定稿，可进入实现：plane provider 改用 `/api/workspaces/mason/issues/`（Cookie: session-id），认证走 Keycloak `auth.successfulmatch.com/realms/ms`（client_id=rt_system）自动登录，复用 viptest-vip.1m.py 的 username/password + TOTP 流程；凭据独立存放于 config.json 同目录的 `rt-auth.json`（配 example 模板）并入 .gitignore；登录态与元数据（user id、Todo 状态 id、project identifier）TTL 7 天。数据口径：包含子 issue、per_page=100、过期时间直读 property、月榜注释。请求预算：冷启动 4 次（6.3s），稳态每轮 1 次（1.0s / 141KB / 26 条 1 页），现状 51 次降为 1 次。

## Questions and Answers

### 1. 新接口 GET /api/workspaces/mason/issues/ 的认证方式与分页/过滤能力是否满足替换条件？（代码库+实测已确认）

**Recommended answer:** 满足列表获取需求，但认证只能用 session cookie

**User answer:** 实测确认：① 认证——PAT（X-API-Key / Bearer）访问 /api/... 全部 401，仅 /api/v1/... 认 PAT；该接口只认 Cookie: session-id（csrftoken 同时发送反而 401），过期后无脚本登录（/api/instances/ 显示 is_keycloak_only=true、email/password 与 magic login 均关闭，/auth/sign-in/ 返回 403 KEYCLOAK_LOGIN_REQUIRED）。② 分页——per_page 支持 100/200/500/1000，返回 total_results/total_pages/next_cursor（如 100:1:0）。③ 过滤——filters 允许 assignee_id__in、state_id__in、project_id__in、completed_at__gte，拒绝 state__group__in、state__group、name__icontains。④ 数据——响应含 97 个字段（72 个 customproperty_*），约 3.6–5.5KB/issue，100 条约 360–550KB；含 state_id/state__group/project_id/sequence_id/archived_at/is_draft/assignee_ids，但没有 idReadable（需 projects 的 identifier 拼接）。

**Status:** resolved

**Notes:** 配套可用的 workspace 级端点：/api/workspaces/mason/projects/（含 identifier）、/api/workspaces/mason/states/（name→id 全量）、/api/users/me/、members/，均 cookie 认证。旧 /api/v1/... 路径对 cookie 返回 401。

### 2. 新接口返回的 customproperty_* 中哪个是 "Expiration time"，能否替代逐 issue 的 activities 查询？

**Recommended answer:** customproperty_eae923a5-714e-56a6-bcd9-e079260ff689 即过期时间

**User answer:** 实测核对：customproperty_eae923a5-714e-56a6-bcd9-e079260ff689 的 ISO 值（分钟精度、形如 2026-11-15T08:20:00Z）与 .rt-cache.json 中 26 条 expiration_ms 逐条比对，25/26 完全一致；DE4-355353 不一致（property=2026-11-13T09:00:00Z，activities 最近变更记录=2026-11-11T00:00:00Z，property 更新），说明 property 是当前真实值、activities 是历史记录。

**Status:** resolved

**Notes:** 去掉 activities 逐条查询后，26 次请求归零。另实测 completed_at 全为 null（连 state__group=completed 的 27 行也是 null），completed_at__gte=2026-11-01 全 workspace 返回 0 → 月榜数据不可得。

### 3. 用现有 API Key（X-API-Key，PAT）能否实现同一条查询（工作区级、服务端过滤、每页 100、直接带过期时间）？

**Recommended answer:** 不能：PAT 只有更弱的 v1 API，缺过滤和 customproperty

**User answer:** 实测不能。① `/api/workspaces/mason/issues/` 用 X-API-Key / X-Api-Key / Authorization: Api-Key / Bearer 全部 401，仅 session-id cookie 200；v1 侧无等价端点（`/api/v1/workspaces/mason/issues/`、`/api/v1/workspaces/mason/states/` 均 404，只有 `.../projects/{id}/work-items/`）。② v1 work-items 对 filters/pql 直接 400："PQL and structured filters are not supported on this RT edition. Remove the pql/filters parameter and filter results client-side"，服务端过滤不可用。③ v1 work-items 列表与详情都不返回 customproperty_*（键里完全没有），`/properties/` 404，只有 `/activities/` 200 —— 过期时间只能靠逐条 activities。④ 但 v1 `per_page=1000` 可用，且 `fields=` 生效：全字段 1000 条 2.5MB/39.4s，`fields=id,name,state,assignees` 只有 0.3MB/3.5s；39.4s 超过插件 timeout=30 会触发重试（当前冷同步 20 次 work-items 请求 = 10 页 × 2 次重试的来源）。⑤ 项目总量：12 个项目，仅 2 个有 issue（DE4=8353、ENGINEER=70，共 8423）。

**Status:** resolved

**Notes:** 请求数结论：现状 51 次；PAT 优化路线 = 1(me)+1(projects)+10(work-items@1000+fields)+2(states)+1(members)+26(activities) ≈ 41 次且无法去掉过期时间查询；cookie 新接口路线 = 1(me)+1(states)+1(projects)+1(issues@100，state_id__in+assignee 过滤后 26 条) ≈ 4 次，但需手动续 cookie、且月榜数据缺失。

### 4. plugins/viptest-vip.1m.py 的 Keycloak 登录逻辑能否复用于 rt.utui.cc 登录（拿到可用的 session-id）？

**Recommended answer:** 能：同一 Keycloak realm（auth.successfulmatch.com/realms/ms），流程完全一致

**User answer:** 实测成功。① RT 的 `/auth/keycloak/` 返回 302 → `https://auth.successfulmatch.com/realms/ms/protocol/openid-connect/auth?client_id=rt_system&redirect_uri=https%3A%2F%2Frt.utui.cc%2Fauth%2Fkeycloak%2Fcallback%2F&code_challenge_method=S256`，与 viptest 同一 realm（ms）、同一账号。② 复用 viptest 的 `otp_settings`/`totp`/`Page`：KC 登录页 `kc-form-login` → 提交 username/password → `kc-otp-login-form` → 提交 TOTP → 回调 `https://rt.utui.cc/auth/keycloak/callback/` → 落地 `https://rt.utui.cc/?next_path=/mason`，拿到 `session-id`（128 字符，Max-Age=604800 即 7 天），另有 KEYCLOAK_*/csrftoken。③ 该 session 直接可用：`/api/workspaces/mason/issues/?per_page=1` → 200。④ 注意 cookie 只发 session-id，附带 csrftoken 会 401。⑤ 端到端验证新方案：me + projects + states + issues(per_page=100, filters=assignee_id__in+state_id__in(Todo×12)) = 4 次请求、6.0s，取回 26 条，与现有 .rt-cache.json 的 26 条 id 集合完全一致（26/26），过期时间取自 customproperty_eae923a5-714e-56a6-bcd9-e079260ff689 正确。

**Status:** resolved

**Notes:** 第 1 步必须禁用自动重定向才能拿到 Keycloak authorize URL（viptest 的 Client 是跟随重定向并靠页面链接抓取，需改）。viptest 的 checked_url 白名单只允许 www.viptest.co / auth.successfulmatch.com，需加入 rt.utui.cc；GatewayAuth 的 Basic 认证只对 viptest.co 生效，RT 不需要。登录只在 401/过期时触发，约 5 次 HTTP 往返/7 天。

### 5. 子 issue 口径：sub_issue=false 排除，还是包含？

**Recommended answer:** 包含子 issue（保持现有 counts 语义）

**User answer:** 子 issue 包含（不传 sub_issue=false）

**Status:** resolved

**Notes:** 实测当前 26 条中 sub_issue 包含/排除结果相同（均为 26 条、0 条有 parent_id），故该口径目前无成本，但语义上保持包含更安全。

### 6. 过期时间来源：直接读 customproperty_eae923a5… 还是保留逐条 activities？

**Recommended answer:** 直接读 property（删掉 activities 逐条查询）

**User answer:** 直接读 property

**Status:** resolved

**Notes:** 删除 plane_list(activities) 与 expiration_from_activities 后，26 次请求归零；菜单文案需从「取最新字段变更记录」改为「取当前过期时间字段值」。

### 7. 月榜排名如何处理？

**Recommended answer:** 注释掉月榜功能（数据源 completed_at 全为 null）

**User answer:** 注释月榜功能

**Status:** resolved

**Notes:** 月榜相关代码（plane_month_ranking、members 请求、排名渲染）注释掉而非删除；members 请求随之一并去掉，菜单不再显示 #排名 与 Top N。

### 8. 每页条数怎么定？

**Recommended answer:** 固定 per_page=100，需要时按 cursor 续页

**User answer:** 每次按抓包请求参数只请求 100 条

**Status:** resolved

**Notes:** 与抓包一致：per_page=100；若 total_results > 100 仍需按 next_cursor 续页（当前 26 条只需 1 页）。

### 9. 缓存登录态与用户/状态/项目映射后，每轮刷新能否压到 1 次请求？

**Recommended answer:** 能：冷启动 4 次，之后每轮 1 次 issues 请求

**User answer:** 能——实测冷启动 4 请求 6.3s，热刷新 1 请求 1.0s（仅 /api/workspaces/mason/issues/?per_page=100&filters=assignee_id__in+state_id__in），26 条 141KB，连续两轮均稳定 1 次

**Status:** resolved

**Notes:** 请求预算：冷启动 4 次（me/projects/states/issues，6.3s）→ 之后每轮 1 次 issues（1.0s，141KB，26 条/1 页）；session 7 天内复用，过期才重登（约 5 次 HTTP 往返/7 天）。元数据缓存放 .rt-meta.json，登录态放同一文件或 .rt-cache 内。

### 10. 元数据缓存（用户 id、Todo 状态 id、项目 identifier）有效期用多久？

**Recommended answer:** 7 天，与 session-id 同步；登录成功/--refresh/400 时强制重建

**User answer:** TTL 7 天

**Status:** resolved

**Notes:** 元数据缓存（user id / Todo 状态 id / project identifier）有效期 7 天，与 session 同步；登录成功时、--refresh 时、filters 报 400 或结果异常偏少时立即重建。

### 11. Keycloak 登录凭据放哪？gitignore 怎么加？

**Recommended answer:** 新建 rt-auth.json 放在 config.json 同目录，配 rt-auth.example.json 模板，并加入 .gitignore

**User answer:** 凭据存于配置文件相同文件夹，添加 gitignore

**Status:** resolved

**Notes:** 凭据文件与 config.json 同目录（仓库根），仿现有 viptest-config.json / viptest-config.example.json 模式：新增 rt-auth.json（忽略）+ rt-auth.example.json（入库模板）。.gitignore 需补 rt-auth.json 与运行期缓存/会话文件（建议统一 .rt-* 覆盖 .rt-cache/.rt-meta/.rt-session/.rt-cache.lock）。

## Agreed Decisions

- 每页固定 per_page=100，total_results>100 时按 next_cursor 续页（当前 26 条只需 1 页）
- 包含子 issue：不传 sub_issue=false
- 过期时间直读 customproperty_eae923a5-714e-56a6-bcd9-e079260ff689，删除 activities 逐条查询与 expiration_from_activities
- 月榜功能注释掉：plane_month_ranking、members 请求、#排名/Top N 渲染、ranking_limit 输出一并处理，不留半死代码
- 编号显示用缓存的 project identifier 拼 DE4-357064
- 元数据缓存 TTL = 7 天，与 session-id 同步；登录成功、--refresh、filters 400 或结果异常偏少时强制重建
- 凭据放 config.json 同目录的 rt-auth.json（username/password/totp），配 rt-auth.example.json 入库模板，rt-auth.json 入 .gitignore
- .gitignore 补运行期文件：建议统一 .rt-* 覆盖 .rt-cache/.rt-cache.lock/.rt-meta.json/.rt-session.json
- 登录兜底：401/403 重登一次后重试；仍失败菜单显示「RT 登录失败」，不静默显示 0
- 请求预算：冷启动 4 次（me/projects/states/issues，6.3s）；热刷新 1 次（1.0s/141KB）；session 过期约 7 天一次重登（约 5 次 HTTP 往返）

## Open Risks

- rt-auth.json 内含 Keycloak 明文密码 + TOTP 迁移链接，等于账号的第二因素；泄露即可完全接管 viptest/RT 两处账号
- 运行期落盘的 session-id（7 天）安全等级等同会话凭据，缓存文件需 chmod 600
- state_id__in 依赖缓存里的 Todo 状态 id：项目新增/重命名状态会导致漏抓，必须保留 400 与结果偏少的重建兜底
- TOTP 时钟漂移或 Keycloak 人机验证会让自动登录失败；viptest 代码已能识别 captcha 文案，需把提示接到菜单而不是抛裸异常
- 第 1 步必须禁用自动重定向才拿得到 authorize URL，viptest 现有 Client 是跟随重定向抓链接，需要重构该处（不可直接照抄 login()）
- check/checked_url 白名单未含 rt.utui.cc，且 GatewayAuth Basic 认证仅对 www.viptest.co 生效；复用时需参数化 host 与 gateway

## Next Decision Needed

无待定项。可以开始实现 plugins/youtrack-count.1m.py 的 plane 分支改造，并新增 rt-auth.example.json 与 .gitignore 条目。
