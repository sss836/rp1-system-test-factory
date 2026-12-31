# 整机台账证据与换机续测

## 2026-12-28 的原件恢复与报告复核

电脑端 `0.4.6+20261228.1` 的运控页通过量产会话按 SN 只读查询台账及当前轮次的备份清单。逐份核对指纹、事实索引、片段 ID、来源、字节数及摘要，再经已授权的单块或批量接口下载。台账摘要只用于显示关联结论，不能替代原件。选择恢复不会创建报告、审批任务或大屏上报。

台账事件、原件备份、正式提交分别以各自的服务回执为准。允许先保存可核验的部分原件。`missing` 非空的备份不能取得本轮完整性确认。补齐后重试会复用已有分块。正式提交依然核对提交权限、轮次、身份、结论版本及固定备份。失败时事务回滚，已有测量事实和此前版本保留。提交成功进入待审核，审批与放行仍由原审批链路处理。

系统实例变更只提供安装来源信息。API 返回 `installation_instance` 和 `image_retest_contract=1`，兼容字段 `reimage_instance` 为空。正式报告仅对同机、同 SN、同轮次确认的产品版本提升核对 SYS-001 和 SYS-004。既有 RP002 及可选的 `image_readings` 是版本依据。实测时间取自对应自检批次和参数回执，恢复、上传或人工编辑的时间不能代替实测时间。

SYS-003 独立固件读取缺少内部观察时间时，必须核对原件保存时间、回执内容和直接改判轨迹。历史镜像副本须同时核对固件与参数投影、地址全集、同次观测时间、直接父事件以及同份备份的机器人缓存和来源快照。仅相同观测的待复核与通过可归为一次，其他失败记录继续参与核对。

隔离验证见 `backend/tests/integration/test_motion_history_contract.py`、`test_firmware_review.py` 和 `test_image_retest.py`。需要匹配的上位机源码、测试夹具及临时 PostgreSQL，不应指向量产数据库。

## 早期归档说明

配套 [整机上位机 0.4.6+20261217.3](https://github.com/sss836/rp1-monitor-app/tree/v0.4.6%2B20261217.3) 和 [工厂大屏](https://github.com/sss836/rp1_test_shn/tree/codex/ledger-recovery-20261217)。量产库升级路径为 `0014 → 0015`。

## 数据流

1. 已授权的量产操作员同步当前整机。上位机按整机 SN 和轮次查询已有分块，只上传缺件，随后提交清单。文件位于持久化归档卷的 ledger-backup 目录，数据库保存不可改写的清单和报告关联。保留本机原始记录。重试时核对回执，缺失的文件不能从摘要重建。
2. 换机后操作员按机器人编号或 SN 查询，明确选择轮次。恢复文件按哈希校验，冲突项不静默覆盖。未封存的缓存单独标示，不能据此判定完成。
3. 工厂端通过只读投影查看已同步详情。提交最终报告时在台账事务内固定证据清单，后来的补传不改写已签发的报告。过程备份不触发批准，也不会进入正式统计。

## 部署

沿用当前量产环境的受控迁移流程，停写后备份数据库和文件卷。核对备份可恢复，再用迁移服务显式升级。API、报告 worker 和飞书同步进程必须使用同一 Alembic 版本。旧版飞书同步镜像只包含 0014，启动检查会拒绝连接 0015。若沿用该自定义镜像，可从仓库根目录使用 `deploy/ledger-recovery/bitable.Dockerfile` 补入同一迁移定义。该文件依赖已有的飞书基础镜像。无需关闭版本检查或重新执行迁移。

## 回归测试

旧版客户端契约测试继续使用锁定的 M3 导出器。该导出器没有台账恢复功能，旧版测试环境跳过新版跨库测试模块。请另用配套的上位机源码运行下列测试，包含七个跨工位恢复场景。需要 Python 3.12、两个项目的测试依赖、Pillow、pdftotext、中文字体和隔离 PostgreSQL。请只把 MFG_TEST_DATABASE_URL 指向测试数据库。

从量产仓库根目录执行，假设同级的 rp1-monitor-app 已检出上述标签。

```sh
cd backend
pc="$(cd ../../rp1-monitor-app && pwd)"
PYTHONPATH="$pc/src:$pc/tests" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q -rs \
  tests/integration/test_backup.py tests/integration/test_robot_ledger.py \
  tests/integration/test_partial_result_reports.py tests/unit/test_ledger_core.py \
  tests/unit/test_ledger_public_report.py
```

配套源码应通过全部 37 项。如果跳过 test_backup.py，请核对上位机版本及 PYTHONPATH。测试只使用模拟机器人、隔离账号与临时目录。
