"""Opening email requirements and wording used by the current RentFlow service."""

from ..styles import get_style


# Every style states the same requirements in its own wording. All variants must
# keep the required phrases ("$5,000 USD", "official business address",
# "occasionally", "not shared with other tenants", "desk and chair",
# "not for residential use") because tests and the inquiry text depend on them.
REQUIREMENT_PARAGRAPHS = {
    "standard": (
        "We are looking for an office space for our exclusive use, not shared with other tenants. "
        "The space would serve as our company's official business address, and we would be on-site "
        "occasionally. Our budget is below $5,000 USD a month, and we would need a desk and chair; "
        "it is for office use only, not for residential use."
    ),
    "formal": (
        "Our company is looking for an office space for its exclusive use, not shared with other "
        "tenants. The premises would serve as our company's official business address, and we would "
        "be present occasionally. Our budget is below $5,000 USD a month. We would require a desk "
        "and chair, and the space is intended for office use only, not for residential use."
    ),
    "concise": (
        "Own use only, not shared with other tenants. It would be our company's official business "
        "address, and we would visit occasionally. Budget below $5,000 USD a month. We need a desk "
        "and chair, and it is office use only, not for residential use."
    ),
    "detailed": (
        "We are looking for a space for our exclusive use, not shared with other tenants, because "
        "we need an office for our company. It would be our company's official business address, and "
        "we would be on-site occasionally rather than every day. Our budget must stay below $5,000 USD a "
        "month, and we would need a desk and chair. The space is for office use only, not for "
        "residential use."
    ),
    "friendly": (
        "We are after an office for our own team, not shared with other tenants. It would be our "
        "company's official business address, and we would stop by occasionally. We can go below "
        "$5,000 USD a month and would need a desk and chair. Office use only, not for residential use."
    ),
    "enthusiastic": (
        "We would love an office we can use exclusively, not shared with other tenants. It would be "
        "our company's official business address, and we would be there occasionally. Our monthly budget must stay below "
        "$5,000 USD, and a desk and chair would be ideal. It is for office use only, not "
        "for residential use."
    ),
    "reserved": (
        "The space would be for our exclusive use, not shared with other tenants. It would serve as "
        "our company's official business address, and we would be there occasionally. Our budget is "
        "below $5,000 USD a month. A desk and chair are required, and the use is office only, not for "
        "residential use."
    ),
    "polite_request": (
        "If possible, we are looking for a space for our own use, not shared with other tenants. We "
        "would also ask that it can serve as our company's official business address, and we would be "
        "on-site occasionally. Our budget is below $5,000 USD a month, and we would ask for a desk and "
        "chair. It is for office use only, not for residential use."
    ),
    "direct_question": (
        "We need it for our own use, not shared with other tenants. It would be our company's "
        "official business address and we would be there occasionally. Our budget is below $5,000 USD "
        "a month, and a desk and chair should be included. Office use only, not for residential use."
    ),
    "grateful": (
        "We are looking for a space for our own use, not shared with other tenants, and we are glad "
        "you listed it. It would be our company's official business address, and we would be there "
        "occasionally. Our budget is below $5,000 USD a month, and a desk and chair would work well. "
        "It is for office use only, not for residential use."
    ),
    "context_first": (
        "Our company is arranging a lease for a nearby office, so we need a space for our own use, "
        "not shared with other tenants. It would serve as our company's official business address, "
        "and we would be on-site occasionally. Our budget is below $5,000 USD a month, and we would "
        "need a desk and chair. It is for office use only, not for residential use."
    ),
    "casual_short": (
        "We need the place for our own use only, not shared with other tenants. It would be our "
        "company's official business address and we would be there occasionally. Budget is below "
        "$5,000 USD a month, and we need a desk and chair. Office use only, not for residential use."
    ),
    "warm_personal": (
        "We'd love an office we can call our own, not shared with other tenants. It would be our "
        "company's official business address, and we'd be there occasionally. Our budget sits below "
        "$5,000 USD a month, and we'd need a desk and chair. It's for office use only, not for "
        "residential use."
    ),
    "brisk": (
        "Own use only, not shared with other tenants. It would serve as our company's official "
        "business address, and we'd be there occasionally. Budget is below $5,000 USD a month. We "
        "need a desk and chair, and it's office use only, not for residential use."
    ),
    "diplomatic": (
        "We are hoping to find an office for our own use, not shared with other tenants. It would "
        "need to serve as our company's official business address, and we would be there "
        "occasionally. Our budget is below $5,000 USD a month, and we would need a desk and chair. "
        "The space is for office use only, not for residential use."
    ),
    "plain_spoken": (
        "We need an office for ourselves, not shared with other tenants. It has to be our company's "
        "official business address, and we'll be there occasionally. Our budget is below $5,000 USD "
        "a month, and we need a desk and chair. Office use only, not for residential use."
    ),
    "upbeat": (
        "We're looking for an office to use on our own, not shared with other tenants. It would be "
        "our company's official business address, and we'd pop in occasionally. Our budget is below "
        "$5,000 USD a month, and a desk and chair would be great. It's for office use only, not for "
        "residential use."
    ),
    "steady_professional": (
        "We are seeking an office for our exclusive use, not shared with other tenants. The space "
        "would act as our company's official business address, and we would be on-site occasionally. "
        "Our budget is below $5,000 USD a month, and we require a desk and chair. It is for office "
        "use only, not for residential use."
    ),
    "neighborly": (
        "Looking for an office for our own use, not shared with other tenants. It would be our "
        "company's official business address, and we'd come by occasionally. Our budget is below "
        "$5,000 USD a month, and we need a desk and chair. Office use only, not for residential use."
    ),
    "thoughtful": (
        "We are looking for an office for our own use, not shared with other tenants, and we want to "
        "be clear about what we need. It would be our company's official business address, and we "
        "would be there occasionally. We need to keep the monthly cost below $5,000 USD, and we "
        "would need a desk and chair. It is for office use only, not for residential use."
    ),
    "no_frills": (
        "Own use only, not shared with other tenants. Our company's official business address. We'd "
        "be there occasionally. Budget below $5,000 USD a month. Need a desk and chair. Office use "
        "only, not for residential use."
    ),
    "narrative": (
        "We are comparing a few offices for our company, and we need one for our own use, not shared "
        "with other tenants. It would be our company's official business address, and we would be "
        "on-site occasionally. Our budget is below $5,000 USD a month, and we would need a desk and "
        "chair. The space is for office use only, not for residential use."
    ),
    "check_first": (
        "Before we go further, we want to confirm the space is for our own use, not shared with "
        "other tenants. It would be our company's official business address, and we would be there "
        "occasionally. Our budget is below $5,000 USD a month, and we would need a desk and chair. "
        "It is for office use only, not for residential use."
    ),
    "option_oriented": (
        "We could use the office for our own team, not shared with other tenants, if the terms line "
        "up. It would be our company's official business address, and we would be there "
        "occasionally. Our budget is below $5,000 USD a month, and we would need a desk and chair. "
        "It is for office use only, not for residential use."
    ),
    "punctual": (
        "We are moving fast on our office search and need a space for our own use, not shared with "
        "other tenants. It would be our company's official business address, and we would be there "
        "occasionally. Our budget is below $5,000 USD a month, and we need a desk and chair. It is "
        "for office use only, not for residential use."
    ),
    "calm_reassuring": (
        "No rush on our side, but we are looking for an office for our own use, not shared with "
        "other tenants. It would be our company's official business address, and we would be there "
        "occasionally. Our budget is below $5,000 USD a month, and we would need a desk and chair. "
        "It is for office use only, not for residential use."
    ),
    "playful_light": (
        "We need an office for our own use, not shared with other tenants, and we promise we are "
        "easy to work with. It would be our company's official business address, and we would drop "
        "by occasionally. Our budget is below $5,000 USD a month, and we would need a desk and "
        "chair. It is for office use only, not for residential use."
    ),
    "old_school": (
        "We seek premises for our exclusive use, not shared with other tenants. The office would "
        "serve as our company's official business address, and we would attend occasionally. Our "
        "budget remains below $5,000 USD a month, and we would require a desk and chair. The "
        "premises are for office use only, not for residential use."
    ),
    "team_voice": (
        "A few of us are handling our office search, and we need a space for our own use, not shared "
        "with other tenants. It would be our company's official business address, and we would be "
        "there occasionally. Our budget is below $5,000 USD a month, and we would need a desk and "
        "chair. It is for office use only, not for residential use."
    ),
    "decisive": (
        "We need an office for our exclusive use, not shared with other tenants. It will be our "
        "company's official business address, and we will be there occasionally. Our budget is "
        "below $5,000 USD a month, and we need a desk and chair. Office use only, not for "
        "residential use."
    ),
}


def ask_price(state: dict):
    return {"question": (
        "Hello,\n\n"
        + opening_requirements() + "\n\n"
        "If you have a property that fits these requirements, could you please share "
        "the address, monthly rent, and what the rent includes?\n\nThanks!"
    )}


def opening_requirements(style_id=None):
    """Requirements for standard and listing-specific opening emails, worded per style."""
    return REQUIREMENT_PARAGRAPHS.get(get_style(style_id)["id"], REQUIREMENT_PARAGRAPHS["standard"])
