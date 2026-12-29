# 经纪人邮箱与资料结构

经纪人邮箱不是房源。联系人主键继续使用标准化邮箱，完整经纪人资料使用与来源表一致的21个独立字段，不写入`knowledge_records`房源表。

| 表 | 用途 |
|---|---|
| `rental_contacts` | 实际联系邮箱、备注、时区、固定发件账号、是否启用 |
| `broker_contact_profiles` | 按邮箱保存的归类及原始来源审计，兼容此前档案 |
| `broker_directory_records` | 每条来源记录的21个正式字段及文件、工作表、行号 |
| `broker_directory_emails` | 邮箱与来源记录的多对多关联，主键为`record_id,email` |

`broker_id`是来源系统编号，不作为跨文件唯一身份。来源记录以`source_hash,source_sheet,source_row`唯一识别。同一邮箱对应不同姓名、公司或办公地址时，所有来源行分别保留，不强行选定一人为真实身份。

## 字段字典

下列来源字段均使用`TEXT`。电话、邮编、执照和来源编号保留前导零及`+`号，采集时间保留原始时间格式，不静默猜测时区。空值在正式列中记为空字符串，未经修改的原始值仍保存在来源审计中。

| 字段 | 含义 |
|---|---|
| `broker_id` | 来源经纪人编号 |
| `full_name` | 姓名 |
| `company_name` | 公司 |
| `job_title` | 职位 |
| `office_name` | 办公机构名称 |
| `office_address` | 经纪人办公地址，不能用作出租房源地址 |
| `city` | 城市 |
| `state` | 州 |
| `postal_code` | 邮编 |
| `country` | 国家 |
| `scope_status` | 原始来源的eligible/review/excluded标记 |
| `business_email` | 原表邮箱单元格，保留原值；一格可能有多个邮箱 |
| `mobile_phone` | 手机 |
| `office_phone` | 办公室电话 |
| `direct_phone` | 直线电话 |
| `unknown_phone` | 其他电话 |
| `license_numbers` | 执照号 |
| `profile_urls` | 资料链接，仅作为资料存储 |
| `source_codes` | 数据来源标记 |
| `biography_excerpt` | 简介，仅作为资料存储 |
| `last_seen_at` | 来源采集时间 |

此外保留`id,source_hash,source_file,source_sheet,source_row,content_hash,imported_at`作为内部关联与导入审计字段。实际收件地址使用`rental_contacts.email`；不能将含分号的原始`business_email`单元格直接作为一次发送的收件列表。

## 导入与查询

既有正式实例可以从保留的来源审计迁移，不需要删除或重新创建联系人：

```powershell
docker compose --env-file instance/production/runtime.env -f compose.live.yaml -p rentflow-live run --rm --no-deps -T api python tools/migrate_broker_directory.py --apply --source-hash <原文件SHA256> --source-file <原文件名.xlsx>
```

执行前先生成数据库备份，并使用已包含新代码的镜像。来源哈希与文件名须与实际文件一致；不提供文件名时留空，不猜测来源。新实例通过`prepare_live_instance.py import`导入时会同时写入正式字段。

迁移具有以下边界：

- 按唯一来源行和邮箱关联去重，重复执行不新增重复记录。
- 同一来源行出现冲突数据时拒绝导入，不静默覆盖旧数据。
- 不改变联系人启用状态、备注、时区、固定发件身份及停止联系记录。
- 不改变自动发送、自动回复或跟进开关，不创建邮件任务。
- 明确标记为`demo_synthetic`的来源行不进入业务资料表。
- 保留原始来源分类；`scope_status`、归类`intake_state`和实际联系开关`active`分别表示不同含义，不能把原表review等同于邮箱无效。

前端“联系人与档案”可按邮箱、姓名、公司、职位、城市、地址、电话、执照号和简介等字段搜索，详情从正式字段读取，旧记录尚未迁移时兼容原始审计。搜索完整邮箱时精确定位该邮箱，不把同一来源行的另一个邮箱混在结果中。

按用户最新要求，原待核验1,484个及来源排除50个均已加入可联系池，业务邮箱合计4,489个。来源分类保留作参考，不是退订或停止联系规则。后续首次导入采用相同口径；字段迁移再次执行仍不会覆盖已有联系开关。
