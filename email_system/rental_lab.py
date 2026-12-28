"""Conversation replay with the production decision engine and no outbox access."""
import json
import secrets

from .rental_dialogue import process_turn, DIALOGUE_EXTENSION
from .rental_requirements import extraction_messages
from .rentflow_agent.llm_client import OpenAICompatibleClient


def replay(app,db,session_id,content,raw=None,model=False):
    if not isinstance(content,str) or not content.strip() or len(content)>50000:raise ValueError('请填写邮件原文（最多50000字）')
    previous={}
    if session_id:
        row=db.execute('SELECT state_json FROM rental_lab_sessions WHERE id=?',(session_id,)).fetchone()
        if not row:raise ValueError('测试会话不存在，请新建会话')
        previous=json.loads(row['state_json'])
    else:session_id=secrets.token_urlsafe(18)
    from .mail_content import current_business_text
    sources={'current':current_business_text(content)}
    history=previous.get('history',[])
    question=next((i['text'] for i in reversed(history) if i['speaker']=='assistant'),'')
    if model:
        if not app.config.get('LLM_API_KEY'):raise ValueError('尚未配置模型；可先用结构化离线回放')
        messages=extraction_messages(previous,sources,question);messages[0]['content']+=DIALOGUE_EXTENSION
        raw=OpenAICompatibleClient(app.config['LLM_BASE_URL'],app.config['LLM_API_KEY'],app.config['LLM_MODEL'],
            timeout=app.config['LLM_TIMEOUT'],connect_retries=app.config['LLM_RETRIES']).complete(messages)
    if not isinstance(raw,dict):raise ValueError('结构化结果必须是JSON对象；离线回放不会调用真实模型')
    from .rental_preferences import reply_preferences
    state,results,output=process_turn(previous,raw,sources,'lab-'+str(len(history)), 'LAB',question,bool(question),preferences=reply_preferences(db))
    state['history']=[*history,{'speaker':'customer','text':content},{'speaker':'assistant','text':output['reply']}][-100:]
    db.execute('INSERT INTO rental_lab_sessions(id,state_json) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET state_json=excluded.state_json,updated_at=CURRENT_TIMESTAMP',
        (session_id,json.dumps(state,ensure_ascii=False)))
    return {'session_id':session_id,'mode':'真实模型解析 / 不发信' if model else '结构化离线回放 / 不调用模型、不发信',
            'reply':output['reply'],'decision':output['active_plan'],'offices':state['office_contexts'],
            'history':state['history'],'metadata':output['metadata']}


def readiness(app,db):
    config=app.config
    return [
        {'name':'模型配置','status':'configured' if config.get('LLM_API_KEY') and config.get('LLM_BASE_URL') else 'missing','detail':'只检查是否配置，未验证真实响应质量'},
        {'name':'绑定邮箱','status':'configured' if db.execute('SELECT 1 FROM mail_accounts').fetchone() else 'missing','detail':'未发送测试信；请使用邮箱配置中的连接测试，再做自有邮箱收发验证'},
        {'name':'真实邮件进箱与回复','status':'unverified','detail':'需要自有测试邮箱完成收发、线程关联、附件和退订联调'},
        {'name':'真实成交','status':'unverified','detail':'只以可核验的签约、付款和交付结果统计，演示和条件齐全均不算成交'},
    ]
