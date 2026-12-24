"""Fictitious, precomputed examples used only by the isolated UI demo."""
import copy
import json

from .db import get_db
from .rental_application import save_projection
from .rental_requirements import VERSION, plan, reply_for


def seed_application_demo(app):
    base = {
        'rental_available': True, 'commercial_address': True, 'shared_office': False, 'independent_office': True,
        'independent_water_bill': True, 'independent_electricity_bill': True,
        'monthly_rent': {'amount': 4200, 'currency': 'USD', 'period': 'month'},
        'deposit_one_pay_one': True, 'rent_payment_methods': 'bank transfer',
        'garbage_bill': True, 'internet_bill': True, 'walkthrough_video': True, 'exterior_video': True,
        'door_sign_video': True, 'mail_receiving': True, 'mail_photo': True,
        'video_fee': {'items': [{'scope': 'all', 'amount': 80, 'currency': 'USD', 'unit': 'one time',
                               'quote': 'All indoor, outdoor and outdoor company-name filming together costs USD 80 one time.'}]},
        'mail_fee': {'items': [{'scope': 'both', 'amount': 15, 'currency': 'USD', 'unit': 'per month',
                              'quote': 'Receiving letters and sending photos together cost USD 15 per month.'}]},
        'sublease_allowed': True,
    }
    examples = [
        ('DEMO-SPA', 'agent@example.com', '10 Main Street, Los Angeles CA', {}, '条件齐全，待人工申请'),
        ('DEMO-002', 'video-agent@example.com', '20 Example Avenue, New York NY 10001',
         {'monthly_rent': {'amount': 5000, 'currency': 'USD', 'period': 'month'}, 'video_fee': None,
          'sublease_allowed': False, 'b_tenant_a_guarantor': True}, '预算内，视频收费待确认'),
        ('DEMO-003', 'review-agent@example.com', '30 Sample Road, Austin TX 78701',
         {'deposit_one_pay_one': False, 'payment_terms_detail': 'two-month deposit with monthly rent payments',
          'garbage_bill': False}, '押付及垃圾账单存在例外，待人工判断'),
        ('DEMO-004', 'shared-agent@example.com', '40 Sample Street, Seattle WA 98101',
         {'shared_office': True}, '共享办公室，不符合硬条件'),
        ('DEMO-005', 'tip-agent@example.com', '50 Example Avenue, Boston MA 02108',
         {'exterior_video': False, 'video_fee': None}, '室外拍摄嫌麻烦，自动询问付费补偿'),
    ]
    details = {}
    with app.state.runtime.context():
        db = get_db()
        for uid, (code, peer, address, overrides, description) in enumerate(examples, 1):
            values = copy.deepcopy(base)
            for field, item in overrides.items():
                if item is None:
                    values.pop(field, None)
                else:
                    values[field] = item
            rent = values['monthly_rent']['amount']
            if uid > 1:
                record = db.execute('INSERT INTO knowledge_records(code,address,price,area,agent_name,source_name) VALUES(?,?,?,?,?,?) RETURNING id',
                    (code, address, f'USD {rent}/month', '1000 sq ft', f'Demo Agent {uid}', '虚构演示数据')).fetchone()['id']
                db.execute('INSERT INTO knowledge_emails(record_id,email) VALUES(?,?)', (record, peer))
            else:
                db.execute("UPDATE knowledge_records SET area='1200 sq ft',agent_name='Demo Agent 1',source_name='虚构演示数据' WHERE code='DEMO-SPA'")
            proofs = {
                'rental_available': 'The premises are available to rent.',
                'commercial_address': 'This is a commercial address.',
                'shared_office': 'This is a shared office.' if values['shared_office'] else 'This is a dedicated office, not shared.',
                'independent_office': 'The room provides a separate, independent office environment.',
                'independent_water_bill': 'Full separate water bills are available for this premises.',
                'independent_electricity_bill': 'Full separate electricity bills are available for this premises.',
                'monthly_rent': f'The total rent is USD {rent} per month.',
                'deposit_one_pay_one': 'A one-month deposit and monthly rent payments are acceptable.' if values['deposit_one_pay_one'] else 'We require a two-month deposit with monthly rent payments.',
                'rent_payment_methods': 'bank transfer',
                'garbage_bill': 'Garbage bills are available.' if values['garbage_bill'] else 'We cannot provide garbage bills.',
                'internet_bill': 'Internet bills are available.',
                'walkthrough_video': 'We can record an indoor video showing the room and its actual condition.',
                'exterior_video': 'We can record an outdoor video of the premises and surroundings.' if values['exterior_video'] else 'Recording the outdoor condition is too much hassle for us.',
                'door_sign_video': 'We can print the tenant company name as a sign, place it outside at the entrance and film the sign from outdoors.',
                'mail_receiving': 'We can receive letters addressed to the tenant company.',
                'mail_photo': 'We can photograph received letters and send the photos.',
                'sublease_allowed': 'A permitted sublease is available.' if values['sublease_allowed'] else 'We cannot offer a sublease.',
                'b_tenant_a_guarantor': 'Company B may be the tenant and Company A the credit guarantor, subject to application review.',
                'payment_terms_detail': 'two-month deposit with monthly rent payments',
            }
            for field in ('video_fee', 'mail_fee'):
                if field in values:
                    proofs[field] = ' '.join(item['quote'] for item in values[field]['items'])
            body = '[DEMO: fictitious incoming mail; no live email or AI call.]\n\n' + '\n'.join(proofs[f] for f in values)
            state = {'workflow_version': VERSION, 'facts': {
                f: {'value': item, 'evidence': proofs[f], 'source_id': 'demo', 'message_key': f'demo-{uid}'}
                for f, item in values.items()}, 'conflicts': {}, 'intent': 'business', 'history': []}
            decision = plan(state)
            thread = f'<demo-thread-{uid}@example.com>'
            message = f'<demo-reply-{uid}@example.com>'
            subject = '[DEMO] Rental inquiry: ' + address
            stamp = f'2026-12-24 0{uid}:00:00'
            outgoing = '[DEMO: saved example; no email was sent.]\n\n' + reply_for(state, decision)
            db.execute("INSERT INTO mail_jobs(account_id,recipients,subject,body,scheduled_at,status,sent_at,outbound_id,knowledge_required) VALUES(1,?,?,?,?,'sent',?,?,0)",
                       (peer, subject, '[DEMO: simulated first enquiry, no email was sent.]', stamp, stamp, thread))
            db.execute('INSERT INTO auto_reply_threads(account_id,thread_key,state,peer,reply_count) VALUES(1,?,?,?,1)',
                       (thread, 'waiting_customer' if decision['status']=='collecting' else 'handoff', peer))
            db.execute("INSERT INTO auto_reply_messages(account_id,message_id,thread_key,sender,subject,status,question,reply_body,replied_at) VALUES(1,?,?,?,?,'replied',?,?,?)",
                       (message, thread, peer, 'Re: '+subject, body, outgoing, stamp))
            detail = {'uid': uid, 'subject': 'Re: '+subject, 'sender': peer, 'date': stamp,
                      'body': body, 'message_id': message, 'references': thread, 'in_reply_to': thread, 'attachments': [],
                      'demo_description': description}
            item = {**detail, 'status': 'ready', 'questions': [], 'materials': [],
                    'information': [{'text': description, 'source': '虚构演示正文'}]}
            details[uid] = detail
            db.execute('INSERT INTO inbox_sync_messages(account_id,uid_validity,message_uid,status,result_json) VALUES(1,1,?,?,?)',
                       (uid, 'done', json.dumps(item, ensure_ascii=False)))
            save_projection(db, 'mail:1:'+thread, message, code, 1, state, decision)
            db.execute("UPDATE rental_application_cases SET handoff_delivery='not_required' WHERE conversation_key=?", ('mail:1:'+thread,))
        db.execute('INSERT INTO reply_knowledge(title,question,answer,category,enabled) VALUES(?,?,?,?,1)',
                   ('演示：申请资料需真实授权', 'company registration documents', 'Provide only the actual authorized company documents during application review.', '租赁申请'))
        db.commit()
    return details
