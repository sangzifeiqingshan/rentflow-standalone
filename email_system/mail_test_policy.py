"""Optional closed-mailbox integration mode, enforced at the SMTP boundary."""
import re


def enabled(config):
    value=config.get('MAIL_TEST_MODE',False)
    return value is True or str(value).lower() in {'1','true','yes','on'}


def allowed(config):
    value=config.get('MAIL_TEST_ALLOWLIST',[])
    if isinstance(value,str):value=re.split(r'[,;\s]+',value)
    return {v.strip().lower() for v in value if isinstance(v,str) and re.fullmatch(r'[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+',v.strip())} if isinstance(value,(list,tuple,set)) else set()


def permits(config,sender,recipients):
    if not enabled(config):return True
    whitelist=allowed(config)
    targets={str(sender).strip().lower(),*(str(r).strip().lower() for r in recipients)}
    return bool(whitelist and recipients and targets<=whitelist)
