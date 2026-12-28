# 场景表达与风格合并报告

本报告由 `tools/scenario_preview.py` 生成，全程离线，不发真实邮件。
“修改后”样例直接调用生产措辞函数和默认取值，不使用报告专用的占位符数据。

## 1. 规模与结构

- 保留风格 ID：30 个；合并实际效果重复的风格后，有效风格 22 个。
- 场景表达总数：180 条，覆盖 13 类。

| 类别 | 数量 |
| --- | ---: |
| 询价开场 (`inquiry`) | 12 |
| 澄清确认 (`clarification`) | 12 |
| 报价与预算 (`budget`) | 18 |
| 出租意愿与担保 (`rental_terms`) | 12 |
| 账单与水电 (`bills`) | 14 |
| 视频与门牌 (`video`) | 14 |
| 代收信与服务费 (`mail_service`) | 12 |
| 还价与费用协商 (`counteroffer`) | 16 |
| 申请与资料 (`application`) | 10 |
| 补件与材料 (`supplement`) | 12 |
| 经纪人推荐与替代房源 (`broker_referral`) | 12 |
| 等待、拒绝与停止联系 (`hold_refuse_stop`) | 20 |
| 付款、签约与跟进收尾 (`payment_followup`) | 16 |

### 合并的重复风格

| 保留 ID（别名） | 合并到 |
| --- | --- |
| `no_frills` | `concise` |
| `decisive` | `brisk` |
| `enthusiastic` | `upbeat` |
| `steady_professional` | `standard` |
| `narrative` | `context_first` |
| `grateful` | `warm_personal` |
| `polite_request` | `diplomatic` |
| `thoughtful` | `calm_reassuring` |

30 个旧 ID 仍可解析（历史会话和外部键不会失效），但别名共享规范风格的问候语、开头、要求段落、主题和情境表达。

## 2. 每条表达的配置

每条表达均声明：`intents`（适用意图）、`formality`（正式/中性/口语）、`stages`（适用阶段）、`prohibited`（禁止场景）、`fields`（可替换字段）。示例：

```json
{
  "id": "budget_017",
  "category": "budget",
  "text": "Our budget stays below {budget} a month. Could you let us know if the owner can meet that?",
  "intents": [
    "quote_negotiation",
    "counteroffer"
  ],
  "formality": "formal",
  "stages": [
    "quote",
    "counteroffer",
    "negotiation"
  ],
  "prohibited": [
    "acceptable_quote",
    "already_agreed",
    "stop_contact"
  ],
  "fields": [
    "budget"
  ]
}
```

## 3. 修改前后样例

### 首次询盘开场（标准风格）

修改前：

```text
Hello,

We are enquiring about renting 100 Test Street for our tenant company. We need a separate, independent commercial office environment ... Kind regards,
```

修改后：

```text
Hello Alex,

We are enquiring about renting 100 Test Street for our tenant company.

We need a separate, independent commercial office environment, not a shared/coworking office. Can full, separate water and electricity bills be provided specifically for the premises?

What is the total monthly rent in USD, and would a one-month deposit with monthly rent payments be acceptable? We are flexible on lease length.

Thanks!
```

### 首次询盘开场（正式风格）

修改前：

```text
Hello,

We are enquiring about renting 100 Test Street for our tenant company. We need a separate, independent commercial office environment ... Kind regards,
```

修改后：

```text
Dear Alex,

Could you share the monthly rent, billing period and included services for 100 Test Street?

We are enquiring about renting 100 Test Street for our tenant company.

We need a separate, independent commercial office environment, not a shared/coworking office. Can full, separate water and electricity bills be provided specifically for the premises?

What is the total monthly rent in USD, and would a one-month deposit with monthly rent payments be acceptable? We are flexible on lease length.

Thank you for your time.
```

### 预算超限（标准风格）

修改前：

```text
Hello,

The quoted rent is outside our budget. Could you offer a total monthly rent below US$5,000?
```

修改后：

```text
Hello,

The quoted rent of USD 6000 per month is above our budget. Could you reduce the total monthly rent to below US$5,000?
```

### 预算超限（正式风格）

修改前：

```text
Hello,

The quoted rent is outside our budget. Could you offer a total monthly rent below US$5,000?
```

修改后：

```text
Dear Sir or Madam,

The quoted rent of USD 6000 per month is above our budget. Could you reduce the total monthly rent to below US$5,000?
```

### 预算超限（口语简短风格）

修改前：

```text
Hello,

The quoted rent is outside our budget. Could you offer a total monthly rent below US$5,000?
```

修改后：

```text
Hi,

We can only consider rent below US$5,000 per month. Could you confirm whether that is workable?
```

### 预算口径不明（标准风格）

修改前：

```text
Hello,

Could you confirm the total monthly rent in USD for the entire office? We can only consider rent below US$5,000 per month.
```

修改后：

```text
Hello,

Could you confirm the rent for the office in USD per month, rather than a per-area or annual figure? We can only consider rent below US$5,000 per month. Could you confirm whether that is workable?
```

### 租赁流程超预算追问（正式风格）

修改前：

```text
Hello,

Thank you for the details. Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.

Kind regards,
```

修改后：

```text
Dear Sir or Madam,

Our budget stays below US$5,000 a month. Could you let us know if the owner can meet that?
```

### 租赁流程超预算追问（标准风格）

修改前：

```text
Hello,

Thank you for the details. Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.

Kind regards,
```

修改后：

```text
Hello,

Would you consider a total monthly rent of no more than USD 5,000 for the whole premises?
```

### 澄清（正式风格）

修改前：

```text
Hello,

Thank you for your reply. Could you clarify which part of our rental inquiry your reply refers to and share the relevant details?

Kind regards,
```

修改后：

```text
Dear Sir or Madam,

Could you clarify the conflicting or incomplete details for this exact office before we move ahead with the application?
```

### 澄清（口语简短风格）

修改前：

```text
Hello,

Thank you for your reply. Could you clarify which part of our rental inquiry your reply refers to and share the relevant details?

Kind regards,
```

修改后：

```text
Hi,

Can you clear up the conflicting or missing details for this office before we proceed?
```

### 停止联系（正式风格）

修改前：

```text
Hello,

Understood. We will not contact you further.
```

修改后：

```text
Dear Sir or Madam,

Understood. We will not contact you again about the office, and we will not send further emails.
```

### 停止联系（口语简短风格）

修改前：

```text
Hello,

Understood. We will not contact you further.
```

修改后：

```text
Hi,

Noted. We will not contact you again by email about the office.
```

### 账单询问（正式风格）

修改前：

```text
Hello,

Thanks for the details.

Can full, separate water and electricity bills be issued for this office?

Kind regards,
```

修改后：

```text
Dear Sir or Madam,

We would prefer separate bills in our company's name for the office. Is that possible for water?
```

### 账单询问（口语简短风格）

修改前：

```text
Hello,

Thanks for the details.

Can full, separate water and electricity bills be issued for this office?

Kind regards,
```

修改后：

```text
Hi,

Can full, separate water and electricity bills be issued for the office?
```

### 门口公司名视频（正式风格）

修改前：

```text
Hello,

Thanks for the details.

Would you print our company name, put it on the storefront door and include it in a video?

Kind regards,
```

修改后：

```text
Dear Sir or Madam,

Could you show our company name on an exterior door sign for the office in a short outdoor video?
```

### 室外视频（友好风格）

修改前：

```text
Hello,

Thanks for the details.

Would you print our company name, put it on the storefront door and include it in a video?

Kind regards,
```

修改后：

```text
Hi there,

Could you film the exterior of the office, including the street entrance?
```

### 代收信（正式风格）

修改前：

```text
Hello,

Thanks for the details.

Could you receive letters addressed to our tenant company at this premises on our behalf?

Kind regards,
```

修改后：

```text
Dear Sir or Madam,

Would you be able to accept mail for our tenant company at the office?
```

### 代收信费用（友好风格）

修改前：

```text
Hello,

Thanks for the details.

Could you receive letters addressed to our tenant company at this premises on our behalf?

Kind regards,
```

修改后：

```text
Hi there,

Is mail handling for the office free, or is there a monthly fee?
```

### 等待（口语简短风格）

修改前：

```text
Hello,

Thanks for letting us know. We will wait for your update.

Kind regards,
```

修改后：

```text
Hi,

Thanks for the update on the office. We will wait for your reply.
```

### 被问是否自动助手（正式风格）

修改前：

```text
（旧固定模板未单独区分身份披露）
```

修改后：

```text
Dear Sir or Madam,

Yes, this is an automated assistant handling our rental enquiries about the office by email. We can continue discussing the rental terms here.

Could you break down the monthly cost for the office into base rent and any mandatory charges?
```

## 4. 仍存在的问题（如实说明）

1. 这些样例证明的是规则、风格和情境措辞在离线模板与校验层生效，不能据此宣称真实模型输出已经“像真人”。
2. 模型仍可能写出规则检查未覆盖的语义问题（如隐含承诺、答非所问）；当前护栏已增加答非所问陈述、重复问题、不同客套类型、隐含接受与转账措辞检查，但仍是规则/正则启发式，不是完整的语义证明。
3. `standard` 作为中性基准风格使用中性措辞；其余风格在 180 条情境库或按正式程度准备的风格变体中变化，政策类固定事实答复也已按正式程度风格化。没有专门场景表达的少数问项使用简短风格变体，而不是新增或突破 180 条场景库。
4. 情境表达中的占位符只从已知事实取值；缺值时会跳过该表达并使用安全兜底，不会编造金额、日期或承诺。
5. 生产环境没有真实流量可用于测量“真人感”命中率，本轮只提供离线对照与回归测试。
