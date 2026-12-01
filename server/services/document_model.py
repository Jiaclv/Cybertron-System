"""DocumentModel：把原始文件解析成带稳定 block_id、页码和坐标的块序列。

解析器是页码、坐标和块边界的唯一来源；LLM 只能引用这里生成的 block_id，不能自行给出页码。
"""
from __future__ import annotations

import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

PARSER_VERSION = "docmodel-v1"
SUPPORTED_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".pdf", ".docx"}
MAX_FILE_SIZE = 12 * 1024 * 1024
MAX_DOCX_EXPANDED_SIZE = 200 * 1024 * 1024
KIND_LABELS = {"heading": "标题", "paragraph": "段落", "list_item": "列表项", "table": "表格", "header_footer": "页眉页脚", "image_only_page": "无文本层页"}

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_CHAPTER = re.compile(r"^第[一二三四五六七八九十百零\d]+[章节部分篇]\s*\S")
_NUMBERED_HEADING = re.compile(r"^(\d{1,2}(?:\.\d{1,3})*|[一二三四五六七八九十]+)[、.．)）]?\s*(\S.*)$")
_UNIT_LIKE = re.compile(r"^(?:kV|kW|MW|MVA|MVAr|Mvar|kA|kWh|Hz|mm|cm|kg|ppm|kV|kW|V|A|m|g|t|s|h|min|%|℃|dB|pC|倍|天|月|年|次|台|套|相|档|级|米|吨|度|小时|分钟|秒)(?![A-Za-z])", re.I)
_LIST_MARKER = re.compile(r"^(?:\s*(?:[-*•·▪●○◆■□]{1,2}|[①-⑳]|(?:\d{1,3}|[a-zA-Z]|[ivxlcIVXLC]+|[一二三四五六七八九十]+)[)）.、](?!\d)\s+|[（(](?:\d{1,3}|[a-zA-Z]|[一二三四五六七八九十]+)[)）])\s*)\S")
_PAGE_NUMBER = re.compile(r"^[-–—\s]*(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|page\s*\d+(?:\s*of\s*\d+)?|\d{1,4}|[ivxlc]{1,7})[-–—\s]*$", re.I)
_BOLD_TOKENS = ("bold", "black", "heavy", "semibold", "demibold", "demi", "hei")


def collapse(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


@dataclass
class Block:
    block_id: str
    index: int
    page: int | None
    kind: str
    text: str
    level: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    table: dict | None = None
    page_estimated: bool = False
    needs_ocr: bool = False

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


@dataclass
class Page:
    page: int
    width: float | None = None
    height: float | None = None
    has_text: bool = True
    needs_ocr: bool = False
    image_count: int = 0


@dataclass
class DocumentModel:
    filename: str
    document_hash: str
    pages: list[Page]
    blocks: list[Block]
    warnings: list[str] = field(default_factory=list)
    parser_version: str = PARSER_VERSION

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def block_map(self) -> dict[str, Block]:
        return {block.block_id: block for block in self.blocks}

    def viewer_pages(self) -> list[dict]:
        """文档查看器用的逐页文本；没有分页信息的文档退化为单页全文。"""
        grouped: dict[int, list[str]] = defaultdict(list)
        unknown: list[str] = []
        for block in self.blocks:
            if block.text:
                (grouped[block.page] if block.page else unknown).append(block.text)
        if unknown:
            return [{"page": 1, "text": "\n".join(unknown)}]
        return [{"page": page.page, "text": "\n".join(grouped[page.page])} for page in self.pages if grouped[page.page]]

    def summary(self) -> dict:
        return {
            "parser_version": self.parser_version,
            "pages": len(self.pages),
            "ocr_pages": [page.page for page in self.pages if page.needs_ocr],
            "blocks": len(self.blocks),
            "block_kinds": dict(Counter(block.kind for block in self.blocks)),
            "chars": sum(len(block.text) for block in self.blocks),
            "warnings": self.warnings,
        }


class _Blocks:
    def __init__(self, document_hash: str) -> None:
        self.document_hash = document_hash
        self.items: list[Block] = []

    def add(self, page: int | None, kind: str, text: str, level: int | None = None, bbox=None, table: dict | None = None, page_estimated: bool = False, needs_ocr: bool = False) -> Block:
        index = len(self.items) + 1
        block = Block(
            block_id=f"{self.document_hash[:8]}-p{page:03d}-b{index:04d}" if page else f"{self.document_hash[:8]}-p000-b{index:04d}",
            index=index, page=page, kind=kind, text=text, level=level, bbox=bbox, table=table, page_estimated=page_estimated, needs_ocr=needs_ocr,
        )
        self.items.append(block)
        return block


def parse_document(filename: str, payload: bytes, document_hash: str) -> DocumentModel:
    if not payload:
        raise ValueError("文件内容为空")
    if len(payload) > MAX_FILE_SIZE:
        raise ValueError("单个文件不能超过 12 MB")
    extension = Path(filename).suffix.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("当前支持 TXT、Markdown、CSV、JSON、PDF、DOCX")
    builder = _Blocks(document_hash)
    warnings: list[str] = []
    if extension in {".txt", ".md", ".csv", ".json"}:
        pages = _build_text(_decode_text(payload), builder, is_markdown=extension == ".md")
    elif extension == ".docx":
        pages = _build_docx(payload, builder, warnings)
    else:
        pages = _build_pdf(payload, builder, warnings)
    if not any(block.text for block in builder.items):
        raise ValueError("未提取到文本层：该文件是扫描件或纯图片，需要先接入 OCR")
    return DocumentModel(filename=Path(filename).name, document_hash=document_hash, pages=pages, blocks=builder.items, warnings=warnings)


def _decode_text(payload: bytes) -> str:
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        return payload.decode("utf-16")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = payload.decode("gb18030")
    if "\x00" in text:
        # 没有 BOM 的 UTF-16 会被 gb18030 "成功"解码成夹着 NUL 的乱码，这里再试一次 UTF-16。
        try:
            text = payload.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise ValueError("无法识别文本编码：文件既不是 UTF-8 / GB18030，也不是 UTF-16") from exc
        if "\x00" in text:
            raise ValueError("无法识别文本编码：文件既不是 UTF-8 / GB18030，也不是 UTF-16")
    return text


def _text_heading_level(text: str) -> int | None:
    if len(text) > 60 or text[-1] in "。；;！!？?：:，,":
        return None
    if _CHAPTER.match(text):
        return 1
    match = _NUMBERED_HEADING.match(text)
    if not match:
        return None
    number, rest = match.group(1), match.group(2)
    if re.search(r"[，,]", rest) or _UNIT_LIKE.match(rest):
        return None
    if "." in number:
        return number.count(".") + 1
    if number.isdigit():
        return 1 if re.search(r"[\u4e00-\u9fff]{2,}", rest) or re.match(r"[A-Z][a-z]", rest) else None
    return None


def _build_text(text: str, builder: _Blocks, is_markdown: bool) -> list[Page]:
    raw_pages = text.split("\f")
    while len(raw_pages) > 1 and not raw_pages[-1].strip():
        raw_pages.pop()
    pages = []
    for number, raw in enumerate(raw_pages, start=1):
        pages.append(Page(page=number, has_text=bool(raw.strip())))
        for raw_line in raw.splitlines():
            line = collapse(raw_line)
            if not line:
                continue
            kind, level = "paragraph", None
            if is_markdown and (match := _MD_HEADING.match(line)):
                kind, level, line = "heading", len(match.group(1)), collapse(match.group(2))
            elif not is_markdown and (level := _text_heading_level(line)):
                kind = "heading"
            elif _LIST_MARKER.match(line):
                kind = "list_item"
            builder.add(number, kind, line, level=level)
    return pages


def _build_docx(payload: bytes, builder: _Blocks, warnings: list[str]) -> list[Page]:
    from docx import Document as DocxDocument
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    # DOCX 是 zip 包：先看解压后的总量，避免压缩炸弹把内存吃光。
    import zipfile

    try:
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            expanded = sum(info.file_size for info in archive.infolist())
    except zipfile.BadZipFile as exc:
        raise ValueError("DOCX 文件损坏或不是有效的 Word 文档") from exc
    if expanded > MAX_DOCX_EXPANDED_SIZE:
        raise ValueError(f"DOCX 解压后超过 {MAX_DOCX_EXPANDED_SIZE // (1024 * 1024)} MB，已拒绝解析")

    document = DocxDocument(BytesIO(payload))
    page, max_page, page_info = 1, 1, False
    last_break = qn("w:lastRenderedPageBreak")

    def breaks_in(element) -> int:
        explicit = len(element.findall(f".//{qn('w:br')}[@{qn('w:type')}='page']"))
        return len(element.findall(f".//{last_break}")) + explicit

    for child in document.element.body.iterchildren():
        count = breaks_in(child)
        current = page if page_info or count else None
        if child.tag == qn("w:p"):
            paragraph = Paragraph(child, document)
            text = collapse(paragraph.text)
            if text:
                style = paragraph.style.name if paragraph.style is not None else ""
                match = re.match(r"^(?:Heading|标题)\s*(\d)$", style or "")
                if match:
                    kind, level = "heading", int(match.group(1))
                elif child.find(f".//{qn('w:numPr')}") is not None:
                    kind, level = "list_item", None
                else:
                    level = _text_heading_level(text)
                    kind = "heading" if level else "paragraph"
                builder.add(current, kind, text, level=level, page_estimated=page_info)
            if paragraph.paragraph_format.page_break_before and (page_info or count):
                page += 1
        elif child.tag == qn("w:tbl"):
            rows = _docx_rows(Table(child, document))
            if any(any(cell for cell in row) for row in rows):
                builder.add(current, "table", _table_text(rows), table={"rows": rows}, page_estimated=page_info)
        if count:
            page_info = True
            page += count
        if child.tag == qn("w:p") and child.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None and page_info:
            page += 1
        max_page = max(max_page, page)
    if not page_info:
        warnings.append("DOCX 不含分页信息：块没有页码，来源以块序号为准")
    return [Page(page=number) for number in range(1, (max_page if page_info else 1) + 1)]


def _docx_rows(table) -> list[list[str]]:
    rows = []
    for row in table.rows:
        cells, previous = [], None
        for cell in row.cells:
            if cell._tc is previous:
                cells.append("")
            else:
                cells.append(collapse(cell.text))
                previous = cell._tc
        rows.append(cells)
    return rows


def _table_text(rows: list[list[str]]) -> str:
    return "\n".join(" | ".join(row) for row in rows)


def _is_bold(fontname: str) -> bool:
    name = fontname.lower()
    return any(token in name for token in _BOLD_TOKENS)


def _pdf_tables(page) -> list[dict]:
    try:
        found = page.find_tables()
    except Exception:
        return []
    # pdfplumber 新版本直接返回列表，旧版本返回带 .tables 的 TableFinder。
    tables = []
    for table in getattr(found, "tables", found):
        rows = [[collapse(cell) for cell in row] for row in table.extract()]
        n_rows, n_cols = len(rows), max((len(row) for row in rows), default=0)
        if n_cols <= 1 and n_rows <= 2:
            continue
        if any(any(cell for cell in row) for row in rows):
            tables.append({"bbox": tuple(float(value) for value in table.bbox), "rows": rows, "n_rows": n_rows, "n_cols": n_cols})
    return tables


def _finish_line(chars: list[dict]) -> dict:
    chars.sort(key=lambda char: char["x0"])
    text, previous = "", None
    for char in chars:
        if previous is not None and char["x0"] - previous["x1"] > 2 and char["text"].strip() and previous["text"].strip():
            text += " "
        text += char["text"]
        previous = char
    visible = [char for char in chars if char["text"].strip()] or chars
    return {
        "text": collapse(text), "chars": chars,
        "size": float(statistics.median(char["size"] for char in visible)),
        "bold": sum(1 for char in visible if _is_bold(char.get("fontname", ""))) / len(visible),
        "x0": visible[0]["x0"], "x1": visible[-1]["x1"],
        "top": min(char["top"] for char in visible), "bottom": max(char["bottom"] for char in visible),
    }


def _cluster_lines(chars: list[dict], y_tolerance: float = 3.0) -> list[dict]:
    """按纵向位置把字符聚成行：以行首字符的 top 为锚，漂移超过容差就另起一行。PDF 的空格本身是字符，要保留。"""
    rows: list[list[dict]] = []
    for char in sorted(chars, key=lambda item: (item["top"], item["x0"])):
        if rows and abs(char["top"] - rows[-1][0]["top"]) <= y_tolerance:
            rows[-1].append(char)
        else:
            rows.append([char])
    return [line for line in (_finish_line(row) for row in rows) if line["text"]]


def _inside_table(char: dict, tables: list[dict]) -> bool:
    center_x, center_y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
    return any(x0 - 2 <= center_x <= x1 + 2 and top - 2 <= center_y <= bottom + 2 for x0, top, x1, bottom in (table["bbox"] for table in tables))


def _detect_columns(chars: list[dict], width: float) -> tuple[float, float] | None:
    """在中部寻找一条 12pt 宽的竖直带，其字符覆盖量远低于两侧 72pt 内的行数峰值，即为栏间沟；跨栏标题只贡献很少的字符。"""
    chars = [char for char in chars if char["text"].strip()]
    if len(chars) < 40 or width <= 0:
        return None
    step, half = 2.0, 3
    bins = int(width / step) + 1
    coverage = [0] * bins
    for char in chars:
        for index in range(max(0, int(char["x0"] / step)), min(bins - 1, int(char["x1"] / step)) + 1):
            coverage[index] += 1
    best: tuple[float, int] | None = None
    for center in range(int(width * 0.3 / step), int(width * 0.7 / step) + 1):
        left = max(coverage[max(0, center - half - 18):center - half] or [0])
        right = max(coverage[center + half + 1:center + half + 19] or [0])
        if min(left, right) < 4:
            continue
        ratio = max(coverage[center - half:center + half + 1]) / min(left, right)
        if best is None or ratio < best[0]:
            best = (ratio, center)
    if best is None or best[0] > 0.3:
        return None
    split = best[1] * step
    left_chars = [char for char in chars if char["x1"] <= split + 1]
    right_chars = [char for char in chars if char["x0"] >= split - 1]
    if len(left_chars) < 0.25 * len(chars) or len(right_chars) < 0.25 * len(chars):
        return None
    overlap = min(max(c["bottom"] for c in left_chars), max(c["bottom"] for c in right_chars)) - max(min(c["top"] for c in left_chars), min(c["top"] for c in right_chars))
    return (split - 0.5, split + 0.5) if overlap > 0 else None


def _line_starts_atomic(text: str) -> bool:
    return bool(_LIST_MARKER.match(text) or _text_heading_level(text) or _CHAPTER.match(text))


def _pdf_groups(lines: list[dict], body_size: float) -> list[dict]:
    """按行距、行尾参差和字体变化把行合并成段；标题和列表项一旦开始就不再吸收后续行。"""
    groups: list[dict] = []
    for line in lines:
        if groups and not groups[-1]["atomic"]:
            group = groups[-1]
            previous = group["lines"][-1]
            gap = line["top"] - previous["bottom"]
            same_style = abs(line["size"] - group["size"]) < 0.6 and (line["bold"] >= 0.6) == (group["bold"] >= 0.6)
            # 上一行明显短于下一行的行尾，说明上一行是某段的末行。
            ragged = previous["x1"] < line["x1"] - 2.5 * body_size
            heading_like = line["bold"] >= 0.6 or line["size"] >= body_size * 1.15 or _line_starts_atomic(line["text"])
            if same_style and not ragged and gap <= 0.7 * body_size and not heading_like:
                group["lines"].append(line)
                group["x1"] = max(group["x1"], line["x1"])
                group["bottom"] = line["bottom"]
                continue
        groups.append({"lines": [line], "x0": line["x0"], "x1": line["x1"], "top": line["top"], "bottom": line["bottom"], "size": line["size"], "bold": line["bold"], "atomic": _line_starts_atomic(line["text"])})
    for group in groups:
        text = " ".join(item["text"] for item in group["lines"])
        numbered = _text_heading_level(text) is not None or bool(_CHAPTER.match(text))
        if len(text) <= 60 and len(group["lines"]) <= 2 and (numbered or group["size"] >= body_size * 1.15 or group["bold"] >= 0.6):
            group["kind"], group["level"] = "heading", _text_heading_level(text) or (1 if group["size"] >= body_size * 1.4 else 2 if group["size"] >= body_size * 1.2 else 3)
        elif _LIST_MARKER.match(text):
            group["kind"], group["level"] = "list_item", None
        else:
            group["kind"], group["level"] = "paragraph", None
        group["text"] = text
        group["bbox"] = (min(item["x0"] for item in group["lines"]), group["top"], group["x1"], group["bottom"])
    return groups


def _by_top(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda item: (round(item["top"], 1), item["x0"] if "x0" in item else item["bbox"][0]))


def _bottom(item: dict) -> float:
    return item["bottom"] if item["type"] == "line" else item["bbox"][3]


def _pdf_page(number: int, width: float, height: float, images: int, chars: list[dict], tables: list[dict]) -> dict:
    """从字符重建行与阅读顺序。pdfplumber 自带的行只按纵向聚类，会把双栏同一基线的文字拼成一行。"""
    flowing = [char for char in chars if char.get("upright", True) and not _inside_table(char, tables)]
    columns = _detect_columns(flowing, width)
    if columns:
        low, high = columns
        # 跨栏要按整行判断：先找出跨越分割线的字符所在的行，这些行整体作为跨栏内容，不能被拆成两半。
        crossing_tops = [char["top"] for char in flowing if char["text"].strip() and char["x0"] < high and char["x1"] > low]
        spanning_rows = []
        for top in sorted(crossing_tops):
            if not spanning_rows or top - spanning_rows[-1] > 3:
                spanning_rows.append(top)
        spanning = [char for char in flowing if any(abs(char["top"] - top) <= 3 for top in spanning_rows)]
        spanning_ids = {id(char) for char in spanning}
        left = [char for char in flowing if char["x1"] <= low + 1 and id(char) not in spanning_ids]
        right = [char for char in flowing if char["x0"] >= high - 1 and id(char) not in spanning_ids]
        left_tables = [table for table in tables if table["bbox"][2] <= low + 0.5]
        right_tables = [table for table in tables if table["bbox"][0] >= high - 0.5 and table not in left_tables]
        spanning_tables = [table for table in tables if table not in left_tables and table not in right_tables]
        left_sequence = _by_top(_items(left) + _items(None, left_tables))
        right_sequence = _by_top(_items(right) + _items(None, right_tables))
        span = _by_top(_items(spanning) + _items(None, spanning_tables))
        top = min(item["top"] for item in left_sequence + right_sequence)
        bottom = max(_bottom(item) for item in left_sequence + right_sequence)
        above_ids = {id(item) for item in span if _bottom(item) <= top + 2}
        below_ids = {id(item) for item in span if item["top"] >= bottom - 2}
        ordered = [item for item in span if id(item) in above_ids] + left_sequence + [item for item in span if id(item) not in above_ids and id(item) not in below_ids] + right_sequence + [item for item in span if id(item) in below_ids]
    else:
        ordered = _by_top(_items(flowing) + _items(None, tables))
    line_items = [item for item in ordered if item["type"] == "line"]
    body_size = statistics.median([item["bottom"] - item["top"] for item in line_items] or [10.0])
    groups = _pdf_groups(line_items, body_size)
    group_of = {id(line): index for index, group in enumerate(groups) for line in group["lines"]}
    elements, seen_groups, seen_tables = [], set(), set()
    for item in ordered:
        if item["type"] == "table":
            if item["bbox"] not in seen_tables:
                seen_tables.add(item["bbox"])
                elements.append({"type": "table", "bbox": item["bbox"], "rows": item["rows"], "n_rows": item["n_rows"], "n_cols": item["n_cols"]})
        elif group_of[id(item)] not in seen_groups:
            seen_groups.add(group_of[id(item)])
            elements.append({"type": "group", **groups[group_of[id(item)]]})
    return {"number": number, "width": width, "height": height, "images": images, "elements": elements}


def _items(lines: list[dict] | None, tables: list[dict] | None = None) -> list[dict]:
    if lines is not None:
        return [{"type": "line", **line} for line in _cluster_lines(lines)]
    return [{"type": "table", **table, "top": table["bbox"][1]} for table in tables or []]


def _header_footer_key(text: str) -> str:
    return re.sub(r"[\s\d]+", "", text).casefold()[:80]


def _build_pdf(payload: bytes, builder: _Blocks, warnings: list[str]) -> list[Page]:
    import pdfplumber

    try:
        pdf = pdfplumber.open(BytesIO(payload))
    except Exception as exc:
        raise ValueError(f"PDF 无法读取（可能已加密或损坏）：{type(exc).__name__}") from exc
    records: list[dict] = []
    pages: list[Page] = []
    with pdf:
        for number, page in enumerate(pdf.pages, start=1):
            try:
                width, height = float(page.width or 0), float(page.height or 0)
                images = len(page.images)
                char_count = len(page.chars)
                if char_count == 0 or (char_count < 30 and images >= 1):
                    pages.append(Page(number, width, height, has_text=False, needs_ocr=True, image_count=images))
                    records.append({"number": number, "width": width, "height": height, "ocr_text": " ".join(collapse(item["text"]) for item in (page.extract_text_lines() or []))})
                    continue
                try:
                    record = _pdf_page(number, width, height, images, page.chars, _pdf_tables(page))
                except Exception as exc:
                    warnings.append(f"第 {number} 页解析失败（{type(exc).__name__}），该页未生成文本块")
                    pages.append(Page(number, width, height, has_text=False, needs_ocr=True, image_count=images))
                    records.append({"number": number, "ocr_text": ""})
                    continue
                records.append(record)
                pages.append(Page(number, width, height, has_text=True, image_count=images))
            finally:
                # pdfplumber 会把每页的字符对象留在内存里，大文件必须逐页释放。
                page.flush_cache()

    text_pages = [record for record in records if "elements" in record]
    votes: Counter = Counter()
    for record in text_pages:
        groups = [item for item in record["elements"] if item["type"] == "group"]
        for group, zone in ((groups[0], "top"), (groups[-1], "bottom")) if groups else ():
            in_zone = group["top"] <= 0.12 * record["height"] if zone == "top" else group["bottom"] >= 0.88 * record["height"]
            if in_zone and len(group["text"]) <= 120:
                votes[_header_footer_key(group["text"])] += 1
    threshold = max(3, math.ceil(0.3 * len(text_pages)))
    for record in records:
        number = record["number"]
        if "elements" not in record:
            builder.add(number, "image_only_page", record.get("ocr_text", ""), needs_ocr=True)
            if record.get("ocr_text"):
                warnings.append(f"第 {number} 页文本极少且含图片，可能是扫描页，需要 OCR 复核")
            continue
        for element in record["elements"]:
            if element["type"] == "table":
                builder.add(number, "table", _table_text(element["rows"]), bbox=element["bbox"], table={"rows": element["rows"], "n_rows": element["n_rows"], "n_cols": element["n_cols"]})
                continue
            key = _header_footer_key(element["text"])
            is_running = votes[key] >= threshold or bool(_PAGE_NUMBER.fullmatch(element["text"]))
            builder.add(number, "header_footer" if is_running else element["kind"], element["text"], level=element["level"], bbox=element["bbox"])
    return pages
