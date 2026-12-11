from __future__ import annotations

import hashlib
import re
from io import BytesIO

import pytest

from server.services.document_model import PARSER_VERSION, parse_document


def _parse(filename: str, payload: bytes):
    return parse_document(filename, payload, hashlib.sha256(payload).hexdigest())


# ---------- 最小手工 PDF：只用来验证版面解析，不依赖外部文件 ----------

def _escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def make_pdf(pages: list[dict]) -> bytes:
    """pages 元素：{"lines": [(text, x, baseline_y, size, bold)], "rects": [(x, y, w, h)]}，坐标为 PDF 左下原点。"""
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        None,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
    ]
    kids = []
    for index, page in enumerate(pages):
        page_number, content_number = 5 + 2 * index, 6 + 2 * index
        kids.append(f"{page_number} 0 R")
        operations = []
        for text, x, y, size, bold in page["lines"]:
            operations.append(f"BT /F{'2' if bold else '1'} {size} Tf {x} {y} Td ({_escape(text)}) Tj ET")
        for x, y, width, height in page.get("rects", []):
            operations.append(f"{x} {y} {width} {height} re S")
        stream = "\n".join(operations).encode("latin-1")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_number} 0 R >>".encode())
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    startxref = len(output)
    output += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    output += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    output += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF".encode()
    return bytes(output)


def test_text_headings_list_items_and_value_lines():
    text = "东南亚某 230 kV 电站主变压器技术规范书\n\f\n1 总体要求\n1.1 本工程海拔不超过 1000 m。\n表 1 主变压器基本参数\n额定容量：240 MVA\n230 / 66 kV\n1.5 倍额定电压\n（1）投标人须提供铭牌\n1. General\n240 MVA\n"
    model = _parse("demo.txt", text.encode("utf-8"))
    kinds = [(block.kind, block.level) for block in model.blocks]
    assert kinds[1] == ("heading", 1)
    assert kinds[7] == ("list_item", None)
    assert kinds[8] == ("heading", 1)
    assert kinds[9] == ("paragraph", None)
    assert all(block.page is not None for block in model.blocks)
    assert model.pages[0].page == 1 and model.pages[1].page == 2
    assert "1 总体要求" in model.viewer_pages()[1]["text"]


def test_block_ids_are_stable_for_same_content_and_scoped_by_document():
    payload = "1.1 变压器应为全新产品。\n".encode("utf-8")
    first, second = _parse("a.txt", payload), _parse("b.txt", payload)
    assert [block.block_id for block in first.blocks] == [block.block_id for block in second.blocks]
    other = _parse("a.txt", "1.1 变压器应为全新产品。\n额外一行。\n".encode("utf-8"))
    assert other.blocks[0].block_id.startswith(other.document_hash[:8])
    assert other.blocks[0].block_id != first.blocks[0].block_id
    assert first.blocks[0].block_id == f"{first.document_hash[:8]}-p001-b0001"


def test_markdown_headings_and_empty_text_rejected():
    model = _parse("spec.md", "# 1 总体\n## 1.1 范围\n设备应满足要求。\n".encode("utf-8"))
    assert [(block.kind, block.level, block.text) for block in model.blocks] == [("heading", 1, "1 总体"), ("heading", 2, "1.1 范围"), ("paragraph", None, "设备应满足要求。")]
    with pytest.raises(ValueError, match="文本层"):
        _parse("blank.txt", b"\n\n  \n")


def test_docx_preserves_order_tables_and_marks_pages_unknown():
    from docx import Document

    document = Document()
    document.add_heading("1 General", level=1)
    document.add_paragraph("The transformer shall be new.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Parameter", "Value"
    table.cell(1, 0).text, table.cell(1, 1).text = "Impedance", "12 %"
    document.add_paragraph("Rated capacity: 240 MVA")
    buffer = BytesIO()
    document.save(buffer)
    model = _parse("spec.docx", buffer.getvalue())
    assert [(block.kind, block.level) for block in model.blocks] == [("heading", 1), ("paragraph", None), ("table", None), ("paragraph", None)]
    assert model.blocks[2].table["rows"] == [["Parameter", "Value"], ["Impedance", "12 %"]]
    assert model.blocks[2].text == "Parameter | Value\nImpedance | 12 %"
    assert all(block.page is None and not block.page_estimated for block in model.blocks)
    assert any("分页信息" in warning for warning in model.warnings)
    assert model.viewer_pages() == [{"page": 1, "text": "1 General\nThe transformer shall be new.\nParameter | Value\nImpedance | 12 %\nRated capacity: 240 MVA"}]


def test_pdf_layout_headings_paragraphs_running_footer_and_page_numbers():
    pages = []
    for number in (1, 2, 3):
        pages.append({"lines": [
            ("Confidential", 72, 740, 9, False),
            ("3 Technical Requirements" if number == 1 else f"3.{number} Tests", 72, 700, 14 if number == 1 else 12, True),
            ("The transformer shall be designed for continuous operation at the site", 72, 680, 11, False),
            ("conditions specified in the Specification.", 72, 666, 11, False),
            ("Impedance voltage shall be 12 %.", 72, 600, 11, False),
            (str(number), 300, 40, 10, False),
        ]})
    model = _parse("spec.pdf", make_pdf(pages))
    kinds = [(block.page, block.kind, block.level) for block in model.blocks]
    assert kinds[0] == (1, "header_footer", None)
    assert kinds[1] == (1, "heading", 1)
    paragraph = model.blocks[2]
    assert paragraph.kind == "paragraph" and paragraph.text.endswith("Specification.")
    assert paragraph.bbox is not None and len(paragraph.bbox) == 4
    assert model.blocks[3].kind == "paragraph" and model.blocks[3].text == "Impedance voltage shall be 12 %."
    page_numbers = [block for block in model.blocks if block.text in {"1", "2", "3"}]
    assert len(page_numbers) == 3 and all(block.kind == "header_footer" for block in page_numbers)
    assert all(block.page_estimated is False for block in model.blocks)
    assert model.summary()["parser_version"] == PARSER_VERSION


def test_pdf_ruled_table_becomes_table_block_with_rows():
    page = {"lines": [
        ("Technical data", 72, 700, 14, True),
        ("Parameter", 80, 540, 11, False),
        ("Value", 220, 540, 11, False),
        ("Impedance", 80, 520, 11, False),
        ("12 %", 220, 520, 11, False),
        ("Notes shall follow the table.", 72, 470, 11, False),
    ], "rects": [(72, 505, 228, 45), (184, 505, 0, 45), (72, 525, 228, 0)]}
    model = _parse("table.pdf", make_pdf([page]))
    table = next(block for block in model.blocks if block.kind == "table")
    assert table.table["rows"] == [["Parameter", "Value"], ["Impedance", "12 %"]]
    assert table.text == "Parameter | Value\nImpedance | 12 %"
    assert [block.kind for block in model.blocks] == ["heading", "table", "paragraph"]


def test_utf16_text_and_docx_expansion_guard(monkeypatch):
    text = "1.1 变压器应为全新产品。"
    for payload in (b"\xff\xfe" + text.encode("utf-16-le"), b"\xfe\xff" + text.encode("utf-16-be"), text.encode("utf-16-le")):
        assert _parse("spec.txt", payload).blocks[0].text == text
    with pytest.raises(ValueError, match="编码"):
        _parse("spec.txt", b"\x00\x01\x02")
    from docx import Document

    import server.services.document_model as module

    buffer = BytesIO()
    Document().save(buffer)
    docx_payload = buffer.getvalue()
    monkeypatch.setattr(module, "MAX_DOCX_EXPANDED_SIZE", 10)
    with pytest.raises(ValueError, match="解压后"):
        _parse("spec.docx", docx_payload)
    with pytest.raises(ValueError, match="Word"):
        _parse("fake.docx", b"not a zip")


def test_pdf_two_column_reading_order_puts_title_first_and_spanning_footer_last():
    lines = [("Summary", 72, 740, 14, True)]
    lines += [(f"Left line {index} of the column with text", 60, 700 - index * 30, 10, False) for index in range(6)]
    lines += [(f"Right line {index} of the column with text", 270, 700 - index * 30, 10, False) for index in range(6)]
    lines.append(("End of document, this line spans across both columns of the page", 72, 100, 9, False))
    model = _parse("two.pdf", make_pdf([{"lines": lines}]))
    texts = [block.text for block in model.blocks]
    positions = [texts.index(f"Left line {index} of the column with text") for index in range(6)] + [texts.index(f"Right line {index} of the column with text") for index in range(6)]
    assert positions == sorted(positions)
    assert texts[0] == "Summary" and texts[-1].startswith("End of document") and positions[5] < positions[6]
    assert not any("Left line" in text and "Right line" in text for text in texts)


def test_single_column_page_is_not_split_into_columns():
    lines = [("Scope", 72, 740, 14, True)] + [("The transformer shall comply with all requirements of this specification clause.", 72, 700 - index * 16, 10, False) for index in range(12)]
    texts = [block.text for block in _parse("single.pdf", make_pdf([{"lines": lines}])).blocks]
    assert all("clause." in text or text == "Scope" for text in texts) and texts[0] == "Scope"


def test_docx_merged_cells_do_not_duplicate_text():
    from docx import Document

    document = Document()
    table = document.add_table(rows=2, cols=3)
    table.cell(0, 0).text, table.cell(0, 2).text = "Parameter", "Value"
    table.cell(1, 0).text, table.cell(1, 1).text, table.cell(1, 2).text = "Rated", "capacity", "240 MVA"
    table.cell(0, 0).merge(table.cell(0, 1))
    rows = next(block for block in _parse("merged.docx", _save(document)).blocks if block.kind == "table").table["rows"]
    assert rows[0][0] == "Parameter" and rows[0][1] == "" and rows[0][2] == "Value"


def test_size_limit_unsupported_type_and_empty_pdf_are_rejected_explicitly():
    from server.services.document_model import MAX_FILE_SIZE

    with pytest.raises(ValueError, match="12 MB"):
        _parse("big.txt", b"x" * (MAX_FILE_SIZE + 1))
    with pytest.raises(ValueError, match="当前支持"):
        _parse("sheet.xlsx", b"PK")
    with pytest.raises(ValueError, match="文本层"):
        _parse("empty.pdf", make_pdf([]))


def _save(document) -> bytes:
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_pdf_without_text_layer_is_flagged_not_faked():
    with pytest.raises(ValueError, match="文本层"):
        _parse("scan.pdf", make_pdf([{"lines": []}]))
    mixed = _parse("mixed.pdf", make_pdf([{"lines": [("Scope of supply", 72, 700, 12, False)]}, {"lines": []}]))
    assert [page.needs_ocr for page in mixed.pages] == [False, True]
    assert mixed.blocks[-1].kind == "image_only_page" and mixed.blocks[-1].needs_ocr
    assert mixed.summary()["ocr_pages"] == [2]
