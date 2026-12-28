"""Generate the scenario/style report with before/after email samples.

Read-only preview: no network, SMTP or database access.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from email_system.rentflow_agent import scenario_library as lib
from email_system.rentflow_agent.rent_budget import budget_reply
from email_system.rentflow_agent.scenario_library import scenario_reply
from email_system.rentflow_agent.service import opening_for_mail
from email_system.rentflow_agent.styles import MERGED_STYLES, canonical_style_ids, style_ids

VALUES = {
    "address": "100 Test Street", "office": "100 Test Street",
    "rent": "USD 6,000 per month", "budget": "USD 5,000", "target": "4,800",
    "offer": "4,800", "currency": "USD", "period": "month", "amount": "4,800",
    "scope": "the whole office", "included": "the agreed services", "charges": "utilities",
    "area": "1,200 sq ft", "topic": "the monthly rent", "other_topic": "the utility bills",
    "option_a": "the quoted rent", "option_b": "the service fee",
    "statement": "the rent is negotiable", "interpretation": "the rent can be reduced",
    "detail": "the monthly rent", "item": "rent", "status": "confirmed",
    "condition": "the rent includes utilities", "detail_a": "the rent", "detail_b": "the bills",
    "name": "utilities", "service": "the filming service", "tenant": "Company B",
    "guarantor": "Company A", "old_term": "two months' deposit", "new_term": "one month's deposit",
    "deposit": "one month's rent", "utility": "water", "fee": "USD 50 per month",
    "limit": "4,900", "service_a": "the indoor video", "service_b": "the outdoor video",
    "document": "the water bill", "document_received": "the water bill",
    "document_missing": "the electricity bill", "field": "the service address",
    "wrong_address": "10 Other Road", "correct_address": "100 Test Street",
    "broker_name": "Alex", "date": "Friday",
}
ACTIVE = ("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed",
          "identity_not_asked")

BEFORE = {
    "budget_over": "Hello,\n\nThe quoted rent is outside our budget. Could you offer a total monthly rent below US$5,000?",
    "budget_unclear": "Hello,\n\nCould you confirm the total monthly rent in USD for the entire office? We can only consider rent below US$5,000 per month.",
    "clarify": "Hello,\n\nThank you for your reply. Could you clarify which part of our rental inquiry your reply refers to and share the relevant details?\n\nKind regards,",
    "courtesy": "Hello,\n\nThank you for your kind message.\n\nKind regards,",
    "stop": "Hello,\n\nUnderstood. We will not contact you further.",
    "bills": "Hello,\n\nThanks for the details.\n\nCan full, separate water and electricity bills be issued for this office?\n\nKind regards,",
    "video": "Hello,\n\nThanks for the details.\n\nWould you print our company name, put it on the storefront door and include it in a video?\n\nKind regards,",
    "mail": "Hello,\n\nThanks for the details.\n\nCould you receive letters addressed to our tenant company at this premises on our behalf?\n\nKind regards,",
    "counteroffer": "Hello,\n\nThank you for the details. Could you reduce the total monthly rent, including mandatory property charges, to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.\n\nKind regards,",
    "waiting": "Hello,\n\nThanks for letting us know. We will wait for your update.\n\nKind regards,",
}


def after_samples():
    return {
        "opening_standard": opening_for_mail({
            "personalize_opening": True, "style_id": "standard",
            "records": [{"address": "100 Test Street", "agent_name": "Alex",
                         "price": "$3200/month", "area": "1200 sqft"}]})[1],
        "opening_formal": opening_for_mail({
            "personalize_opening": True, "style_id": "formal",
            "records": [{"address": "100 Test Street", "agent_name": "Alex",
                         "price": "$3200/month", "area": "1200 sqft"}]})[1],
        "budget_over_standard": budget_reply("over_budget", "standard", {"quote": 6000}),
        "budget_over_formal": budget_reply("over_budget", "formal", {"quote": 6000}),
        "budget_over_casual": budget_reply("over_budget", "casual_short", {"quote": 6000}),
        "budget_unclear_standard": budget_reply("unclear", "standard", {"quote": "2.70/PSF"}),
        "clarify_formal": scenario_reply(
            "formal", "clarification", intent="clarify", stage="clarification",
            active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
            values=VALUES, salt="clarify"),
        "clarify_casual": scenario_reply(
            "casual_short", "clarification", intent="clarify", stage="clarification",
            active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
            values=VALUES, salt="clarify"),
        "stop_formal": scenario_reply(
            "formal", "hold_refuse_stop", intent="stop_contact", stage="hold_refuse_stop",
            active=("stop_contact",), values=VALUES, salt="stop_contact"),
        "stop_casual": scenario_reply(
            "casual_short", "hold_refuse_stop", intent="stop_contact", stage="hold_refuse_stop",
            active=("stop_contact",), values=VALUES, salt="stop_contact"),
        "bills_formal": scenario_reply(
            "formal", "bills", intent="bills_question", stage="bills",
            active=ACTIVE, values=VALUES, salt="bills_question"),
        "bills_casual": scenario_reply(
            "casual_short", "bills", intent="bills_question", stage="bills",
            active=ACTIVE, values=VALUES, salt="bills_question"),
        "video_formal": scenario_reply(
            "formal", "video", intent="door_sign_question", stage="video",
            active=ACTIVE, values=VALUES, salt="video_door_sign"),
        "video_friendly": scenario_reply(
            "friendly", "video", intent="video_question", stage="video",
            active=ACTIVE, values=VALUES, salt="video_outdoor"),
        "mail_formal": scenario_reply(
            "formal", "mail_service", intent="mail_question", stage="mail_service",
            active=ACTIVE, values=VALUES, salt="mail_receive"),
        "mail_friendly": scenario_reply(
            "friendly", "mail_service", intent="mail_fee_question", stage="mail_service",
            active=ACTIVE, values=VALUES, salt="mail_fee"),
        "counteroffer_formal": scenario_reply(
            "formal", "counteroffer", intent="counteroffer", stage="counteroffer",
            active=ACTIVE, values=VALUES, salt="counter_rent",
            exclude=("filming", "receiving letters", "fee")),
        "counteroffer_standard": scenario_reply(
            "standard", "counteroffer", intent="counteroffer", stage="counteroffer",
            active=ACTIVE, values=VALUES, salt="counter_rent",
            exclude=("filming", "receiving letters", "fee")),
        "waiting_casual": scenario_reply(
            "casual_short", "hold_refuse_stop", intent="wait", stage="hold_refuse_stop",
            active=ACTIVE, values=VALUES, salt="wait_update"),
        "identity_formal": scenario_reply(
            "formal", "hold_refuse_stop", intent="identity_check", stage="inquiry",
            active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
            values=VALUES, salt="identity"),
    }


def build_report():
    lines = ["# 场景表达与风格合并报告", ""]
    lines.append("本报告由 `tools/scenario_preview.py` 生成，全程离线，不发真实邮件。")
    lines.append("")
    lines.append("## 1. 规模与结构")
    lines.append("")
    lines.append(f"- 保留风格 ID：{len(style_ids())} 个；合并实际效果重复的风格后，有效风格 {len(canonical_style_ids())} 个。")
    lines.append(f"- 场景表达总数：{len(lib.SCENARIO_EXPRESSIONS)} 条，覆盖 {len(lib.CATEGORY_COUNTS)} 类。")
    lines.append("")
    lines.append("| 类别 | 数量 |")
    lines.append("| --- | ---: |")
    for category, count in lib.CATEGORY_COUNTS.items():
        lines.append(f"| {lib.CATEGORY_LABELS[category]} (`{category}`) | {count} |")
    lines.append("")
    lines.append("### 合并的重复风格")
    lines.append("")
    lines.append("| 保留 ID（别名） | 合并到 |")
    lines.append("| --- | --- |")
    for alias, canonical in MERGED_STYLES.items():
        lines.append(f"| `{alias}` | `{canonical}` |")
    lines.append("")
    lines.append("30 个旧 ID 仍可解析（历史会话和外部键不会失效），但别名共享规范风格的问候语、开头、要求段落、主题和情境表达。")
    lines.append("")
    lines.append("## 2. 每条表达的配置")
    lines.append("")
    lines.append("每条表达均声明：`intents`（适用意图）、`formality`（正式/中性/口语）、`stages`（适用阶段）、"
                 "`prohibited`（禁止场景）、`fields`（可替换字段）。"
                 "示例：")
    sample = lib.SCENARIO_EXPRESSIONS[40]
    lines.append("")
    lines.append("```json")
    lines.append(json_dumps(sample))
    lines.append("```")
    lines.append("")
    lines.append("## 3. 修改前后样例")
    lines.append("")
    samples = after_samples()
    pairs = [
        ("预算超限（标准风格）", BEFORE["budget_over"], samples["budget_over_standard"]),
        ("预算超限（正式风格）", BEFORE["budget_over"], samples["budget_over_formal"]),
        ("预算超限（口语简短风格）", BEFORE["budget_over"], samples["budget_over_casual"]),
        ("预算口径不明（标准风格）", BEFORE["budget_unclear"], samples["budget_unclear_standard"]),
        ("澄清（正式风格）", BEFORE["clarify"], samples["clarify_formal"]),
        ("澄清（口语简短风格）", BEFORE["clarify"], samples["clarify_casual"]),
        ("停止联系（正式风格）", BEFORE["stop"], samples["stop_formal"]),
        ("停止联系（口语简短风格）", BEFORE["stop"], samples["stop_casual"]),
        ("账单询问（正式风格）", BEFORE["bills"], samples["bills_formal"]),
        ("账单询问（口语简短风格）", BEFORE["bills"], samples["bills_casual"]),
        ("门口公司名视频（正式风格）", BEFORE["video"], samples["video_formal"]),
        ("视频询问（友好风格）", BEFORE["video"], samples["video_friendly"]),
        ("代收信（正式风格）", BEFORE["mail"], samples["mail_formal"]),
        ("代收信费用（友好风格）", BEFORE["mail"], samples["mail_friendly"]),
        ("还价（正式风格）", BEFORE["counteroffer"], samples["counteroffer_formal"]),
        ("还价（标准风格）", BEFORE["counteroffer"], samples["counteroffer_standard"]),
        ("等待（口语简短风格）", BEFORE["waiting"], samples["waiting_casual"]),
        ("被问是否自动助手（正式风格）", "（旧固定模板未单独区分身份披露）", samples["identity_formal"]),
    ]
    for title, before, after in pairs:
        lines.append(f"### {title}")
        lines.append("")
        lines.append("修改前：")
        lines.append("")
        lines.append("```text")
        lines.append(before)
        lines.append("```")
        lines.append("")
        lines.append("修改后：")
        lines.append("")
        lines.append("```text")
        lines.append(after)
        lines.append("```")
        lines.append("")
    lines.append("## 4. 仍存在的问题（如实说明）")
    lines.append("")
    lines.append("1. 这些样例证明的是规则、风格和情境措辞在离线模板与校验层生效，不能据此宣称真实模型输出已经“像真人”。")
    lines.append("2. 模型仍可能写出规则检查未覆盖的语义问题（如隐含承诺、答非所问）；当前护栏是保守的规则/正则检查，不是完整的语义证明。")
    lines.append("3. 固定模板的默认 `standard` 文案在部分流程中保留为规范写法，以兼容现有线程与业务断言；其他风格通过同一情境库变化。")
    lines.append("4. 情境表达仍是可选参考句，真实回复质量取决于模型是否按已知事实正确填充占位符；填不出的字段会被拒绝渲染。")
    lines.append("5. 生产环境没有真实流量可用于测量“真人感”命中率，本轮只提供离线对照与回归测试。")
    lines.append("")
    return "\n".join(lines)


def json_dumps(value):
    import json
    return json.dumps(value, ensure_ascii=False, indent=2)


def main():
    report = build_report()
    target = Path(__file__).resolve().parents[1] / "docs" / "scenario_style_report.md"
    target.write_text(report, encoding="utf-8")
    print(report)
    print(f"\n已写入 {target}")


if __name__ == "__main__":
    main()
