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
