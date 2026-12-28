"""Fill explicit Word application placeholders using sender-owned facts only."""
import io
import re
from zipfile import ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree as ET

W='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
PLACEHOLDER=re.compile(r'\{\{\s*([A-Za-z_][A-Za-z0-9_ ]{0,80})\s*\}\}')
SIGNATURE=re.compile(r'signature|initials|agree|consent|certify|accept',re.I)


def fill_docx(data,fields):
    from .rental_fulfillment import FIELD_ALIASES,FIELDS
    if len(data)>8*1024**2:raise ValueError('Word application exceeds size limit')
    report={'filled':[],'missing_required':[],'signature_fields':[],'signed':False}
    with ZipFile(io.BytesIO(data)) as archive:
        names=archive.namelist()
        if len(names)>1000 or len(names)!=len(set(names)) or sum(x.file_size for x in archive.infolist())>32*1024**2:
            raise ValueError('Word application archive exceeds limits')
        if any('vbaproject' in n.lower() or n.startswith('word/embeddings/') for n in names):
            raise ValueError('Active or embedded application content is unsupported')
        content=archive.read('word/document.xml')
        if b'<!DOCTYPE' in content or b'<!ENTITY' in content:raise ValueError('Unsupported XML declaration')
        namespaces={}
        for _,(prefix,uri) in ET.iterparse(io.BytesIO(content),events=['start-ns']):
            namespaces[prefix]=uri
            if not re.fullmatch(r'ns\d+',prefix):ET.register_namespace(prefix,uri)
        document=ET.fromstring(content)
        title=' '.join(t.text or '' for t in document.iter(W+'t'))[:30000]
        if not re.search(r'(?:rental|lease|tenant|guarantor)\s+application|租赁申请|承租申请',title,re.I):
            return data,{**report,'not_application':True}

        def value(name):
            name=name.strip()
            if SIGNATURE.search(name):
                report['signature_fields'].append(name);return None
            field=name if name in FIELDS else FIELD_ALIASES.get(re.sub('[^a-z0-9]','',name.casefold()))
            if not field or not fields.get(field):
                report['missing_required'].append(name);return None
            report['filled'].append(name)
            return fields[field]

        # Plain placeholders may span several Word runs. Preserve runs containing
        # fields/bookmarks/drawings rather than rewriting their semantics.
        for paragraph in document.iter(W+'p'):
            texts=list(paragraph.iter(W+'t'))
            text=''.join(t.text or '' for t in texts)
            if not PLACEHOLDER.search(text):continue
            if any(next(paragraph.iter(W+tag),None) is not None for tag in ('fldChar','fldSimple','drawing','bookmarkStart','sdt')):
                report['missing_required'].append('Complex application field');continue
            def substitute(match):
                result=value(match[1])
                return result if result is not None else match[0]
            replaced=PLACEHOLDER.sub(substitute,text)
            if texts and replaced!=text:
                texts[0].text=replaced;texts[0].set('{http://www.w3.org/XML/1998/namespace}space','preserve')
                for node in texts[1:]:node.text=''
        # Content controls are filled only when an explicit tag names our field.
        for control in document.iter(W+'sdt'):
            properties=control.find(W+'sdtPr')
            if properties is None:continue
            tag=properties.find(W+'tag')
            if tag is None:tag=properties.find(W+'alias')
            if tag is None:continue
            name=tag.get(W+'val','')
            content_node=control.find(W+'sdtContent')
            if content_node is None:continue
            unsupported={'checkbox','dropdownlist','combobox','date','picture','lock','docpartobj','docpartlist'}
            if any(node.tag.split('}')[-1].casefold() in unsupported for node in properties.iter()):
                report['missing_required'].append('Unsupported or locked application control');continue
            texts=list(content_node.iter(W+'t'))
            if not texts:continue
            if list(content_node.iter(W+'sdt')):
                report['missing_required'].append('Nested application field');continue
            result=value(name)
            if result is not None:
                texts[0].text=result
                for node in texts[1:]:node.text=''
        if not report['filled'] and not report['missing_required']:
            report['missing_required'].append('No supported application text fields')
        report={k:list(dict.fromkeys(v)) if isinstance(v,list) else v for k,v in report.items()}
        output=io.BytesIO()
        serialized=ET.tostring(document,encoding='utf-8',xml_declaration=True)
        # Word's compatibility attributes contain prefix names as text values;
        # keep declarations even when ElementTree sees no element using them.
        for prefix,uri in namespaces.items():
            attribute='xmlns:'+prefix if prefix else 'xmlns'
            if (attribute+'=').encode() not in serialized:document.set(attribute,uri)
        serialized=ET.tostring(document,encoding='utf-8',xml_declaration=True)
        with ZipFile(output,'w',ZIP_DEFLATED) as generated:
            for info in archive.infolist():
                generated.writestr(info,serialized if info.filename=='word/document.xml' else archive.read(info.filename))
        return output.getvalue(),report
