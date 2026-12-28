"""Read-only business metrics. Never infer a lease or rebuild missing history."""
import json
from collections import Counter


def summary(db):
    from .rental_autonomy import PHASES
    phases=Counter();losses=Counter();missing=Counter()
    for row in db.execute('SELECT state_json,outcome,outcome_note FROM rental_application_cases'):
        auto=json.loads(row['state_json']).get('automation',{})
        phases[auto.get('phase') or 'unclassified']+=1
        for name in set(auto.get('configuration_missing',[])):missing[name]+=1
        if row['outcome']=='lost':losses[row['outcome_note'] or '未记录原因']+=1
    return {'phases':[{'phase':k,'label':PHASES.get(k,'未分类'),'count':v} for k,v in sorted(phases.items())],
            'missing_configuration':[{'reason':k,'count':v} for k,v in missing.most_common()],
            'loss_reasons':[{'reason':k,'count':v} for k,v in losses.most_common()],
            'basis':'当前业务数据库全量案件；演练实例只代表演练；缺失的历史阶段时间不补造'}
