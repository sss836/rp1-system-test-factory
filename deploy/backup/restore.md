# 备份与隔离恢复

production 配置的 backup-scheduler 在每天 02:30（默认 Asia/Shanghai）运行；MFG_BACKUP_TZ 控制时区，MFG_BACKUP_DAYS 控制保留天数，默认 30。源数据库导出一致性快照，pg_dump、表行数和数据库引用共用该快照。证据和软件卷只读挂载，通过 rsync --link-dest 增量复制。pg/、files/、meta/ 保存在项目专属 mfg-backup 卷，meta 包含每个文件及 dump 的 SHA256。status.json 提供最近状态给 M6。

部署宿主机可将异地 NAS 挂载到专用绝对目录，在部署或运行备份脚本前导出 MFG_BACKUP_NAS_DIR。目标目录需独占、加密并限制权限。NAS 经 rsync 保留硬链接和全量清单，远端留存周期独立管理。定期从异地副本重做演练。源和目标容器均从环境私密目录读取配置。恢复命令在原服务器使用原项目备份卷；异地演练时先在隔离主机以源项目同名空备份卷接收 NAS 内容，并核对权限与清单。

在仓库根目录设置 MFG_PROJECT 为源项目、MFG_SECRETS_DIR 为该环境的私密目录，使用本次发布的备份镜像。手动生成一份备份，记录最后输出的 UTC 日期和随机编号。选择之前从未使用的新目标名。

```bash
deploy/backup/backup.sh
deploy/backup/restore.sh "$NEW_PROJECT" "$BACKUP_ID"
```

脚本拒绝源项目名、任何已存在的目标容器/网络/命名卷，恢复服务以只读方式访问源备份。自动创建目标空数据库和两个目标文件卷。恢复前核对 dump 与清单；恢复后重新枚举每张表的行数、所有文件的 SHA256，以及数据库引用的 CSV、trace、READY 证据包和软件发布文件。输出 verified=true 后保留 JSON 和备份编号。失败的项目保留供调查，使用不同的新项目名重试。

恢复结束仅隔离 PostgreSQL 运行，业务审批、消息投递及网页不自动启动。先在隔离网络封锁出站、保持公开端口隔离，人工抽查档案、证据及软件版本。需实际启用时由管理员审核新项目的私密配置、镜像、迁移和补偿队列，另选维护窗口切换入口。已验证的测试演练见[交付报告](../../docs/delivery/M9.md)。
