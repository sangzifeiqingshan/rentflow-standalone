"""Generate the scenario/style report with before/after email samples.

Read-only preview: no network, SMTP or database access.  The "after" samples
are produced by the production wording functions with their real defaults, so
the report cannot silently diverge from the outgoing email path.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from email_system.rental_dialogue import process_turn
from email_system.rental_requirements import VERSION, opening, reply_for
from email_system.rentflow_agent import scenario_library as lib
from email_system.rentflow_agent.rent_budget import budget_reply
from email_system.rentflow_agent.scenario_library import enforce_scenario_safety
from email_system.rentflow_agent.styles import MERGED_STYLES, canonical_style_ids, style_ids

BEFORE = {
    "opening": "Hello,\n\nWe are enquiring about renting 100 Test Street for our tenant company. "
               "We need a separate, independent commercial office environment ... Kind regards,",
    "budget_over": "Hello,\n\nThe quoted rent is outside our budget. Could you offer a total monthly rent below US$5,000?",
    "budget_unclear": "Hello,\n\nCould you confirm the total monthly rent in USD for the entire office? "
                      "We can only consider rent below US$5,000 per month.",
    "clarify": "Hello,\n\nThank you for your reply. Could you clarify which part of our rental inquiry your reply refers to "
               "and share the relevant details?\n\nKind regards,",
    "stop": "Hello,\n\nUnderstood. We will not contact you further.",
    "bills": "Hello,\n\nThanks for the details.\n\nCan full, separate water and electricity bills be issued for this office?\n\nKind regards,",
    "video": "Hello,\n\nThanks for the details.\n\nWould you print our company name, put it on the storefront door and include it in a video?\n\nKind regards,",
    "mail": "Hello,\n\nThanks for the details.\n\nCould you receive letters addressed to our tenant company at this premises on our behalf?\n\nKind regards,",
    "counteroffer": "Hello,\n\nThank you for the details. Could you reduce the total monthly rent, including mandatory property charges, "
                    "to no more than USD 5,000? If not, please recommend another suitable independent office within this budget.\n\nKind regards,",
    "waiting": "Hello,\n\nThanks for letting us know. We will wait for your update.\n\nKind regards,",
    "identity": "（旧固定模板未单独区分身份披露）",
}

RECORD = {"address": "100 Test Street", "agent_name": "Alex"}


def _state(style_id, facts=None, **extra):
    state = {"style_id": style_id, "workflow_version": VERSION, "facts": facts or {},
             "intent": "business", "questions": []}
    state.update(extra)
    return state


def _rent_fact(amount=6000):
    return {"monthly_rent": {"value": {"amount": amount, "currency": "USD", "period": "month"},
                             "evidence": f"The rent is USD {amount} per month.",
                             "source_id": "current", "message_key": "m1"}}


def _clarify(style_id):
    raw = {"intent": "business", "updates": [{
        "field": "monthly_rent",
        "value": {"amount": 3000, "currency": "USD", "period": "month"},
        "source_id": "current", "evidence": "USD 3000 per month"}], "questions": []}
    _, _, out = process_turn(_state(style_id), raw, {"current": "The rent is around 3000."}, "m1", "TEST")
    return out["reply"]


def _waiting(style_id):
    _, _, out = process_turn(_state(style_id), {"intent": "wait", "updates": [], "questions": []},
                             {"current": "Please wait while I check."}, "m1", "TEST")
    return out["reply"]


def _stop(style_id):
    result = enforce_scenario_safety(
        {"action": "send_email", "reply": "Hello,\n\nUnderstood. We will not contact you further."},
        _state(style_id), "Please do not contact me again.", style_id)
    return result["reply"]


def _identity(style_id):
    return reply_for(_state(style_id, questions=["Is this an AI or a real person?"]),
                     {"status": "collecting", "next_fields": ["monthly_rent"]})


def after_samples():
    return {
        "opening_standard": opening(RECORD, "standard"),
        "opening_formal": opening(RECORD, "formal"),
        "budget_over_standard": budget_reply("over_budget", "standard", {"quote": 6000}),
        "budget_over_formal": budget_reply("over_budget", "formal", {"quote": 6000}),
        "budget_over_casual": budget_reply("over_budget", "casual_short", {"quote": 6000}),
        "budget_unclear_standard": budget_reply("unclear", "standard", {"quote": "2.70/PSF"}),
        "rental_over_formal": reply_for(_state("formal", _rent_fact()),
                                        {"status": "collecting", "next_fields": ["monthly_rent"]}),
        "rental_over_standard": reply_for(_state("standard", _rent_fact()),
                                          {"status": "collecting", "next_fields": ["monthly_rent"]}),
        "clarify_formal": _clarify("formal"),
        "clarify_casual": _clarify("casual_short"),
        "stop_formal": _stop("formal"),
        "stop_casual": _stop("casual_short"),
        "bills_formal": reply_for(_state("formal"), {"status": "collecting", "next_fields": ["independent_water_bill"]}),
        "bills_casual": reply_for(_state("casual_short"), {"status": "collecting", "next_fields": ["independent_water_bill"]}),
        "video_formal": reply_for(_state("formal"), {"status": "collecting", "next_fields": ["door_sign_video"]}),
        "video_friendly": reply_for(_state("friendly"), {"status": "collecting", "next_fields": ["exterior_video"]}),
        "mail_formal": reply_for(_state("formal"), {"status": "collecting", "next_fields": ["mail_receiving"]}),
        "mail_friendly": reply_for(_state("friendly"), {"status": "collecting", "next_fields": ["mail_fee"]}),
        "waiting_casual": _waiting("casual_short"),
        "identity_formal": _identity("formal"),
    }


def build_report():
    lines = ["# 场景表达与风格合并报告", ""]
    lines.append("本报告由 `tools/scenario_preview.py` 生成，全程离线，不发真实邮件。")
    lines.append("“修改后”样例直接调用生产措辞函数和默认取值，不使用报告专用的占位符数据。")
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
                 "`prohibited`（禁止场景）、`fields`（可替换字段）。示例：")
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
        ("首次询盘开场（标准风格）", BEFORE["opening"], samples["opening_standard"]),
        ("首次询盘开场（正式风格）", BEFORE["opening"], samples["opening_formal"]),
        ("预算超限（标准风格）", BEFORE["budget_over"], samples["budget_over_standard"]),
        ("预算超限（正式风格）", BEFORE["budget_over"], samples["budget_over_formal"]),
        ("预算超限（口语简短风格）", BEFORE["budget_over"], samples["budget_over_casual"]),
        ("预算口径不明（标准风格）", BEFORE["budget_unclear"], samples["budget_unclear_standard"]),
        ("租赁流程超预算追问（正式风格）", BEFORE["counteroffer"], samples["rental_over_formal"]),
        ("租赁流程超预算追问（标准风格）", BEFORE["counteroffer"], samples["rental_over_standard"]),
        ("澄清（正式风格）", BEFORE["clarify"], samples["clarify_formal"]),
        ("澄清（口语简短风格）", BEFORE["clarify"], samples["clarify_casual"]),
        ("停止联系（正式风格）", BEFORE["stop"], samples["stop_formal"]),
        ("停止联系（口语简短风格）", BEFORE["stop"], samples["stop_casual"]),
        ("账单询问（正式风格）", BEFORE["bills"], samples["bills_formal"]),
        ("账单询问（口语简短风格）", BEFORE["bills"], samples["bills_casual"]),
        ("门口公司名视频（正式风格）", BEFORE["video"], samples["video_formal"]),
        ("室外视频（友好风格）", BEFORE["video"], samples["video_friendly"]),
        ("代收信（正式风格）", BEFORE["mail"], samples["mail_formal"]),
        ("代收信费用（友好风格）", BEFORE["mail"], samples["mail_friendly"]),
        ("等待（口语简短风格）", BEFORE["waiting"], samples["waiting_casual"]),
        ("被问是否自动助手（正式风格）", BEFORE["identity"], samples["identity_formal"]),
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
    lines.append("2. 模型仍可能写出规则检查未覆盖的语义问题（如隐含承诺、答非所问）；当前护栏已增加答非所问陈述、重复问题、不同客套类型、隐含接受与转账措辞检查，但仍是规则/正则启发式，不是完整的语义证明。")
    lines.append("3. `standard` 作为中性基准风格使用中性措辞；其余风格在 180 条情境库或按正式程度准备的风格变体中变化，政策类固定事实答复也已按正式程度风格化。没有专门场景表达的少数问项使用简短风格变体，而不是新增或突破 180 条场景库。")
    lines.append("4. 情境表达中的占位符只从已知事实取值；缺值时会跳过该表达并使用安全兜底，不会编造金额、日期或承诺。")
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
