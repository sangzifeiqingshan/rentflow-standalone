# RentFlow Standalone

当前入口已合并为自动租赁工作台、联系人与档案、测试中心、运行与备份。申请信息、授权附件、部分PDF表格与材料分类可自动处理；实际签约、支付、视频/账单真实性核验仍需接入服务。详见[当前验收状态](docs/CURRENT_ACCEPTANCE.md)与[页面合并说明](docs/WORKSPACE_CONSOLIDATION.md)。

接收、核对、接受报价与办理完成的表达遵守[12类回复语义约定](docs/REPLY_SEMANTICS.md)。审计后的收件回补、敏感资料认证和投递未知恢复配置见[自动邮件操作说明](docs/AUTOMATIC_MAIL_OPERATIONS.md)。

新增“邮箱先保存后验证”和“完整收发演练”，支持重启保留待配置邮箱、虚拟房东连续来信、问题队列恢复、联系人进度及自动申请推进。入口、实测结果和剩余上线条件见[本地闭环与上线前清单](docs/本地闭环与上线前清单.md)。

独立租赁沟通系统的开发基线。第一业务目标是推进真实租赁成交：从可联系房源开始，持续沟通租赁条件，逐步补齐申请、合同、授权付款和交付环节。

本仓库已整理可复用的前端、邮件、Agent、附件、进度及测试代码。当前保留原有 MailPilot 产品名和 `email_system` 包名，减少抽取时的行为变化。当前默认不设人工审核或接手节点；电子签约、实际支付和交付核验接口尚待接入，邮件沟通完成不代表已经租成。

当前默认流程以全自动邮件回复和推进租赁成交为目标，条件合适后自动准备并推进申请，不转人工。要求商业、非共享且有独立办公环境、完整独立水电，并确认押付、支付方式、垃圾/网费、室内及室外实况、室外公司名、代收信拍照及费用。室外画面可合并，小费可自动协商；月租上限含 USD 5,000，租期不限。只有经纪人联系方式时也可先询问合适办公室；真实公司资料可后补；爬虫交付规范暂不做。详见 [租赁需求与流程](docs/RENTAL_REQUIREMENTS.md)。

旧版本的“租赁联系人”“跟进工作台”“自动申请进度”“对话测试台”已并入上述统一入口。同一经纪人的不同办公室分别记录。早期变更说明保存在[历史完善记录](docs/本轮完善进度.md)，当前状态以本页顶部验收清单为准。

收件箱每位联系人保留可点击的租赁进度流程图及条件清单；新增“房东回复档案”和“历史邮件测试库”。后续真实上线历史邮件只导入独立测试数据库。入口、格式和存储位置见 [房东回复档案与测试隔离](docs/房东回复档案与测试隔离.md)。

第一轮历史场景离线测试及未完成项见 [离线测试第一轮报告](docs/离线测试第一轮报告.md)。

此前P2增加过逐轮审核演练；当前默认已改为完整自动演练。运行诊断、备份校验和隔离恢复的入口及本地部署方式见 [P2本地验收进度](docs/P2本地验收进度.md)。真实邮箱测试等待服务器恢复。

当前小费策略：拍摄/门牌合计优先50美元、最高100美元一次；代收信/拍照合计优先50美元、最高100美元/月，低价不抬高。具体流程与未接入能力见[最新租赁流程](docs/RENTAL_REQUIREMENTS.md)。

## 已整理的能力

| 能力 | 位置 |
|---|---|
| 房源 Excel / CSV / JSON 导入、联系人索引 | `email_system/knowledge.py` |
| SMTP / IMAP、会话关联、任务领取、限速及重试 | `mailer.py`、`auto_reply.py`、`worker.py` |
| 租赁对话、业务约束、报价及补偿校验 | `email_system/rentflow_agent/` |
| 多意图识别、证据与账单清单检查 | `intent_analysis.py`、`intent_api.py` |
| PDF / Office / 图片附件文本提取 | `email_system/attachment_*.py` |
| 租赁进度、材料记录与变更历史 | `rentflow_progress*.py`、`follow_up.py` |
| Vue 工作台、收件箱、租赁进度界面 | `frontend/src/` |
| 可选飞书财务、外部接口和事件回调 | `rentflow_agent/finance.py`、`events.py`、`routes.py` |

新实例从空房源、空邮箱开始。测试专用的虚构房源位于 `tests/fixtures/knowledge_seed.json`，不会自动导入正常实例。没有复制原数据库、联系人清单、邮箱凭据或 Git 历史。

## 环境准备

使用 Python 3.12、Node.js 24 和 pnpm 11；依赖以锁定文件为准。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
```

PDF 和图片 OCR 还需要 Tesseract，旧版 Word 解析需要 antiword；Dockerfile 已包含这两个外部程序。本地缺少程序时相关附件可能只能部分解析。

## 离线体验

```powershell
python tools/run_separated_demo.py
```

打开 `http://127.0.0.1:8010`，密码为 `demo-test-password`。该入口使用临时数据库和模拟邮箱，阻止真实邮件、模型及 Redis 网络调用；进程关闭后演示数据不保留。

前端开发可另开终端运行 `pnpm --dir frontend dev`；Vite 将 `/api` 和 `/health` 代理到本机 8010。

## 独立 API 与完整后台

```powershell
Copy-Item .env.example .env
python app.py
```

正常实例会读取本项目 `.env`，首次访问创建管理员密码。此命令仅启动 API 和静态前端，不启动后台任务。模型接口配置、邮箱绑定、真实业务资料需要自行准备。

完整后台采用 PostgreSQL + Redis + Celery Worker + Beat。先在 `.env` 设置独立的 `POSTGRES_PASSWORD`，再运行：

```powershell
docker compose up -d --build
```

Compose 默认网页端口为 8000；可通过 `APP_PORT_HOST` 调整。只运行一个 Beat。将本项目使用的实例文件和数据卷纳入备份。

`AUTO_REPLY_ENABLED=false` 为默认值。完成测试邮箱配置后再在页面启用所需自动任务；单独启动 API 不会代替 Worker / Beat。`LLM_ENABLED` 控制部分房源匹配兜底，租赁 Agent 本身仍需要有效的 `LLM_API_KEY`。

## 验证

```powershell
python tools/test_offline.py
pnpm --dir frontend build
```

离线测试使用临时实例、虚构房源并阻断外部网络，报告输出到忽略提交的 `artifacts/tests/`。它验证本地功能，不代表真实邮件、真实模型、飞书或 PostgreSQL 已联调成功。

## 下一步开发

优先统一识别、决策与投递链路，补充案件、租赁申请、合同、付款确认与交付状态。账单和视频是否为成交前置，应按真实租赁用途确定。

当前保留原业务约束与可选集成，没有直接改写团队原有规则，也没有合并另一分支的财务改动。后续范围和入口见：

- [可复用代码清单](docs/REUSE_INVENTORY.md)
- [抽取来源与变更](docs/ORIGIN.md)
- [接口与处理链路](docs/API.md)
- [以租赁成交为目标的后续任务](docs/ROADMAP.md)
- [基线验证记录](docs/VALIDATION.md)
- [P0离线验收进度](docs/P0离线验收进度.md)
- [P1开发与验收进度](docs/P1验收进度.md)
- [租赁需求与流程](docs/RENTAL_REQUIREMENTS.md)

临时邮件故障先快速重试3次，之后进入30～60分钟慢速重发的问题队列，支持重启后继续。查看[问题队列说明](docs/MAIL_PROBLEM_QUEUE.md)。


## 场景表达与风格层

保留 30 个风格 ID，按联系人邮箱/会话稳定分配；检查后合并 8 个实际效果重复的别名（如 `no_frills→concise`、`steady_professional→standard`、`thoughtful→calm_reassuring`），有效风格 22 个。`email_system/rentflow_agent/scenario_library.py` 提供 13 类共 180 条场景表达，每条声明适用意图、正式程度、适用阶段、禁止场景和可替换字段；询价开场、澄清、预算/还价、账单、视频/门牌、代收信、申请/补件、经纪人替代房源、等待/拒绝/停止联系和付款跟进等固定模板均接入风格与情境层。被问及是否为自动系统时如实说明是自动邮件助手。修改前后样例与仍存在的问题见 [场景表达与风格报告](docs/scenario_style_report.md)，可运行 `python tools/scenario_preview.py` 离线重新生成。
