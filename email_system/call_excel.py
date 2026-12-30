"""On-demand Excel handoffs from the same live projection as the call page."""
from io import BytesIO
from math import ceil
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment,Font,PatternFill
from openpyxl.worksheet.table import Table,TableStyleInfo
from openpyxl.utils import get_column_letter

from .call_requests import EXPORT_HEADERS,export_values,rows

SUMMARY_FIELDS=['编号','中介姓名','中介公司','对方电话号码（未核验）','房源地址','房号/套间','面积',
    '报价/费用原话（非确认全包月租）','状态','负责人','待沟通事项','来源邮件编号']
SUMMARY_HEADERS=['编号','中介姓名','中介公司','联系电话（未核验）','房源地址','房号 / 套间','面积',
    '报价原话（待核实）','跟进状态','跟进业务员','待沟通事项','来源邮件编号']
WIDTHS=[8,18,18,28,44,13,13,60,12,16,55,15]
ILLEGAL=re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def put(sheet,row,values):
    for col,value in enumerate(values,1):
        cell=sheet.cell(row,col)
        if isinstance(value,str):
            # Customer mail and filenames must remain literal text, including
            # strings beginning with '='. Do not create spreadsheet formulas.
            cell.value=ILLEGAL.sub('',value)[:32767]
            cell.data_type='s'
        else:cell.value=value


def style(sheet,headers,widths,table_name):
    header_fill=PatternFill('solid',fgColor='E8EEF7')
    font=Font(name='Microsoft YaHei',size=10,color='172B4D')
    for col,width in enumerate(widths,1):sheet.column_dimensions[get_column_letter(col)].width=width
    for row in sheet:
        for cell in row:
            cell.font=font;cell.alignment=Alignment(vertical='top',wrap_text=True)
    for cell in sheet[1]:
        cell.font=Font(name='Microsoft YaHei',size=10,bold=True,color='172B4D')
        cell.fill=header_fill;cell.alignment=Alignment(horizontal='center',vertical='center',wrap_text=True)
    sheet.row_dimensions[1].height=36
    for number in range(2,sheet.max_row+1):
        lines=1
        for col,width in enumerate(widths,1):
            value=str(sheet.cell(number,col).value or '')
            count=sum(max(1,ceil(sum(2 if ord(c)>127 else 1 for c in part)/max(width-2,1))) for part in value.splitlines())
            lines=max(lines,count)
        sheet.row_dimensions[number].height=min(180,max(42,lines*14+12))
    sheet.freeze_panes='C2';sheet.sheet_view.zoomScale=85
    if sheet.max_row>1:
        table=Table(displayName=table_name,ref=f'A1:{get_column_letter(len(headers))}{sheet.max_row}')
        table.tableStyleInfo=TableStyleInfo(name='TableStyleLight9',showRowStripes=False,showColumnStripes=False)
        sheet.add_table(table)
    else:sheet.auto_filter.ref=f'A1:{get_column_letter(len(headers))}1'


def export(db,status='all',query=''):
    """No stored export file, new mail, model call or business-data write."""
    return export_rows(rows(db,status,query))


def export_rows(requests):
    workbook=Workbook();brief=workbook.active;brief.title='业务员交接'
    complete=workbook.create_sheet('完整资料29列')
    put(brief,1,SUMMARY_HEADERS);put(complete,1,EXPORT_HEADERS)
    indexes=[EXPORT_HEADERS.index(key) for key in SUMMARY_FIELDS]
    for number,values in enumerate(export_values(requests),2):
        put(complete,number,values)
        summary=[values[i] for i in indexes]
        for i,key in enumerate(SUMMARY_FIELDS):
            if not summary[i] and key in {'负责人','房号/套间','面积'}:summary[i]='待补充'
        put(brief,number,summary)
        if values[21] is not None:brief.cell(number,12).hyperlink=f"#'完整资料29列'!A{number}"
    style(brief,SUMMARY_HEADERS,WIDTHS,'CallBriefings')
    full_widths=[10,18,18,32,40,56,36,24,44,14,14,65,40,28,65,90,12,18,56,55,24,16,55,36,65,50,65,24,24]
    style(complete,EXPORT_HEADERS,full_widths,'CompleteCallDetails')
    workbook.active=0
    output=BytesIO();workbook.save(output)
    return output.getvalue()
