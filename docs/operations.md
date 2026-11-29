# 本地运行

执行 README 的开发启动步骤。用 `make migrate` 显式创建表，`make dev-down` 停止容器并保留数据卷。开发时查看 API 日志可执行 `docker compose --env-file .env -f deploy/compose.yml logs api`。生产配置、备份和恢复由 M9 补充。

### 飞书原生审批

管理员分别创建审核、放行审批，将对应的审批定义代码写入私有环境变量。按真实表单修改 `deploy/approval-forms.json` 控件 ID 与类型后构建，或将同结构文件只读挂载至 `MFG_APPROVAL_FORMS_FILE`。飞书订阅事件为 `approval_instance`。使用长连接的生产环境设置 `MFG_FEISHU_EVENT_SOURCE=ws`，开发环境可用 fake。定义校验失败会暂停发起；任务失败或取消可由管理员重新发起。

已验证独立 PostgreSQL 和 fake 飞书，包括重复、撤回后晚到、补偿查询和过期放行依据。真实飞书长连接和群权限待管理员在测试租户实测。收件箱按事件编号去重，worker 只采信最新查询的实例详情；超过五分钟未完成的审批由两分钟定时任务补偿查询。创建实例使用稳定任务 UUID 支持飞书侧幂等。飞书恢复后查看发件箱积压以及失败任务并核对审批状态。
