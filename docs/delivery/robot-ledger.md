# 整机测试台账（机器人 / 上位机 / 平台三方同步）

状态：代码与自动化测试已完成（隔离数据库、假飞书、假机器人目录）；**未在真实机器人、真实飞书上验证**。

## 记录以谁为准

- 测试事实是不可变事件，编号 = 内容的 SHA-256（`ledger_core.compute_id`）。机器人、每台上位机、平台各自保存“见过的全部事件的并集”，任何一方都不覆盖、不删除。
- 每个项目的有效结论由同一套确定性规则从并集算出（`ledger_core.project`）：
  - 后来的记录如果基于前一条（parents），以后来的为准，与本机时钟无关；
  - 互相未见过的实测记录取时间最新的，并标注提示；
  - 互相未见过、结论不同的人工结论标为“冲突”，在本机重新确认前不能最终提交。
- 报告和飞书消息只看平台接受的“最终提交”：上位机必须带上它看到的全部事件摘要（`basis_digest`），并逐项确认待测试项目，平台用相同规则重算后才会受理。

三份代码需保持一致：后端 `backend/app/services/ledger_core.py`、上位机 `src/rp1_monitor/factory_ledger.py`、机器人运行端 `collector_runtime._ledger_event`。两边测试都固定了同一个事件编号，规则一旦不一致测试就会失败。

## 报告措辞

| 有效结论 | 报告显示 |
|---|---|
| 通过 | 通过 |
| 不适用，或该机型不适用（28 轴无 SYS-011，24 轴无 SYS-013） | 通过（不适用） |
| 不通过、中断、待复核、未测试、冲突 | 待测试 |

只要有一项“待测试”，整机结论就是“部分功能待测试”，否则为“通过”。PDF 生成时会检查，出现“不通过”字样就拒绝生成。原始结论保存在提交快照里，只用于 LINE 群的复测提醒卡片。

## 接口（`/api/v1/factory/robot-ledgers`，需带 `X-RP1-System: MFG`）

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| GET | `/progress?sn=&limit=` | 读者 | 大屏实时进度，`formal_statistics_eligible=false` |
| GET | `/lookup?hw_fingerprint=` 或 `?robot_id=` | 读者 | 重装系统后按硬件查回 SN |
| GET | `/{sn}?cycle=n&summaries=false` | 读者 | 事件、有效结论、待测试项、身份、提交记录 |
| POST | `/{sn}/events` | 操作员 | 上传 1–256 条事件，重复的忽略，篡改返回 409 `ledger_integrity` |
| POST | `/{sn}/identity` | 操作员 | 以比较后写入的方式（CAS）登记机器人档案身份；换主板或换编号要填原因 |
| POST | `/{sn}/cycles` | 测试管理员 / 质量 | 返修后开启新一轮测试 |
| POST | `/{sn}/cycles/{n}/final-submissions` | 操作员 | 必须带 `Idempotency-Key`；409 表示记录已过期，422 表示有冲突或确认项不一致 |
| GET | `/{sn}/reports`、`/{sn}/reports/{id}.pdf` | 读者 | 报告列表、PDF |
| POST | `/reports/{id}/resend` | 质量 | 飞书发送失败后补发；已发出或正在发送时拒绝 |

## 飞书

最终提交后，outbox 依次执行：`ledger.report.render` 生成 PDF，然后发送 `card.ledger_report`（LINE+QA 群）。如果有待测试项，还会发送 `card.ledger_retest`（LINE 群），卡片里用 `<at>` @ 最终提交的执行者（取 `mfg_users.feishu_user_id`，与现有“驳回 @提交人”同一机制），飞书会单独推送给此人；执行者没有飞书身份（例如本地账号登录）时，卡片照常发到群里但不 @ 任何人。发送沿用现有的 `messages.prepare → message.deliver` 流程，并按事件去重。只有最终提交才会触发飞书，同步事件不会。

## 部署（对现场服务不会自动生效）

1. 先备份数据库。
2. 手动执行迁移 `0014`（`alembic upgrade 0014`）。服务启动时不会自动迁移；未迁移时新接口返回 503 `schema_mismatch`。降级会被拒绝。
3. 重新构建并发布 mfg-api 和 worker 镜像。
4. 大屏侧需要发布平台改动：nginx 把 `robot-ledgers` 路由到 mfg-api，并增加 `/api/v1/factory/outgoing/ledger*` 代理和前端“整机测试实时进度”。
5. 上位机升级到带 `factory-ledger` 的版本，机器人采集端也要更新。采集端未更新时，上位机会照旧同步原来的最新结果，台账状态显示“机器人档案暂不可用”。

## 未完成或未验证

- 尚未在真实机器人上确认 `hw_fingerprint` 的来源（设备树序列号、DMI、MAC 依次尝试）。
- 尚未连接真实飞书。“提醒执行者”= 提交前上位机弹窗 + LINE 群复测卡片 @执行者；@ 是否真正送达取决于执行者在 LINE 群内、且飞书应用可见范围包含此人，需现场确认。没有做一对一私聊消息（需要另开 `receive_id_type=open_id` 发送与权限）。
- 台账数据不进入正式统计，正式审批仍只走现有飞书审批流程。
