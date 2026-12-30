# 概览改版交接清单（2026-12-30）

## 用户当前要求

用户要求按此前清单改造概览：先看运行状态和今天发送进度，再看租赁业务进展、异常、最近业务来信；累计历史与跨日队列下移。所有卡片可进入同口径明细，保留每封邮件的联系人节点 / 分支看板。最新指令是「你的额度要用完了，准备交接清单」，因此当前先保存进度，**尚未合并 main 或替换正式 API**。

## 工作目录与边界

- 正式代码：`D:\rentflow-standalone`，main 基线 `2d0ffaf`，本次未修改该工作区。
- 本次独立 worktree：`D:\rentflow-overview`，分支 `codex/overview-clarity`。
- 不推送远端；不改既有回复链路、主营业务、电话口径、Alex Morgan 身份与语气风格逻辑。
- 不改数据库业务 / 电话 / 联系人数据；看板投影只读，不通过 GET 建任务或补发。
- 已有用户授权：只更新页面 / API 服务。**不要停、重建或重启 worker、sender、beat。** 不要改邮件策略或重新开启 / 关闭现有开关。
- 主动联系继续固定加州周一至周五 08:00–18:00，日上限配置当前 2400、每账号60；同一收件人每日最多一封主动联系，正常自动回复另计。本次仅展示，不修改这些发送规则。

## 已完成代码

1. `email_system/overview_dashboard.py`
   - 新增只读 dashboard 和明细投影，16 个统计项目共享筛选。
   - 加州自然日和 UTC 边界支持夏令时；发送与回复分别按 sent_at / replied_at 统计。
   - 可跟进来信复用现有 classify，不重写分类 / 回复链路；默认排除退信、纯通知、停止联系。
   - 当前联系人按对方邮箱去重；电话 pending+assigned；申请按保存阶段；成交只按 outcome=leased。
   - unknown / uncertain 独立展示，不作为明确失败，不触发重发。
   - 同步异常取两个收件通道账号并集；只取调度心跳和最近收信，不做实时外部探测。
   - 读取短摘要与元数据，不在概览加载完整 MIME、附件正文或调用模型。
2. `email_system/routes.py`
   - 只改 dashboard 构建及 overview detail 分发，旧累计路由保留。
3. `frontend/src/DashboardOverview.vue`
   - 运行状态 / 加州与北京时间 / 两个开关。
   - 今日主动联系目标进度，自动回复另计。
   - 五个业务卡片、四个异常入口、最近8封可跟进来信。
   - 跨日队列与累计统计折叠下移，避免40,944个积压任务被误解为今日计划。
4. `Workspace.vue` 只替换原 dashboard 内联块为组件。
5. `OverviewDetail.vue` 支持动态列、单位、日期、搜索分页保留日期及原文 / 看板跳转，旧明细兼容。
6. `tests/test_overview_dashboard.py` 新增8个测试；统计定义见 `docs/overview-metrics.md`。

## 验证结果

- 第一轮全量：**1156 passed, 1 warning**，190.67秒；报告 `artifacts/overview-results.xml`。
- 随后完善状态说明、unknown 排除失败及2个测试后，相关测试：**42 passed, 1 warning**（新概览 + 旧概览 + FastAPI前端契约）。
- 最终全量已启动，需收集结果：命令会话 `22356`；报告路径 `artifacts/overview-final-results.xml`。若会话不可用，检查报告是否完整，必要时重新运行全量。
- 前端 `pnpm.cmd --dir frontend run build` 已通过。
- 正式 PostgreSQL **只读事务**核对过所有新卡片与对应明细的数量相同。
- 核对时：可跟进17封、跟进联系人7位、电话3项、申请0套、成交0套；投递待核对15封、回复失败0、收件连接异常2账号、退信81封；当天已提交0。
- 15封历史投递待核对保持原状；本次未发测试邮件、未补发旧邮件。
- 唯一测试 warning 是原有 Starlette / AnyIO 弃用提醒。

## 尚未完成：按顺序继续

### 1. 修复预览发现的前端布局问题（优先）

在约1265px窗口实看新版时发现：

- 页面横向溢出，运行区右侧开关被挤出可视区域。
- 进度数字的 `/ 2,400 封` 换到下一行；小卡片单位也单独占一行。
- 尚未修复，不应宣称正式页面改版完成。

可能原因，需通过 DOM 尺寸和 CSS 验证：

- 全局 `frontend/src/style.css` 有 `small{display:block}`，新组件需要局部 inline / inline-block 覆盖。
- `.dashboard-overview` 是 grid，包含 DataTable 的 grid child 缺少 `min-width:0`，表格最小内容宽度可能撑开整页。
- 建议仅在新组件范围修复：容器 / grid 子项宽度约束、表格内部横向滚动、flex 换行及 small 显示；不要为此改所有页面的全局排版。
- 修复后重跑前端构建，在桌面和窄屏检查无整页横向滚动，两个开关可见；业务表格内部滚动可接受。

### 2. 验证新页面跳转与测试结果

- 新卡片的 API 路由、鉴权、日期和分页已有测试；还需要在浏览器点可跟进来信→详情→联系人看板，以及电话 / 异常入口实际走一遍。
- 收集最终全量结果。如果 Python 逻辑再变，重跑相关测试；需要时重跑全量。
- 待首试 / 重试是含积压的当前队列，不是今天承诺发送量，已经放在折叠区；保持这一解释。
- 退信仅有现成总归档分类，尚未可靠区分永久 / 临时退信，不要在界面编造。

### 3. 提交、合并、只更新 API

- 修复并验证后，本地提交分支，检查正式 main 仍干净；若有其他 agent 新提交，先检查并整合，不能覆盖。
- 当前已构建候选镜像 `rentflow-overview:20261230`，但包含上述布局问题，**修复后必须重建**。
- 可用基础运行镜像 `rentflow-p2-runtime:local`，ID `sha256:a21158ccd7a3f805622690dafc081befa547e677e4ac3ef093e0f9877464764c`。
- 构建命令（worktree）：

```powershell
pnpm.cmd --dir frontend run build
docker build -f Dockerfile.cached-runtime --build-arg RUNTIME_IMAGE=rentflow-p2-runtime:local --build-context frontend_bundle=./frontend/dist -t rentflow-overview:20261230 .
```

- 部署前保留当前正式镜像回滚标签；按需快照数据库（此功能无结构迁移）。
- 部署仅在正式目录执行：

```powershell
docker tag rentflow-live:local rentflow-live:before-overview-20261230
docker tag rentflow-overview:20261230 rentflow-live:local
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live up -d --no-build --no-deps api
```

- 验证 API healthy、正式页面 `http://127.0.0.1:8010/` 生效、数字与详情一致，并确认三个后台容器 ID / StartedAt 不变。不要 push。

## 正式容器基线（本次未更新）

| 服务 | 容器ID | 启动时间 UTC |
| --- | --- | --- |
| api | 4226b8b98a1c83b25d0edc5127f15a776c6ee37097e0d04c08d5b0cf65dc15df | 2026-12-30T09:14:29.211000269Z |
| worker | f64aa25323e92b38205de102a05f73dd88c124907f29ba1e007d2b7369d7ed39 | 2026-12-30T07:53:26.299450789Z |
| sender | 7e52f0b3ef5e3711193c2bb67028c688abab9728b5c735ff0e7ce1bfcfe45783 | 2026-12-30T07:53:26.710622308Z |
| beat | 245771d1bbf89c366a729bdd1208ce2243d563f2645dc034b5ae4c2899aada63 | 2026-12-30T07:53:26.49625462Z |

正式镜像别名 `rentflow-live:local` 仍指向之前电话Excel版本 `8e58b0db82b6`。

## 临时资源与测试命令

- 只读预览容器 `rentflow-overview-preview`（端口8037）已经停止并自动删除；正式服务未停止。
- 浏览器临时标签已关闭，浏览器活动已结束。
- 若需再次使用只读预览，可用正式 env 和 runtime 只读挂载，并设置 `MAILPILOT_SKIP_INIT_DB=true`、`PGOPTIONS=-c default_transaction_read_only=on`；不启动任何 worker。预览与正式只读数据库共用时，禁止运行写接口。
- 全量隔离命令：

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
Remove-Item Env:DATABASE_URL,Env:DATABASE_REMOTE_HOST,Env:LLM_API_KEY,Env:FEISHU_WEBHOOK_URL,Env:FEISHU_APP_SECRET,Env:SECRET_KEY,Env:CREDENTIAL_KEY -ErrorAction SilentlyContinue
$env:DATABASE_REMOTE_ENABLED='false'
$env:MAILPILOT_INSTANCE_PATH='D:/rentflow-overview/artifacts/final-test-instance'
$env:MAILPILOT_SKIP_INIT_DB='false'
D:/software/an/python.exe -m pytest -q --junitxml=artifacts/overview-final-results.xml
```

如需正式登录，仅使用已有本地凭据 `D:\rentflow-standalone\instance\production\admin-access.txt` 的正常登录流程；不要输出凭据、改密码或绕过鉴权。

## 接续完成记录（2026-12-30 晚）

### 布局修复（仅 `frontend/src/DashboardOverview.vue` scoped 样式）

根因：`.dashboard-overview` 是单列 grid，grid 子项默认 `min-width:auto`，被「最近业务来信」DataTable 的最小内容宽度（约 1045px）撑到 1187px，整页横向溢出并把运行区开关挤出视口；全局 `small{display:block}` 让进度单位和小卡片单位另起一行。

修复：grid 改为 `grid-template-columns:minmax(0,1fr)` 且所有子项 `min-width:0`；表格容器/表格 `max-width:100%`，内部横向滚动；`.dashboard-overview small{display:inline}` 局部覆盖；进度数字/小卡片数字 `white-space:nowrap`；开关区 `flex-wrap`。未改全局 `style.css`。

实测（本地临时 SQLite 预览，不连正式库、不发信）：

- 1265px 视口：修复前 `scrollWidth=1450 > clientWidth=1250`，开关位于 1183–1426 超出视口；修复后 `scrollWidth=clientWidth=1250`，开关 954–1194 完整可见，进度单行显示 `1,234 / 2,400 封`，小卡片单位与数字同行，表格内部滚动（953 / 1045）。
- 1024 / 768 / 390 / 1440 及浏览器实际视口 867px：均无整页横向滚动，两个开关可见，单位不单独占行。

### 跳转与入口验证

- 最近业务来信「查看详情与看板」→ `/inbox/replies/{id}`，页面出现「联系人流程看板 / 租赁流程看板」与 8 个流程节点。
- 可跟进来信卡片 → `/overview/business_mail`（19 封）→ 查看详情 → 联系人看板正常。
- 待电话跟进卡片 → `/overview/calls_open`（3 项）→ 查看详情 → `/call-requests?status=all&q=...` 正常显示对应事项。
- 收件连接异常卡片 → `/overview/sync_issues`（2 个账号）→ 查看详情 → `/accounts` 正常。
- 跟进中联系人 → `/overview/negotiating` → 查看详情 → `/inbox/follow-up/...` 正常（预览需补种联系人/来信汇总）。
- 今日已提交卡片带 `date=2026-12-30`，翻页后 URL 保留 `date` 且返回 50 条；16 个明细路由与顶部入口（`/rental-ops`、`/rental-work`、`/operation-logs`、`/overview/records` 等）均返回 200，数量与卡片一致。

### 构建与全量测试

- `pnpm.cmd --dir frontend run build` 通过（vue-tsc + vite）。
- 全量隔离命令重跑：**1158 passed, 1 warning**（195.51 秒），报告 `artifacts/overview-final-results.xml`；唯一 warning 仍为原有 Starlette / AnyIO 弃用提醒。

### 分支与 main 状态

- 本分支 `codex/overview-clarity` 已本地提交布局修复与本文档；未推送、未合并 main、未重建或重启任何 Docker 容器。
- 正式 `main` 已前进到 `e1dd891`（回复队列半小时重试机制），与本次改动文件无重叠；合并与只更新 API 的步骤见交接报告，需与回复重试任务协调后执行。
