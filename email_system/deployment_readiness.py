"""Static deployment checks: no connections, file changes or secret values."""
from urllib.parse import urlsplit


def assess(config):
    checks=[]
    def add(name,ok,detail):
        checks.append({'name':name,'status':'configured' if ok else 'missing','detail':detail})
    def endpoint(name,schemes):
        try:
            value=urlsplit(str(config.get(name) or ''))
            return value.scheme in schemes and bool(value.hostname)
        except ValueError:return False
    add('业务运行模式',config.get('RENTAL_OPERATING_MODE','live')=='live','正式自动运行须使用live；演练与恢复模式保持禁用外部操作')
    add('生产数据库',endpoint('DATABASE_URL',{'postgresql','postgres'}),'检查PostgreSQL配置，未尝试连接')
    add('后台队列',config.get('QUEUE_BACKEND')=='celery' and endpoint('REDIS_URL',{'redis','rediss'}),'检查Celery与Redis配置，未测试队列')
    add('会话密钥',len(str(config.get('SECRET_KEY') or ''))>=32,'需配置独立持久化会话密钥；不显示密钥')
    add('凭据密钥',bool(config.get('CREDENTIAL_KEY')),'需持久化凭据密钥；本检查不验证解密结果')
    add('模型接口',endpoint('LLM_BASE_URL',{'https'}) and bool(config.get('LLM_MODEL')) and bool(config.get('LLM_API_KEY')),'仅检查HTTPS、模型名及密钥是否存在，不代表模型验收通过')
    add('自动回复开关',str(config.get('AUTO_REPLY_ENABLED','')).casefold() in {'true','1','yes','on'},'启用前须完成自有测试邮箱验收；本工具不修改开关')
    add('备份目录',bool(config.get('BACKUP_DIRECTORY')),'需明确备份持久化目录；本检查不创建文件或执行恢复')
    return {'checks':checks,'configuration_complete':all(c['status']=='configured' for c in checks),
            'production_ready':False,'scope':'static_configuration_only',
            'remaining_validation':['真实模型稳定性','真实邮箱收发','生产数据库及队列连通性','密钥解密与备份恢复','实际办理服务接入']}
