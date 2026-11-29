# AGENTS.md —— rp1-mfg-platform（RP1 量产测试系统）

> 由 M1 任务把本文件放到新仓库根目录，命名为 `AGENTS.md`。

## 项目定位

RP1 人形机器人**量产整机测试**的独立系统。负责以下数据和功能：
- 量产整机测试结果、证据、审核、出厂放行、不良处置、工单与 SN 计划；
- 工位在线状态；
- 整机上位机的软件分发。

与研发可靠性平台（`rp1_test_shn`）完全独立：独立部署、独立数据库、独立账号体系（飞书身份）。

## 技术栈（固定，不要更换）

- 后端：Python 3.12，FastAPI，SQLAlchemy 2.x（Core + ORM 均可，统一风格），Alembic，PostgreSQL 16，httpx，pydantic 2，`lark-oapi`（只用于长连接收事件），pytest，ruff。
- 前端：React 18 + Vite + TypeScript（strict），React Router，TanStack Query，Ant Design 5，ECharts。用 Vitest + Testing Library 做测试，ESLint 做检查。
- 部署：Docker Compose，服务包括 nginx、web、api、worker、feishu-connector、postgres、fake-feishu（仅开发 / 测试）。

## 目录约定

```text
backend/app/
  main.py  config.py
  core/        auth.py（会话/CSRF/角色依赖）  audit.py  errors.py  logging.py
  api/routes/  每个业务一个文件
  services/    业务逻辑（不依赖 FastAPI）
  services/feishu/  client.py auth.py approval.py messages.py connector.py
  repositories/  数据访问
  workers/     mfg_worker.py（发件箱 / 补偿查询 / 离线检测）
  models/      SQLAlchemy 模型
backend/alembic/  迁移
backend/tests/    unit/  integration/  contract/
fake_feishu/      飞书 fake 服务（FastAPI），供开发和测试
frontend/src/     api/  pages/  components/  feishu/  hooks/  layouts/
deploy/           compose.yml  compose.prod.yml  nginx/  backup/
docs/             architecture.md  operations.md  delivery/
```

## 必须遵守

1. **测试事实不可改：** 结果归档、行版本、证据文件、审核和放行决定、审计记录都是只追加；修改通过追加新版本实现。数据库层用触发器或权限阻止 UPDATE / DELETE。
2. **单一审核入口：** 审核和放行只由飞书审批结果驱动，任何 HTTP 接口都不能直接写入“已批准 / 已放行”。
3. **秘密只从环境变量或 secrets 文件读取**，不进仓库、日志、错误响应或前端。
4. **后端只出站访问飞书**，不提供任何需要公网入站的回调；审批结果通过长连接事件加补偿查询获得。
5. **幂等：** 所有外部调用（飞书审批、消息）都走发件箱并带去重键；所有外部事件按 event_id 去重写入收件箱后再处理。
6. **simulated 隔离：** 配置 `MFG_ACCEPT_SIMULATED=false`（生产默认）时，拒绝 simulated 来源上传。
7. **迁移显式执行：** 生产启动不自动建表或迁移；提供 `make migrate` / 文档化命令。
8. **结构化日志：** JSON 格式，带 request_id、user_id、sn、archive_id 等上下文；脱敏规则见 `core/logging.py`；禁止记录 token、Secret、Cookie、口令。
9. 每个 PR：`ruff check`、`pytest`（含 integration，使用临时 PostgreSQL 容器或 testcontainers）、`npm run check`（lint + typecheck + test + build）全部通过。

## 角色

`MFG_ADMIN`、`MFG_QA`、`MFG_PLANNER`、`MFG_OPERATOR`、`MFG_VIEWER`。为兼容现有上位机客户端，会话返回的 `user.role` 字段做映射，见 API 契约。

## 不做的事

不做 MTBF 和研发档案；不接收研发数据；不连接机器人；不提供远程控制；不自动删除数据。
