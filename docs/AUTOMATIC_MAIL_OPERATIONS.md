# 自动收件与投递核对配置

这是一次性服务器及连接服务配置，不是逐单人工审批。真实邮箱未恢复前保留local_review演练模式，不把本机协议测试当成真实邮箱验收。

## 敏感公司资料的收件认证

正式环境普通租赁问询可以继续；申请文字和公司文件的自动外发要求原来信存在可信收件认证。

1. 在收件MTA配置中清理外部输入的Authentication-Results，并由收件服务器把自己的认证结果放在首个该头部位置。
2. 核实这个行为后设置`MAIL_AUTH_HEADER_SANITIZED=true`，通过`MAIL_TRUSTED_AUTH_SERVERS`列出MTA实际使用的authserv-id（多个用逗号隔开）。不要猜写域名或在未清理头部时启用。
3. 使用自有白名单邮箱验证正确From域DMARC通过、失败、未知以及伪造额外认证头的实际行为。应用本身不替代MTA执行域认证。

未配置、认证失败或未知时，敏感提交保留在原任务中，每30分钟复核，不进入人工接手，不假称申请已发送。原联系人新的可信回复可以替代旧的等待拟回复。设置修改不会把此前未经过可信认证的旧邮件自动升级为已验证；需要对应可信新来信或后续真实服务核验。

## SMTP投递结果核对

临时失败仍按10/20/30秒及后续30～60分钟问题队列处理。提交结果未知不能按普通临时失败直接重发。

- `mail_jobs.status`兼容原数据库约束；机器可读的`delivery_stage`区分`preparing`、`prepared`、`submitting`、`accepted`、`unknown`。未知任务可以是`status=failed, delivery_stage=unknown`，页面统一显示为投递待核对。
- 准备阶段进程中断自动恢复；进入提交阶段后中断，保留原Message-ID等待可信证据。旧领取令牌/时间戳不能覆盖新领取或再次提交。
- 设置`MAIL_DELIVERY_RECEIPT_PROVIDER`为实际核对连接器名称。连接器必须查询SMTP/服务商真实日志；“已发送文件夹没有找到”不能证明未提交。
- 核对器通过已有`INTEGRATION_API_KEY`调用`POST /api/v1/integrations/mail-delivery-receipts`，请求体例如：

```json
{
  "account_id": 1,
  "outbound_id": "<synthetic-message@example.test>",
  "provider": "configured-log-connector",
  "external_id": "provider-log-reference-123",
  "result": "accepted",
  "evidence": "Reference to the provider's final SMTP acceptance log"
}
```

`accepted`只表示服务端接收，更新原投递与相关申请发送记录，不代表进箱、审批或租成。`not_submitted`只在日志明确证实未提交时使用，把原任务交回原Worker恢复。回执关联账号和Message-ID，重放幂等，内容变更或冲突被拒绝，停止联系和显式暂停继续生效。

正式申请、签约、付款和交付的办理回执仍走`POST /api/v1/rental-execution/receipts`；两个端点均使用API Key，不需要浏览器会话或表单CSRF。浏览器写入接口继续验证CSRF。

## 首次同步、超限邮件与查询

`MAIL_RECOVERY_DAYS`默认14天（1～90天）。首次同步或UIDVALIDITY变化只回补能关联已有出站会话的邮件，包含已读回复；初始化高水位跨页保留，后续新邮件按UID处理。不会对全部历史邮件自动回复。每轮最多处理100封，未完成页保留可继续的游标。

`MAIL_MAX_RAW_BYTES`默认32MB（最大64MB）。IMAP按上限读取；POP3先检查服务端大小。MIME数量及深度超限的邮件不参与自动解析，隔离提示在运行页可见，原邮箱邮件保留。邮件归档的附件字节仍有独立总额和数量限制。

工作台案件、任务、材料及回执使用数据库分页，每页50条，查询在全量记录中执行。前端保留联系人进度流程图和历史测试库的独立存储。
