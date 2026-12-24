"""Bounded document extraction, run in an isolated process for each attachment."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.etree import ElementTree
from zipfile import ZipFile
from .attachment_detection import detect_type, dedupe_text, pdf_pages, readable_text

MAX_CHARS = 48000
MAX_PAGES = 20


def _ocr(image, directory):
    """Recognize Chinese and English print using Tesseract."""
    from PIL import ImageOps

    if image.width * image.height > 24_000_000:
        raise ValueError("图片分辨率过高，请缩小后提供")
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((3500, 3500))
    path = Path(directory) / "ocr.png"
    image.save(path)
    for mode in ("3", "6"):
        result = subprocess.run(
            ["tesseract", str(path), "stdout", "-l", "eng+chi_sim", "--psm", mode],
            capture_output=True, timeout=35, check=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if text:
            return text
    return ""


def _check_zip(data):
    """Bound expanded Office content before opening a zipped document."""
    with ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) > 10000 or sum(i.file_size for i in archive.infolist()) > 80 * 1024**2:
            raise ValueError("文档展开后过大")


def parse_document(data, filename, content_type=''):
    """Read document text, tables and scanned content with explicit partial warnings."""
    kind, warnings = detect_type(data, filename, content_type)
    suffix = '.' + kind
    pieces, pages, total_pages = [], [], None
    with tempfile.TemporaryDirectory(prefix="mailpilot-attachment-") as directory:
        if suffix == ".pdf":
            pieces, pages, pdf_warnings, total_pages = pdf_pages(data, directory, _ocr, MAX_PAGES, MAX_CHARS)
            warnings.extend(pdf_warnings)
        elif suffix == ".docx":
            _check_zip(data)
            with ZipFile(io.BytesIO(data)) as archive:
                parts = ["word/document.xml"] + [
                    n for n in archive.namelist() if n.startswith(("word/header", "word/footer")) and n.endswith(".xml")
                ]
                for name in parts:
                    root = ElementTree.fromstring(archive.read(name))
                    for paragraph in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
                        pieces.append("".join(
                            node.text or "" for node in paragraph.iter()
                            if node.tag == "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"
                        ))
                images = [n for n in archive.namelist() if n.startswith("word/media/")]
                if images:
                    from PIL import Image
                    for name in images[:10]:
                        try:
                            pieces.append(_ocr(Image.open(io.BytesIO(archive.read(name))), directory))
                        except Exception:
                            warnings.append("Word 中有图片未能识别")
                    if len(images) > 10:
                        warnings.append("Word 图片超过10张，仅识别前10张")
        elif suffix == ".doc":
            path = Path(directory) / "document.doc"
            path.write_bytes(data)
            result = subprocess.run(["antiword", str(path)], capture_output=True, check=True, timeout=30)
            pieces.append(result.stdout.decode("utf-8", errors="replace"))
        elif suffix in {".xlsx", ".xlsm"}:
            from openpyxl import load_workbook

            _check_zip(data)
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
            try:
                for sheet in workbook.worksheets[:20]:
                    pieces.append("工作表 " + sheet.title)
                    if (sheet.max_row or 0) > 10000 or (sheet.max_column or 0) > 100:
                        warnings.append("Excel 工作表仅解析前10000行、100列")
                    for row in sheet.iter_rows(max_row=min(sheet.max_row or 10000, 10000),
                                               max_col=min(sheet.max_column or 100, 100), values_only=True):
                        pieces.append(" | ".join(str(v) if v is not None else "" for v in row))
                        if sum(map(len, pieces)) > MAX_CHARS:
                            break
                    if sum(map(len, pieces)) > MAX_CHARS:
                        warnings.append("Excel 后续内容超出文本解析范围")
                        break
                if len(workbook.worksheets) > 20:
                    warnings.append("Excel 仅解析前20个工作表")
            finally:
                workbook.close()
            with ZipFile(io.BytesIO(data)) as archive:
                images = [name for name in archive.namelist() if name.startswith("xl/media/")]
                if images:
                    from PIL import Image
                    for name in images[:10]:
                        try:
                            pieces.append(_ocr(Image.open(io.BytesIO(archive.read(name))), directory))
                        except Exception:
                            warnings.append("Excel 中有图片未能识别")
                    if len(images) > 10:
                        warnings.append("Excel 图片超过10张，仅识别前10张")
        elif suffix == ".xls":
            import xlrd

            with xlrd.open_workbook(file_contents=data, on_demand=True) as workbook:
                for sheet in workbook.sheets()[:20]:
                    pieces.append("工作表 " + sheet.name)
                    for index in range(min(sheet.nrows, 10000)):
                        pieces.append(" | ".join(str(v) for v in sheet.row_values(index)[:100]))
                        if sum(map(len, pieces)) > MAX_CHARS:
                            break
                    if sum(map(len, pieces)) > MAX_CHARS:
                        warnings.append("Excel 后续内容超出文本解析范围")
                        break
                    if sheet.nrows > 10000 or sheet.ncols > 100:
                        warnings.append("Excel 部分行列超出解析范围")
                if workbook.nsheets > 20:
                    warnings.append("Excel 仅解析前20个工作表")
        elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}:
            from PIL import Image, ImageSequence

            with Image.open(io.BytesIO(data)) as image:
                for index, frame in enumerate(ImageSequence.Iterator(image)):
                    if index >= 10:
                        warnings.append("图片超过10帧，仅识别前10帧")
                        break
                    try:
                        value = dedupe_text(_ocr(frame.copy(), directory))
                        if not readable_text(value):
                            raise ValueError('图片未识别到可靠文字')
                        pieces.append(value)
                        pages.append({'page': index + 1, 'method': 'ocr', 'status': 'success', 'chars': len(value), 'warnings': []})
                    except Exception:
                        warnings.append(f'图片第{index + 1}帧识别失败或无可靠文字')
                        pages.append({'page': index + 1, 'method': 'ocr', 'status': 'failed', 'chars': 0, 'warnings': ['识别失败或无可靠文字']})
        else:
            raise ValueError("附件格式暂不支持解析")
    text = "\n".join(pieces).strip()
    if len(text) > MAX_CHARS:
        warnings.append("附件文本超过48000字，已截取")
    if not text:
        warnings.append("未识别到可用文字")
    methods = {page['method'] for page in pages}
    method = 'mixed' if 'mixed' in methods or len(methods) > 1 else next(iter(methods), 'text')
    partial = any(page['status'] != 'success' for page in pages) or any(
        not warning.startswith(('文件扩展名', '邮件MIME')) for warning in warnings)
    return {"text": text[:MAX_CHARS], "warnings": list(dict.fromkeys(warnings)),
            'detected_type': kind, 'method': method, 'pages': pages, 'total_pages': total_pages,
            'status': 'failed' if not text else 'partial' if partial else 'success'}


if __name__ == "__main__":
    try:
        content = sys.stdin.buffer.read(20 * 1024**2 + 1)
        if len(content) > 20 * 1024**2:
            raise ValueError("单个附件超过20 MB")
        result = parse_document(content, sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else '')
    except Exception as exc:
        result = {"text": "", 'detected_type': 'unknown', 'method': 'unknown', 'pages': [], 'status': 'failed',
                  "warnings": [str(exc) if isinstance(exc, ValueError) else "附件解析失败，请下载核对"]}
    print(json.dumps(result, ensure_ascii=True))
