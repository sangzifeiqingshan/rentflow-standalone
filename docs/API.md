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

主要处理链路：

```text
房源导入 → mail_jobs → Worker / SMTP
IMAP 来信 → auto_reply → RentFlow → rentflow_turns
                                  → 进度投影 → 前端看板
调用方 → 独立意图识别 → mail_intent_analyses → 显式合并材料
IMAP 同步 → 中文摘要 → 联系人收件箱 / 导出
```

独立识别尚未统一接入每轮自动回复；局部材料合并不会自动推进全部阶段。后续开发要明确唯一事实来源与事件消费顺序。
