"""Read-only local soak progress. Elapsed time alone never proves continuity."""
from datetime import datetime,timezone
import json
from pathlib import Path


def latest(root=None,now=None):
    root=Path(root) if root else Path(__file__).resolve().parents[1]/'artifacts/unattended'
    paths=list(root.glob('*/report.json')) if root.exists() else []
    if not paths:return {'status':'not_run','day_soak_verified':False,'detail':'尚无持续运行记录'}
    path=max(paths,key=lambda p:p.stat().st_mtime)
    try:
        if json.loads((path.parent/'owner.json').read_text())['kind']!='rentflow-offline-soak':raise ValueError('Unknown owner')
        data=json.loads(path.read_text());now=now or datetime.now(timezone.utc)
        age=(now-datetime.fromisoformat(data['updated_at'])).total_seconds()
        requested=float(data['requested_seconds']);elapsed=float(data['elapsed_seconds']);interval=float(data['interval_seconds'])
        status=data['status']
        if status=='running' and age>max(180,interval*3):status='stale'
        qualified=(status=='completed' and requested>=86400 and elapsed>=requested and data.get('cycles',0)>=2
                   and data.get('real_deadline_retry',{}).get('real_deadline_respected') is True)
        label={'running':'运行中','stale':'报告停更，请核对进程','completed':'指定测试时长已完成','completed_with_gaps':'运行出现长时间空档','failed':'测试失败','superseded':'旧基线测试已结束'}.get(status,status)
        return {'status':status,'day_soak_verified':qualified,'cycles':data.get('cycles',0),
                'elapsed_seconds':elapsed,'requested_seconds':requested,'updated_at':data['updated_at'],
                'detail':f"{label}；已运行{elapsed:.0f}秒，目标{requested:.0f}秒，{data.get('cycles',0)}轮；"+('已满足本地24小时条件' if qualified else '尚未认定24小时通过')+'；模拟模型及邮件，不代表真实收发验收'}
    except (ValueError,KeyError,TypeError,OSError):
        return {'status':'invalid','day_soak_verified':False,'detail':'持续运行报告无效，不能认定通过'}
