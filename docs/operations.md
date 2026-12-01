# 量产系统运维

## 首次部署

在内网 Linux 主机安装 Docker Engine、带 include 和 --wait 支持的 Compose、curl、openssl、flock、Python 3，校准系统时间。将正式 DNS 记录指向内网地址，仅向获准的内网客户端开放 TCP 443。PostgreSQL、API、worker 与飞书连接器使用项目私网。浏览器需能访问正式域名以及飞书登录和 H5 SDK 域名。服务器允许向 open.feishu.cn:443 以及 SDK 端点发现结果中的 WSS 域名出站。域名和 DNS 解析变化应通过出口代理日志复核。

从审核过的发布标签检出仓库，并以部署账号执行以下命令。默认项目名为 rp1-mfg。外部私密目录可通过 MFG_SECRETS_DIR 指定。

```sh
umask 077
install -d -m 0700 deploy/secrets deploy/secrets/tls
# 从受控配置库提供 .env.prod、release-public.pem、tls/fullchain.pem、tls/privkey.pem。
chmod 0600 deploy/secrets/.env.prod deploy/secrets/release-public.pem deploy/secrets/tls/*.pem
scripts/deploy.sh --check
scripts/deploy.sh
```

在私有 .env.prod 中设置 MFG_ENV=prod、MFG_ACCEPT_SIMULATED=false、MFG_PUBLIC_BASE_URL 为正式 HTTPS 源、MFG_BIND 为内网监听地址、MFG_HTTPS_PORT=443。POSTGRES_PASSWORD 与 MFG_DATABASE_URL 中编码后的口令须一致，连接指向服务 postgres、用户和数据库 mfg。按下节填写 MFG_FEISHU_APP_ID、MFG_FEISHU_APP_SECRET、两个审批代码、三个群与放行发起人 MFG_RELEASE_INITIATOR_USER_ID。MFG_BOOTSTRAP_ADMINS 取受控的初始管理员账号。MFG_FEISHU_EVENT_SOURCE=ws，飞书服务使用正式默认地址。可在 .env.prod 指定 MFG_BACKEND_IMAGE、MFG_WEB_IMAGE、MFG_BACKUP_IMAGE 的不可变发布标签；已有全部镜像时导出 MFG_PULL_IMAGES=1。软件签名公钥为 PEM Ed25519，通过独立渠道核对指纹。

脚本检查私密输入、证书信任链、SAN、剩余有效期和配对私钥，启动 PostgreSQL 后提示键入项目名迁移。API、网页、worker、连接器、网关、每日备份在迁移后启动；脚本核验 /readyz 和 60 秒内的连接器心跳。开发环境使用 README 的 make dev-up 和本地 fake。生产 Compose 可在仓库根目录用以下方式查看状态，环境文件内容仅供 Docker 读取。

```bash
source scripts/ops-common.sh
"${compose[@]}" ps
"${compose[@]}" logs --since 30m api worker feishu-connector nginx backup-scheduler
```

## 上位机个人账号

升级到 Alembic `0011` 后，现有管理员可使用原网页会话在人员管理中分配账号、角色及个人密码。给已有人员登记凭据会保留原 UUID、角色及历史提交。新建个人身份时可按需要关联本人真实的飞书 user_id。账号停用或重置密码后，已有会话会被撤销。新版原生上位机直接向量产后端 HTTPS 登录。

首次建设也可在后端控制台运行下列命令。交互终端两次隐藏输入密码，不接受密码命令行参数。控制台首次成功会留下永久审计标记。此后或已有启用的个人密码管理员时，分配和重置通过人员管理完成。

```bash
source scripts/ops-common.sh
"${compose[@]}" exec api python -m app.bootstrap_admin --username mfg.admin --name '管理员姓名'
```

如需给已有管理员登记，使用 `--existing-user 用户UUID` 替代 `--name`。独立部署使用受信任的 HTTPS 反代。Compose 将 `MFG_AUTH_PROXY_HOST` 指向 nginx 服务，通过可信代理地址识别 TLS 和登录来源。

未绑定飞书的测试员也可上传。后端的 `MFG_APPROVAL_INITIATOR_USER_ID` 可配置为租户中获准代发的真实飞书用户 ID，供未绑定人员发起审核；放行继续支持专用 `MFG_RELEASE_INITIATOR_USER_ID`。平台归档、审计和送审摘要保留实际测试员身份。后台飞书服务暂时离线时，登录和已授权的数据提交仍可使用，审批按发件箱流程处理。

## 飞书应用与审批

1. 在测试租户创建测试自建应用；正式租户使用独立自建应用、凭据、审批定义和群。分别启用网页和机器人。将桌面和移动主页设为各自的量产 HTTPS 首页，OAuth 重定向精确填写同源 /api/v1/auth/feishu/callback；在 H5/JS-SDK 安全设置中添加该 HTTPS 可信域名。按租户指引完成所有权验证。
2. 申请登录用户基本身份与 user_id 的读取权限（含获取用户 ID），审批定义读取、事件订阅、实例创建/撤回/读取，及机器人发消息 im:message:send_as_bot。通过开发者后台 API 调试台核对各接口所需权限和生效范围。若启用具名审核员，确保该账号在应用范围内。业务访问角色在网页管理员角色页分配并核查审计。[飞书原生审批 API](https://open.feishu.cn/document/server-docs/approval-v4/approval-overview)；[发送群消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create)。
3. 管理员在飞书审批后台分别创建「整机归档审核」和「整机放行」，设置审批人并发布；分别填入 MFG_APPROVAL_CODE_REVIEW、MFG_APPROVAL_CODE_RELEASE。用审批定义查询接口取出每个表单控件的实际 ID 与类型，逐个填入 deploy/approval-forms.json 的 fields。审核使用 sn、model、work_order、station、archive_no、summary、fail_items、versions、detail_url；放行使用 sn、model、work_order、basis、detail_url。summary、fail_items、basis 使用 textarea，其余使用 input。安装后检查集成状态中的定义校验，再发起测试实例。
4. 在事件配置中选择长连接、添加 approval_instance。两个审批定义的事件订阅由 worker 自动完成，不要手工调用订阅审批事件接口，详见 README「飞书用户 ID 与审批订阅」。测试应用发布后走完同意、拒绝、撤回，记录实例号、飞书事件 UUID、收件箱和补偿处理时间。**现场验证项**：官方审批实例文档目前仅列 Webhook。M5 在 fake 与独立 PostgreSQL 中验证了事件和补偿查询，真实租户的长连接收件仍待实测。心跳只证明连接建立。遇到收件缺失，通过运行中的 worker 补偿查询实例；保留网络边界和业务审计。[审批实例事件](https://open.feishu.cn/document/ukTMukTMukTM/uIDO24iM4YjLygjN/event/common-event/approval-instance-event)。
5. 分别将应用机器人加入质量、产线和告警群；群管理员从群设置的群 ID，或使用带访问权限的飞书 API 调试台的机器人所在群列表，核对每个群的 chat_id，写入 MFG_CHAT_QA、MFG_CHAT_LINE、MFG_CHAT_ALERT。在测试应用可见范围中加入验收人员并发布新版本，租户管理员审核授权，验证 H5、登录、两类审批和三群收卡后再走正式应用相同的发布/授权流程。凭据、群 ID、实例和人员原始信息由租户保存。

## 证书、更新和软件分发

接受公司受信任 CA 的完整证书链，或由公司控制的 ACME 客户端通过 DNS-01 续签。公司内部 CA 应先加入部署机与客户端信任库。监测及年度轮换可执行下列命令。更新证书和配对私钥后按 0600 安装，执行部署预检，再重载网关。

```bash
openssl x509 -in deploy/secrets/tls/fullchain.pem -noout -dates -checkend 2592000
scripts/deploy.sh --check
source scripts/ops-common.sh
"${compose[@]}" exec -T nginx nginx -t && "${compose[@]}" exec -T nginx nginx -s reload
```

升级前记录当前发布标签和镜像 digest。执行 scripts/upgrade.sh，核实备份成功并确认新迁移。失败时保留现场；核对迁移前后表结构对旧镜像的兼容性，兼容时将 MFG_BACKEND_IMAGE、MFG_WEB_IMAGE 和 MFG_BACKUP_IMAGE 指向记录的旧标签并用现存镜像重建相应服务。需要回退数据库时先在新项目恢复验证，再由运维人员安排切换。具体步骤见[恢复手册](../deploy/backup/restore.md)。

研发构建上位机 DEB 并核对 Ubuntu 版本、架构和 Debian 版本。在离线签名设备生成规范化 release manifest 的 Ed25519 签名。量产管理员在软件发布页上传同一份 manifest、Base64 签名和 DEB，核对页面显示的版本、SHA256 和字节数。确认测试工位独立校验并安装后设置最低版本。下限影响结果上传，在线上报仍可用。撤销发布后保留软件与历史审计。软件卷路径为 /var/lib/rp1-mfg/software；后端只读取 /etc/rp1-mfg/release-public.pem 的公钥。

## 日常检查与故障处理

管理页查看连接器和 worker 心跳、审批定义、事件收件、发件箱和告警。日志 JSON 的 ts、level、logger、event 标记时间和事件；request_id、incident、sn、archive_id、user_id 用于关联内网记录。向外部提供日志时仅摘取必要字段。

| 症状 | 检查与恢复 |
| --- | --- |
| 长连接中断或没有审批事件 | 检查连接器日志、时间、DNS、代理 WSS、应用版本及两个定义订阅。确认单实例持有连接锁，再查实例详情与后台补偿队列。 |
| 审批定义校验暂停 | 对照飞书最新两个 definition 的控件 ID、类型、审核人范围，修正映射、重新部署并复核定义后，通过页面重试原任务。 |
| 发件箱积压 | 查任务失败原因、退避与飞书限流，检查群成员和权限、worker 心跳、数据库连接；修复后按管理页幂等重试，查飞书实例号及审计。 |
| 证据空间不足 | 核对证据/软件卷余量、inode 和告警阈值，扩容并验证新备份。按工位本地队列重传；生产原件和历史记录应保留。 |
| 备份失败或过期 | 查看 backup-scheduler 日志、备份卷 status.json、磁盘和 NAS；检查哈希异常指向的原件和存储健康，排障后手工执行 backup.sh，再在新项目演练恢复。 |
| 浏览器提示证书无效 | 检查 DNS、主机与客户端时间、SAN、链和到期日；安装新证书、跑预检、重载 nginx 后从客户端验证。 |
| /readyz 或数据库失败 | 核对 PostgreSQL 健康、数据卷、数据库连接串和口令，核对迁移版本，检查 API 和 worker。代理使用 Docker DNS，服务替换后稍候重试。 |
| 工位上报中断 | 核对出厂站的局域网、DNS、证书、软件版本和本地待发数量；恢复后核对服务器回执和文件哈希，再检查归档状态。 |

## 迁移历史整机归档

使用已授权的 060 只读账号配置 MFG_LEGACY_SOURCE_URL，将源 ARCHIVE_ROOT/factory-robot-results 只读挂载。目标 MFG_DATABASE_URL 属于新量产库并已迁移至 head，目标业务证据卷单独可写。每次在新的私有报告路径执行 dry-run。源端使用只读可重复读事务。

```sh
umask 077
.venv/bin/python scripts/migrate_from_reliability_platform.py --dry-run --source-files /mnt/source/factory-robot-results --report /secure/runs/060-review.json
sha256sum /secure/runs/060-review.json
.venv/bin/python scripts/migrate_from_reliability_platform.py --execute --confirm "$REVIEWED_SHA256" --source-files /mnt/source/factory-robot-results --destination-files /mnt/new-archive --report /secure/runs/060-review.json > /secure/runs/060-result.json
```

核对总数、SHA256 错误、SN/机型冲突、行版本、审批和来源绑定后，由操作人设置 REVIEWED_SHA256。源事实或文件发生变化时应生成新报告。默认跳过 simulated，若有明确的历史导入授权，应在两个步骤都加 --include-simulated；保留其原始来源。RESEARCH 分区和非 SYS 测试排除。执行结果包含新增、已存在、逐项验证数量和重算后的整机摘要。历史审批、源整数 ID、公开归档 ID、时间与行版本保存在不可变的迁移事实中。保留 dry-run、结果、目标库批次及审计，后续可以同批重跑核验。
