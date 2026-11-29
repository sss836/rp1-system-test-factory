# 本地运行

执行 README 的开发启动步骤。用 `make migrate` 显式创建表，`make dev-down` 停止容器并保留数据卷。开发时查看 API 日志可执行 `docker compose --env-file .env -f deploy/compose.yml logs api`。生产配置、备份和恢复由 M9 补充。
