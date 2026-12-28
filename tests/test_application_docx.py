import io
from zipfile import ZipFile,ZIP_DEFLATED
from xml.etree import ElementTree as ET
import pytest
from email_system.application_docx import fill_docx,W


def form(text='Rental Application',unknown=False):
    extra='<w:p><w:r><w:t>{{unknown_required}}</w:t></w:r></w:p>' if unknown else ''
    xml=('''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" mc:Ignorable="w14"><w:body><w:p><w:r><w:t>'''+text+'''</w:t></w:r></w:p><w:p><w:r><w:t>{{tenant_</w:t></w:r><w:r><w:t>legal_name}}</w:t></w:r></w:p><w:p><w:r><w:t>{{TenantSignature}}</w:t></w:r></w:p><w:sdt><w:sdtPr><w:tag w:val="guarantor_legal_name"/></w:sdtPr><w:sdtContent><w:p><w:r><w:t>company A</w:t></w:r></w:p></w:sdtContent></w:sdt>'''+extra+'''</w:body></w:document>''')
    output=io.BytesIO()
    with ZipFile(output,'w',ZIP_DEFLATED) as z:
        z.writestr('word/document.xml',xml)
        z.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr('_rels/.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
    return output.getvalue()


def test_word_application_keeps_roles_signatures_and_compatibility_namespaces():
    data,report=fill_docx(form(),{'tenant_legal_name':'Synthetic B LLC','guarantor_legal_name':'Synthetic A LLC'})
    assert not report['signed'] and not report['missing_required']
    assert report['signature_fields']==['TenantSignature']
    with ZipFile(io.BytesIO(data)) as z:
        xml=z.read('word/document.xml');root=ET.fromstring(xml)
        assert b'xmlns:w14=' in xml
        text=' '.join(t.text or '' for t in root.iter(W+'t'))
        assert 'Synthetic B LLC' in text and 'Synthetic A LLC' in text
        assert '{{TenantSignature}}' in text


def test_word_unknown_fields_block_completion_and_ordinary_documents_are_unchanged():
    _,report=fill_docx(form(unknown=True),{'tenant_legal_name':'B','guarantor_legal_name':'A'})
    assert 'unknown_required' in report['missing_required']
    ordinary=form('Water Utility Statement')
    assert fill_docx(ordinary,{'tenant_legal_name':'B'})==(ordinary,{'filled':[],'missing_required':[],'signature_fields':[],'signed':False,'not_application':True})


def test_word_with_embedded_active_content_is_rejected():
    output=io.BytesIO(form())
    with ZipFile(output,'a') as z:z.writestr('word/vbaProject.bin',b'unused')
    with pytest.raises(ValueError):fill_docx(output.getvalue(),{})


def test_complex_word_paragraph_is_not_flattened():
    with ZipFile(io.BytesIO(form())) as source:
        output=io.BytesIO()
        with ZipFile(output,'w') as target:
            for name in source.namelist():
                data=source.read(name)
                if name=='word/document.xml':
                    data=data.replace(b'<w:t>{{tenant_',b'<w:bookmarkStart w:id="1" w:name="field"/><w:t>{{tenant_')
                target.writestr(name,data)
    _,report=fill_docx(output.getvalue(),{'tenant_legal_name':'B','guarantor_legal_name':'A'})
    assert 'Complex application field' in report['missing_required']
    assert 'tenant_legal_name' not in report['filled']


def test_received_word_form_runs_through_attachment_bytes_and_authorized_storage(auto_app):
    from email_system.db import get_db
    from email_system.rental_fulfillment import prepare_forms,save_fields,authorized_attachments
    from test_autonomous_consolidation import execution_case,bill_attachment
    runtime=auto_app.state.runtime
    with runtime.context():
        db=get_db();case=execution_case(db,runtime)
        save_fields(db,{'tenant_legal_name':'Synthetic B LLC','guarantor_legal_name':'Synthetic A LLC'})
        inbound,attachment=bill_attachment(db,case,form())
        db.execute("UPDATE external_attachments SET filename='rental-application.docx',content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document' WHERE id=?",(attachment,))
        result=prepare_forms(db,inbound)
        assert len(result)==1 and result[0]['document_id'] and not result[0]['signed']
        stored=db.execute('SELECT id,sha256 FROM rental_company_documents WHERE id=?',(result[0]['document_id'],)).fetchone()
        files=authorized_attachments(db,[dict(stored)])
        assert files[0]['filename'].endswith('-unsigned.docx')
        assert prepare_forms(db,inbound)==result


from test_rental_autonomy import auto_app
