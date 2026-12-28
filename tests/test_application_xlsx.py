import io
import openpyxl
import pytest
from email_system.application_xlsx import fill_xlsx
from email_system.deployment_readiness import assess
from test_rental_autonomy import auto_app


def form(*,title='Rental Application',unknown=False,formula=False):
    b=openpyxl.Workbook();s=b.active;s['A1']=title
    s['A2']='{{tenant_legal_name}}';s['A3']='{{guarantor_legal_name}}';s['A4']='{{TenantSignature}}'
    if unknown:s['A5']='{{UnknownRequired}}'
    if formula:s['A6']='=1+1'
    out=io.BytesIO();b.save(out);b.close();return out.getvalue()


def test_spreadsheet_application_preserves_roles_signatures_and_literal_company_names():
    data,report=fill_xlsx(form(),{'tenant_legal_name':'=Synthetic B','guarantor_legal_name':'Synthetic A'})
    assert not report['signed'] and not report['missing_required']
    b=openpyxl.load_workbook(io.BytesIO(data),data_only=False)
    try:
        assert b.active['A2'].value=='=Synthetic B' and b.active['A2'].data_type=='s'
        assert b.active['A3'].value=='Synthetic A'
        assert b.active['A4'].value=='{{TenantSignature}}'
    finally:b.close()


def test_spreadsheet_unknown_fields_block_completion_and_bills_are_unchanged():
    _,report=fill_xlsx(form(unknown=True),{'tenant_legal_name':'B','guarantor_legal_name':'A'})
    assert 'UnknownRequired' in report['missing_required']
    bill=form(title='Water invoice')
    assert fill_xlsx(bill,{})[0]==bill
    with pytest.raises(ValueError):fill_xlsx(form(formula=True),{})


def test_spreadsheet_bytes_are_automatically_prepared_and_cached(auto_app):
    from email_system.db import get_db
    from email_system.rental_fulfillment import save_fields,prepare_forms
    from test_autonomous_consolidation import execution_case,bill_attachment
    r=auto_app.state.runtime
    with r.context():
        db=get_db();case=execution_case(db,r)
        save_fields(db,{'tenant_legal_name':'Synthetic B LLC','guarantor_legal_name':'Synthetic A LLC'})
        inbound,attachment=bill_attachment(db,case,form())
        db.execute("UPDATE external_attachments SET filename='application.xlsx',content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' WHERE id=?",(attachment,))
        result=prepare_forms(db,inbound)
        assert result[0]['document_id'] and not result[0]['signed']
        row=db.execute('SELECT filename FROM rental_company_documents WHERE id=?',(result[0]['document_id'],)).fetchone()
        assert row['filename'].endswith('-unsigned.xlsx')
        assert prepare_forms(db,inbound)==result


def test_static_preflight_does_not_expose_secrets_or_claim_live_readiness():
    import json
    config={'LLM_API_KEY':'sensitive-test-value','SECRET_KEY':'secret-value','DATABASE_URL':'postgresql://user:private-password@db/db'}
    before=dict(config);report=assess(config)
    assert config==before and not report['production_ready']
    text=json.dumps(report)
    for value in ['sensitive-test-value','secret-value','private-password']:assert value not in text


def test_grouped_hidden_columns_are_not_filled():
    book=openpyxl.load_workbook(io.BytesIO(form()))
    book.active.column_dimensions.group('A','C',hidden=True)
    out=io.BytesIO();book.save(out);book.close()
    data,report=fill_xlsx(out.getvalue(),{'tenant_legal_name':'B','guarantor_legal_name':'A'})
    assert not report['filled'] and report['missing_required']


def test_unknown_non_english_placeholder_blocks_a_partly_completed_form():
    book=openpyxl.load_workbook(io.BytesIO(form()))
    book.active['A5']='{{未知必填字段}}'
    out=io.BytesIO();book.save(out);book.close()
    _,report=fill_xlsx(out.getvalue(),{'tenant_legal_name':'B','guarantor_legal_name':'A'})
    assert '未知必填字段' in report['missing_required']
