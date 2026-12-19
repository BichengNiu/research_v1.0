from io import StringIO
import csv


def csv_line(values):
    stream = StringIO()
    csv.writer(stream, lineterminator="\r\n").writerow(values)
    return stream.getvalue()[:-2]


def local_html(raw):
    from bs4 import BeautifulSoup

    try:
        raw = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass  # Honor the HTML charset or Beautiful Soup's detector.
    soup = BeautifulSoup(raw, "html.parser")
    if not soup.find():
        raise ValueError("HTML 缺少可读取的标记，请检查原件。")
    return soup


def html_units(raw):
    from bs4 import NavigableString
    from bs4.element import PreformattedString

    soup = local_html(raw)
    body = soup.body or soup
    issues = []
    for element in body.select("head,script,style,noscript,template"):
        element.decompose()
    if body.select("img,svg,canvas,iframe,object,embed,video"):
        issues.append("HTML 包含需要人工核对的媒体内容")
    for element in body.select("table"):
        if element.select("table,[rowspan],[colspan]"):
            issues.append("HTML 包含需要人工核对的复杂表格")
    headings = {f"h{n}" for n in range(1, 7)}
    blocks = headings | {"p", "li", "blockquote", "pre", "figcaption", "dt", "dd", "caption",
                         "div", "section", "article", "main", "header", "footer", "aside",
                         "nav", "ul", "ol", "dl", "figure", "table", "thead", "tbody", "tfoot", "tr"}
    units = []

    def emit(tag, kind, text):
        if text.strip():
            units.append(dict(location=f"HTML block {len(units) + 1} ({tag})", kind=kind, text=text))

    def walk(element):
        tag = element.name
        if tag == "tr":
            cells = element.find_all(["th", "td"], recursive=False)
            values = [cell.get_text(" ", strip=True) for cell in cells]
            if any(values):
                emit(tag, "csv_row", csv_line(values))
            return
        if tag == "pre":
            emit(tag, "paragraph", element.get_text())
            return
        inline = []
        kind = "heading" if tag in headings else "paragraph"
        for child in element.children:
            if isinstance(child, PreformattedString):
                continue
            if child.name in blocks or (child.name and child.name != "br" and child.find(blocks)):
                emit(tag, kind, "".join(inline).strip())
                inline.clear()
                walk(child)
            elif isinstance(child, NavigableString):
                inline.append(str(child))
            elif child.name == "br":
                inline.append("\n")
            elif child.name != "title":
                inline.append(child.get_text())
        emit(tag, kind, "".join(inline).strip())

    walk(body)
    return units, list(dict.fromkeys(issues))


def xlsx_units(raw):
    from io import BytesIO
    from zipfile import ZipFile
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > 64 * 1024 * 1024:
            raise ValueError("XLSX expanded size exceeds 64 MiB")
        has_drawings = any(entry.filename.startswith("xl/drawings/") for entry in entries)
    formulas = load_workbook(BytesIO(raw), read_only=True, keep_links=False)
    values = None
    units, issues = [], []
    if has_drawings:
        issues.append("XLSX 包含需要人工核对的图形")
    try:
        values = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
        scanned = 0
        for sheet in formulas.worksheets:
            # Some producers leave stale worksheet dimensions. Read actual XML rows.
            cached_sheet = values[sheet.title]
            declared_width = sheet.max_column or 0
            sheet.reset_dimensions()
            cached_sheet.reset_dimensions()
            for row_number, (cells, cached) in enumerate(
                zip(sheet.iter_rows(), cached_sheet.iter_rows(), strict=True), 1
            ):
                width = max(declared_width, len(cells))
                scanned += width
                if scanned > 250_000:
                    raise ValueError("XLSX exceeds 250,000 worksheet cells")
                row = []
                for cell, value in zip(cells, cached, strict=True):
                    if cell.data_type == "f" and value.value is None:
                        issues.append(f"{sheet.title}!{cell.coordinate} 的公式缺少缓存值，请重新计算并保存原件")
                    if cell.data_type == "e" or value.data_type == "e":
                        issues.append(f"{sheet.title}!{cell.coordinate} 包含电子表格错误值")
                    row.append(value.value)
                if any(value is not None for value in row):
                    row.extend([None] * (width - len(row)))
                    end = get_column_letter(width)
                    units.append({"location": f"{sheet.title}!A{row_number}:{end}{row_number}",
                                  "kind": "csv_row", "text": csv_line(row)})
        return units, issues
    finally:
        formulas.close()
        if values is not None:
            values.close()
