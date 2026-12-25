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
