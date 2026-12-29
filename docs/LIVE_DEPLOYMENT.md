# 独立正式业务实例

本机正式业务部署使用`compose.live.yaml`及独立项目名`rentflow-live`。它与演练实例、P2验收实例及历史测试库分开。当前本机正式地址为`http://127.0.0.1:8010`，旧演练已移至8012。此部署不是公网发布；HTTP只监听本机回环地址。

## 首次准备

已有真实发件账号在演练库时，只迁移账号连接字段，使用新的持久凭据密钥重新加密。只导入独立经纪人线索库中的业务邮箱和完整来源，不复制演练邮件、进度、假房源或测试收件人。

```powershell
python tools/prepare_live_instance.py config
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live up -d postgres redis
python tools/prepare_live_instance.py import
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live build api
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live up -d
```

初始化脚本限定新业务数据库；导入在事务中执行，有完成标记时再次执行不会覆盖账号、联系人或运行开关。禁止用它覆盖已有的其他业务实例。它依赖本机既有20个业务账号、独立线索库及既有模型配置，不能用作任意第三方环境的通用导入器。

配置文件`instance/production/runtime.env`、独立管理员凭据`instance/production/admin-access.txt`及运行文件均处于Git忽略目录，禁止提交。管理员密码不复用演练密码。会话Cookie名称也独立，登录两个实例不会互相覆盖。

默认正式访问地址为`http://127.0.0.1:8011`。数据库与Redis只对本机发布15440、16390端口，不共享旧实例数据库或队列。容器及数据库卷归属于`rentflow-live`；不要用其他项目名启动同一正式配置，避免产生第二组队列和后台任务。

本机迁移完成后`runtime.env`中的`LIVE_HTTP_PORT`已设为8010，管理员凭据文件的地址同步更新。脚本默认8011用于避免首次检查时抢占旧页面端口；实际地址以私有配置为准。

### 复用已验证的运行依赖

首次从公共包服务器安装依赖因TLS连接中断失败，本机使用此前已验收的运行基础镜像，复制当前代码和新前端重建正式镜像；没有关闭证书验证。需要重现这种构建方式时：

```powershell
pnpm --dir frontend run build
docker build -f Dockerfile.cached-runtime --build-arg RUNTIME_IMAGE=rentflow-p2-runtime:local --build-context frontend_bundle=./frontend/dist -t rentflow-live:local .
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live up -d --no-build
```

这个路径要求指定的基础镜像已在本地并通过项目依赖及运行检查；不从未识别来源选择镜像。迁往其他主机时需一并提供经过核对的正式镜像或重新完成标准构建，不能假设目标机也有上述本地镜像。

## 外联状态与业务边界

首次导入后自动首封、自动回复和自动跟进均暂停，没有预先生成邮件任务。按用户要求，全部正式业务邮箱纳入可联系池，eligible/review/excluded及身份冲突标记仅作为参考，不自动充当停用规则；明确停止联系及系统发件账号排除规则继续生效。来源eligible不代表满足租赁条件，语法合法也不代表邮箱真实可投递。

准备结束后可在正式概览中开启自动发送及自动回复。按预设条件自动询租、议价和跟进，无须逐封人工参与；不要在尚未完成部署核验时开启。当前范围不自动假称已提交申请、签约、付款或租成。实际公司材料、可信邮件认证、投递核对及办理连接器的配置和限制见[AUTOMATIC_MAIL_OPERATIONS.md](AUTOMATIC_MAIL_OPERATIONS.md)。

概览六块统计固定显示零值，和对应明细共用口径：

| 分块 | 口径 |
|---|---|
| 待发送邮箱 | 允许联系、未停止联系且没有成功主动发信记录的去重邮箱 |
| 已发送邮箱 | 主动发信成功任务中To收件邮箱去重，不含抄送、密送及自动回复 |
| 发送记录 | 主动发信及跟进任务，重试仍计同一条任务 |
| 发送成功 | SMTP服务器接收的成功任务数，不能推定进箱或已读 |
| 发送失败 | 已确认失败，排除delivery_stage=unknown的投递待核对任务 |
| 回复记录 | 每封来信的自动处理记录，不按联系人合并；含等待、忽略、已回复和失败 |

点击每块进入独立详情，可搜索及分页。联系人完整来源资料在“联系人与档案”中，按邮箱、姓名、公司搜索，每页50个。经纪人办公地址不写入房源地址。

## 运维

```powershell
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live ps
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live logs --tail 80 api worker beat monitor
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live stop
```

`restart: unless-stopped`仅在Docker引擎运行时生效；停机、休眠和Docker未启动时系统不能执行收发。不要把本机部署描述成已经具备公网域名、HTTPS或云主机托管。

每日备份由监控服务写入`instance/production/runtime/system_backups`，包含PostgreSQL、Redis及恢复所需密钥。备份必须与密钥一起保护，并定期复制到独立存储。查看`/health/ready`只表示服务就绪，不代表公司材料及签约/支付渠道已配置。

历史真实邮件测试库仍留在原独立位置，不迁入正式业务数据；正式实例测试功能使用自己的隔离目录。更新代码后重新构建并重建服务，不能只替换页面而让后端长期运行旧进程。
