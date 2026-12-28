# 接口与链路

浏览器页面请求 `/api/ui/*`，使用登录 Cookie 和 CSRF。页面入口为 `/`，前端开发代理的后端端口为 8010。

外部对接使用 `X-API-Key: <INTEGRATION_API_KEY>`，不要把该密钥放进前端。写操作按具体接口支持携带稳定的 `Idempotency-Key`。

| 接口 | 用途 |
|---|---|
| `POST /api/integrations/knowledge/import` | 房源导入 |
| `GET /api/integrations/knowledge/export` | 房源查询 |
| `POST /api/v1/integrations/send-jobs` | 创建询价任务 |
| `GET /api/v1/integrations/send-jobs/{job_id}` | 查询任务 |
| `GET /api/v1/integrations/inbound-messages` | 查询已保存来信 |
| `POST /api/v1/integrations/rentflow/cases` | 启动租赁案件 |
| `POST /api/v1/integrations/message-analysis` | 独立识别正文或附件 |
| `GET /api/v1/integrations/message-analysis/{analysis_id}` | 读取识别结果 |
| `POST /api/v1/integrations/message-analysis/{analysis_id}/progress` | 合并识别出的局部材料 |
| `GET /api/v1/integrations/rentflow/progress` | 查询进度 |
| `POST /api/v1/integrations/rentflow/progress/turns` | 提交完整进度快照 |
| `POST /api/v1/integrations/rentflow/progress/artifacts` | 更新局部材料 |
| `GET /api/v1/integrations/rentflow/progress/events` | 查询变更事件 |
| `POST /api/v1/integrations/conversations/control` | 暂停、恢复及人工接管 |
| `POST /api/v1/rental-execution/receipts` | 已配置办理服务核对后的申请、签约、付款及交付回执；默认未启用来源 |

主要处理链路：

```text
房源导入 → mail_jobs → Worker / SMTP
IMAP 来信 → auto_reply → RentFlow → rentflow_turns
                                  → 进度投影 → 前端看板
调用方 → 独立意图识别 → mail_intent_analyses → 显式合并材料
IMAP 同步 → 中文摘要 → 联系人收件箱 / 导出
```

独立意图接口继续单独保存结果，不擅自改变全部阶段。默认租赁自动回复在同轮提取中支持有实际附件及逐字引用的材料分类，逐项核对来源、字段和办公室地址；内容匹配不等于真实性核验。

自动模式的浏览器入口统一为`/rental-work?view=applications|tasks|materials|settings`及`/rental-contacts?tab=archive`。公司资料配置、授权文件上传和停用使用登录Cookie与CSRF；机器回执接口使用X-API-Key及逐项配置的来源名称。详细边界与回执要求见[页面合并说明](WORKSPACE_CONSOLIDATION.md)。
