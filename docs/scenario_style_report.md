# 场景表达与风格合并报告

本报告由 `tools/scenario_preview.py` 生成，全程离线，不发真实邮件。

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

Could you clarify whether your reply refers to the monthly rent or to the utility bills?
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

Just so we follow you, do you mean the quoted rent or the service fee?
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

Understood. We will not contact you again about 100 Test Street, and we will not send further emails.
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

Noted. We will not contact you again by email about 100 Test Street.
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

Could you confirm whether the bills for 100 Test Street cover the whole office and not just a share?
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

Is waste collection for 100 Test Street billed separately, and can you provide that bill?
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

Would you print our company name on a sign, place it outside at the entrance of 100 Test Street, and film it from outdoors?
```

### 视频询问（友好风格）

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

Can you also record a short outdoor video showing the entrance and surroundings of 100 Test Street?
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

After a letter arrives at 100 Test Street, could you photograph it and email us the photos?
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

Is mail handling for 100 Test Street free, or is there a monthly fee?
```

### 还价（正式风格）

修改前：

```text
Hello,

Thank you for the details. Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.

Kind regards,
```

修改后：

```text
Dear Sir or Madam,

We cannot go above 4,900 USD per month for the whole office at 100 Test Street.
```

### 还价（标准风格）

修改前：

```text
Hello,

Thank you for the details. Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.

Kind regards,
```

修改后：

```text
Hello,

We can meet you at 4,800 USD per month, provided the whole office is included for 100 Test Street.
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

No rush on 100 Test Street. Please get back to us when you have the details.
```

### 被问是否自动助手（正式风格）

修改前：

```text
（旧固定模板未单独区分身份披露）
```

修改后：

```text
Dear Sir or Madam,

Yes, this is an automated assistant handling our rental enquiries about 100 Test Street by email. We can continue discussing the rental terms here.
```

## 4. 仍存在的问题（如实说明）

1. 这些样例证明的是规则、风格和情境措辞在离线模板与校验层生效，不能据此宣称真实模型输出已经“像真人”。
2. 模型仍可能写出规则检查未覆盖的语义问题（如隐含承诺、答非所问）；当前护栏是保守的规则/正则检查，不是完整的语义证明。
3. 固定模板的默认 `standard` 文案在部分流程中保留为规范写法，以兼容现有线程与业务断言；其他风格通过同一情境库变化。
4. 情境表达仍是可选参考句，真实回复质量取决于模型是否按已知事实正确填充占位符；填不出的字段会被拒绝渲染。
5. 生产环境没有真实流量可用于测量“真人感”命中率，本轮只提供离线对照与回归测试。
