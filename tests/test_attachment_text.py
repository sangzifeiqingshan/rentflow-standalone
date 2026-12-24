"""Attachment extraction and provenance regression checks."""

from io import BytesIO
from zipfile import ZipFile

import pymupdf
from openpyxl import Workbook

from email_system.attachment_parser import parse_document
from email_system.attachment_text import attachment_sources
from email_system.inbox_summary import _validated


def test_pdf_word_excel_text_and_table_extraction():
    with pymupdf.open() as document:
        page = document.new_page()
        text = "What will the space be used for? Please send company documents."
        page.insert_text((40, 60), (text + "\n") * 4)
        data = document.tobytes()
    assert "Please send company documents." in parse_document(data, "questions.pdf")["text"]

    docx = BytesIO()
    with ZipFile(docx, "w") as archive:
        archive.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:body><w:p><w:r><w:t>What size do you need?</w:t></w:r></w:p>
          <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Please send a company profile.</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
          </w:body></w:document>""")
    word = parse_document(docx.getvalue(), "requirements.docx")
    assert "What size do you need?" in word["text"] and "company profile" in word["text"]

    book = Workbook()
    book.active.append(["Question", "Required documents"])
    book.active.append(["What is your intended use?", "Company registration"])
    xlsx = BytesIO()
    book.save(xlsx)
    parsed = parse_document(xlsx.getvalue(), "requirements.xlsx")
    assert "intended use" in parsed["text"] and "Company registration" in parsed["text"]


def test_unreadable_attachment_is_reported_and_wrong_source_is_rejected():
    sources, warnings = attachment_sources({
        "attachment_contents": [{"index": 0, "filename": "broken.pdf", "data": b"broken"}],
    })
    assert not sources and warnings
    payload = {"subject_zh": "资料要求", "information": [],
               "questions": [], "materials": [{"text": "公司资料", "evidence": "Send company profile.",
                                              "evidence_zh": "请发送公司资料", "source_id": "attachment-1"}]}
    documents = [{"id": "body", "label": "邮件正文", "text": "Thank you."},
                 {"id": "attachment-1", "label": "requirements.pdf", "text": "Send company profile."}]
    result = _validated(payload, documents)
    assert result["materials"][0]["source"] == "requirements.pdf"
    payload["materials"][0]["source_id"] = "body"
    import pytest
    with pytest.raises(ValueError):
        _validated(payload, documents)
