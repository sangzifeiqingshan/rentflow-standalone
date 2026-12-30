"""Scenario expression library for RentFlow customer emails.

The library holds 180 reviewed English expressions across 13 scenario categories.
An expression only changes wording: it never decides a business fact, amount,
item state, or commitment level.  Every entry declares:

* intents       - which customer-facing intents the expression can serve
* formality     - formal / neutral / casual
* stages        - communication stages where the wording fits
* prohibited    - situations where the expression must not be selected
* fields        - replaceable placeholders in the template

Selection is deterministic per canonical style and situation, so one contact
keeps a stable voice while the wording follows the current stage.  Rendering is
strict: every placeholder must be filled with a known value; callers must never
invent facts to fill a field.
"""

from __future__ import annotations

import re
import string
import zlib

HUMAN_HANDOFF_PROMISE = re.compile(r'\b(?:a person on our team|someone (?:on|from) our team|a human|our (?:colleague|staff|agent|team member))\b[^.!?\n]{0,80}\b(?:can|will|could)\s+(?:take over|call|contact|reach out)\b|\bour team\b[^.!?\n]{0,30}\b(?:can|will|could)\s+take over\b',re.I)


def strip_human_handoff_promises(reply):
    """Last-mile protection also for drafts queued by an earlier release."""
    if not HUMAN_HANDOFF_PROMISE.search(reply or ''):return reply
    greeting=_greeting_line(reply)
    sentences=[s for s in _sentences(_strip_greeting(reply)) if not HUMAN_HANDOFF_PROMISE.search(s)]
    body=' '.join(sentences).strip() or 'We handle this rental enquiry for our company by email. Please send the rental details here so we can continue in writing.'
    return (greeting+'\n\n' if greeting else '')+body

from .styles import (
    DEFAULT_STYLE,
    canonical_style_id,
    reply_greeting,
    style_formality,
)

TOTAL_EXPRESSIONS = 180

CATEGORY_COUNTS = {
    "inquiry": 12,
    "clarification": 12,
    "budget": 18,
    "rental_terms": 12,
    "bills": 14,
    "video": 14,
    "mail_service": 12,
    "counteroffer": 16,
    "application": 10,
    "supplement": 12,
    "broker_referral": 12,
    "hold_refuse_stop": 20,
    "payment_followup": 16,
}

CATEGORY_LABELS = {
    "inquiry": "询价开场",
    "clarification": "澄清确认",
    "budget": "报价与预算",
    "rental_terms": "出租意愿与担保",
    "bills": "账单与水电",
    "video": "视频与门牌",
    "mail_service": "代收信与服务费",
    "counteroffer": "还价与费用协商",
    "application": "申请与资料",
    "supplement": "补件与材料",
    "broker_referral": "经纪人推荐与替代房源",
    "hold_refuse_stop": "等待、拒绝与停止联系",
    "payment_followup": "付款、签约与跟进收尾",
}

FORMALITY_LEVELS = ("formal", "neutral", "casual")

# Communication stages used by the scenario layer.  They intentionally cover
# the full automatic flow rather than only the first inquiry.
STAGES = (
    "inquiry",
    "opening",
    "qualification",
    "clarification",
    "quote",
    "rental_terms",
    "bills",
    "video",
    "mail_service",
    "counteroffer",
    "negotiation",
    "application",
    "supplement",
    "broker_referral",
    "hold_refuse_stop",
    "acceptance",
    "payment",
    "signing",
    "followup",
    "closing",
)

# Commitment intents must stay separate (rule 9).  No expression mixes them.
COMMITMENT_INTENTS = (
    "accept_quote",
    "accept_terms",
    "signing_complete",
    "payment_complete",
)

# Active-scenario flags used when filtering expressions.  An expression is
# excluded when any flag in the active situation appears in its prohibited list.
ACTIVE_SCENARIOS = (
    "stop_contact",
    "not_explicit_stop_request",
    "identity_not_asked",
    "over_budget",
    "acceptable_quote",
    "unverified_rent",
    "unconfirmed_rent",
    "unresolved_terms",
    "unauthorized_fee",
    "signing_not_confirmed",
    "payment_not_confirmed",
    "short_confirmation",
    "waiting",
    "courtesy_only",
    "completed_item",
    "no_alternatives_available",
    "application_not_submitted",
    "documents_not_sent",
    "already_accepted",
)

# Metadata rows: (text, intents, formality, stages, prohibited)
_CATEGORY_DATA = {
    "inquiry": (
        ("We are looking into {address} and would like to confirm whether it is available.",
         ("initial_inquiry", "availability"), "formal", ("inquiry", "opening"),
         ("known_availability", "existing_application")),
        ("Could you confirm the total monthly rent for {address} and what it includes?",
         ("initial_inquiry", "rent_question"), "formal", ("inquiry", "opening"),
         ("known_rent", "known_inclusions", "short_confirmation")),
        ("We saw {address} listed at {rent}. Is the space still available at that rate?",
         ("initial_inquiry", "availability", "rent_question"), "neutral", ("inquiry", "opening"),
         ("known_availability", "known_rent", "unconfirmed_rent")),
        ("Is {address} still on the market, and what is the all-in monthly rent?",
         ("initial_inquiry", "availability", "rent_question"), "neutral", ("inquiry", "opening"),
         ("known_availability", "known_rent")),
        ("We are comparing a few offices and would like to ask about {address}.",
         ("initial_inquiry", "availability"), "formal", ("inquiry", "opening"),
         ("existing_application", "known_availability")),
        ("Quick question about {address}: is it available, and what does the rent cover?",
         ("initial_inquiry", "availability", "rent_question"), "casual", ("inquiry", "opening"),
         ("known_availability", "known_inclusions")),
        ("Could you share the monthly rent, billing period and included services for {address}?",
         ("initial_inquiry", "rent_question"), "formal", ("inquiry", "opening"),
         ("known_rent", "known_inclusions")),
        ("We are interested in {address}. Could you confirm availability and the current asking rent?",
         ("initial_inquiry", "availability", "rent_question"), "neutral", ("inquiry", "opening"),
         ("known_availability", "known_rent")),
        ("Is {address} available as a separate office, and what is the total monthly cost?",
         ("initial_inquiry", "availability", "rent_question"), "formal", ("inquiry", "opening"),
         ("known_availability", "known_rent", "shared_office_confirmed")),
        ("Is {address} still available, and what is the monthly rent in USD?",
         ("initial_inquiry", "availability", "rent_question"), "casual", ("inquiry", "opening"),
         ("known_availability", "known_rent")),
        ("We would like to check whether {address} is available and whether the quoted rent is monthly.",
         ("initial_inquiry", "availability", "rent_question"), "formal", ("inquiry", "opening"),
         ("known_availability", "known_rent")),
        ("Could you confirm availability for {address} and whether {area} is the size of the space on offer?",
         ("initial_inquiry", "availability", "area_question"), "neutral", ("inquiry", "opening"),
         ("known_availability", "known_area")),
    ),
    "clarification": (
        ("Could you clarify whether your reply refers to {topic} or to {other_topic}?",
         ("clarify", "ask_question"), "formal", ("clarification",),
         ("parrot_whole_message", "already_confirmed")),
        ("Just so we follow you, do you mean {option_a} or {option_b}?",
         ("clarify", "ask_question"), "casual", ("clarification",),
         ("already_confirmed",)),
        ("When you say {statement}, do you mean {interpretation}?",
         ("clarify", "confirm"), "neutral", ("clarification",),
         ("parrot_whole_message", "already_confirmed")),
        ("Could you confirm which office your reply about {detail} refers to?",
         ("clarify", "ask_question"), "formal", ("clarification",),
         ("single_office_known",)),
        ("Do you mean the {item} is {status}, or only that it may be possible later?",
         ("clarify", "confirm"), "neutral", ("clarification",),
         ("already_confirmed",)),
        ("Could you confirm the currency and billing period for {amount}?",
         ("clarify", "ask_question"), "formal", ("clarification",),
         ("known_currency_period",)),
        ("Is {amount} the total monthly rent for the whole office, or a per-area rate?",
         ("clarify", "confirm"), "neutral", ("clarification", "quote"),
         ("known_rent",)),
        ("Could you confirm whether {condition} applies to this office?",
         ("clarify", "ask_question"), "formal", ("clarification",),
         ("already_confirmed",)),
        ("Which detail is still unclear: {detail_a} or {detail_b}?",
         ("clarify", "ask_question"), "casual", ("clarification",),
         ("already_confirmed",)),
        ("Could you point to the specific {item} your answer covers?",
         ("clarify", "ask_question"), "neutral", ("clarification",),
         ("already_confirmed",)),
        ("Do you mean {name} is included in the rent, or charged separately?",
         ("clarify", "confirm"), "casual", ("clarification",),
         ("known_inclusions",)),
        ("Could you confirm the exact amount, currency and billing cycle for {service}?",
         ("clarify", "ask_question"), "formal", ("clarification", "counteroffer"),
         ("known_fee_terms",)),
    ),
    "budget": (
        ("Our total monthly rent budget is no more than {budget} for the whole office.",
         ("budget_question_answer", "quote_provided"), "neutral", ("inquiry", "quote", "qualification"),
         ("unprompted_budget_disclosure", "over_budget")),
        ("We can consider a total monthly rent below {budget}.",
         ("budget_question_answer", "quote_provided"), "formal", ("inquiry", "quote", "qualification"),
         ("unprompted_budget_disclosure", "over_budget")),
        ("The quoted rent of {rent} is above our budget. Could you reduce the total monthly rent to below {budget}?",
         ("quote_negotiation", "counteroffer"), "formal", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote", "unknown_rent")),
        ("Is there room to bring the monthly rent down from {rent} to {target} {currency} or less?",
         ("quote_negotiation", "counteroffer"), "neutral", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote", "unknown_rent", "offer_over_budget")),
        ("Our budget is {budget} per month, and the rent needs to include {included}.",
         ("budget_question_answer", "quote_provided"), "neutral", ("inquiry", "quote"),
         ("unprompted_budget_disclosure", "unknown_inclusions")),
        ("Could you confirm whether {rent} is the total monthly rent for the entire office?",
         ("quote_question", "clarify"), "formal", ("quote", "qualification"),
         ("known_rent_total",)),
        ("We cannot accept {rent} as a total monthly rent. Is a lower rate below {budget} possible?",
         ("quote_negotiation", "counteroffer"), "formal", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote", "unknown_rent")),
        ("If the rent is {rent}, it is outside our range. What lower monthly figure could you offer?",
         ("quote_negotiation", "counteroffer"), "casual", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote", "unknown_rent")),
        ("We can proceed at {rent} if that covers the whole office and {scope}.",
         ("quote_acceptance", "accept_quote"), "neutral", ("quote", "acceptance"),
         ("over_budget", "unverified_rent", "unconfirmed_rent", "unknown_scope", "accept_terms")),
        ("Does the quoted rent of {rent} include {charges}, or are they billed separately?",
         ("quote_question", "clarify"), "formal", ("quote", "qualification"),
         ("known_inclusions",)),
        ("Could you break down the monthly cost for {office} into base rent and any mandatory charges?",
         ("quote_question", "clarify"), "neutral", ("quote", "qualification"),
         ("already_itemized",)),
        ("We can only consider rent below {budget} per month. Could you confirm whether that is workable?",
         ("quote_negotiation", "counteroffer"), "formal", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote", "already_accepted")),
        ("Would a monthly rent of {offer} {currency} work for the whole space, with {scope} included?",
         ("quote_negotiation", "counteroffer"), "neutral", ("quote", "counteroffer", "negotiation"),
         ("offer_over_budget", "unknown_scope", "unconfirmed_offer")),
        ("The rate looks higher than we can go. Is there a lower monthly total, ideally under {budget}?",
         ("quote_negotiation", "counteroffer"), "casual", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote",)),
        ("We are comparing total monthly costs for {office}. Is {rent} inclusive of {charges}?",
         ("quote_question", "clarify"), "neutral", ("quote", "qualification"),
         ("known_inclusions",)),
        ("Could you confirm the rent for {office} in USD per month, rather than a per-area or annual figure?",
         ("quote_question", "clarify"), "formal", ("quote", "qualification"),
         ("known_rent",)),
        ("Our budget stays below {budget} a month. Could you let us know if the owner can meet that?",
         ("quote_negotiation", "counteroffer"), "formal", ("quote", "counteroffer", "negotiation"),
         ("acceptable_quote", "already_agreed")),
        ("We accept the quoted total monthly rent of {rent} for the whole office.",
         ("accept_quote",), "neutral", ("quote", "acceptance"),
         ("over_budget", "unverified_rent", "unconfirmed_rent", "accept_terms", "signing_complete", "payment_complete")),
    ),
    "rental_terms": (
        ("Are you willing to rent {address} to us on these terms?",
         ("rental_question",), "formal", ("rental_terms", "qualification"),
         ("already_confirmed", "unresolved_terms")),
        ("Would you be open to renting {address} to our company?",
         ("rental_question",), "neutral", ("rental_terms", "qualification"),
         ("already_confirmed",)),
        ("Can you confirm that {address} is available to rent?",
         ("rental_question", "availability"), "formal", ("rental_terms", "qualification"),
         ("already_confirmed", "known_availability")),
        ("Could you confirm whether {tenant} can be the tenant with {guarantor} as guarantor?",
         ("guarantee_question",), "formal", ("rental_terms", "qualification"),
         ("already_confirmed",)),
        ("Would a guarantee from {guarantor} work for you on {address}?",
         ("guarantee_question",), "formal", ("rental_terms", "qualification"),
         ("already_confirmed",)),
        ("Would a guarantee from {guarantor} on behalf of {tenant} work for {address}?",
         ("guarantee_question",), "neutral", ("rental_terms", "qualification"),
         ("already_confirmed",)),
        ("Could you confirm whether a permitted sublease is available for {address}?",
         ("rental_question", "sublease_question"), "formal", ("rental_terms", "qualification"),
         ("already_confirmed",)),
        ("We can accept the rental terms for {address} as discussed, provided the monthly rent stays below {budget}.",
         ("accept_terms",), "formal", ("rental_terms", "acceptance"),
         ("over_budget", "unresolved_terms", "quote_not_accepted", "signing_complete", "payment_complete")),
        ("We accept the lease terms you outlined for {address}.",
         ("accept_terms",), "neutral", ("rental_terms", "acceptance"),
         ("unresolved_terms", "quote_not_accepted", "signing_complete", "payment_complete")),
        ("The terms for {address} changed from {old_term} to {new_term}. We can work with the new terms.",
         ("terms_change",), "neutral", ("rental_terms", "negotiation"),
         ("no_change",)),
        ("We noticed the deposit for {address} changed to {deposit}. Could you confirm whether the rent terms stay the same?",
         ("terms_change", "ask_question"), "formal", ("rental_terms", "negotiation"),
         ("no_change",)),
        ("Could you confirm the deposit and payment schedule you require for {office}?",
         ("rental_question", "ask_question"), "neutral", ("rental_terms", "qualification"),
         ("already_confirmed",)),
    ),
    "bills": (
        ("Can full, separate water and electricity bills be issued for {office}?",
         ("bills_question",), "formal", ("bills", "qualification"),
         ("already_confirmed",)),
        ("Could you confirm whether the water bill for {address} is in the landlord's name or the tenant's name?",
         ("bills_question", "clarify"), "formal", ("bills", "qualification"),
         ("already_confirmed",)),
        ("Would the utility bills for {address} be issued in our company's name?",
         ("bills_question",), "neutral", ("bills", "qualification"),
         ("already_confirmed",)),
        ("Are the water and electricity bills for {office} separate for this unit, rather than shared with the building?",
         ("bills_question", "clarify"), "formal", ("bills", "qualification"),
         ("already_confirmed",)),
        ("Could you send a recent water bill for {address}?",
         ("bills_request", "supplement"), "neutral", ("bills", "supplement"),
         ("already_received",)),
        ("We have the water bill for {address}. Could you also send the electricity bill for the same period?",
         ("supplement", "bills_request"), "neutral", ("supplement", "bills"),
         ("already_received", "no_missing_item")),
        ("Could you share the internet bill for {office} as well?",
         ("supplement", "bills_request"), "casual", ("supplement", "bills"),
         ("already_received",)),
        ("Is waste collection for {address} billed separately, and can you provide that bill?",
         ("bills_question", "bills_request"), "neutral", ("bills", "qualification"),
         ("already_confirmed", "already_received")),
        ("Which utility bills for {office} are included in the rent, and which are separate?",
         ("bills_question", "clarify"), "neutral", ("bills", "qualification"),
         ("already_itemized",)),
        ("The bill you sent is for {wrong_address}. Could you send the bill for {correct_address}?",
         ("supplement", "bills_request"), "formal", ("supplement",),
         ("correct_document",)),
        ("We could not read the account holder and billing period on the bill for {office}. Could you resend a clearer copy?",
         ("supplement",), "formal", ("supplement",),
         ("readable_document",)),
        ("We would prefer separate bills in our company's name for {office}. Is that possible for {utility}?",
         ("bills_question",), "formal", ("bills", "qualification"),
         ("already_confirmed", "not_possible")),
        ("We can arrange the utility bills for {address} in our company's name. Could you confirm the account details needed?",
         ("bills_submitted", "ask_question"), "neutral", ("bills", "qualification"),
         ("not_possible", "already_completed")),
        ("Could you confirm whether the bills for {office} cover the whole office and not just a share?",
         ("bills_question", "clarify"), "formal", ("bills", "qualification"),
         ("already_confirmed",)),
    ),
    "video": (
        ("Could you record a short indoor walkthrough video of {office}?",
         ("video_question",), "formal", ("video", "qualification"),
         ("already_confirmed",)),
        ("Would you film the interior of {office} as it is now?",
         ("video_question",), "neutral", ("video", "qualification"),
         ("already_confirmed",)),
        ("Can you also record a short outdoor video showing the entrance and surroundings of {address}?",
         ("video_question", "supplement"), "formal", ("video", "supplement", "qualification"),
         ("already_confirmed", "already_received")),
        ("Could you film the exterior of {address}, including the street entrance?",
         ("video_question",), "neutral", ("video", "qualification"),
         ("already_confirmed",)),
        ("Would you print our company name on a sign, place it outside at the entrance of {address}, and film it from outdoors?",
         ("door_sign_question",), "formal", ("video", "qualification"),
         ("door_sign_already_confirmed", "indoor_sign_only")),
        ("Could you show our company name on an exterior door sign for {address} in a short outdoor video?",
         ("door_sign_question",), "neutral", ("video", "qualification"),
         ("door_sign_already_confirmed", "indoor_sign_only")),
        ("We received the indoor video of {office}. Could you also send the outdoor video?",
         ("supplement", "video_question"), "neutral", ("supplement", "video"),
         ("already_received",)),
        ("The video of {office} does not clearly show the entrance. Could you reshoot that part?",
         ("supplement",), "formal", ("supplement", "video"),
         ("clear_video_received",)),
        ("Could you confirm whether the outdoor clip of {address} shows both the exterior and the company-name sign?",
         ("video_question", "clarify"), "formal", ("video", "supplement"),
         ("already_confirmed",)),
        ("We can compensate you for the time it takes to record the video of {office}. What amount, currency and billing basis would you consider?",
         ("video_refused", "negotiation"), "neutral", ("video", "counteroffer"),
         ("compensation_already_agreed", "already_confirmed")),
        ("Would a combined outdoor clip for {address} showing the exterior and our company-name sign work?",
         ("video_question", "clarify"), "neutral", ("video", "qualification"),
         ("separate_clips_required", "already_confirmed")),
        ("Could you confirm the fee for {office} covers all requested videos and is charged once?",
         ("video_fee_question", "clarify"), "formal", ("video", "counteroffer"),
         ("fee_already_confirmed",)),
        ("We have the video of {office}, thank you. No further filming is needed for now.",
         ("video_submitted", "confirm"), "casual", ("video", "closing"),
         ("still_missing_video",)),
        ("We can film the indoor and outdoor videos for {address}. Could you confirm the exact scope you need?",
         ("video_submitted", "ask_question"), "neutral", ("video", "qualification"),
         ("not_agreed",)),
    ),
    "mail_service": (
        ("Could you receive letters addressed to our company at {address}?",
         ("mail_question",), "formal", ("mail_service", "qualification"),
         ("already_confirmed",)),
        ("Would you be able to accept mail for our tenant company at {address}?",
         ("mail_question",), "neutral", ("mail_service", "qualification"),
         ("already_confirmed",)),
        ("After a letter arrives at {address}, could you photograph it and email us the photos?",
         ("mail_question",), "formal", ("mail_service", "qualification"),
         ("already_confirmed",)),
        ("What would receiving letters and sending photos cost per month for {office}?",
         ("mail_fee_question",), "neutral", ("mail_service", "qualification"),
         ("fee_already_confirmed",)),
        ("Is mail handling for {office} free, or is there a monthly fee?",
         ("mail_fee_question",), "casual", ("mail_service", "qualification"),
         ("fee_already_confirmed",)),
        ("Does {fee} cover both receiving letters and sending photos for {office}?",
         ("mail_fee_question", "clarify"), "formal", ("mail_service", "counteroffer"),
         ("fee_scope_known",)),
        ("Is the mail fee for {office} charged per letter or as a fixed monthly amount?",
         ("mail_fee_question", "clarify"), "neutral", ("mail_service", "counteroffer"),
         ("billing_basis_known",)),
        ("Could you confirm the currency and billing period for the mail service fee for {office}?",
         ("mail_fee_question", "clarify"), "formal", ("mail_service", "counteroffer"),
         ("known_fee_terms",)),
        ("We can compensate you for receiving letters and photographing them at {address}. Could you confirm the scope and fee?",
         ("mail_refused", "negotiation"), "neutral", ("mail_service", "counteroffer"),
         ("fee_already_agreed",)),
        ("Could we agree on {fee} for receiving company letters and sending photos at {address}, with no per-letter charge?",
         ("counteroffer", "mail_fee_question"), "formal", ("counteroffer", "mail_service"),
         ("fee_over_authorized_limit", "fee_not_authorized")),
        ("We do not need mail handling for {office} after all. Please remove that item from the quote.",
         ("mail_refused", "withdraw_request"), "neutral", ("mail_service", "closing"),
         ("mail_already_used",)),
        ("Could you confirm whether the mail service at {address} covers only letters, or parcels too?",
         ("mail_question", "clarify"), "formal", ("mail_service", "qualification"),
         ("scope_already_confirmed",)),
    ),
    "counteroffer": (
        ("Could you lower the total monthly rent for the whole office at {office} to {offer} {currency} per {period}?",
         ("negotiate", "counteroffer"), "formal", ("counteroffer", "negotiation", "quote"),
         ("offer_over_budget", "offer_not_authorized", "unknown_scope", "acceptable_quote")),
        ("We would like to propose {amount} {currency} per {period} for {scope} at {office}.",
         ("negotiate", "counteroffer"), "formal", ("counteroffer", "negotiation"),
         ("offer_over_budget", "scope_unclear", "unauthorized_fee", "offer_not_authorized")),
        ("Would you accept {amount} {currency} per {period} to cover {scope} at {office}?",
         ("negotiate", "counteroffer"), "neutral", ("counteroffer", "negotiation"),
         ("offer_over_budget", "scope_unclear", "offer_not_authorized")),
        ("Our offer for {office} is {amount} {currency} per {period}, including {scope}.",
         ("negotiate", "counteroffer"), "neutral", ("counteroffer", "negotiation"),
         ("offer_over_budget", "scope_unclear", "unknown_inclusions", "offer_not_authorized")),
        ("Could you reduce the one-time filming fee for {office} to {amount} {currency} for {scope}?",
         ("negotiate", "counteroffer"), "formal", ("counteroffer", "negotiation", "video"),
         ("fee_over_authorized_limit", "scope_unclear", "fee_not_authorized")),
        ("We can offer {amount} {currency} per month for receiving letters and sending photos at {office}.",
         ("negotiate", "counteroffer"), "formal", ("counteroffer", "negotiation", "mail_service"),
         ("fee_over_authorized_limit", "scope_unclear", "fee_not_authorized")),
        ("Is {amount} {currency} per {period} workable for the full scope we discussed for {office}?",
         ("negotiate", "counteroffer"), "neutral", ("counteroffer", "negotiation"),
         ("offer_over_budget", "scope_unclear", "offer_not_authorized")),
        ("We can meet you at {amount} {currency} per {period}, provided {scope} is included for {office}.",
         ("negotiate", "counteroffer"), "neutral", ("counteroffer", "negotiation"),
         ("offer_over_budget", "scope_unclear", "offer_not_authorized")),
        ("The fee you quoted for {office} is higher than we can approve. Could you offer a lower amount for the same scope?",
         ("negotiate", "counteroffer"), "formal", ("counteroffer", "negotiation"),
         ("within_authorized_limit",)),
        ("Could you clarify whether {amount} {currency} for {office} is per month or one time?",
         ("negotiate", "clarify"), "formal", ("counteroffer", "negotiation"),
         ("billing_basis_known",)),
        ("Which services for {office} does the {amount} {currency} fee include?",
         ("negotiate", "clarify"), "neutral", ("counteroffer", "negotiation"),
         ("scope_known",)),
        ("We accept the fee of {amount} {currency} per {period} for {scope} at {office}.",
         ("accept_quote",), "neutral", ("counteroffer", "acceptance"),
         ("fee_over_authorized_limit", "scope_unclear", "fee_not_authorized", "accept_terms", "signing_complete", "payment_complete")),
        ("We accept the revised total monthly rent of {amount} {currency} for {office}.",
         ("accept_quote",), "formal", ("counteroffer", "acceptance"),
         ("over_budget", "unverified_rent", "unconfirmed_rent", "accept_terms", "signing_complete", "payment_complete")),
        ("Thanks for lowering the rent for {office} to {amount} {currency} per month. That works for us.",
         ("accept_quote",), "casual", ("counteroffer", "acceptance"),
         ("over_budget", "unverified_rent", "unconfirmed_rent", "accept_terms", "signing_complete", "payment_complete")),
        ("We cannot go above {limit} {currency} per {period} for {scope} at {office}.",
         ("negotiate", "counteroffer"), "formal", ("counteroffer", "negotiation"),
         ("offer_over_budget", "scope_unclear", "limit_not_authorized", "fee_over_authorized_limit")),
        ("Could you combine {service_a} and {service_b} for {office} into one clear total instead of separate fees?",
         ("negotiate", "clarify"), "formal", ("counteroffer", "negotiation"),
         ("already_combined",)),
    ),
    "application": (
        ("The conditions for {address} look workable. Could you send the rental application form and document checklist?",
         ("application_request",), "formal", ("application",),
         ("application_already_submitted",)),
        ("Please send the lease application instructions and the list of required company documents for {address}.",
         ("application_request",), "formal", ("application",),
         ("application_already_submitted",)),
        ("We are ready to apply for {address}. What information and documents do you need from our company?",
         ("application_request",), "neutral", ("application",),
         ("application_already_submitted",)),
        ("Could you confirm the application process and expected timeline for {address}?",
         ("application_request", "ask_question"), "formal", ("application",),
         ("timeline_known", "application_already_submitted")),
        ("Can we submit the application for {address} under our company name?",
         ("application_request", "ask_question"), "neutral", ("application",),
         ("company_name_known", "application_already_submitted")),
        ("We can provide company registration and signatory documents for {address}. What else is required?",
         ("application_submit", "ask_question"), "neutral", ("application",),
         ("documents_complete", "application_already_submitted")),
        ("Could you confirm whether there is an application fee for {address} before we submit?",
         ("application_request", "ask_question"), "formal", ("application",),
         ("fee_already_confirmed", "unauthorized_fee")),
        ("Please send the draft lease and any service agreement for {address} for review.",
         ("application_request",), "formal", ("application",),
         ("lease_already_received",)),
        ("We have submitted the application information for {address}. Could you confirm receipt?",
         ("application_submit", "confirm"), "neutral", ("application", "followup"),
         ("not_submitted", "claim_receipt_unverified")),
        ("What are the next steps after the application for {address} is received?",
         ("application_request", "ask_question"), "neutral", ("application", "followup"),
         ("already_explained", "application_already_submitted")),
    ),
    "supplement": (
        ("Could you resend {document} for {address} in a readable format?",
         ("supplement", "document_missing"), "neutral", ("supplement", "application"),
         ("document_received_ok",)),
        ("The copy of {document} for {address} is missing {field}. Could you send a complete copy?",
         ("supplement", "document_missing"), "formal", ("supplement", "application"),
         ("complete_document",)),
        ("We received {document_received} for {address}, but {document_missing} is still missing.",
         ("supplement", "document_missing"), "neutral", ("supplement", "application"),
         ("all_received",)),
        ("Could you send {document} for {address}? The copy we received is for another property.",
         ("supplement", "document_missing"), "formal", ("supplement", "application"),
         ("same_property",)),
        ("Please provide {document} for {address} showing the account holder and service address.",
         ("supplement", "document_missing"), "formal", ("supplement", "bills", "application"),
         ("already_provided",)),
        ("Could you confirm which items for {address} are still outstanding from our application?",
         ("supplement", "ask_question"), "formal", ("supplement", "application", "followup"),
         ("all_received",)),
        ("We have attached the missing {document} for {address}. Please confirm receipt.",
         ("supplement", "confirm"), "neutral", ("supplement", "application"),
         ("already_received", "claim_verified")),
        ("Could you send the remaining {document} for {address} by email?",
         ("supplement", "document_missing"), "casual", ("supplement", "application"),
         ("all_received",)),
        ("The file for {document} about {address} could not be opened. Could you upload it again?",
         ("supplement", "document_missing"), "casual", ("supplement", "application"),
         ("file_readable",)),
        ("Could you confirm whether {document} is required for the application for {address}?",
         ("supplement", "ask_question"), "formal", ("supplement", "application"),
         ("requirement_known",)),
        ("We can provide {document} for {address} once you confirm the exact format required.",
         ("supplement", "ask_question"), "formal", ("supplement", "application"),
         ("format_known",)),
        ("Please confirm whether the documents we sent for {address} are complete or if anything else is needed.",
         ("supplement", "ask_question"), "formal", ("supplement", "application", "followup"),
         ("already_confirmed_complete",)),
    ),
    "broker_referral": (
        ("Do you have another available office that fits our requirements for {budget}?",
         ("ask_referral", "alternative_property"), "formal", ("broker_referral", "inquiry", "followup"),
         ("no_alternatives_available",)),
        ("Could you recommend an alternative independent office within {budget} per month?",
         ("ask_referral", "alternative_property"), "formal", ("broker_referral", "followup"),
         ("no_alternatives_available",)),
        ("If {address} is not available, could you suggest another suitable space?",
         ("ask_referral", "alternative_property"), "neutral", ("broker_referral", "inquiry"),
         ("property_available",)),
        ("We are working with a broker who represents several landlords. Could you share suitable options for {budget}?",
         ("broker_intro", "ask_referral"), "formal", ("broker_referral", "inquiry"),
         ("no_broker_context", "no_alternatives_available")),
        ("Our broker, {broker_name}, may contact you about {address}. Please let us know if that is convenient.",
         ("broker_intro",), "formal", ("broker_referral", "inquiry"),
         ("broker_already_known",)),
        ("Could you confirm whether you work with tenant brokers for {address}?",
         ("broker_intro", "ask_question"), "formal", ("broker_referral", "inquiry"),
         ("broker_already_known",)),
        ("Do you have other offices with separate water and electricity bills below {budget} per month?",
         ("ask_referral", "alternative_property"), "formal", ("broker_referral", "followup"),
         ("no_alternatives_available",)),
        ("If {address} is no longer available, what other properties do you represent?",
         ("ask_referral", "alternative_property"), "neutral", ("broker_referral", "followup"),
         ("property_available",)),
        ("Could you send details of other suitable offices near {address}, including address and monthly rent?",
         ("ask_referral", "alternative_property"), "formal", ("broker_referral", "followup"),
         ("no_current_area", "no_alternatives_available")),
        ("We are open to another office near {address} if it meets the same requirements.",
         ("alternative_property",), "neutral", ("broker_referral", "followup"),
         ("no_current_area",)),
        ("Could you refer us to a colleague who handles other available offices like {address}?",
         ("ask_referral",), "casual", ("broker_referral", "followup"),
         ("no_alternatives_available",)),
        ("Thanks, we will keep your other listings in mind. Could you confirm which one near {address} is still available?",
         ("alternative_property", "confirm"), "neutral", ("broker_referral", "followup"),
         ("none_available",)),
    ),
    "hold_refuse_stop": (
        ("Thanks for the update on {address}. We will wait for your reply.",
         ("wait",), "casual", ("hold_refuse_stop", "followup", "closing"),
         ("waiting", "immediate_followup_required")),
        ("We will wait until {date} and check back after that if we have not heard from you about {address}.",
         ("wait",), "neutral", ("hold_refuse_stop", "followup"),
         ("waiting", "immediate_followup_required")),
        ("No rush on {address}. Please get back to us when you have the details.",
         ("wait",), "casual", ("hold_refuse_stop", "followup"),
         ("urgent",)),
        ("Understood. We will pause here until you confirm the details for {address}.",
         ("wait",), "neutral", ("hold_refuse_stop", "followup"),
         ("waiting",)),
        ("Thanks for letting us know about {address}. We can wait for your update.",
         ("wait",), "casual", ("hold_refuse_stop", "followup"),
         ("urgent",)),
        ("That does not meet our requirements for {address}, so we will pass on this office.",
         ("refuse",), "formal", ("hold_refuse_stop", "closing"),
         ("accept_terms", "still_negotiating")),
        ("We are not interested in {address}. Thank you for your time.",
         ("refuse",), "neutral", ("hold_refuse_stop", "closing"),
         ("still_negotiating",)),
        ("We cannot proceed on these terms for {address}. Could you offer a suitable alternative?",
         ("refuse", "ask_referral"), "formal", ("hold_refuse_stop", "broker_referral"),
         ("accept_terms", "no_alternative_request")),
        ("Understood. We will not contact you again about {address}, and we will not send further emails.",
         ("stop_contact",), "formal", ("hold_refuse_stop",),
         ("not_explicit_stop_request",)),
        ("Understood. We will not contact you further about {address}.",
         ("stop_contact",), "neutral", ("hold_refuse_stop",),
         ("not_explicit_stop_request",)),
        ("We will not contact you again by email about {address}.",
         ("stop_contact",), "formal", ("hold_refuse_stop",),
         ("not_explicit_stop_request",)),
        ("Thanks for the note about {address}. Have a good week.",
         ("courtesy",), "casual", ("hold_refuse_stop", "closing"),
         ("new_question_required",)),
        ("You are welcome. Let us know if anything changes with {address}.",
         ("courtesy",), "casual", ("hold_refuse_stop", "closing"),
         ("new_question_required",)),
        ("Thanks for the clarification about {address}. That is helpful.",
         ("courtesy", "confirm"), "neutral", ("hold_refuse_stop", "closing"),
         ("new_question_required",)),
        ("We handle this rental enquiry for our company by email. Please send the rental terms and any questions about {address} here so we can continue in writing.",
         ("identity_check",), "formal", ("hold_refuse_stop", "inquiry"),
         ("identity_not_asked", "claim_human")),
        ("We're handling this rental enquiry for our company by email. Send the rental terms and any questions about {address} here and we can keep going in writing.",
         ("identity_check",), "casual", ("hold_refuse_stop", "inquiry"),
         ("identity_not_asked", "claim_human")),
        ("We are not able to continue with {address}, but we appreciate your help.",
         ("refuse",), "formal", ("hold_refuse_stop", "closing"),
         ("still_negotiating",)),
        ("Please give us a little time to review the terms for {address} before we respond.",
         ("wait",), "neutral", ("hold_refuse_stop", "followup"),
         ("urgent",)),
        ("We will get back to you by {date} with our decision on {address}.",
         ("wait",), "formal", ("hold_refuse_stop", "followup"),
         ("no_date_known",)),
        ("Noted. We will not contact you again by email about {address}.",
         ("stop_contact",), "formal", ("hold_refuse_stop",),
         ("not_explicit_stop_request",)),
    ),
    "payment_followup": (
        ("Could you share the rent payment link or another accepted payment method for {address}?",
         ("payment_question",), "formal", ("payment",),
         ("payment_already_received",)),
        ("How should we pay the rent for {address}, and is it due before move-in?",
         ("payment_question",), "neutral", ("payment",),
         ("payment_already_received",)),
        ("Can you confirm whether the rent for {address} is paid monthly in advance?",
         ("payment_question", "clarify"), "formal", ("payment",),
         ("payment_already_received",)),
        ("Please send the payment instructions for the rent of {address} only, excluding any service fees.",
         ("payment_question",), "formal", ("payment",),
         ("payment_already_received", "mixed_fees")),
        ("We have received the rent payment link for {address}. Thank you.",
         ("confirm",), "neutral", ("payment", "closing"),
         ("link_not_received",)),
        ("The rent payment method for {address} is confirmed. What are the next steps?",
         ("follow_up",), "neutral", ("payment", "followup"),
         ("payment_not_confirmed",)),
        ("We have signed the lease for {address}.",
         ("signing_complete",), "formal", ("signing",),
         ("signing_not_confirmed", "acceptance_only")),
        ("The lease agreement for {address} has been signed by our company. Please confirm receipt.",
         ("signing_complete",), "formal", ("signing",),
         ("signing_not_confirmed", "acceptance_only")),
        ("We have completed the rent payment of {amount} {currency} for {address}. Please confirm receipt.",
         ("payment_complete",), "formal", ("payment",),
         ("payment_not_confirmed", "receipt_unverified", "acceptance_only")),
        ("The payment for {address} has been sent. Could you confirm when it is received?",
         ("payment_complete", "ask_question"), "neutral", ("payment",),
         ("payment_not_confirmed", "acceptance_only")),
        ("We have received your confirmation of the signed lease for {address}. Could you send the next steps?",
         ("signing_complete", "follow_up"), "formal", ("signing", "followup"),
         ("signing_not_confirmed",)),
        ("Could you confirm the move-in date and handover process for {address}?",
         ("follow_up", "ask_question"), "formal", ("followup", "closing"),
         ("date_not_agreed",)),
        ("We are following up on our application for {address}. Could you confirm whether anything is still outstanding?",
         ("follow_up", "ask_question"), "formal", ("followup",),
         ("application_not_submitted",)),
        ("Could you confirm receipt of the documents we sent for {address}?",
         ("follow_up", "ask_question"), "neutral", ("followup", "supplement"),
         ("documents_not_sent", "claim_verified")),
        ("Thanks for confirming the terms for {address}. We will wait for the lease documents.",
         ("follow_up", "wait"), "casual", ("followup", "closing"),
         ("no_date_known",)),
        ("Could you confirm whether the lease agreement for {address} is ready for signature?",
         ("follow_up", "ask_question"), "formal", ("followup", "signing"),
         ("signing_already_done",)),
    ),
}


def _placeholders(template):
    fields = []
    for _, field, spec, conversion in string.Formatter().parse(template):
        if field is None:
            continue
        if not field or spec or conversion:
            raise ValueError(f"unsupported template field in {template!r}")
        if field not in fields:
            fields.append(field)
    return tuple(fields)


def _build_expressions():
    expressions = []
    for category, rows in _CATEGORY_DATA.items():
        expected = CATEGORY_COUNTS[category]
        if len(rows) != expected:
            raise ValueError(f"{category}: expected {expected} expressions, got {len(rows)}")
        for index, (text, intents, formality, stages, prohibited) in enumerate(rows, 1):
            if formality not in FORMALITY_LEVELS:
                raise ValueError(f"{category}_{index:03d}: invalid formality")
            if not intents or not stages:
                raise ValueError(f"{category}_{index:03d}: intents and stages are required")
            if not prohibited:
                raise ValueError(f"{category}_{index:03d}: prohibited scenarios are required")
            fields = _placeholders(text)
            if not fields:
                raise ValueError(f"{category}_{index:03d}: at least one replaceable field is required")
            # Stop-contact expressions are only for an explicit stop request.
            # Every other expression is prohibited once stop contact is requested.
            blocked = list(dict.fromkeys(prohibited))
            if "stop_contact" in intents:
                if "normal_contact" not in blocked:
                    blocked.append("normal_contact")
                if "stop_contact" in blocked:
                    blocked.remove("stop_contact")
            else:
                if "stop_contact" not in blocked:
                    blocked.append("stop_contact")
            if "identity_check" in intents and "identity_not_asked" not in blocked:
                blocked.append("identity_not_asked")
            # Commitment families are mutually exclusive (rule 9).
            if any(intent in COMMITMENT_INTENTS for intent in intents):
                for other in COMMITMENT_INTENTS:
                    if other not in intents and other not in blocked:
                        blocked.append(other)
            expressions.append({
                "id": f"{category}_{index:03d}",
                "category": category,
                "text": text,
                "intents": tuple(intents),
                "formality": formality,
                "stages": tuple(stages),
                "prohibited": tuple(blocked),
                "fields": fields,
            })
    if len(expressions) != TOTAL_EXPRESSIONS:
        raise ValueError(f"expected {TOTAL_EXPRESSIONS} expressions, got {len(expressions)}")
    return tuple(expressions)


SCENARIO_EXPRESSIONS = _build_expressions()
_BY_ID = {item["id"]: item for item in SCENARIO_EXPRESSIONS}


def expression(expression_id):
    return _BY_ID[expression_id]


def expressions_for(category=None, *, intent=None, stage=None, formality=None,
                   active=(), categories=None, allowed_prohibited=()):
    """Return expressions matching the filters and not blocked by active scenarios.

    ``active`` contains the scenarios that are true right now.  An expression is
    excluded when its ``prohibited`` tuple contains any active scenario.  The
    ``allowed_prohibited`` escape hatch is only for diagnostics/tests.
    """
    active = set(active) - set(allowed_prohibited)
    if categories is not None:
        wanted_categories = set(categories)
    elif category is not None:
        wanted_categories = {category}
    else:
        wanted_categories = set(CATEGORY_COUNTS)
    result = []
    for item in SCENARIO_EXPRESSIONS:
        if item["category"] not in wanted_categories:
            continue
        if intent is not None and intent not in item["intents"]:
            continue
        if stage is not None and stage not in item["stages"]:
            continue
        if formality is not None and item["formality"] != formality:
            continue
        if active & set(item["prohibited"]):
            continue
        result.append(item)
    return tuple(result)


def render_expression(item, values=None, *, strict=True):
    """Fill an expression template from known values only."""
    if isinstance(item, str):
        item = _BY_ID[item]
    values = dict(values or {})
    missing = [field for field in item["fields"] if field not in values]
    if missing and strict:
        raise ValueError(f"{item['id']} missing values for fields: {', '.join(missing)}")
    rendered = item["text"]
    for field in item["fields"]:
        if field in values:
            rendered = rendered.replace("{" + field + "}", str(values[field]))
    if strict and ("{" in rendered or "}" in rendered):
        raise ValueError(f"{item['id']} left an unfilled placeholder")
    return " ".join(rendered.split())


def pick_expression(style_id=DEFAULT_STYLE, category=None, *, intent=None, stage=None,
                    formality=None, active=(), values=None, salt="", required=(),
                    avoid_ids=(), avoid_texts=(), categories=None, strict=True, exclude=()):
    """Deterministically pick one expression for a canonical style and situation."""
    style = canonical_style_id(style_id)
    candidates = list(expressions_for(
        category, intent=intent, stage=stage, formality=formality,
        active=active, categories=categories,
    ))
    if not candidates:
        return None
    if values is not None:
        values = dict(values)
        candidates = [item for item in candidates if all(field in values for field in item["fields"])]
        if not candidates:
            return None
    else:
        values = {}
    avoid_ids = set(avoid_ids)
    avoid_texts = {" ".join(str(text).split()).casefold() for text in avoid_texts}
    exclude = tuple(str(word).casefold() for word in exclude if str(word))
    if required or avoid_texts or avoid_ids or exclude:
        filtered = []
        for item in candidates:
            if item["id"] in avoid_ids:
                continue
            if any(field not in values for field in item["fields"]):
                continue
            text = render_expression(item, values, strict=False)
            if any(str(token).casefold() not in text.casefold() for token in required):
                continue
            if any(word in text.casefold() for word in exclude):
                continue
            if text.casefold() in avoid_texts:
                continue
            filtered.append(item)
        candidates = filtered
    if not candidates:
        return None
    key = "|".join((
        style, str(category or "any"), str(intent or ""), str(stage or ""),
        str(formality or ""), str(salt), ",".join(sorted(active)),
    ))
    start = zlib.crc32(key.encode("utf-8")) % len(candidates)
    ordered = candidates[start:] + candidates[:start]
    return ordered[0]


def scenario_sentence(style_id=DEFAULT_STYLE, category=None, *, intent=None, stage=None,
                      formality=None, active=(), values=None, salt="", required=(),
                      avoid_ids=(), avoid_texts=(), categories=None, exclude=()):
    """Pick and render one expression, or return an empty string when none fits."""
    chosen = pick_expression(
        style_id, category, intent=intent, stage=stage, formality=formality,
        active=active, values=values, salt=salt, required=required,
        avoid_ids=avoid_ids, avoid_texts=avoid_texts, categories=categories, exclude=exclude,
    )
    if chosen is None:
        return ""
    return render_expression(chosen, values)


def scenario_sentences(style_id=DEFAULT_STYLE, category=None, *, intent=None, stage=None,
                       formality=None, active=(), values=None, salt="", count=1,
                       required=(), avoid_ids=(), avoid_texts=(), categories=None, exclude=()):
    """Pick several distinct expressions for one situation."""
    picked, texts, ids = [], [], set(avoid_ids)
    for index in range(max(0, count)):
        item = pick_expression(
            style_id, category, intent=intent, stage=stage, formality=formality,
            active=active, values=dict(values or {}), salt=f"{salt}:{index}",
            required=required, avoid_ids=ids, avoid_texts=[*avoid_texts, *texts],
            categories=categories, exclude=exclude,
        )
        if item is None and formality is not None:
            item = pick_expression(
                style_id, category, intent=intent, stage=stage, formality=None,
                active=active, values=dict(values or {}), salt=f"{salt}:{index}",
                required=required, avoid_ids=ids, avoid_texts=[*avoid_texts, *texts],
                categories=categories, exclude=exclude,
            )
        if item is None:
            break
        rendered = render_expression(item, values)
        picked.append(item)
        texts.append(rendered)
        ids.add(item["id"])
    return tuple(texts)


def scenario_reply(style_id=DEFAULT_STYLE, category=None, *, intent=None, stage=None,
                   formality=None, active=(), values=None, salt="", required=(),
                   avoid_ids=(), avoid_texts=(), categories=None, greeting=True,
                   closing="", count=1, join=" ", exclude=()):
    """Compose a short customer reply from scenario expressions.

    The greeting always uses the style's canonical reply greeting.  No signature
    or ceremonial signoff is added here; callers may pass ``closing`` only when
    their channel expects one.
    """
    formality = formality or style_formality(style_id)
    texts = scenario_sentences(
        style_id, category, intent=intent, stage=stage, formality=formality,
        active=active, values=values, salt=salt, count=count, required=required,
        avoid_ids=avoid_ids, avoid_texts=avoid_texts, categories=categories, exclude=exclude,
    )
    body = join.join(text for text in texts if text).strip()
    if not body:
        return ""
    parts = []
    if greeting:
        parts.append(reply_greeting(style_id))
    parts.append(body)
    if closing:
        parts.append(closing)
    return "\n\n".join(parts)


def scenario_rule(style_id=DEFAULT_STYLE, *, stage=None, intent=None, formality=None,
                  active=(), values=None, limit=4, categories=None):
    """Prompt fragment offering a few situation-matched wording references.

    Expressions are references, never mandatory text.  Unknown fields are shown
    as placeholders so the model must fill them only from known facts.
    """
    style = canonical_style_id(style_id)
    formality = formality or style_formality(style)
    candidates = list(expressions_for(
        None, intent=intent, stage=stage, formality=formality, active=active,
        categories=categories,
    ))
    if not candidates:
        candidates = list(expressions_for(
            None, intent=intent, stage=stage, active=active, categories=categories,
        ))
    if not candidates:
        return ""
    key = f"{style}|{stage or ''}|{intent or ''}|{formality}"
    start = zlib.crc32(key.encode("utf-8")) % len(candidates)
    ordered = candidates[start:] + candidates[:start]
    lines = []
    for item in ordered[:max(0, limit)]:
        lines.append(
            f"- [{CATEGORY_LABELS[item['category']]} / {item['formality']} / "
            f"{'/'.join(item['intents'])}] {item['text']}"
        )
    if not lines:
        return ""
    return (
        "\n\n本轮情境表达参考（只影响措辞，不改变事实、金额、事项状态或下一步；"
        "下列表达只是可选句式，不要全部照抄，也不要连续两封使用同一条；"
        "占位符只能用已知事实填写，未知就不要使用该表达；每封只用 0 到 2 条礼貌或衔接表达）：\n"
        + "\n".join(lines)
    )


# ---------------------------------------------------------------------------
# Rule checking and deterministic safety helpers (rules 1-12)
# ---------------------------------------------------------------------------

SHORT_CONFIRMATIONS = frozenset({
    "yes", "no", "ok", "okay", "sure", "noted", "got it", "thanks", "thank you",
    "sounds good", "fine", "agreed", "confirmed", "understood", "可以", "好", "好的", "是", "行",
})

_PLEASANTRY_PATTERNS = (
    r"\bthanks\b", r"\bthank you\b", r"\bmuch appreciated\b", r"\bappreciate\b",
    r"\bsorry\b", r"\bapologies\b", r"\bplease\b", r"\bof course\b",
    r"\bhappy to\b", r"\bglad to\b", r"\bno worries\b", r"\byou(?:'| a)re welcome\b",
    r"\bsounds good\b", r"\bgreat\b", r"\bwonderful\b", r"\bexcited\b", r"\bdelighted\b",
)
# Rule 4 counts distinct politeness/connector types, so repeating "please" twice
# in a normal request does not by itself count as two separate pleasantries.
_PLEASANTRY_GROUPS = (
    ("thanks", r"\bthanks\b|\bthank you\b"),
    ("appreciation", r"\bmuch appreciated\b|\bappreciate\b"),
    ("apology", r"\bsorry\b|\bapologies\b"),
    ("please", r"\bplease\b"),
    ("reassurance", r"\bof course\b|\bno worries\b|\byou(?:'| a)re welcome\b"),
    ("warmth", r"\bhappy to\b|\bglad to\b|\bdelighted\b"),
    ("enthusiasm", r"\bsounds good\b|\bgreat\b|\bwonderful\b|\bexcited\b"),
)
_CONTENT_STOPWORDS = frozenset({
    "the", "and", "for", "are", "you", "your", "our", "we", "can", "could", "would", "will",
    "have", "has", "had", "this", "that", "these", "those", "with", "from", "about", "please",
    "thanks", "thank", "hello", "dear", "any", "what", "when", "where", "which", "who", "how",
    "does", "did", "is", "it", "its", "to", "of", "in", "on", "at", "be", "been", "or", "if",
    "not", "no", "yes", "still", "just", "let", "us", "know", "need", "want", "like", "get",
    "got", "message", "email", "also", "there", "their", "them", "they", "was", "were", "but",
    "all", "any", "some", "one", "two", "more", "most", "very", "into", "out", "up", "down",
    "here", "then", "than", "too", "only", "own", "same", "such", "nor", "off", "over", "under",
})


def _content_words(text):
    return {word for word in re.findall(r"[a-z0-9']+", str(text or "").casefold())
            if len(word) >= 3 and word not in _CONTENT_STOPWORDS}


# Topic synonym groups let a statement-only reply count as on-topic even when
# it uses a different word from the question ("What is the rent?" -> "It is
# USD 6,000 per month.").  This keeps rule 1 conservative: unrelated text is
# still flagged, but natural answers are not.
_ANSWER_TOPIC_GROUPS = (
    frozenset({"rent", "rental", "monthly", "month", "price", "pricing", "cost", "costs",
               "fee", "fees", "rate", "rates", "amount", "quote", "quoted", "usd", "dollar",
               "dollars", "deposit", "pay", "payment"}),
    frozenset({"included", "include", "includes", "including", "covered", "cover", "covers",
               "utilities", "utility", "bills", "bill", "water", "electricity", "internet",
               "wifi", "garbage", "trash"}),
    frozenset({"available", "availability", "vacant", "vacancy", "lease", "rent", "renting",
               "rental", "office", "space", "property"}),
    frozenset({"video", "videos", "filming", "film", "record", "recording", "walkthrough", "tour"}),
    frozenset({"mail", "letters", "letter", "mailing", "post", "packages", "package"}),
    frozenset({"viewing", "visit", "tour", "see", "show", "appointment", "schedule"}),
    frozenset({"sign", "signing", "signature", "contract", "agreement", "lease"}),
    frozenset({"guarantee", "guarantor", "guaranteeing", "deposit"}),
)
_MONEY_QUESTION_WORDS = frozenset({
    "rent", "rental", "monthly", "month", "price", "pricing", "cost", "costs", "fee",
    "fees", "rate", "rates", "amount", "quote", "quoted", "deposit", "much",
})
_MONEY_REPLY_RE = re.compile(
    r"(?:US\s*\$|\$|\b(?:USD|EUR|GBP|CAD|AUD)\b|\d[\d,]*(?:\.\d+)?\s*(?:dollars?|per\s+month|monthly|a\s+month))",
    re.I,
)


def _answers_topic(incoming_text, reply_body):
    """Whether a statement-only reply is plausibly on the asked topic."""
    incoming_words = _content_words(incoming_text)
    reply_words = _content_words(reply_body)
    if incoming_words & reply_words:
        return True
    for group in _ANSWER_TOPIC_GROUPS:
        if (incoming_words & group) and (reply_words & group):
            return True
    if (incoming_words & _MONEY_QUESTION_WORDS) and _MONEY_REPLY_RE.search(reply_body or ""):
        return True
    return False

_STOP_REQUEST = (
    r"\b(?:do not|don't|dont|never)\s+(?:contact|email|write|message|send)\b",
    r"\bstop\s+(?:contacting|emailing|sending|writing|messaging)\b",
    r"\bunsubscribe\b", r"\bremove me\b", r"\bno more emails\b", r"\bopt out\b",
    r"不要再联系", r"停止联系", r"停止发信", r"退订", r"不要发邮件",
)
_STOP_CONFIRMATION = (
    r"\b(?:will not|won't|wont|do not|don't)\s+(?:contact|email|write|message|send)\b",
    r"\bno further emails\b", r"\bstop(?:ped)? (?:emailing|contacting)\b", r"\bremoved you\b",
    r"不会再联系", r"不再联系", r"停止发信", r"不再发送",
)
_WAIT_REQUEST = (
    r"\bplease wait\b", r"\bget back to you\b", r"\blet me check\b", r"\bwill check\b",
    r"\bwill confirm\b", r"\bneed some time\b", r"请稍等", r"稍后回复", r"我确认后",
)
_IDENTITY_QUESTION = (
    r"\bare you (?:an? )?(?:ai|bot|robot|human|real person|automated)\b",
    r"\bis this (?:an? )?(?:ai|bot|automated|real person)\b",
    r"\bwho are you\b",
    r"\bwhat are you\b(?=\s*(?:\?|$|please\b))",
    r"\b(?:chatbot|automated assistant|automated email)\b",
    r"你是.{0,4}(?:ai|机器人|真人|自动|谁)",
)
_HUMAN_CLAIM = (
    r"\bi am (?:a )?(?:real )?(?:person|human)\b", r"\bi'm (?:a )?(?:real )?(?:person|human)\b",
    r"\bnot an? (?:bot|robot|ai|automated)\b", r"\bthis is a human\b",
    r"\bthis (?:email|message) is from a (?:real )?(?:person|human)\b",
    r"\b(?:written|sent) by a (?:real )?(?:person|human)\b",
)
# The sender must never introduce itself as an automated assistant/bot/AI.
_MACHINE_SELF_REFERENCE = (
    r"\bautomated\s+(?:email\s+)?assistant\b", r"\bautomated\s+assistant\b",
    r"\bemail\s+assistant\b", r"\b(?:ai|virtual)\s+assistant\b",
    r"\bautomated\s+(?:emails?|system|service|reply)\b", r"\bauto[- ]?reply\b",
    r"\b(?:chatbot|bot|robot)\b", r"自动(?:邮件)?助手", r"自动回复", r"机器人",
)
# Identity questions are answered as the company handling the rental enquiry.
_HANDLER_DISCLOSURE = (
    r"\bwe(?:'re| are)?\s+handl(?:e|ing)\b[^.\n]{0,80}\b(?:enquir\w*|inquir\w*|rental|company)\b",
    r"\bwe\b[^.\n]{0,60}\b(?:handle|handling)\b[^.\n]{0,60}\b(?:enquir\w*|inquir\w*|rental|company)\b",
    r"\bfor our company\b",
    r"\bon behalf of our company\b",
)
_VISIT_PLAN = (
    r"\b(?:we will|we plan to|we'd like to|we would like to|can we|let's)\s+"
    r"(?:visit|tour|come by|stop by|schedule a viewing)\b",
    r"\b(?:visit|viewing|tour)\s+(?:on|at|tomorrow|today|next week|this week)\b",
    r"\b(?:we|i)\s+(?:already\s+)?(?:visited|went to|stopped by|came by|toured)\b",
)
_NAMED_PLACE = (
    r"\b(?:we are located in|we are based in|our office is in|we are near|we are in the)\s+"
    r"([A-Z][\w.-]+(?:\s+[A-Z][\w.-]+)*)",
)
_OTHER_PROPERTY = (r"\b(?:another|other)\s+(?:property|properties|listing|listings|office|offices|space|spaces)\b",)
_URGENCY = (r"\b(?:as soon as possible|urgent|urgently|right away|immediately|time-sensitive|deadline is)\b",)

_ACCEPT_QUOTE = (
    r"\bwe accept\b[^.\n]{0,60}\b(?:quote|quoted|rent|rate|offer|fee|price)\b",
    r"\b(?:the )?rent works for us\b", r"\bwe agree to the (?:rent|monthly rent|quoted rent)\b",
    r"\bwe can proceed at\b[^.\n]{0,40}\b(?:rent|month|monthly)\b",
    r"\bthat works for us\b[^.\n]{0,40}\b(?:rent|quote|rate|fee)\b",
    r"\bwe(?:'ll| will) take (?:it|the (?:office|space|place|unit))\b",
    r"\bwe(?:'re| are) (?:happy|fine|okay|ok) (?:with|to (?:accept|proceed|pay))\b",
    r"\bwe(?:'ll| will) pay (?:the )?(?:rent|amount|price|fee)\b",
    r"\bwe agree to (?:the )?(?:price|offer|fee|amount|rate|rent|monthly rent|quoted rent)\b",
    r"\bwe(?:'d| would) like to accept\b",
    r"\b(?:let'?s|we(?:'ll| will)|we(?:'re| are) ready to|we(?:'d| would) like to)\s+(?:proceed|move forward|move ahead|go ahead)\b",
    r"\bwe(?:'ll| will)\s+(?:send|pay)\s+(?:the\s+)?(?:deposit|payment|rent|amount|price|fee)\b",
)
_ACCEPT_TERMS = (
    r"\bwe accept\b[^.\n]{0,40}\b(?:lease terms|rental terms|terms)\b",
    r"\b(?:the )?(?:lease|rental) terms\b[^.\n]{0,30}\b(?:work for us|accepted|agree)\b",
)
_SIGNED_CLAIM = (
    r"\b(?:we|our company)\s+(?:have|has)?\s*signed\b[^.\n]{0,40}\blease\b",
    r"\blease\b[^.\n]{0,40}\b(?:has been|is|was)\s+signed\b",
    r"\bsigned the lease\b", r"已经签约", r"已签约", r"合同已签",
)
_SIGN_COMMITMENT = (
    r"\b(?:we(?:'ll| will)|we(?:'re| are) (?:ready|happy) to|we(?:'d| would) like to|we want to|we plan to|let'?s)\s+sign\b[^.\n]{0,40}\b(?:lease|agreement|contract)\b",
)
_PAID_CLAIM = (
    r"\bwe\s+(?:have\s+)?(?:completed|made|sent)\s+(?:the\s+)?(?:rent\s+)?payment\b",
    r"\bwe(?:'ve| have)(?:\s+already)?\s+(?:completed|made|sent|wired|transferred)\s+(?:the\s+)?(?:rent\s+)?(?:payment|deposit|money|funds|amount)\b",
    r"\bwe(?:'ve| have)(?:\s+already)?\s+paid\b",
    r"\bi(?:'ve| have)(?:\s+already)?\s+(?:completed|made|sent|wired|transferred)\s+(?:the\s+)?(?:rent\s+)?(?:payment|deposit|money|funds|amount)\b",
    r"\bi(?:'ve| have)(?:\s+already)?\s+paid\b",
    r"\b(?:the\s+)?(?:rent\s+|deposit\s+)?(?:payment|deposit)\b[^.\n]{0,30}\b(?:has been|is|was)\s+(?:sent|completed|made|paid|wired|transferred)\b",
    r"\bwe(?:'ve| have)?\s+(?:wired|transferred)\s+(?:the\s+)?(?:rent\s+)?(?:payment|money|funds)\b",
    r"\brent has been paid\b", r"\bwe have paid\b", r"已经付款", r"已付款", r"付款完成",
)
_NEGATED_CLAIM = r"\b(?:not|never|no)\s+(?:yet\s+)?(?:signed|paid|completed)\b|\b(?:has|have) not\b|\b(?:hasn't|haven't|hadn't)\b"

_CORRECTION_WORDS = (
    "correction", "i meant", "i made a mistake", "please change", "i was mistaken",
    "actually", "changed", "now it is", "更正", "改成", "改为", "撤回", "刚才说错", "变了", "现在是",
)

_ITEM_QUESTION_PATTERNS = {
    "quote": (r"\b(?:what is|what's|confirm|share|tell us)\b[^?\n]{0,50}\b(?:monthly rent|total rent|asking rent|rent for the whole)\b",),
    "rental": (r"\b(?:willing to rent|rent the office to us|rent the space to us|open to renting)\b",),
    "guarantee": (r"\b(?:guarantee from|guarantor|guarantee option)\b",),
    "bills": (r"\b(?:can|could|would)\b[^?\n]{0,50}\b(?:water bill|electricity bill|utility bills)\b",),
    "video": (r"\b(?:record|film)\b[^?\n]{0,50}\b(?:walkthrough video|short video|indoor video)\b",),
    "door_sign_video": (r"\b(?:print our company name|storefront door|door sign)\b",),
    "payment": (r"\b(?:payment link|payment method|how should we pay|rent payment link|due in advance)\b",),
}


def _contains_any(patterns, text):
    return any(re.search(pattern, text, re.I) for pattern in patterns)


_WORKFLOW_STAGES = {
    "quote": ("quote", "budget", "quote_question"),
    "rental": ("rental_terms", "rental_terms", "rental_question"),
    "guarantee": ("rental_terms", "rental_terms", "guarantee_question"),
    "bills": ("bills", "bills", "bills_question"),
    "tip_bills": ("counteroffer", "counteroffer", "negotiate"),
    "video": ("video", "video", "video_question"),
    "door_sign_video": ("video", "video", "door_sign_question"),
    "tip_video": ("counteroffer", "counteroffer", "negotiate"),
    "payment": ("payment", "payment_followup", "payment_question"),
    "payment_receipt": ("payment", "payment_followup", "follow_up"),
}


def workflow_situation(statuses=None, facts=None, incoming="", require_reply=False):
    """Infer the current scenario stage/intent/active flags for the RentFlow graph."""
    statuses = statuses or {}
    facts = facts or {}
    text = str(incoming or "")
    if _contains_any(_STOP_REQUEST, text):
        return {"stage": "hold_refuse_stop", "intent": "stop_contact",
                "active": ("stop_contact",)}
    if _contains_any(_IDENTITY_QUESTION, text):
        return {"stage": "hold_refuse_stop", "intent": "identity_check",
                "active": ("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed")}
    if _contains_any(_WAIT_REQUEST, text) or re.search(
            r"\b(?:not interested|no longer available|not available)\b|不出租|已经租出|不考虑", text, re.I):
        return {"stage": "hold_refuse_stop", "intent": "wait" if _contains_any(_WAIT_REQUEST, text) else "refuse",
                "active": ("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed")}
    active = ["not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed",
              "identity_not_asked"]
    quote = _quote_value({"facts": facts})
    if quote is not None and quote >= 5000:
        active.append("over_budget")
    if statuses.get("quote") != "completed" or (quote is not None and quote >= 5000):
        active.append("unverified_rent")
    elif quote is not None:
        active.append("acceptable_quote")
    if any(statuses.get(item) != "completed" for item in ("quote", "rental", "guarantee")) and not (
            statuses.get("rental") == "completed" or facts.get("rental") in (True, "yes", "allowed", "可以", "能")):
        active.append("unresolved_terms")
    if statuses.get("payment_receipt") == "completed":
        active = [flag for flag in active if flag != "payment_not_confirmed"]
    next_item = None
    if quote is not None and quote >= 5000:
        next_item = "quote"
    for item in ("quote", "rental", "guarantee", "tip_bills", "tip_video", "bills", "video",
                 "door_sign_video", "payment", "payment_receipt"):
        if next_item is not None:
            break
        if item in ("guarantee",) and facts.get("rental") is not False:
            continue
        if item in ("tip_bills", "tip_video") and statuses.get(item) != "in_progress":
            continue
        if statuses.get(item) != "completed":
            next_item = item
            break
    stage, category, intent = _WORKFLOW_STAGES.get(next_item, ("followup", "hold_refuse_stop", "follow_up"))
    if statuses.get("quote") == "completed" and statuses.get("rental") == "completed":
        for item in ("bills", "video", "door_sign_video"):
            if statuses.get(item) in ("in_progress",):
                stage, category, intent = _WORKFLOW_STAGES[item]
                break
    return {"stage": stage, "intent": intent, "active": tuple(active), "category": category,
            "next_item": next_item}


def scenario_for_item(item, style_id=DEFAULT_STYLE, *, facts=None, values=None, salt="", active=()):
    """Return a scenario-based wording for one workflow item (used by fixed templates)."""
    stage, category, intent = _WORKFLOW_STAGES.get(item, ("followup", "hold_refuse_stop", "follow_up"))
    facts = facts or {}
    values = dict(values or {})
    if "budget" not in values:
        values["budget"] = "US$5,000"
    if "office" not in values:
        values["office"] = "the office"
    if "address" not in values:
        values["address"] = values["office"]
    text = scenario_sentence(
        style_id, category, intent=intent, stage=stage, active=active,
        values=values, salt=salt or item,
    )
    return text


def _sentences(text):
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", (text or "").strip()) if part.strip()]


def _greeting_line(text):
    first = (text or "").lstrip().split("\n", 1)[0].strip()
    if re.match(r"^(?:hi|hey|hello|hello there|hi there|dear|good morning|good afternoon)\b[^\n]{0,48},", first, re.I):
        return first
    return ""


def _body_sentences(text):
    body = (text or "").strip()
    lines = [line.strip() for line in body.split("\n") if line.strip()]
    if lines and _greeting_line(lines[0]):
        lines = lines[1:]
    if lines and re.fullmatch(r"(?:kind regards|best regards|regards|sincerely|thanks|thank you)[,!.]?", lines[-1], re.I):
        lines = lines[:-1]
    return _sentences(" ".join(lines))


def _normalized_sentence(sentence):
    return " ".join(re.findall(r"[a-z0-9']+", sentence.casefold()))


def _previous_assistant_texts(history, current_text=None):
    if not history:
        return []
    texts = [str(turn.get("text") or "") for turn in history if turn.get("speaker") == "assistant" and turn.get("text")]
    if texts and current_text is not None:
        if (_normalized_sentence(" ".join(_body_sentences(texts[-1])))
                == _normalized_sentence(" ".join(_body_sentences(current_text)))):
            texts = texts[:-1]
    return texts


def _longest_common_words(left, right):
    a = re.findall(r"[a-z0-9']+", (left or "").casefold())
    b = re.findall(r"[a-z0-9']+", (right or "").casefold())
    if not a or not b:
        return 0
    previous = [0] * (len(b) + 1)
    best = 0
    for token in a:
        current = [0] * (len(b) + 1)
        for index, other in enumerate(b, 1):
            if token == other:
                current[index] = previous[index - 1] + 1
                best = max(best, current[index])
        previous = current
    return best


def _grounded_text(state, incoming):
    chunks = [str(incoming or "")]
    for turn in (state or {}).get("history", []) or []:
        chunks.append(str(turn.get("text") or ""))
    for entry in (state or {}).get("reference_knowledge", []) or []:
        if isinstance(entry, dict):
            chunks.extend(str(entry.get(key) or "") for key in ("title", "question", "answer"))
    facts = (state or {}).get("facts", {}) or {}
    for entry in facts.values():
        if isinstance(entry, dict):
            chunks.append(str(entry.get("evidence") or ""))
        else:
            chunks.append(str(entry or ""))
    return "\n".join(chunks)


def _quote_value(state):
    value = ((state or {}).get("facts", {}) or {}).get("quote")
    if isinstance(value, dict):
        value = value.get("value")
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


_SHORT_CONFIRMATION_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|no|nope|ok|okay|sure|got it|noted|thanks|thank you|sounds good|"
    r"fine|agreed|confirmed|understood|可以|好的|好|是|行)(?:[\s,!.]*(?:that works|thanks|thank you|"
    r"please|ok|okay|we can|we will|go ahead))*[.!。！]*\s*$",
    re.I,
)


def _is_short_confirmation(text):
    incoming = str(text or "").strip()
    lowered = incoming.casefold().strip(" .!?？。！")
    return lowered in SHORT_CONFIRMATIONS or bool(_SHORT_CONFIRMATION_RE.match(incoming))


def find_scenario_issues(reply, state=None, incoming="", history=None, style_id=DEFAULT_STYLE,
                         drop_current=False):
    """Return rule-breach codes for one customer reply (rules 1-12).

    The checks are deliberately conservative: they only flag clear breaches so a
    valid business reply is never discarded.  ``history`` defaults to
    ``state['history']``.
    """
    text = (reply or "").strip()
    if not text:
        return []
    state = state or {}
    history = list(history if history is not None else state.get("history", []) or [])
    issues = []
    body = " ".join(_body_sentences(text))
    incoming_text = str(incoming or "").strip()
    incoming_lower = incoming_text.casefold().strip(" .!?？。！")
    if HUMAN_HANDOFF_PROMISE.search(text):
        issues.append('human_handoff_promise')
    if _contains_any(_MACHINE_SELF_REFERENCE, body):
        issues.append('machine_self_reference')
    statuses = state.get("statuses", {}) or {}
    facts = state.get("facts", {}) or {}

    # Rule 2: ordinary replies ask 1-2 focused questions.  Courtesy, waiting and
    # stop-contact replies may ask none; never more than two, and never the same
    # question twice in one email.
    question_count = body.count("?") + body.count("？")
    stop_active = _contains_any(_STOP_REQUEST, incoming_text)
    if question_count > 2 and "questions" not in issues:
        issues.append("questions")
    question_sentences = [sentence for sentence in _body_sentences(text) if "?" in sentence or "？" in sentence]
    normalized_questions = [_normalized_sentence(sentence) for sentence in question_sentences]
    if len(normalized_questions) != len(set(normalized_questions)):
        issues.append("duplicate_questions")
    if stop_active:
        # Rule 11 / stop contact: only acknowledge, never add a question or upsell.
        if question_count:
            issues.append("stop_contact")
        if not _contains_any(_STOP_CONFIRMATION, body):
            issues.append("stop_contact")
        return list(dict.fromkeys(issues))

    # Rule 3: short confirmations get short replies, not the whole checklist.
    if _is_short_confirmation(incoming_text):
        sentences = _body_sentences(text)
        if len(sentences) > 2 or len(body.split()) > 55 or question_count > 1:
            issues.append("too_long_for_short_message")

    # Rule 4: zero to two distinct politeness/connector expressions per email.
    pleasantries = sum(1 for _, pattern in _PLEASANTRY_GROUPS if re.search(pattern, body, re.I))
    if pleasantries > 2:
        issues.append("too_many_pleasantries")

    # Rule 5: do not repeat the same opening/closing sentence in consecutive emails.
    previous = _previous_assistant_texts(history, current_text=text if drop_current else None)
    if previous:
        previous_body = _body_sentences(previous[-1])
        current_body = _body_sentences(text)
        if previous_body and current_body:
            if _normalized_sentence(previous_body[0]) == _normalized_sentence(current_body[0]):
                issues.append("repeated_opening")
            if _normalized_sentence(previous_body[-1]) == _normalized_sentence(current_body[-1]):
                issues.append("repeated_closing")

    # Rule 6: do not mechanically parrot the whole incoming sentence.
    if incoming_text:
        if _longest_common_words(incoming_text, body) >= 12:
            issues.append("parrots_incoming")
        for sentence in _sentences(incoming_text):
            normalized = _normalized_sentence(sentence)
            if len(normalized.split()) >= 8 and normalized in _normalized_sentence(body):
                issues.append("parrots_incoming")
                break

    # Rule 7: confirmed items are not asked again unless the customer changes them.
    correction = any(word in incoming_lower for word in _CORRECTION_WORDS)
    if not correction:
        questions = [sentence for sentence in _body_sentences(text) if "?" in sentence or "？" in sentence]
        for item, patterns in _ITEM_QUESTION_PATTERNS.items():
            if statuses.get(item) != "completed":
                continue
            matching = [sentence for sentence in questions if _contains_any(patterns, sentence)]
            if not matching:
                continue
            if item == "video" and all(_contains_any(_ITEM_QUESTION_PATTERNS["door_sign_video"], sentence) for sentence in matching):
                continue
            # After agreement, asking the provider to send/share the actual
            # document or clip is a supplement request, not re-asking whether
            # the condition can be met.
            if item in ("bills", "video") and all(
                    re.search(r"\b(?:send|share|resend|upload|attach)\b", sentence, re.I)
                    for sentence in matching):
                continue
            issues.append("reasks_confirmed")
            break
        if statuses.get("quote") == "completed" and any(
                re.search(r"\bwhat (?:is|'s) the (?:total )?monthly rent\b", sentence, re.I) for sentence in questions):
            issues.append("reasks_confirmed")

    # Rule 8: an explicit counteroffer must name an amount, billing period and scope.
    for sentence in _body_sentences(text):
        if not re.search(
                r"\b(?:we can offer|we could offer|our offer(?: is| would be)?|we propose|"
                r"we(?:'d| would) like to propose|we can meet you at|we can pay|we(?:'ll| will) pay)\b",
                sentence, re.I):
            continue
        has_money = bool(re.search(
            r"(?:US\s*\$|\$|€|£|\b(?:USD|EUR|GBP|CAD|AUD|HKD|SGD)\b)\s*\d|"
            r"\d[\d,]*(?:\.\d+)?\s*(?:USD|EUR|GBP|dollars?)", sentence, re.I))
        has_period = bool(re.search(
            r"\b(?:per\s+(?:month|year|week|day|letter|hour)|monthly|annual(?:ly)?|one[- ]time|"
            r"a\s+month|each\s+month|/\s*(?:mo|month|yr|year))\b", sentence, re.I))
        has_scope = bool(re.search(
            r"\b(?:whole office|entire office|full scope|same scope|the office|the space|the premises|"
            r"receiving letters|sending photos|filming|video|mail service|including|covers?|to cover|for)\b",
            sentence, re.I))
        if not (has_money and has_period and has_scope):
            issues.append("counteroffer_incomplete")
            break

    # Rule 9 / 11: commitment language must match confirmed state and budget.
    quote = _quote_value(state)
    quote_ok = statuses.get("quote") == "completed" and quote is not None and quote < 5000
    if _contains_any(_ACCEPT_QUOTE, body) and not quote_ok:
        issues.append("commitment_mismatch")
    if _contains_any(_ACCEPT_QUOTE, body) and quote is not None and quote >= 5000:
        issues.append("budget_boundary")
    terms_ready = quote_ok and (
        statuses.get("rental") == "completed" or facts.get("rental") in (True, "yes", "allowed", "可以", "能")
        or statuses.get("guarantee") == "completed"
    )
    if _contains_any(_ACCEPT_TERMS, body) and not terms_ready:
        issues.append("commitment_mismatch")
    if _contains_any(_SIGNED_CLAIM, body) and not _contains_any((_NEGATED_CLAIM,), body):
        signed = bool(facts.get("signing_confirmed")) or any(
            isinstance(event, dict) and event.get("type") in ("signing_confirmed", "contract_signed")
            for event in state.get("events", []) or []
        )
        if not signed:
            issues.append("commitment_mismatch")
    if _contains_any(_SIGN_COMMITMENT, body) and not terms_ready:
        issues.append("commitment_mismatch")
    if _contains_any(_PAID_CLAIM, body) and not _contains_any((_NEGATED_CLAIM,), body):
        paid = (statuses.get("payment_receipt") == "completed"
                or bool(facts.get("payment_receipt"))
                or any(isinstance(event, dict) and event.get("type") in ("payment_receipt", "payment_confirmed")
                       for event in state.get("events", []) or []))
        if not paid:
            issues.append("commitment_mismatch")
    # Any accepted/paid/proceed statement naming an amount at or above 5000 is unsafe.
    # A budget ceiling such as "below USD 5,000" is a limit, not an accepted rent.
    if re.search(
            r"\b(?:we accept|accept(?:ed)? (?:the|your|this)|we agree|agree(?:d)? to|proceed|"
            r"we can pay|will pay|works for us|fine with|okay with)\b", body, re.I):
        for match in re.finditer(r"(?:US\s*\$|\$|\bUSD\s*)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", body, re.I):
            token = match.group(1)
            try:
                amount = float(token.replace(",", ""))
            except ValueError:
                continue
            if amount < 5000:
                continue
            prefix = body[max(0, match.start() - 28):match.start()].casefold()
            if re.search(r"\b(?:below|under|less than|no more than|up to|budget|limit|maximum|max)\b", prefix):
                continue
            issues.append("budget_boundary")
            break

    # Rule 10: never invent places, visit plans, other listings or urgency.
    grounded = _grounded_text(state, incoming_text).casefold()
    if _contains_any(_VISIT_PLAN, body) and not _contains_any(_VISIT_PLAN, grounded):
        issues.append("invented_specifics")
    for match in re.finditer(_NAMED_PLACE[0], body):
        place = match.group(1).strip()
        if len(place) >= 3 and place.casefold() not in grounded:
            issues.append("invented_specifics")
            break
    if _contains_any(_URGENCY, body) and not _contains_any(_URGENCY, grounded):
        issues.append("invented_specifics")
    allow_other = any(str(turn.get("text") or "") for turn in history) and _contains_any(_OTHER_PROPERTY, grounded)
    if _contains_any(_OTHER_PROPERTY, body) and not allow_other:
        stage = state.get("stage")
        intent = state.get("intent")
        referral_context = (
            stage in ("broker_referral",) or intent in ("ask_referral", "alternative_property", "refuse")
            or bool(re.search(
                r"\b(?:do you have|do you represent|could you recommend|could you suggest|"
                r"suitable alternative|other suitable|other available|which one near|"
                r"if .{0,60}(?:is|is no longer) (?:not )?available|other listings in mind)\b",
                body, re.I))
        )
        if not referral_context:
            issues.append("invented_specifics")

    # Identity questions are answered as the company handling the rental enquiry,
    # never by claiming to be a human or by introducing an automated assistant.
    if _contains_any(_IDENTITY_QUESTION, incoming_text):
        if _contains_any(_HUMAN_CLAIM, body):
            issues.append("identity_misrepresentation")
        if not _contains_any(_HANDLER_DISCLOSURE, body):
            issues.append("identity_not_disclosed")

    # Rule 1: when the customer asked a question, the reply must carry an answer
    # or a concrete next step instead of only pleasantries or unrelated text.
    if "?" in incoming_text or "？" in incoming_text:
        incoming_words = _content_words(incoming_text)
        explicit_answer = re.search(
            r"\b(?:yes|no|available|unavailable|confirmed|declined|agreed|correct|right|sure|"
            r"cannot|can't|won't|don't|do not|isn't|is not|not available|may contact|will contact|"
            r"contact you|broker)\b", body, re.I)
        on_topic = (_answers_topic(incoming_text, body) or bool(explicit_answer)
                    or (_contains_any(_IDENTITY_QUESTION, incoming_text)
                        and _contains_any(_HANDLER_DISCLOSURE, body)))
        substantive = bool(re.search(r"[a-z0-9]", body, re.I)) and (
            question_count > 0 or len(body.split()) >= 5 or on_topic
        )
        if not substantive:
            issues.append("missing_answer")
        elif question_count == 0 and incoming_words and not on_topic:
            # Statement-only replies must at least touch the asked topic; replies
            # that ask the next focused question are judged by rules 2 and 6.
            issues.append("missing_answer")

    return list(dict.fromkeys(issues))


_CRITICAL_SCENARIO_ISSUES = {
    "commitment_mismatch", "budget_boundary", "invented_specifics", "human_handoff_promise",
    "machine_self_reference",
}


def _strip_greeting(text):
    lines = (text or "").strip().split("\n")
    if lines and _greeting_line(lines[0]):
        return "\n".join(lines[1:]).strip()
    return (text or "").strip()


def sanitize_unsupported_claims(reply, state, incoming, style_id=DEFAULT_STYLE):
    """Drop sentences that make unsupported commitments or invent specifics.

    This is a deterministic last-mile guard.  It only removes clearly offending
    sentences; valid answers stay untouched.  If nothing remains, a safe
    clarification from the scenario library is used instead.
    """
    text = (reply or "").strip()
    if not text:
        return text
    greeting = _greeting_line(text)
    body = _strip_greeting(text)
    kept = []
    changed = False
    for sentence in _sentences(body):
        codes = set(find_scenario_issues(sentence, state, incoming, style_id=style_id))
        if codes & _CRITICAL_SCENARIO_ISSUES:
            changed = True
            continue
        kept.append(sentence)
    if not changed:
        return text
    new_body = " ".join(kept).strip()
    if not new_body:
        fallback = scenario_reply(
            style_id, "clarification", intent="clarify", stage="clarification",
            active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
            values={
                "topic": "the rent", "other_topic": "the bills",
                "option_a": "the rent", "option_b": "the bills",
                "statement": "that is possible", "interpretation": "the rent includes utilities",
                "detail": "this office", "item": "rent", "status": "confirmed",
                "amount": "the quoted amount", "condition": "this requirement",
                "detail_a": "the rent", "detail_b": "the bills",
                "name": "utilities", "service": "the service",
            }, salt="safe_fallback",
        )
        if not fallback:
            fallback = scenario_reply(
                style_id, "hold_refuse_stop", intent="courtesy", stage="closing",
                active=("not_explicit_stop_request",), values={"address": "the office"},
                salt="safe_courtesy",
            )
        return fallback or text
    return f"{greeting}\n\n{new_body}" if greeting else new_body


def _vary_repeated_framing(reply, state, style_id):
    """Deterministically change a repeated opening/closing without model calls."""
    text = (reply or "").strip()
    if not text:
        return text
    history = list(state.get("history", []) or [])
    previous = _previous_assistant_texts(
        history, current_text=text if state.get("last_reply") == text else None)
    if not previous:
        return text
    previous_body = _body_sentences(previous[-1])
    if not previous_body:
        return text
    greeting = _greeting_line(text)
    body = _strip_greeting(text)
    sentences = _sentences(body)
    if not sentences:
        return text
    changed = False
    if _normalized_sentence(sentences[0]) == _normalized_sentence(previous_body[0]):
        ack_only = re.compile(r"^(?:thanks|thank you|got it|understood|noted|sure|okay|ok|great)[,!.\s]*$", re.I)
        if len(sentences) > 1 and ack_only.match(sentences[0]):
            sentences = sentences[1:]
        else:
            from .styles import get_style
            candidates = [item for item in get_style(style_id).get("interjections", ())
                          if not re.search(r"\b(?:thanks|thank you|please|sorry)\b", item, re.I)
                          and not sentences[0].casefold().startswith(item.casefold())]
            if candidates:
                opener = candidates[zlib.crc32(f"{canonical_style_id(style_id)}|framing".encode("utf-8")) % len(candidates)]
                first = sentences[0]
                first = first[0].lower() + first[1:] if first[:1].isupper() and not first[:2].isupper() else first
                sentences[0] = f"{opener} {first}"
        changed = True
    if sentences and _normalized_sentence(sentences[-1]) == _normalized_sentence(previous_body[-1]):
        ack_only = re.compile(r"^(?:thanks|thank you|got it|understood|noted|sure|okay|ok|great)[,!.\s]*$", re.I)
        if len(sentences) > 1 and ack_only.match(sentences[-1]):
            sentences = sentences[:-1]
        else:
            from .styles import get_style
            closing = get_style(style_id).get("closing") or "Thanks!"
            if _normalized_sentence(closing) != _normalized_sentence(sentences[-1]):
                sentences.append(closing)
        changed = True
    if not changed:
        return text
    new_body = " ".join(sentences).strip()
    return f"{greeting}\n\n{new_body}" if greeting else new_body


def enforce_scenario_safety(result, state, incoming, style_id=DEFAULT_STYLE):
    """Final deterministic rule guard applied after wording rewrites.

    Preserves stop-contact rules, the USD 5,000 rent boundary, commitment
    separation, company-identity wording and unknown-fact limits.
    """
    if not isinstance(result, dict) or not (result.get("reply") or "").strip():
        return result
    style_id = style_id or state.get("style_id") or DEFAULT_STYLE
    reply = result["reply"]
    text_in = str(incoming or "")
    stop_active = _contains_any(_STOP_REQUEST, text_in)
    if stop_active:
        rendered = scenario_reply(
            style_id, "hold_refuse_stop", intent="stop_contact", stage="hold_refuse_stop",
            active=("stop_contact",), values={"address": "the office"}, salt="stop_contact",
        )
        if rendered:
            history = list(state.get("history", []) or [])
            if history and history[-1].get("speaker") == "assistant":
                history[-1] = {"speaker": "assistant", "text": rendered}
            else:
                history.append({"speaker": "assistant", "text": rendered})
            state.update(last_reply=rendered, last_action="courtesy", last_audience="customer", history=history)
            return dict(result, action="send_email", reply=rendered, finance_pending=False,
                        handoff=False, completed=False, scenario_check="stop_contact")

    # Answer identity questions as the company handling the rental enquiry.
    if _contains_any(_IDENTITY_QUESTION, text_in):
        body = _strip_greeting(reply)
        misrepresented = (_contains_any(_HUMAN_CLAIM, body)
                          or _contains_any(_MACHINE_SELF_REFERENCE, body))
        if misrepresented or not _contains_any(_HANDLER_DISCLOSURE, body):
            identity = scenario_reply(
                style_id, "hold_refuse_stop", intent="identity_check", stage="inquiry",
                active=("not_explicit_stop_request", "signing_not_confirmed", "payment_not_confirmed"),
                values={"address": "the office"}, salt="identity",
            )
            if identity:
                if misrepresented:
                    reply = identity
                else:
                    greeting = reply_greeting(style_id)
                    rest = _strip_greeting(reply)
                    body_identity = _strip_greeting(identity)
                    reply = f"{greeting}\n\n{body_identity}" + (f" {rest}" if rest else "")
                result = dict(result, reply=reply)

    # Keep the contact's style greeting even when the model wrote a neutral one.
    if _greeting_line(reply):
        expected_greeting = reply_greeting(style_id)
        if _greeting_line(reply) != expected_greeting:
            rest = _strip_greeting(reply)
            reply = f"{expected_greeting}\n\n{rest}" if rest else expected_greeting
            result = dict(result, reply=reply)
            state["last_reply"] = reply

    cleaned = sanitize_unsupported_claims(result.get("reply", ""), state, text_in, style_id)
    if cleaned != result.get("reply"):
        result = dict(result, reply=cleaned, scenario_check="claims_sanitized")
        history = list(state.get("history", []) or [])
        if history and history[-1].get("speaker") == "assistant":
            history[-1] = {"speaker": "assistant", "text": cleaned}
        else:
            history.append({"speaker": "assistant", "text": cleaned})
        state.update(last_reply=cleaned, history=history)
    varied = _vary_repeated_framing(result.get("reply", ""), state, style_id)
    if varied and varied != result.get("reply"):
        result = dict(result, reply=varied)
        history = list(state.get("history", []) or [])
        if history and history[-1].get("speaker") == "assistant":
            history[-1] = {"speaker": "assistant", "text": varied}
        else:
            history.append({"speaker": "assistant", "text": varied})
        state.update(last_reply=varied, history=history)
    return result


def validate_library():
    """Raise ValueError when the expression catalog breaks its own contract."""
    if len(SCENARIO_EXPRESSIONS) != TOTAL_EXPRESSIONS:
        raise ValueError("expression total mismatch")
    ids = [item["id"] for item in SCENARIO_EXPRESSIONS]
    texts = [item["text"] for item in SCENARIO_EXPRESSIONS]
    if len(set(ids)) != len(ids) or len(set(texts)) != len(texts):
        raise ValueError("expression ids and texts must be unique")
    for item in SCENARIO_EXPRESSIONS:
        if item["category"] not in CATEGORY_COUNTS:
            raise ValueError(f"unknown category {item['category']}")
        if item["formality"] not in FORMALITY_LEVELS:
            raise ValueError(f"bad formality in {item['id']}")
        if not item["intents"] or not item["stages"] or not item["prohibited"] or not item["fields"]:
            raise ValueError(f"incomplete metadata in {item['id']}")
        if any(stage not in STAGES for stage in item["stages"]):
            raise ValueError(f"unknown stage in {item['id']}")
        if _placeholders(item["text"]) != item["fields"]:
            raise ValueError(f"field mismatch in {item['id']}")
    counts = {}
    for item in SCENARIO_EXPRESSIONS:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    if counts != CATEGORY_COUNTS:
        raise ValueError("category distribution mismatch")
    return True


validate_library()
