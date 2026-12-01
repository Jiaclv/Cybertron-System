from __future__ import annotations

from io import BytesIO
from pathlib import Path

SUPPORTED_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".pdf", ".docx"}
MAX_FILE_SIZE = 12 * 1024 * 1024


def parse_document(filename: str, payload: bytes) -> list[dict]:
    if not payload:
        raise ValueError("文件内容为空")
    if len(payload) > MAX_FILE_SIZE:
        raise ValueError("单个文件不能超过 12 MB")
    extension = Path(filename).suffix.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("当前支持 TXT、Markdown、CSV、JSON、PDF、DOCX；扫描 PDF 需后续接入 OCR")
    if extension in {".txt", ".md", ".csv", ".json"}:
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = payload.decode("gb18030")
        raw_pages = text.split("\f")
    elif extension == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(payload))
        raw_pages = [(page.extract_text() or "") for page in reader.pages]
    else:
        from docx import Document
        document = Document(BytesIO(payload))
        lines = [paragraph.text for paragraph in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                lines.append(" | ".join(cell.text for cell in row.cells))
        raw_pages = ["\n".join(lines)]
    pages = [{"page": index, "text": text} for index, text in enumerate(raw_pages, start=1) if text.strip()]
    if not pages:
        raise ValueError("未提取到文本；扫描件需要先接入 OCR，当前未静默生成空需求")
    return pages
