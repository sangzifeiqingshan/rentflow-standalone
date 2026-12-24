# 可复用代码清单

首版采取“保留可运行链路，标明职责”的方式整理。各模块目前共享运行时和 SQL 数据模型，因此暂不物理拆成多个独立服务。

| 模块 | 文件 | 复用方式 |
|---|---|---|
| HTTP 和运行时 | `app.py`、`asgi.py`、`email_system/runtime.py`、`http_api.py`、`__init__.py` | 直接保留，后续可整理大路由文件 |
| 登录与凭据 | `security.py`、`sessions.py`、`account_import.py`、`account_audit.py` | 保留单管理员模式；多人权限另开发 |
| 数据与维护 | `db.py`、`database_config.py`、`maintenance.py` | 独立数据；后续补版本化迁移 |
| 房源资料 | `knowledge.py`、`contact_timezone.py` | 导入和筛选基础；不含房源网站爬虫 |
| 发信基础 | `mailer.py`、`limits.py`、`outreach_quota.py`、`worker.py` | 保留限速、领取、重试及未知投递结果处理 |
| 询价调度 | `scheduled_inquiry.py` | 保留能力，后续调整联系人覆盖和停止联系规则 |
| 收信与线程 | `inbox.py`、`auto_reply.py`、`external_mail.py`、`mail_history.py` | 核心复用，后续统一两种回复投递路径 |
| 来信整理 | `inbox_sync.py`、`inbox_summary.py`、`inbox_export.py`、`follow_up.py` | 收件箱与联系人摘要 |
| 附件文本 | `attachment_detection.py`、`attachment_parser.py`、`attachment_text.py`、`reply_attachments.py` | 文本提取基础，不等于视频理解或材料验真 |
| 独立识别 | `intent_analysis.py`、`intent_api.py`、`intent_progress.py` | 多意图、证据及账单清单检查 |
| 租赁对话 | `rentflow.py`、`rentflow_agent/` | 保留会话状态、提示词与规则；按成交目标继续改造 |
| 参考知识 | `reply_knowledge.py` | 现有关键词检索；不包含原业务知识内容 |
| 进度 | `rentflow_progress.py`、`rentflow_progress_sync.py`、`rentflow_progress_consumer.py` | 保留七阶段展示、材料与事件记录 |
| 前端 | `frontend/src/` | 工作台、房源、邮箱、收件箱和进度 |
| 可选财务 | `rentflow_agent/finance.py`、`feishu.py`、`notifier.py` | 需独立飞书配置；不执行支付 |
| 可选外部对接 | `events.py`、`routes.py` 中 integration 路由 | API Key、幂等与 Webhook |
| 后台部署 | `celery_app.py`、`compose*.yaml`、`Dockerfile`、`tools/run_monitor.py` | 独立 Worker、Beat 与监控 |
| 回归与演示 | `tests/`、`tools/test_offline.py`、`tools/run_separated_demo.py` | 虚构数据和临时实例 |

没有抽取完整 Bond 流程、房源爬虫、公司注册、5106 办理或 Bond 申请表填写，因为本次代码中没有对应完整实现。
