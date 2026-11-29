# 量产后端（rp1-mfg-platform）与整机上位机（rp1-monitor-app）接口契约 v1

**原则：**
- 尽量**沿用上位机现有的平台协议**（`platform_client.py`、`factory_bridge.py`、`factory_trace_upload.py`、`display_presence.py`、OTA 文档），减少上位机改动；
- 新增能力（飞书登录、证据包、SN 计划、产品维度 OTA）在此定义；
- 两边的实现和测试都以本文件为准。

**修改流程：** 先改本文件，PR 中注明“契约变更”，两个仓库同步调整。

---

## 0. 通用

| 项 | 约定 |
|---|---|
| 基础地址 | `https://mfg.<公司域名>`；上位机配置项 `RP1_MFG_URL` |
| 响应信封 | 成功：`{"data": {...}}`；失败：`{"error": {"code": "<机器可读码>", "message": "<中文说明>", "incident": "<8位诊断编号>"}}`，HTTP 状态码按语义返回 |
| 会话 | Cookie `rp1_session`（httpOnly、Secure、SameSite=Lax）+ `rp1_csrf`（JS 可读）；所有非 GET 请求必须带请求头 `X-CSRF-Token`，值等于 `rp1_csrf` |
| 幂等 | 写接口支持 `Idempotency-Key` 请求头：同键同内容返回同一结果；同键不同内容返回 409 `idempotency_conflict` |
| 时间 | ISO 8601，必须带时区 |
| 角色映射（兼容字段） | 会话返回的 `user.role` 按以下规则映射：`MFG_ADMIN→SYSTEM_ADMIN`、`MFG_OPERATOR→TEST_EXECUTOR`、`MFG_QA→FACTORY_REVIEWER`、`MFG_PLANNER→VIEWER`、`MFG_VIEWER→VIEWER`。另返回 `user.mfg_roles: [...]` 和 `user.system: "MFG"` |

---

## 1. 认证

### 1.1 网页：飞书内免登

`POST /api/v1/auth/feishu/h5`，请求体 `{"code": "<tt.requestAccess 得到的临时码>"}`

- 后端调用 `POST https://open.feishu.cn/open-apis/authen/v2/oauth/token`（grant_type=authorization_code），再调用 `GET /open-apis/authen/v1/user_info`，然后创建或更新 `mfg_users`，签发会话 Cookie。
- 响应：`{"data": {"user": User, "expires_at": "..."}}`

### 1.2 网页：普通浏览器扫码

- `GET /api/v1/auth/feishu/login?next=/units`：重定向到 `https://accounts.feishu.cn/open-apis/authen/v1/authorize?client_id&redirect_uri&state`。
- `GET /api/v1/auth/feishu/callback?code&state`：飞书回调。校验 state 后签发会话，再重定向到 `next`（只允许站内相对路径）。

### 1.3 旧版上位机桌面 PKCE 兼容入口

```text
1) 上位机生成 code_verifier（43–128 字符）和 code_challenge = BASE64URL(SHA256(verifier))，生成 state；
   在 127.0.0.1 的随机端口启动一次性接收器 /cb
2) 打开系统浏览器：
   GET /api/v1/auth/feishu/desktop/start?redirect=http://127.0.0.1:{port}/cb&state={state}
       &code_challenge={challenge}&code_challenge_method=S256&workstation={source_id}
   - redirect 只允许 http://127.0.0.1:{1024-65535}/cb
   - 后端保存 (state, challenge, redirect, workstation) 5 分钟，然后重定向到飞书授权页
3) 飞书回调 /api/v1/auth/feishu/callback → 后端识别这是桌面流程 → 生成一次性 desktop_code（60 秒有效，只能用一次）
   → 302 到 http://127.0.0.1:{port}/cb?code={desktop_code}&state={state}
4) 上位机校验 state，然后：
   POST /api/v1/auth/desktop/token  {"code": desktop_code, "code_verifier": verifier}
   - 校验通过后，响应体与 1.1 相同，并同样下发 Set-Cookie: rp1_session / rp1_csrf
     （这样现有 PlatformSessionClient 的 Cookie + CSRF 机制可以原样复用）
```

### 1.4 会话查询与退出（与现有客户端一致）

- `GET /api/v1/auth/me` → `{"data": {"user": User, "expires_at": "..."}}`
- `POST /api/v1/auth/logout` → 204
- 新版原生上位机通过内网 HTTPS 调用 `POST /api/v1/auth/login`，JSON 字段为 `username`、`password` 和可选的 `workstation`（上位机编号）。`client` 可取 `desktop`（默认）或 `web`。返回 `{data:{user,expires_at}}`，同时写入相同的 Secure 会话和 CSRF Cookie。失败均返回通用凭据错误，超过尝试次数暂时限制登录。
- 管理员使用 `POST /api/v1/admin/users` 创建启用的个人身份。字段为 `name`、`username`、`password`、`roles`、`reason` 和可选的真实 `feishu_user_id`。已有用户通过 `PUT /api/v1/admin/users/{id}/credentials` 登记、改名或重置，字段为 `username`、`password`、`reason`。两者均要求管理员会话及 CSRF，成功返回 `{data:{id,username}}`。账号3–64位、支持字母数字及 ._-，统一小写；密码12–128个字符。分配或重置凭据会撤销目标用户现有会话。用户列表可按账号、姓名或飞书用户 ID 查找。

### 1.5 User 对象

```json
{
  "id": "uuid",                 // 后端用户 ID
  "kind": "HUMAN",
  "name": "张三",
  "role": "TEST_EXECUTOR",      // 兼容映射，见第 0 节
  "mfg_roles": ["MFG_OPERATOR"],
  "system": "MFG",
  "must_change_password": false,
  "feishu_user_id": "xxxx"      // 可能为空（未授予 user_id 权限时）
}
```

会话有效期默认 12 小时（`MFG_SESSION_HOURS`）。

---

## 2. 工厂整机结果（沿用现有协议）

### 2.1 上传 17 列结果 CSV

`POST /api/v1/factory/robot-result-archives?{metadata}`

- 请求头：`Content-Type: text/csv`、`Idempotency-Key`、`X-CSRF-Token`
- query 参数（与 `factory_bridge.result_upload()` 完全一致）：`source_id`、`robot_id`、`source_kind`（`real` / `simulated`）、`filename`、`size_bytes`、`sha256`、`verified=true`、`completed=true`、`reason`
- 请求体：原始 CSV 字节（UTF-8 BOM，17 列，最大 4 MiB，最多 1000 行）
- 校验规则：移植自 `rp1_test_shn` 的 `backend/app/services/factory_robot_results.py` 中的 `parse_result_csv()`，并增加：
  - `source_kind=simulated` 且 `MFG_ACCEPT_SIMULATED=false` 时返回 422 `simulated_not_accepted`；
  - 上传人必须有 `MFG_OPERATOR` 或 `MFG_ADMIN` 角色；
  - `source_id` 必须是已登记的工位，或者首次自动登记并绑定到当前账号所在班组（策略见 M3）。
- 响应 `data`（与 `factory_bridge.validate_receipt()` 校验的字段一致）：

```json
{"id": "uuid", "sha256": "...", "size_bytes": 1234, "source_id": "PC-01", "robot_id": "RP1-ROBOPI2",
 "source_kind": "real", "serial_number": "SN...", "status": "PENDING", "revision": 1,
 "formal_statistics_eligible": false}
```

部分项目使用 `POST /api/v1/factory/robot-result-archives/partial?{metadata}`，凭据、幂等键及回执与整份上传相同。上传所选项目的真实 CSV；子项随对应项目上传。相同 SN 只合并同机器人编号、机型及数据来源。服务器为本次飞书审核冻结完整行清单，选中行替换同项目号和原始子项 ID 的行，未上传行保留原始来源、工位及提交人。每次原件与追溯按新归档 ID 保存。完整提交直接成为该范围的当前整机报告，提交顺序在服务器取得样品锁后确定，保留行内原始测量时间。相同 SN 已绑定其他机器人编号时返回 409。同一机器人历史保留的不同机型或来源各有独立审核范围。

详情的 `rows` 是本次原始上传行，部分归档另返回 `effective_rows`（当次审核快照）及逐行 `source_archive_id`、`submitted_by`、`submitter_name`。`GET /api/v1/factory/robot-result-archives/{id}/latest-report.pdf` 下载该机器人编号和 SN、机型、来源当前的整机 PDF。报告列出审核状态、缺少的项目和来源归档。适用版本需先显式迁移到 Alembic 0010。

### 2.2 上传追溯清单

`POST /api/v1/factory/robot-result-archives/{id}/trace`

- 请求头：`Content-Type: application/json`、`Idempotency-Key: factory-trace-<sha256>`
- 请求体：`.csv.trace.json` 原始字节，schema 为 `rp1.summary-trace.v1`（校验逻辑与上位机 `factory_trace_upload.validate_trace` 一致）
- 响应：`{"data": {"id": "...", "trace_sha256": "...", "formal_statistics_eligible": false}}`

### 2.3 查询

- `GET /api/v1/factory/robot-result-archives?robot_id=&serial_number=&source_id=&status=&limit=&cursor=` → 列表
- `GET /api/v1/factory/robot-result-archives/{id}` → 详情，含 `status`、`revision`、`review`（审批任务状态、审批人、意见、时间、飞书审批链接）、`rows`
- `GET /api/v1/factory/robot-result-archives/{id}/file` → 原始 CSV（下载前复核哈希）
- `POST /api/v1/factory/robot-result-archives/{id}/review` → **固定返回 410** `review_in_feishu_only`（单一入口）

### 2.4 证据包（新增）

格式 `rp1.factory-evidence.v1`：一个 tar 文件（不压缩，便于流式校验），内部必须有 `manifest.json`。

```json
{
  "schema": "rp1.factory-evidence.v1",
  "sample_id": "SN...", "csv_sha256": "...", "trace_sha256": "...",
  "software_version": "0.4.6+20261201.1", "created_at": "...",
  "files": [
    {"path": "report.pdf", "kind": "report_pdf", "sha256": "...", "bytes": 123, "source_kind": "real"},
    {"path": "board/<report_id>.json", "kind": "board_report", "sha256": "...", "bytes": 456, "source_kind": "real"}
  ]
}
```

- `kind` 取值：`report_pdf`、`trace`、`board_report`、`motor_receipt`、`soc_screenshot`、`dexhand_capture`、`calibration_check`、`segment_manifest`、`segment_key_summary`、`segment_sqlite`。
- 上传协议（分块、可续传）：

```text
POST /api/v1/factory/robot-result-archives/{id}/evidence
     body {"bundle_sha256","bundle_bytes","manifest_sha256"}，带 Idempotency-Key
     → {"data": {"evidence_id","received_bytes":0,"chunk_bytes":4194304}}
GET  /api/v1/factory/evidence/{evidence_id} → {"data": {"received_bytes", "state"}}
PUT  /api/v1/factory/evidence/{evidence_id}/content?offset={n}
     body 为 octet-stream 分块，≤ 4 MiB；offset 必须等于 received_bytes
POST /api/v1/factory/evidence/{evidence_id}/complete
     → 后端校验整体 SHA256、tar 结构（只允许普通文件、禁止 ../ 和绝对路径）、manifest 中每个文件的哈希
     → {"data": {"state":"READY", ...}}
```

- 单个证据包上限由 `MFG_EVIDENCE_MAX_BYTES` 配置，默认 4 GiB。

---

## 3. 工位与在线状态

### 3.1 整机在线状态（沿用 native presence）

`PUT /api/v1/whole-machine/presence/{installation_id}`

- 请求体、响应格式与上位机 `display_presence.py` 当前发送和校验的完全一致（实现前先阅读该文件，并在契约测试中用它的真实请求验证）。
- 后端在 45 秒内未收到新上报时判定离线。

### 3.2 桥接 presence（兼容旧 CLI）

`POST /api/v1/factory/robots/presence`

- 请求体：`{"protocol":"reliability_v1","source_id","source_kind","robots":[{"robot_id","serial_number","model","station_name","online","observed_at","data_fresh"}]}`
- 响应：`{"data":{"source_id","accepted":<robots数>,"as_of_at","offline_after_seconds":45}}`

### 3.3 工位信息上报（新增，可合并到 3.1 的 payload 中）

上位机每次 presence 附带 `software_version`、`workstation_type`，后端写入工位表，用于“工位管理”和最低版本提示。

---

## 4. SN 计划（新增）

`GET /api/v1/factory/sn-plan?sn={SN}`

- 在计划内：

```json
{"data": {"sn": "SN...", "in_plan": true, "work_order": {"id":"uuid","order_no":"WO-001"},
          "model": "24轴", "release_state": "未放行"}}
```

- 不在计划内：`{"data": {"sn": "...", "in_plan": false}}`

`POST /api/v1/factory/sn-plan/exceptions`，请求体 `{"sn","reason","approved_by_name"}`：上位机记录“不在计划内但班组长确认继续”，后端写审计。

---

## 5. 软件更新（沿用 OTA 协议，增加 product）

| 接口 | 说明 |
|---|---|
| `GET /api/v1/hmi/updates/latest?product=rp1-monitor-app&os_id=ubuntu&os_version=24.04&architecture=amd64&current_version=<当前版本>` | 返回 `{"data": {"available": bool, "release": Release \| null, "min_supported_version": "x" \| null, "upload_allowed": bool}}`。不带 product 时默认 `rp1-test-hmi`（兼容旧客户端） |
| `GET /api/v1/hmi/updates/releases/{release_id}/package` | DEB 二进制；需登录 |
| `POST /api/v1/hmi/updates/releases` | 管理员发布（multipart：签名清单 + DEB），服务端验签 |
| `POST /api/v1/hmi/updates/releases/{release_id}/promote-from-rd` | 预留，本轮不实现（研发通道推广） |
| `PUT /api/v1/hmi/updates/policy/{product}` | 管理员设置 `min_supported_version` |

Release 对象：

```json
{"release_id": "hex32", "product": "rp1-monitor-app", "version": "0.4.6+20261201.1",
 "architecture": "amd64", "os_id": "ubuntu", "os_version": "24.04",
 "size_bytes": 123, "sha256": "...", "notes": "更新说明", "published_at": "..."}
```

签名清单的 schema 为 `rp1-hmi-release-v1`，**增加必填字段 `product`**，并且必须与 DEB 的 `Package` 字段一致。

---

## 6. 错误码（双方都要识别）

| code | HTTP | 含义 | 上位机提示 |
|---|---|---|---|
| `login_required` | 401 | 会话失效 | 请重新扫码登录 |
| `csrf_invalid` | 403 | CSRF 校验失败 | 请重新登录 |
| `forbidden` | 403 | 角色不足 | 当前账号没有此权限 |
| `invalid_credentials` | 401 | 凭据或登录授权无效 | 核对账号或联系管理员 |
| `login_rate_limited` | 429 | 登录尝试过于频繁 | 等待十分钟后重试 |
| `https_required` | 403 | 个人凭据要求 HTTPS | 使用已受信任的内网 HTTPS 地址 |
| `review_in_feishu_only` | 410 | 审核只能在飞书审批完成 | — |
| `simulated_not_accepted` | 422 | 正式环境拒绝模拟数据 | 模拟数据不能上传到量产台账 |
| `upload_version_too_old` | 426 | 上位机版本低于最低版本 | 请先升级上位机 |
| `idempotency_conflict` | 409 | 同一幂等键的内容不同 | 请重新核实后提交 |
| `sn_domain_mismatch` | 409 | 该 SN 已作为研发样品锁定 | 请登录研发系统 |
| `invalid_17_column_csv` 等 | 422 | 沿用现有错误码 | 沿用 `platform_client.NativePlatformError` 的文案 |

上传接口在请求头 `X-RP1-Client-Version` 低于最低版本时返回 426。
