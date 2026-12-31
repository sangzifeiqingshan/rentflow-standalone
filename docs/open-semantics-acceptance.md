# 邮件开放语义与逐问题应答验收

验收日期：2026-12-31。实现候选：`d404f49`；基线：`main / d2bcea1`。独立分支：`codex/open-semantics`。

## 改动范围

在现有理解、确定性决策、生成、独立审核及投递凭据之间增量接入，没有替换原有租赁流程。

- 理解层保留自由命名的新意图、新问题类型、真实诉求和逐字上下文指代证据。常见分类继续作为快捷路径，不再作为所有问题的封闭清单。
- 宽泛公司介绍组合当前绑定公司的已授权名称、主营业务和官网。明确询问的多个独立事项仍分别追踪。
- 新增受限语义检索：模型仅能选择本轮授权事实账本里的证据 ID；服务端重新核验确认状态及房源范围。公司资料来自当前会话绑定的公司库，历史房源事实继续经过现有记忆库的来源、公司、联系人、完整房源引用及有效期检查。全局无归属 FAQ、旧回复原文、未确认或矛盾事实不会因此升级成可用答案。
- 部分信息有依据时先实质回答该部分，保留缺失事项与 `coverage=partial`；其状态不会因邮件投递而升级为“已回答”。完全缺失的资料继续待确认；指代含糊时可请求澄清，不编造或承诺。
- 审核独立读取原始来信，逐项比对实际答复、证据和问题含义。误判可凭当前来信的逐字证据修正问题计划，再检索、生成、复核。修正不能改变公司绑定、房源范围或业务权限。
- 空泛话术不能代替已知事实；公司介绍必须覆盖所有有依据的介绍字段。合并追问仅对齐正文中的标注范围，不改写正文，不免除独立审核。开放意图的同义标签不再单独导致误拦截，问题 ID、原文和事实引用仍须核验。
- 对非法 JSON 增加一次有上限的格式纠正；网络故障仍走原有重试机制。模型仍不能决定付款、签署合同或更改业务条件。“今天能转押金吗”作为一个付款请求处理，不再错误拆成两个问题。
- 详情页保留原看板与逐问题清单，补充部分回答和缺失依据的显示。

未改租金、费用、租期、停止联系、电话、联系人、公司主营业务、发信数量或时间规则。未新增数据库表。

## 隔离与执行方式

真实模型使用原配置的 `glm-5.3-flash`。测试容器只读挂载候选代码及模型配置，只开放测试结果目录写入；数据库为临时 SQLite，无可用邮箱密码，不连接业务数据库。网络限制只允许所配置模型的 HTTPS 源，禁止 SMTP、IMAP 及无关网络；每轮断言 `mail_jobs=0`。模型配置仅提取模型相关字段，未将密钥写入报告或代码。

全量回归使用独立 `MAILPILOT_INSTANCE_PATH`、关闭远程数据库和 pytest 插件自动加载；协议单元测试使用隔离模拟服务，没有向真实联系人发测试邮件。主工作区保持干净，没有重建或切换线上容器、迁移或回填生产数据，测试执行过程未推送远端。

最终冻结版本的回归与模型专项命令：

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
$env:DATABASE_REMOTE_ENABLED='false'
$env:MAILPILOT_INSTANCE_PATH='D:/rentflow-open-semantics/artifacts/acceptance-test-instance-2'
python -m pytest -q --junitxml=artifacts/open-acceptance-regression2.xml
```

结果：`1411 passed`（最终提交含新增守护测试）。中间版本 `artifacts/open-frozen-regression.xml` 为 `1407 passed`，仅作历史记录。

前端按仓库 `pnpm-lock.yaml` 执行 `pnpm install --frozen-lockfile --offline`、`pnpm run build`。模型重放入口：`tools/run_layered_reply_acceptance.py --config <只读模型配置> --direct --reasoning-effort low --connect-retries 4 --open`；该入口不会发邮件。金标准见 `tests/fixtures/open_semantic_cases.json`。最终全量重放使用隔离实例 `artifacts/model-final-instance-3`，产物 `artifacts/open-acceptance-final3.json`（2026-12-31 16:54:08），`production_database_used=false`、`emails_sent=0`、`mail_jobs=0`。

## 验收口径

专项包含 18 封邮件、28 个金标准问题，其中 22 个有授权依据可答、6 个没有充分依据或需澄清。包含历史脱敏问法及新增场景：陌生表达、新意图、宽泛介绍、隐含请求、多问题、上下文指代、部分缺失、全部缺失、私密资料和付款边界。既有 15 条脱敏历史问题、复合问题排列、跨公司和房源隔离、旧回复隔离、报价更新和投递状态测试继续参与全量回归。

指标按金标准计算，不要求模型使用某个固定标签。有效回答必须有实际正文、对应授权证据，并通过独立审核；生成后被拦截的草稿算漏答，不算有效回答。无依据项保留待处理不会提高有效回答覆盖率。

| 指标 | 定义 |
| --- | --- |
| 意图及证据路由准确率 | 正确识别并关联金标准事实，或正确保留无依据事项的问题数 / 28 |
| 有效回答覆盖率 | 有正文、有依据且审核放行的可答问题数 / 22 |
| 漏答率 | 未获有效回答的可答问题数 / 22，包含审核拦截造成的未答 |
| 答非所问率 | 有实际答复但与对应金标准事实不符的问题数 / 有实际答复的问题数 |
| 事实检查准确率 | 满足金标准内容、无禁用内容、且通过原文与事实账本审核的非空回复数 / 非空回复数 |

最后一项是本测试集内的事实检查结果，不代表对现实公司、房源或网站作外部真实性认证。审核与生成使用同一服务的独立请求；离线金标准、字面值和权限测试提供额外约束，不能将模型自评直接当成通用准确率。

## 最终验收结果（冻结版本）

最终冻结版本：`codex/open-semantics` 当前提交（含本轮收尾修复）。模型仍为 `glm-5.3-flash`，`reasoning_effort=low`，隔离临时 SQLite，未连接生产数据库、未发任何邮件。最终全量产物：`artifacts/open-acceptance-final3.json`（2026-12-31 16:54:08，18 封邮件 / 28 个金标准问题）。

全量 18 例中 **17 例通过，1 例执行失败**：

- `five-questions` 在 understanding 阶段因模型连接 `ConnectTimeout` 执行失败（48.36s），未产生回复或审核结论，属于**执行失败（网络/模型服务不可达）**，不是语义错误；随后单独重放 `artifacts/open-fixed-five.json`（16:55:09）与 `artifacts/open-fixed-five2.json` 仍遇同一连接超时。该例的 5 个问题（4 个可答、1 个待澄清）未进入本次评分分母，因此本轮指标分母为 17 例 / 23 个问题（可答 18、待处理 5），其中待处理项不含 `five-questions` 的 `payment_method`。
- 其余 17 例、23 个问题全部通过：无多余问题、无禁用内容、无答非所问；17 例均有非空回复且全部经独立审核批准。**审核通过仅代表生成与审核链路通过，验收工具未实际发送邮件，投递状态仍为 `not_sent`。**

| 指标 | 最终值 | 口径与分子/分母 |
| --- | --- | --- |
| 意图及证据路由准确率 | 1.0000 | 23 / 23（已评分问题；`five-questions` 未评分） |
| 有效回答覆盖率 | 1.0000 | 18 / 18（可答问题；须有正文、授权证据且审核放行） |
| 漏答率 | 0.0000 | 0 / 18（可答问题） |
| 答非所问率 | 0.0000 | 0 / 20（有非空回复跨度的问题） |
| 事实检查准确率 | 1.0000 | 17 / 17（有非空回复的案例；金标准字面值、禁用内容、原文与事实账本审核均通过） |
| 执行失败数 | 1 | `five-questions`：`LLMTemporaryError: 模型连接暂时失败：ConnectTimeout` |
| 多余问题数 | 0 | 全部已评分案例 |

逐例结果（`artifacts/open-acceptance-final3.json`）：

| 案例 | 类别 | 结果 |
| --- | --- | --- |
| broad-company | 宽泛问题 | 通过 |
| implicit-introduction | 隐含问题 | 通过 |
| novel-entity-structure | 全新意图 | 通过 |
| unfamiliar-tenant-name | 陌生问法 | 通过 |
| registered-address | 语义歧义 | 通过 |
| online-store | 陌生问法 | 通过 |
| context-arrangement | 上下文指代 | 通过 |
| context-why | 上下文指代 | 通过 |
| partial-profile | 部分缺失 | 通过 |
| fully-missing | 完全缺失 | 通过 |
| ambiguous-reference | 缺少指代 | 通过 |
| five-questions | 多意图 | 失败（执行失败：ConnectTimeout；5 个问题未评分） |
| partial-new-request | 部分缺失 | 通过 |
| private-info | 授权边界 | 通过 |
| no-payment-promise | 付款边界 | 通过 |
| legacy-67 | 历史脱敏 | 通过 |
| legacy-301 | 历史脱敏 | 通过 |
| legacy-35-context | 历史脱敏补上下文 | 通过 |

与首轮对照：首轮 `artifacts/open-release-a.json`（9/9）与 `artifacts/open-release-b.json`（8/9）合计 **17/18**，唯一失败为 `partial-new-request`（无依据的年度营业额问题被过宽检索到公司介绍事实，审核拒绝后生成仍留下兜底句）。最终冻结版本全量同样为 **17/18**，但失败性质已变化：首轮失败项 `partial-new-request` 在最终全量中通过，最终唯一失败 `five-questions` 是模型连接超时的执行失败；可评分的 17 例 23 个问题全部通过。最终代码下的补充重放：`open-fixed-partial.json`（16:46:10，`partial-new-request` 通过）；`five-questions` 单独重放 `open-fixed-five.json`（16:55:09）与 `open-fixed-five2.json` 仍为 `ConnectTimeout`。更早的补充与失败记录 `open-fixed-affected3.json`（16:45:27，`context-why` 通过）、`open-verified-a.json`、`open-verified-b.json`、`open-acceptance-final.json`（15/18，含 `context-arrangement` 理解校验失败）、`open-acceptance-final2.json`（14/18，含 `context-why` 重复澄清与 `partial-new-request` 审核说明写入 issues）均保留，未删除或覆盖。

### 本轮收尾修复的残余问题

- `context-why`：开放问题（`other` 或自由 topic）的审核标签被强制 snake_case，审核给出描述性短语即触发 `atomic_review_topic_mismatch`；改为开放类型只要求非空描述标签，仍核验问题 ID、原文证据、来源与回答跨度。
- `context-arrangement`、`legacy-67`：理解层把非逐字改写的 `condition` 或未确认意图引用历史邮件时整轮校验失败；改为非逐字 condition 直接丢弃并强制该观察 `unconfirmed`（不信任改写文本），未确认意图可引用历史背景但不进入当前确认意图；提示词补充逐字与 current 约束。
- `legacy-35-context`：审核与检索把 “Why not?” 当成必须提供独立动机的问题，生成器编造理由被拒；提示词明确此类问题以已确认要求/政策本身作为依据作答，禁止编造动机，审核仍拒绝编造理由。
- `context-why` 重复澄清：无字段（`field=""`）的不确定观察生成 `clarify.base.0`，与已有追问重复；改为无字段观察不生成澄清追问、不阻断进度。
- `partial-new-request`：审核输出 `approved=true` 同时把“已正确延后”的说明放进 `issues[]`，被按拒绝处理；提示词要求 `approved=true` 时 `issues` 必须为空，说明写入 `checks[].detail`。
- `test_rental_autonomy.py::test_requests_for_calls_or_application_prerequisites_continue_automatically[phone]`：随机风格命中电话应答变体 “We'll be in touch to pick a time”，不含测试断言的 `arrange a call` 或 `follow up`；将该变体改为 “We'll follow up to pick a time”，断言保持严格，全量回归 1411 项全绿。

## 开发中发现并修复的问题

这些是开发迭代中的真实失败，不是对原版系统做的同条件基准，不能据此声称提升了某个百分比。

| 失败样例 | 原因 | 修复和验证 |
| --- | --- | --- |
| 新组织形式问题能理解却暂缓 | 固定 topic → source 映射没有组织形式 | 自由问题类型加受限检索；真实模型读出授权 LLC |
| “公司具体信息”只有名称 | 没有介绍组合和覆盖约束 | 公司介绍绑定名称、业务、官网；缺官网仍保留待处理 |
| 注册地址被当成找房地区 | 地区关键词覆盖了问题语义 | 模型语义可细化单个词法提示；独立审核可重新判定并检索地址；专项离线验证误判修复 |
| “Why not?” 回复被拒 | 同义新标签被要求字面相等；合并问句的标注不完整 | 开放类型以 ID、原文、证据核验；对齐已有问句标注，复核最终正文；保留失败记录 |
| 合法追问被标成没有处理 | 审核把“澄清已提出”误解为“事实已确认” | 明确澄清的 substantive 含义，仍保持 pending_clarification |
| “今天能转押金吗”产生重复问题 | 把押金这个前提名词当成另一个问题 | 单一 payment_execution 请求，只援引既有禁止自动付款/签署的授权规则 |
| 模型返回非法 JSON | 模型格式输出不稳定 | 一次有上限格式纠正；二次仍失败保留错误，不发送 |
| 空泛句带合法引用试图过审 | 仅检查引用存在不足以证明回答有效 | 注入 “Happy to discuss the details.”，独立审核识别无实质内容，重写为 LLC 答案后通过 |
| 首次全量回归静态页面返回 503 | 新 worktree 尚未生成前端构建产物 | 按仓库 pnpm 锁文件安装、构建，再跑全量；未修改页面服务可用性测试来绕过问题 |

## 验收结论

- **通过项**：全量回归 `1411 passed`（`artifacts/open-acceptance-regression2.xml`，隔离实例，无失败）。真实模型专项最终全量 18 例中 17 例通过，可评分的 17 例 / 23 个问题中：意图及证据路由 23/23、有效回答覆盖 18/18、漏答 0/18、答非所问 0/20、事实检查 17/17，多余问题 0、禁用内容 0；审核通过但未实际发送邮件（`emails_sent=0`、`mail_jobs=0`、投递状态 `not_sent`）。
- **仍受模型服务影响**：`five-questions` 在最终冻结全量中因 `ConnectTimeout` 执行失败（模型服务不可达），未产生语义结果；最终代码下单独重放 `open-fixed-five.json` 与 `open-fixed-five2.json` 仍遇同一连接超时。多轮运行中 `implicit-introduction`、`registered-address`、`legacy-67`、`context-arrangement` 等也出现过间歇性 `ConnectError/ConnectTimeout`，重放后通过，均属执行失败而非语义/审核失败。模型输出仍有概率性格式或措辞偏差（例如 `approved=true` 却带 `issues`、重复签名、focus_quote 改写、非逐字条件），已通过提示词约束与一次有上限的格式纠正缓解，但不能保证每次模型调用都零重试。
- **可合并标准**：达到可合并候选标准——全量回归全绿，最终可评分专项全部通过，未放宽事实审核与授权边界，未修改业务主流程、未新增数据库表、未发真实邮件、未改生产数据；残余风险是模型服务可达性会导致单轮出现可重试的执行失败，以及模型输出稳定性依赖提示词与重试。**未合并到 `main`，未部署、未重启任何生产容器，未推送生产环境。**
- **下一步建议**：由负责人确认后合并 `codex/open-semantics` 到 `main`；若需上线，按仓库现有部署文档在维护窗口执行，合并前无需数据库迁移。模型服务方面建议在验收/生产重试策略中保留连接重试并对 `ConnectTimeout` 单独告警，必要时在服务恢复后补跑 `five-questions` 作为完整 18 例归档。

## 文件与后续使用

核心改动：`pipeline_semantics.py`、`semantic_retrieval.py`、`pipeline_decision.py`、`question_loop.py`、`reply_pipeline.py`；客户端仅增加格式错误类型，保留原连接及重试实现。新增专项测试在 `tests/test_open_semantics.py`，金标准与统计入口随代码提交。

该版本尚未合并或发布。以后部署时沿用既有四层功能开关与审计表；不存在需要导入生产的测试数据。旧错误回复不会成为标准答案，旧投递待确认邮件也没有被重发。

## 正式发布记录（2026-12-31 09:27 UTC）

- 用户明确确认“合并到 main 并构建发布上线”。`main` 以 `--no-ff` 依次合并 `codex/open-semantics`（`301c65f`）与 `codex/reply-grouping`（`0211e2a`），无冲突；合并后 `main` 为 `0211e2a`，已普通推送至 `origin/main`（`1640a95..0211e2a`，未改写历史）。
- 合并后按锁文件离线构建前端，隔离实例全量回归 `1414 passed`（259.84 秒，`artifacts/release-main-regression.xml`）。新镜像 `rentflow-open-semantics:0211e2a` 构建成功，镜像内关键源码及前端 `index.html` 与合并后工作区哈希一致，前端入口资源由旧镜像的 `index-Ci1lkSzC.js` 更新为 `index-ChXJxGzB.js`。
- 发布前只读确认 `mail_jobs.status='sending'` 为 0、`auto_reply_messages.status in ('processing','retrying')` 为 0。PostgreSQL 自定义格式备份：`instance/production/runtime/system_backups/before-open-semantics-20261231T092434Z/postgres.dump`，26133989 字节；`pg_restore --list` 校验通过（575 行，564 个 TOC 条目）。同目录保存发布前 override 配置、容器清单及数据库计数基线。
- 本次无数据库表/列变更（代码差异中无建表/加列/迁移，发布前后 `public` 表数均为 96），未执行迁移或数据库恢复。发布前后 `auto_reply_messages` 计数一致（uncertain=15、ignored=600、replied=7，uncertain 记录哈希不变），`mail_jobs` 计数一致（sent=3849、cancelled=1080、queued=51583）。
- 仅重建 `api`、`worker`、`sender` 三个容器并切换至新镜像，`stop_grace_period: 10m`；`beat` 容器 ID `35ef728b82adce69c4dca3700b596a85f95ff6f94e21ee3de68a2d6f852ccaea`、启动时间 `2026-12-31T02:24:13.828789332Z` 未变，`postgres`、`redis`、`monitor`、`init` 未重建。`instance/production/layered-replies.override.yaml` 与 `reply-memory.override.yaml` 均已更新为新镜像配置。
- 核验结果：`api` 容器 healthy，`/health/ready` 返回 200（`127.0.0.1:8010`）；`worker` 与 `sender` 的 Celery ping 均返回 pong（2 nodes online，`sender` 仅消费 `mail_send` 队列）；三个容器环境变量 `REPLY_PIPELINE_ENABLED=true`、`MAILPILOT_SKIP_INIT_DB=true`、`LLM_REASONING_EFFORT=low` 保留；首页 HTML 引用新资源且新 JS 静态资源返回 200；`api` 与 `sender` 启动日志无错误。`worker` 启动后 `sync_board_inbox` 任务成功，但其中 5 个邮箱账号输出“看板收件同步失败”WARNING（`RuntimeError`）；本次改动未涉及该同步逻辑，无法从旧容器日志比对，已如实记录。
- 回滚标签：`rentflow-live:before-open-semantics-20261231-0924`（旧镜像 `rentflow-layered-replies:84d0de7`）。如需回退，使用备份目录中的 `layered-replies.override.yaml` 将镜像改回该标签，仅重建 `api`/`worker`/`sender`，无需回滚数据库。未在线上触发真实发信或回信。
