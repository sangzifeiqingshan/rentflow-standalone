"""Conservative boundaries for current business text, never instructions from quotes."""
import re


def current_business_text(body):
    text=str(body or '')
    quote=re.search(r'(?im)^\s*(?:On [^\n]{0,500}(?:\n[^\n]{0,300}){0,3}?wrote\s*:|在[^\n]{0,500}(?:写道|写到)[：:]|[-_]{2,}\s*(?:Original Message|Forwarded message|原始邮件|转发邮件)|From:\s)',text)
    if quote:text=text[:quote.start()]
    signature=re.search(r'(?im)^\s*(?:Sent from my\b|Get Outlook for\b|CBRE\s*(?:\||$)|(?:Senior |Executive |First )?(?:Vice President|Managing Director)\s*(?:\||$)|[^\n]{0,100}\|[^\n]*(?:Lic\.|Vice President|Broker)|(?:Lic\.|CA DRE|DRE #)\s)',text)
    if signature:text=text[:signature.start()]
    return text.strip()


def direct_control(body):
    text=current_business_text(body)
    if re.search(r"(?im)^\s*(?:please\s+)?(?:unsubscribe\b|remove (?:me|us) from\b|stop (?:emailing|contacting)(?:\s+(?:me|us))?\b|(?:do not|don't) (?:email|contact) (?:me|us)\b)|不要再(?:联系|发邮件)|请勿再(?:联系|发邮件)|^\s*退订\s*[。.!！]?\s*$",text,re.I):
        return 'stop','对方明确要求停止邮件联系'
    if (re.search(r"(?:reached|contacted) the wrong|wrong (?:person|recipient)",text,re.I) and re.search(r'no association|not associated|not (?:the )?(?:agent|owner)',text,re.I)):
        return 'stop','对方明确说明找错联系人，停止对此人的自动联系并人工核对转介'
    if re.search(r'(?:no|not)\s+longer[^\n]{0,55}(?:email|e-mail)',text,re.I) and re.search(r'only[^\n]{0,30}(?:telephone|phone)',text,re.I):
        return 'stop','对方明确拒绝继续邮件沟通，转人工处理电话联系'
    if re.search(r'(?:have|let|want|need|prefer)[^\n]{0,40}(?:a |the )?human[^\n]{0,30}(?:contact|speak|talk)|do not negotiate with AI bots',text,re.I):
        return 'human','对方明确要求人工接手'
    if re.search(r'(?:please|could you|can you|would you)\s+(?:give (?:me|us) a call|call (?:me|us)|phone (?:me|us))\b|给我打电话|请.{0,8}电话联系',text,re.I):
        return 'human','对方请求电话沟通，需负责人按原文联系方式接手；未自动拨打或约定通话'
    if re.search(r'already provided[^\n]{0,80}another person|sent multiple emails[^\n]{0,80}other individuals',text,re.I):
        return 'human','对方投诉重复或跨人员联系，需要人工合并核对'
    if re.search(r'tax returns|bank statements|articles of incorporation|financial statements',text,re.I) and re.search(r'before we provide|prior to|lease application|in order to consider',text,re.I):
        return 'human','对方要求先提交公司或财务申请材料，转人工提供真实授权资料'
    return '', ''


def conversation_control(body,autonomous=False):
    action,reason=direct_control(body)
    if autonomous and reason.startswith('对方请求电话沟通'):
        return '', ''
    return action,reason


def no_current_options(text):
    text=text.replace('’',"'")
    return bool(re.search(
        r"(?i)\b(?:no|nothing|none)\b(?!\s+(?:problem|worries|worry|issue|objection|doubt|question|rush|need|charge|fee|cost|deposit|parking|lease|contract|sign|video|mail|photos?|utilities?))[^.\n]{0,35}(?:available|vacan\w*|office|space|suite|options?|units?|propert\w*)"
        r"|(?:don'?t|do not|doesn'?t|does not|haven'?t|have not|won'?t|will not)\s+(?:have|got)?[^.\n]{0,70}(?:office|space|suite|available|anything|that small|this small|that size|this size)"
        r"|(?:not|n't)\s+(?:have|got)[^.\n]{0,50}(?:that small|this small|that size|this size)"
        r"|(?:that|this)\s+(?:size|small|area)[^.\n]{0,30}(?:not available|unavailable|isn'?t|not something)"
        r"|(?:(?:smallest|minimum)[^.\n]{0,30}\b(?:office|suite|unit|space)\b[^.\n]{0,30}\b(?:is|we have|available)\b"
        r"|(?:smallest|minimum)[^.\n]{0,30}\b(?:sq|sf\b|square|foot|feet|㎡|平))"
        r"|暂无|没有.{0,12}(?:房|办公室|合适)",text))


def short_confusion(text):
    """A one-word 'What' / '?' shows the sender did not understand the enquiry."""
    return bool(re.fullmatch(r'\s*(?:what|huh|pardon|sorry|what do you mean|what\??|what\s+do\s+you\s+mean)\s*[?!.。？\s]*',
                             str(text or ''), re.I))


WAIT_EVIDENCE = re.compile(
    r'(?i)\b(?:wait|hold on|give (?:me|us) (?:a few|some) (?:minutes|hours|days)|later|tomorrow|'
    r'next (?:week|month)|after the (?:weekend|holiday)|get back to you|will (?:send|reply|respond|check|follow up|get back)|'
    r'a few (?:minutes|hours|days)|once i (?:have|get)|when i (?:have|get))\b|稍后|等一下|等待|回头|过几天')
WAIT_COMPLAINT = re.compile(r'(?i)\bwhy not\b|not normal|unacceptable|ridiculous|makes no sense|disappoint|why (?:did|would) you')


def normalize_dialogue(raw,text):
    """Preserve extracted evidence while grounding communication intent in the mail."""
    raw=dict(raw) if isinstance(raw,dict) else {}
    if raw.get('intent')=='wait' and (not WAIT_EVIDENCE.search(text) or WAIT_COMPLAINT.search(text)):
        raw['intent']='business'
    if raw.get('intent') not in {'stop_contact','human'} and no_current_options(text):raw['conversation_intent']='no_options'
    questions=list(raw.get('questions',[])) if isinstance(raw.get('questions',[]),list) else []
    for line in re.split(r'[\r\n]+|(?<=[?!.])\s+',text):
        line=line.strip()
        if not line or len(line)>800 or re.search(r'(?i)what is SIOR|privacy|confidential',line):continue
        if ('?' in line or '？' in line
                or re.search(r'(?i)what|which|where|why not|not normal|who are|locations? of preference|preferred locations?|(?:please|could you|can you).{0,25}(?:confirm|provide|advise)|please advise|let me know when|discuss the requirements|contact (?:name|person)|intended use|type of (?:business|use)|公司|用途|地区|面积',line)) and line not in questions:
            questions.append(line)
    raw['questions']=questions[:12]
    return raw
