"""Typed broker import: preserve source relationships and contact stop decisions."""
import copy
import json
import pytest

from email_system import create_app
from email_system.db import get_db
from email_system.broker_directory import FIELDS, synchronize_profiles, search_emails, source_rows_for
from email_system.overview import directory


@pytest.fixture
def broker_db():
    app=create_app({'TESTING':True,'RENTAL_AUTONOMOUS_ENABLED':True,'RENTAL_WORKFLOW':'application'})
    with app.context():
        yield get_db()


def source(number=2,**overrides):
    values={field:None for field in FIELDS}
    values.update(broker_id='001',full_name='First Broker',company_name='Office Leasing Co',
                  job_title='Leasing Advisor',office_address='Office headquarters only',
                  city='Testville',state='CA',postal_code='00123',country='US',scope_status='review',
                  business_email='one@broker.test; two@broker.test',mobile_phone='+0012345678',
                  license_numbers='CA: 000123',source_codes='source_a',
                  biography_excerpt='Office leasing with literal 10% terms',last_seen_at='2026-12-29T00:00:00')
    values.update(overrides)
    return {'source_hash':'a'*64,'source_sheet':'经纪人','source_row':number,'data':values}


def profile(db,email,rows,active=0):
    db.execute('INSERT INTO rental_contacts(email,label,active,timezone,source) VALUES(?,?,?,?,?)',
               (email,'Operator label',active,'America/Los_Angeles','broker_import'))
    db.execute('''INSERT INTO broker_contact_profiles(email,intake_state,names_json,companies_json,
        source_rows_json,source_hash) VALUES(?,'needs_scope_validation','[]','[]',?,?)''',
        (email,json.dumps(rows,ensure_ascii=False),'a'*64))


def test_all_21_columns_multiple_addresses_sources_and_idempotency(broker_db):
    db=broker_db
    first=source();second=source(3,full_name='Different Broker',company_name='Another Company',business_email='one@broker.test')
    profile(db,'one@broker.test',[first,second]);profile(db,'two@broker.test',[first],1)
    db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','one@broker.test','Keep stopped')")
    before=[tuple(r)for r in db.execute('SELECT * FROM rental_contacts ORDER BY email')]
    raw=[r['source_rows_json']for r in db.execute('SELECT source_rows_json FROM broker_contact_profiles ORDER BY email')]
    result=synchronize_profiles(db,{'a'*64:'brokers.xlsx'})
    assert result['inserted_records']==2 and result['inserted_email_associations']==3
    assert result['profile_emails']==2 and len(FIELDS)==21
    assert set(FIELDS)<={r['name']for r in db.execute('PRAGMA table_info(broker_directory_records)')}
    records=source_rows_for(db,['one@broker.test'])['one@broker.test']
    assert len(records)==2 and len(records[0]['data'])==21
    assert records[0]['data']['mobile_phone']=='+0012345678'
    assert records[0]['data']['postal_code']=='00123'
    assert records[0]['source_file']=='brokers.xlsx'
    assert records[0]['data']['office_address']=='Office headquarters only'
    again=synchronize_profiles(db,{'a'*64:'brokers.xlsx'})
    assert again['inserted_records']==again['inserted_email_associations']==0
    assert before==[tuple(r)for r in db.execute('SELECT * FROM rental_contacts ORDER BY email')]
    assert raw==[r['source_rows_json']for r in db.execute('SELECT source_rows_json FROM broker_contact_profiles ORDER BY email')]
    assert db.execute("SELECT reason FROM rental_suppressions WHERE target='one@broker.test'").fetchone()['reason']=='Keep stopped'


def test_conflicting_same_source_row_fails_before_writing(broker_db):
    db=broker_db
    first=source();second=copy.deepcopy(first);second['data']['job_title']='Contradictory role'
    profile(db,'one@broker.test',[first]);profile(db,'two@broker.test',[second])
    with pytest.raises(ValueError,match='冲突'):synchronize_profiles(db)
    assert db.execute('SELECT COUNT(*) n FROM broker_directory_records').fetchone()['n']==0


def test_reimport_conflicting_source_never_overwrites_native_fields(broker_db):
    db=broker_db;row=source();profile(db,'one@broker.test',[row]);synchronize_profiles(db)
    row['data']['company_name']='Changed silently'
    db.execute('UPDATE broker_contact_profiles SET source_rows_json=?',(json.dumps([row]),))
    with pytest.raises(ValueError,match='冲突'):synchronize_profiles(db)
    assert db.execute('SELECT company_name FROM broker_directory_records').fetchone()['company_name']=='Office Leasing Co'


def test_wrong_source_email_is_rejected(broker_db):
    db=broker_db;profile(db,'unrelated@broker.test',[source()])
    with pytest.raises(ValueError,match='邮箱'):synchronize_profiles(db)
    assert db.execute('SELECT COUNT(*) n FROM broker_directory_records').fetchone()['n']==0


def test_explicit_demo_rows_remain_out_of_business_directory(broker_db):
    db=broker_db;profile(db,'one@broker.test',[source(source_codes='demo_synthetic')])
    result=synchronize_profiles(db)
    assert result['excluded_synthetic_rows']==1 and result['inserted_records']==0


def test_search_native_fields_literal_wildcards_and_shared_email_cell(broker_db):
    db=broker_db
    profile(db,'one@broker.test',[source()]);profile(db,'two@broker.test',[source()])
    synchronize_profiles(db)
    for query in ['Testville','+0012345678','00123','CA: 000123','Leasing Advisor','10%']:
        assert search_emails(db,query)=={'one@broker.test','two@broker.test'}
    assert search_emails(db,"%' OR 1=1 --")==set()
    assert {r['email']for r in directory(db,'one@broker.test')}=={'one@broker.test'}
    assert len(directory(db,'Testville'))==2
    assert len(source_rows_for(db,['two@broker.test']))==1
    assert source_rows_for(db,[])=={}


def test_enable_all_source_classes_without_overriding_stop_rules(broker_db):
    from email_system.broker_directory import enable_business_contact_pool
    db=broker_db
    for index,email in enumerate(['one@broker.test','two@broker.test','stopped@broker.test']):
        profile(db,email,[source(index+2,business_email=email)])
    db.execute("UPDATE broker_contact_profiles SET intake_state='excluded_by_source' WHERE email='one@broker.test'")
    db.execute("INSERT INTO rental_suppressions(scope,target,reason) VALUES('contact','stopped@broker.test','unsubscribe')")
    synchronize_profiles(db)
    result=enable_business_contact_pool(db)
    assert result['newly_enabled']==2 and result['stopped_contacts_skipped']==1
    states={r['email']:r['active']for r in db.execute('SELECT email,active FROM rental_contacts')}
    assert states['one@broker.test']==states['two@broker.test']==1
    assert states['stopped@broker.test']==0
    assert db.execute('SELECT COUNT(*) n FROM mail_jobs').fetchone()['n']==0
    assert db.execute("SELECT intake_state FROM broker_contact_profiles WHERE email='one@broker.test'").fetchone()['intake_state']=='excluded_by_source'
    assert enable_business_contact_pool(db)['newly_enabled']==0
