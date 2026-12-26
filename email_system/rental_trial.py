"""Physically separate, human-reviewed local trials. There is no outbox API here."""
import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .rental_dialogue import process_turn

SCHEMA='''
CREATE TABLE IF NOT EXISTS trial_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trial_events(id INTEGER PRIMARY KEY,run_id TEXT NOT NULL REFERENCES trial_runs(id),
 outcome TEXT NOT NULL,reviewer TEXT NOT NULL,note TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS trial_runs(id TEXT PRIMARY KEY,label TEXT NOT NULL,state_json TEXT NOT NULL DEFAULT '{}',
 status TEXT NOT NULL DEFAULT 'active',outcome TEXT NOT NULL DEFAULT '',outcome_note TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS trial_turns(id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL REFERENCES trial_runs(id),
 client_key TEXT NOT NULL,input_hash TEXT NOT NULL,content TEXT NOT NULL,extraction_json TEXT NOT NULL,
 proposed_state_json TEXT NOT NULL,output_json TEXT NOT NULL,decision TEXT NOT NULL DEFAULT 'pending',
 reviewer TEXT NOT NULL DEFAULT '',note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 reviewed_at TEXT NOT NULL DEFAULT '',UNIQUE(run_id,client_key));
'''


def trial_path(app):
    path=Path(app.config.get('RENTAL_TRIAL_DATABASE') or Path(app.instance_path)/'local-trial'/'reviews.sqlite3').resolve()
    from .landlord_knowledge import test_store_path
    if str(path).casefold() in {str(Path(app.config['DATABASE']).resolve()).casefold(),str(test_store_path(app)).casefold()}:
        raise ValueError('本地试运行不能使用正式业务库或历史测试库文件')
    return path


@contextmanager
def store(app):
    path=trial_path(app);path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=30);db.row_factory=sqlite3.Row
    try:
        tables={r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables-{'trial_meta','trial_runs','trial_turns','trial_events','sqlite_sequence'}:raise ValueError('试运行文件含其他业务数据，拒绝混用')
        db.execute('PRAGMA foreign_keys=ON');db.executescript(SCHEMA)
        columns={r['name'] for r in db.execute('PRAGMA table_info(trial_turns)')}
        for column in ('incoming_effective','new_office_option'):
            if column not in columns:db.execute('ALTER TABLE trial_turns ADD COLUMN '+column+' INTEGER')
        db.execute("INSERT INTO trial_meta VALUES('mode','local-only-never-mail') ON CONFLICT(key) DO NOTHING");db.commit()
        if db.execute("SELECT value FROM trial_meta WHERE key='mode'").fetchone()[0]!='local-only-never-mail':raise ValueError('试运行环境标识不符')
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.commit()
    except Exception:db.rollback();raise
    finally:db.close()


def new_run(app,label):
    label=str(label).strip()
    if not label or len(label)>200:raise ValueError('请填写演练名称，最多200字')
    ident=secrets.token_urlsafe(18)
    with store(app) as db:db.execute('INSERT INTO trial_runs(id,label) VALUES(?,?)',(ident,label))
    return ident


def _run(db,ident):
    row=db.execute('SELECT * FROM trial_runs WHERE id=?',(ident,)).fetchone()
    if row is None:raise ValueError('本地试运行不存在')
    return row


def draft(app,ident,client_key,content,raw,preferences=None):
    if not isinstance(content,str) or not content.strip() or len(content)>50000 or not isinstance(raw,dict):raise ValueError('请提供有效正文及结构化识别结果')
    if not isinstance(client_key,str) or not client_key or len(client_key)>100:raise ValueError('本轮请求编号无效')
    fingerprint=hashlib.sha256(json.dumps([content,raw],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with store(app) as db:
        run=_run(db,ident)
        cached=db.execute('SELECT id,input_hash FROM trial_turns WHERE run_id=? AND client_key=?',(ident,client_key)).fetchone()
        if cached:
            if cached['input_hash']!=fingerprint:raise ValueError('同一请求编号不能改换内容，请刷新后重试')
            return cached['id']
        if run['status']!='active':raise ValueError('请先审核当前拟回复；转人工、停止或关闭的演练请新建会话')
        state,_,output=process_turn(json.loads(run['state_json']),raw,{'current':content},'trial-'+client_key,'LOCAL-TRIAL',
                                   actual_question_confirmed=False,preferences=preferences)
        turn=db.execute('''INSERT INTO trial_turns(run_id,client_key,input_hash,content,extraction_json,proposed_state_json,output_json)
            VALUES(?,?,?,?,?,?,?) RETURNING id''',(ident,client_key,fingerprint,content,json.dumps(raw,ensure_ascii=False),
            json.dumps(state,ensure_ascii=False),json.dumps(output,ensure_ascii=False))).fetchone()['id']
        db.execute("UPDATE trial_runs SET status='needs_review',updated_at=CURRENT_TIMESTAMP WHERE id=?",(ident,))
        return turn


def review(app,ident,turn_id,decision,reviewer,note,incoming_effective=None,new_office_option=None):
    if any(v is not None and type(v) is not bool for v in (incoming_effective,new_office_option)):raise ValueError('来信标记必须明确是、否或未评估')
    reviewer=str(reviewer).strip();note=str(note).strip()
    if decision not in {'approved','rejected'} or not reviewer or len(reviewer)>100 or not note or len(note)>2000:raise ValueError('请明确通过或驳回，并填写审核人及依据')
    with store(app) as db:
        run=_run(db,ident);turn=db.execute('SELECT * FROM trial_turns WHERE id=? AND run_id=?',(turn_id,ident)).fetchone()
        latest=db.execute('SELECT MAX(id) FROM trial_turns WHERE run_id=?',(ident,)).fetchone()[0]
        if not turn or turn['decision']!='pending' or turn_id!=latest or run['status']!='needs_review':raise ValueError('这份拟回复已处理或已失效，请刷新')
        db.execute('UPDATE trial_turns SET decision=?,reviewer=?,note=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?',(decision,reviewer,note,turn_id))
        db.execute('UPDATE trial_turns SET incoming_effective=?,new_office_option=? WHERE id=?',(incoming_effective,new_office_option,turn_id))
        if decision=='rejected':
            db.execute("UPDATE trial_runs SET status='active',updated_at=CURRENT_TIMESTAMP WHERE id=?",(ident,));return
        output=json.loads(turn['output_json']);status='active'
        if output['stop_contact']:status='stopped'
        elif output.get('human_control') or output['active_plan']['status'] in {'ready_for_application','review_required'}:status='human'
        db.execute('UPDATE trial_runs SET status=?,state_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(status,turn['proposed_state_json'],ident))


def outcome(app,ident,value,reviewer,note):
    if value not in {'simulated_application','simulated_leased','simulated_lost','paused'} or not str(reviewer).strip() or not str(note).strip() or len(note)>2000:
        raise ValueError('请填写演练结果、记录人及依据')
    with store(app) as db:
        run=_run(db,ident)
        if run['status'] in {'needs_review','closed'}:raise ValueError('请先审核待处理建议；已关闭演练不能改写结果')
        if value=='simulated_application' and run['status']!='human':raise ValueError('请先完成条件沟通并审核转人工建议')
        if value=='simulated_leased' and run['outcome']!='simulated_application':raise ValueError('请先记录模拟申请，再记录模拟成交')
        db.execute('INSERT INTO trial_events(run_id,outcome,reviewer,note) VALUES(?,?,?,?)',(ident,value,str(reviewer).strip(),note))
        db.execute('UPDATE trial_runs SET outcome=?,outcome_note=?,status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',
                   (value,str(reviewer).strip()+': '+note,'human' if value=='simulated_application' else 'closed',ident))


def snapshot(app,ident=''):
    with store(app) as db:
        runs=[dict(r) for r in db.execute('SELECT id,label,status,outcome,outcome_note,created_at,updated_at FROM trial_runs ORDER BY created_at DESC,rowid DESC LIMIT 100')]
        selected=ident or (runs[0]['id'] if runs else '')
        run=dict(_run(db,selected)) if selected else None
        turns=[]
        if run:
            run['state']=json.loads(run.pop('state_json'))
            run['outcome_history']=[dict(r) for r in db.execute('SELECT outcome,reviewer,note,created_at FROM trial_events WHERE run_id=? ORDER BY id',(selected,))]
            for row in db.execute('SELECT * FROM trial_turns WHERE run_id=? ORDER BY id DESC LIMIT 100',(selected,)):
                item=dict(row);item['output']=json.loads(item.pop('output_json'));item['extraction']=json.loads(item.pop('extraction_json'))
                item.pop('proposed_state_json');item.pop('input_hash');turns.append(item)
        counts={r['decision']:r['n'] for r in db.execute('SELECT decision,COUNT(*) n FROM trial_turns GROUP BY decision')}
        reviewed=counts.get('approved',0)+counts.get('rejected',0)
        outcomes={r['outcome']:r['n'] for r in db.execute("SELECT outcome,COUNT(*) n FROM trial_runs WHERE outcome<>'' GROUP BY outcome")}
        funnel=dict(db.execute('SELECT COUNT(incoming_effective) evaluated_incoming,COALESCE(SUM(incoming_effective),0) effective_incoming,COALESCE(SUM(new_office_option),0) recommended_options FROM trial_turns').fetchone())
        funnel['simulated_applications']=db.execute("SELECT COUNT(DISTINCT run_id) FROM trial_events WHERE outcome='simulated_application'").fetchone()[0]
        return {'runs':runs,'selected':run,'turns':turns,'local_only':True,
            'metrics':{'turns':sum(counts.values()),'pending':counts.get('pending',0),'approved':counts.get('approved',0),
                'rejected':counts.get('rejected',0),'approval_rate':counts.get('approved',0)/reviewed if reviewed else None,
                'outcomes':outcomes,**funnel},'counts_are_simulation_only':True,'mail_jobs_created':0}
