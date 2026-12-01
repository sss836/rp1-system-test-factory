# RP1 量产测试系统

为量产工位提供独立的网页、接口与归档服务。开发环境使用本地模拟飞书。

```sh
cp .env.example .env
make dev-up
curl --cacert deploy/secrets/tls/fullchain.pem https://localhost/readyz
```

浏览器入口为 https://localhost 。开发证书只对 localhost 有效。端口已占用时可在环境中设置 `MFG_HTTPS_PORT`，并将 `MFG_PUBLIC_BASE_URL` 指向相应 HTTPS 地址。

`backend/` 提供 API、worker 与数据库迁移，`frontend/` 为网页，`fake_feishu/` 为开发替身，`deploy/` 包含 Compose 和网关配置。

本地检查使用 Python 3.12 和 Node 20.19+。运行 `python3 -m venv .venv && .venv/bin/pip install -e './backend[dev]'` 及 `cd frontend && npm ci`。为测试单独创建空 PostgreSQL 16 库并设置 `MFG_TEST_DATABASE_URL`，然后在仓库根目录执行 `make lint test frontend-check`。测试会在该库执行迁移降级。

开发启动等待 PostgreSQL 就绪并迁移后再启动 worker。正式部署、飞书配置和经验证的备份恢复步骤见 [运维手册](docs/operations.md)。

## 飞书用户 ID 与审批订阅

`MFG_APPROVAL_INITIATOR_USER_ID`、`MFG_RELEASE_INITIATOR_USER_ID` 和 `mfg_users.feishu_user_id` 都必须是租户内的 user_id（形如 `f7cb567e`），不能填以 `ou_` 开头的 open_id 或以 `on_` 开头的 union_id。各接口的用法如下：

- `ApprovalService.create_instance` 把发起人放在请求体的 `user_id` 字段。飞书《创建审批实例》规定这个字段就是 user_id；如果要传 open_id，应改用 `open_id` 字段。
- `ApprovalService.cancel_instance` 同样把发起人放在请求体的 `user_id`。飞书《撤回审批实例》按查询参数 `user_id_type` 解释这个字段，不传时默认是 open_id。所以请求固定附带 `user_id_type=user_id`，这需要应用开通 `contact:user.employee_id:readonly` 权限。
- `approvals.apply` 用飞书返回的审批人 user_id，去匹配 `mfg_users.feishu_user_id`。

审批事件订阅由系统自动完成，不需要手工调用接口。`fetch_definition` 每次刷新都会核对审批定义，但对每个审批代码只订阅一次，订阅成功后写入 `mfg_integration_state` 的 `subscribed.review` 和 `subscribed.release`，`detail` 为审批代码。进程重启后先查这条记录，查到就不再调用订阅接口。审批代码变化后会重新订阅。飞书对重复订阅返回 HTTP 400 和错误码 1390007，系统把它视为已经订阅。这个错误码也用于"已取消订阅"的定义，这种情况下收不到事件，审批结果改由 worker 的补偿查询取回。

## 卡片与审批里的链接

`messages.page_url` 统一生成飞书卡片按钮和审批表单 `detail_url` 中的链接，地址以 `MFG_PUBLIC_BASE_URL` 开头。卡片按钮只接受 https 链接。环境变量 `MFG_LINK_TARGET` 决定路径指向哪一套前端：

| 页面 | 默认（本仓库前端） | `MFG_LINK_TARGET=platform`（现场 8443 主平台） |
| --- | --- | --- |
| 归档（待审核、不通过项、驳回卡片，审核审批） | `/archives/{id}` | `/archives/{id}` |
| 整机（已放行卡片，放行审批） | `/units/{sn}` | `/units/{sn}` |
| 工位（离线、恢复、版本过低卡片） | `/stations` | `/?view=outgoing&kind=whole&domain=FACTORY`（出厂总览里的「上位机在线共享」） |
| 集成状态（`alert.*` 告警卡片） | `/admin/integration` | 同上；主平台没有集成状态页面 |

`MFG_DETAIL_LINK_TEMPLATE` 仍可整体包装，例如 `https://gw.example{path}`。
