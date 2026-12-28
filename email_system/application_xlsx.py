"""Fill explicit spreadsheet application fields; never evaluate formulas."""
import io
import re
from zipfile import ZipFile
import openpyxl

TOKEN=re.compile(r'\{\{\s*([^{}\r\n]{1,100}?)\s*\}\}')


def fill_xlsx(data,fields):
    from .rental_fulfillment import FIELD_ALIASES,FIELDS
    if len(data)>8*1024**2:raise ValueError('Spreadsheet application exceeds limit')
    with ZipFile(io.BytesIO(data)) as z:
        if len(z.infolist())>1000 or sum(i.file_size for i in z.infolist())>32*1024**2:raise ValueError('Spreadsheet expands beyond limit')
        if any('vbaproject' in n.casefold() or n.startswith(('xl/externalLinks/','xl/embeddings/')) for n in z.namelist()):
            raise ValueError('Active or external spreadsheet content is unsupported')
    book=openpyxl.load_workbook(io.BytesIO(data),data_only=False,keep_links=False)
    try:
        if len(book.worksheets)>20 or any(s.max_row*s.max_column>50000 for s in book.worksheets):
            raise ValueError('Spreadsheet application has too many cells')
        cells=[c for sheet in book.worksheets for row in sheet.iter_rows() for c in row if isinstance(c.value,str)]
        title=' '.join(c.value for c in cells if c.data_type!='f')[:30000]
        report={'filled':[],'missing_required':[],'signature_fields':[],'signed':False}
        if not re.search(r'(?:rental|lease|tenant|guarantor)\s+application|租赁申请|承租申请',title,re.I):
            return data,{**report,'not_application':True}
        # Returning a workbook with live formulas can evaluate or link data when
        # opened. Request a plain template instead, without modifying originals.
        if any(c.data_type=='f' for c in cells):raise ValueError('Application formulas require a plain template')
        for cell in cells:
            location=cell.parent.title+'!'+cell.coordinate
            if not TOKEN.search(cell.value):
                if '{{' in cell.value or '}}' in cell.value:report['missing_required'].append(location+': unsupported placeholder')
                continue
            from openpyxl.utils import column_index_from_string
            row_dimension=cell.parent.row_dimensions.get(cell.row)
            hidden_column=any(d.hidden and (d.min or column_index_from_string(d.index))<=cell.column<=(d.max or column_index_from_string(d.index)) for d in cell.parent.column_dimensions.values())
            if cell.parent.sheet_state!='visible' or cell.parent.protection.sheet or (row_dimension and row_dimension.hidden) or hidden_column:
                report['missing_required'].append(location+': hidden or protected field');continue
            def replace(match):
                name=match[1].strip()
                if re.search(r'signature|initials|agree|consent|accept|certify',name,re.I):
                    report['signature_fields'].append(name);return match[0]
                field=name if name in FIELDS else FIELD_ALIASES.get(re.sub('[^a-z0-9]','',name.casefold()))
                if not field or not fields.get(field):
                    report['missing_required'].append(name);return match[0]
                report['filled'].append(name)
                return fields[field]
            value=TOKEN.sub(replace,cell.value)
            cell.value=value
            # Authorized names can themselves start '='; they remain literal.
            cell.data_type='s'
        if not report['filled'] and not report['missing_required']:
            report['missing_required'].append('No supported application fields')
        report={k:list(dict.fromkeys(v)) if isinstance(v,list) else v for k,v in report.items()}
        output=io.BytesIO();book.save(output)
        return output.getvalue(),report
    finally:book.close()
