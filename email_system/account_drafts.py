"""Unverified credentials never enter the active sender pool."""
import json
from .account_import import _connection_settings
from .security import encrypt_secret
from .db import begin_write


def save_import(db,rows,source,digest):
    begin_write(db)
    try:
        for row in rows:
            password=row.pop('password');settings=row.pop('settings')
            values=row.pop('config_values',settings or {});issue=row.pop('config_issue','')
            if row['status']:continue
            email=row['email_address']
            if db.execute('SELECT 1 FROM mail_accounts WHERE LOWER(email_address)=? UNION ALL SELECT 1 FROM mail_account_drafts WHERE email_address=?',(email,email)).fetchone():
                row['status']='已有账号或待配置记录，已跳过';continue
            db.execute('''INSERT INTO mail_account_drafts(email_address,label,display_name,encrypted_password,config_json,config_issue,source_name,file_sha256)
                VALUES(?,?,?,?,?,?,?,?)''',(email,row['label'],row['display_name'],encrypt_secret(password),json.dumps(values),issue,source[:255],digest))
            row['status']='已保存，待补全服务器配置' if issue else '已保存，待测试连接'
        db.commit()
    except Exception:db.rollback();raise


def edit(db,ident,form):
    old=db.execute('SELECT * FROM mail_account_drafts WHERE id=?',(ident,)).fetchone()
    if not old:raise ValueError('待配置邮箱不存在或已经启用')
    fields=('smtp_host','smtp_port','security','imap_host','imap_port','imap_security')
    values={k:str(form.get(k,'')).strip() for k in fields}
    try:_connection_settings(values);issue=''
    except ValueError as error:issue=str(error)
    password=form.get('password','')
    if password and (len(password)>1024 or any(c in password for c in '\r\n\x00')):raise ValueError('密码格式无效')
    db.execute('UPDATE mail_account_drafts SET config_json=?,config_issue=?,encrypted_password=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',
        (json.dumps(values),issue,encrypt_secret(password) if password else old['encrypted_password'],ident));db.commit()


def activation_candidate(row):
    return {**_connection_settings(json.loads(row['config_json'])),'label':row['label'],'display_name':row['display_name'],
        'email_address':row['email_address'],'username':row['email_address'],'encrypted_password':row['encrypted_password']}
