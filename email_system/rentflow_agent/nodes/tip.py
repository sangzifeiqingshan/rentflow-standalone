"""Compensation limits and offer validation used by the current supervisor."""

from ..styles import DEFAULT_STYLE, reply_greeting, style_variant


TOTAL_TIP_LIMIT = 1000

# Openers that keep the compensation offer from reading like the same template
# for every customer; the core offer sentence stays identical.
COMPENSATION_OPENERS = (
    "Thank you for letting us know.",
    "Got it, thanks for telling us.",
    "Thanks for flagging that.",
    "Understood, thanks for the heads-up.",
)


def ensure_compensation_offer(decision, state, statuses, remaining):
    """把模型识别出的首次拒绝落实为一次有偿提议。"""
    if decision["action"] == "handoff":
        return
    previous = state.get("statuses", {})
    tasks = {
        "bills": ("tip_bills", "prepare redacted copies of the bills"),
        "video": ("tip_video", "record a short video walkthrough"),
        "door_sign_video": ("tip_video", "print our company name, put it on the storefront door, and film it"),
    }
    offers = []
    for update in decision["updates"]:
        item = update["item"]
        if item not in tasks or update["value"] not in ("declined", "hesitant", "fee_requested"):
            continue
        if not update["evidence"] or update["evidence"] not in state["incoming_message"]:
            continue
        tip, _ = tasks[item]
        if previous.get(item) == "completed" or statuses.get(tip) == "completed" or statuses.get(item) == "blocked":
            continue
        if previous.get(tip) == "in_progress":
            if update["value"] == "declined":
                raise ValueError("对方已拒绝有偿方案，停止协商")
            continue
        if remaining <= 0:
            raise ValueError("补偿额度已用完")
        if item not in offers:
            offers.append(item)
            statuses[item] = statuses[tip] = "in_progress"

    if not offers:
        return
    work = " and ".join(tasks[item][1] for item in offers)
    fee = "total fee for this work" if len(offers) > 1 else "fee"
    opener = style_variant(state.get("style_id", DEFAULT_STYLE), COMPENSATION_OPENERS, "compensation")
    decision.update(
        action="ask", audience="customer",
        reply=(
            f"{reply_greeting(state.get('style_id', DEFAULT_STYLE))}\n\n"
            f"{opener} We can compensate you for the time "
            f"it takes to {work}.\n\nWould you be open to that arrangement? "
            f"If so, what {fee} would you consider reasonable?\n\nKind regards,"
        ),
    )
