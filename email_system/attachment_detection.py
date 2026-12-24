"""Content-based attachment identification and per-page PDF extraction helpers."""

import io
import re
from pathlib import Path
from zipfile import ZipFile, is_zipfile


def detect_type(data, filename, content_type=''):
    """Use signatures and real parsers instead of trusting a filename or MIME label."""
    suffix = Path(filename).suffix.lower()
    if data[:1024].lstrip().startswith(b'%PDF-'):
        kind = 'pdf'
    elif is_zipfile(io.BytesIO(data)):
        with ZipFile(io.BytesIO(data)) as archive:
            if len(archive.infolist()) > 10000 or sum(x.file_size for x in archive.infolist()) > 80 * 1024**2:
                raise ValueError('文档展开后过大')
            names = set(archive.namelist())
            kind = 'docx' if 'word/document.xml' in names else 'xlsx' if 'xl/workbook.xml' in names else 'unknown'
    elif data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        # The legacy Office readers validate this container before extracting text.
        import xlrd
        try:
            with xlrd.open_workbook(file_contents=data, on_demand=True):
                kind = 'xls'
        except xlrd.XLRDError:
            if b'W\x00o\x00r\x00d\x00D\x00o\x00c\x00u\x00m\x00e\x00n\x00t\x00' in data[:262144]:
                kind = 'doc'
            else:
                kind = 'unknown'
    else:
        from PIL import Image, UnidentifiedImageError
        try:
            with Image.open(io.BytesIO(data)) as image:
                kind = (image.format or '').lower()
                image.verify()
        except (UnidentifiedImageError, OSError, SyntaxError) as exc:
            raise ValueError('文件内容无法验证：不是支持的PDF、图片或Office文档，或文件已损坏') from exc
    if kind not in {'pdf', 'png', 'jpeg', 'webp', 'bmp', 'tiff', 'gif', 'doc', 'docx', 'xls', 'xlsx'}:
        raise ValueError('附件实际格式暂不支持解析')
    expected = {'.jpg': 'jpeg', '.tif': 'tiff', '.xlsm': 'xlsx'}.get(suffix, suffix.lstrip('.'))
    warnings = []
    if expected != kind:
        warnings.append(f'文件扩展名与实际内容不一致，已按{kind.upper()}解析')
    mime = content_type.split(';', 1)[0].strip().lower()
    if (mime == 'application/pdf' and kind != 'pdf') or (mime.startswith('image/') and kind not in {'png', 'jpeg', 'webp', 'bmp', 'tiff', 'gif'}):
        warnings.append('邮件MIME类型与实际内容不一致，已按实际内容解析')
    return kind, warnings


def dedupe_text(*texts):
    """Remove repeated lines, including overlaps between native text and OCR on the same page."""
    seen, lines = set(), []
    for text in texts:
        for line in text.splitlines():
            line = line.strip()
            key = re.sub(r'\s+', '', line).casefold()
            if key and key not in seen:
                lines.append(line)
                seen.add(key)
    return '\n'.join(lines)


def readable_text(text):
    """Reject empty, symbol-heavy, corrupt or highly repetitive extracted text."""
    compact = ''.join(text.split())
    if not compact:
        return False
    useful = sum(c.isalnum() for c in compact)
    if useful < 2 or useful / len(compact) < 0.45 or text.count('\ufffd') / len(compact) > 0.01:
        return False
    lines = [re.sub(r'\s+', '', line) for line in text.splitlines() if line.strip()]
    if len(lines) > 8 and len(set(lines)) / len(lines) < 0.2:
        return False
    return bool(re.search(r'[A-Za-z]{2,}|[\u4e00-\u9fff]{2,}', text))


def pdf_pages(data, directory, ocr, max_pages, max_chars):
    """Extract usable native text and OCR meaningful image regions with page provenance."""
    import pymupdf
    from PIL import Image
    pieces, pages, warnings = [], [], []
    with pymupdf.open(stream=data, filetype='pdf') as document:
        if document.needs_pass:
            raise ValueError('PDF 已加密，需要解密后重新提供')
        total = len(document)
        for index, page in enumerate(document):
            if index >= max_pages:
                warnings.append(f'PDF 超过{max_pages}页，仅解析前{max_pages}页')
                break
            raw_text = page.get_text(sort=True)
            native = dedupe_text(raw_text) if readable_text(raw_text) else ''
            rectangles = []
            for info in page.get_image_info():
                rect = pymupdf.Rect(info['bbox']) & page.rect
                if rect.get_area() >= page.rect.get_area() * 0.02:
                    rectangles.append(rect)
            rectangles.sort(key=lambda rect: -rect.get_area())
            unique = []
            for rect in rectangles:
                if not any((rect & existing).get_area() >= rect.get_area() * .9 for existing in unique):
                    unique.append(rect)
            if not native or any(rect.get_area() >= page.rect.get_area() * .7 for rect in unique):
                regions = [page.rect]
            else:
                regions = unique[:4]
                if len(unique) > 4:
                    warnings.append(f'PDF 第{index + 1}页图片区域过多，仅识别前4个区域')
            extracted, issues = [], []
            for rect in regions:
                try:
                    scale = min(2.5, 3500 / max(rect.width, rect.height, 1))
                    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect, alpha=False)
                    with Image.open(io.BytesIO(pixmap.tobytes('png'))) as image:
                        value = ocr(image, directory)
                    if readable_text(value):
                        extracted.append(value)
                    else:
                        issues.append('图片区域未识别到可靠文字')
                except Exception:
                    issues.append('图片文字识别失败')
            text = dedupe_text(native, *extracted)
            if raw_text.strip() and not native:
                issues.append('原文字层可读性不足，已尝试OCR')
            # A recovered corrupt text layer need not be treated as an incomplete page.
            incomplete = any(x != '原文字层可读性不足，已尝试OCR' for x in issues) or not text
            method = 'mixed' if native and extracted else 'text' if native else 'ocr'
            pages.append({'page': index + 1, 'method': method, 'status': 'partial' if text and incomplete else 'success' if text else 'failed',
                          'chars': len(text), 'warnings': list(dict.fromkeys(issues))})
            warnings.extend(f'PDF 第{index + 1}页：{issue}' for issue in dict.fromkeys(issues))
            if text:
                pieces.append(f'第{index + 1}页\n{text}')
            if sum(map(len, pieces)) > max_chars:
                warnings.append('PDF 后续页超出文本解析范围')
                break
    return pieces, pages, warnings, total
