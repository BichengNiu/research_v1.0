from io import StringIO
import csv
import re
from decimal import Decimal, ROUND_HALF_UP, localcontext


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


_XLSX_LAYOUT = re.compile(r'[_*].')
_XLSX_COLOR = re.compile(r'^\[(?:Black|Blue|Cyan|Green|Magenta|Red|White|Yellow|Color\d+)\]', re.I)
_XLSX_CONDITION = re.compile(r'\[\s*(?:[<>=]|!=)')
_XLSX_SECTION_SPLIT = re.compile(r';(?=(?:[^"]*"[^"]*")*[^"]*$)')
# The only number patterns whose displayed text can be reproduced exactly.
_XLSX_PATTERN = re.compile(r'(?P<sign>-?)(?P<open>\(?)(?P<integer>#,##0|0+)(?:\.(?P<fraction>0+))?(?P<percent>%?)(?P<close>\)?)')


def xlsx_number_text(value, number_format):
    """Render a number the way its whitelisted display format shows it.

    Parenthesized (accounting) negatives become a leading minus sign. Formats whose display
    cannot be reproduced exactly (currency, scientific notation, scaling commas, conditions,
    literal text) raise ValueError."""
    if number_format.casefold() == "general":
        return value
    sections = _XLSX_SECTION_SPLIT.split(number_format)
    if any(_XLSX_CONDITION.match(_XLSX_COLOR.sub("", section)) for section in sections):
        # With a comparison in any section Excel selects by value, not by position.
        raise ValueError("unsupported conditional XLSX number format")
    index = 1 if value < 0 and len(sections) > 1 else 2 if not value and len(sections) > 2 else 0
    pattern = _XLSX_COLOR.sub("", sections[index])
    pattern = _XLSX_LAYOUT.sub("", pattern).strip()
    if index == 2 and pattern in ('"-"', "-"):
        return "-"
    match = _XLSX_PATTERN.fullmatch(pattern)
    if not match or bool(match["open"]) != bool(match["close"]) or match["sign"] and match["open"]:
        raise ValueError("unsupported XLSX number format")
    places = len(match["fraction"] or "")
    with localcontext() as context:
        number = abs(Decimal(str(value)))
        context.prec = max(32, number.adjusted() + places + 5)
        if match["percent"]:
            number *= 100
        number = number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    whole, _, decimals = format(number, "f").partition(".")
    whole = whole.zfill(len(match["integer"]) if "," not in match["integer"] else 1)
    if "," in match["integer"]:
        whole = format(int(whole), ",")
    shown = whole + ("." + decimals if decimals else "") + match["percent"]
    # Excel prints the minus itself only when the format has no section of its own for negatives.
    return "-" + shown if value < 0 and (index == 0 or match["sign"] or match["open"]) else shown


def _local_name(tag):
    return tag.rsplit("}", 1)[-1]


def xlsx_number_format_rules(archive):
    """Cell areas per sheet title that a conditional-format rule may print with another number format."""
    from posixpath import normpath
    from openpyxl.utils.cell import range_boundaries
    from openpyxl.xml.functions import fromstring

    def read(name):
        return fromstring(archive.read(name))

    names = set(archive.namelist())
    if "xl/styles.xml" not in names:
        return {}
    styles = read("xl/styles.xml")
    dxfs = next((node for node in styles if _local_name(node.tag) == "dxfs"), [])
    numeric = {index for index, dxf in enumerate(dxfs) if any(_local_name(c.tag) == "numFmt" for c in dxf)}
    if not numeric:
        return {}
    relations = {node.get("Id"): node.get("Target") for node in read("xl/_rels/workbook.xml.rels")}
    areas = {}
    for sheet in next(node for node in read("xl/workbook.xml") if _local_name(node.tag) == "sheets"):
        target = relations[sheet.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")]
        path = normpath("xl/" + target) if not target.startswith("/") else target.lstrip("/")
        for block in (node for node in read(path) if _local_name(node.tag) == "conditionalFormatting"):
            if any(_local_name(rule.tag) == "cfRule" and rule.get("dxfId", "").isdigit() and int(rule.get("dxfId")) in numeric
                   for rule in block):
                areas.setdefault(sheet.get("name"), []).extend(
                    range_boundaries(part) for part in block.get("sqref", "").split())
    return areas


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
        # A rule's own number format overrides the cell's, which this reader cannot evaluate.
        overridden = xlsx_number_format_rules(archive)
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
                    display = value.value
                    if cell.data_type == "f" and value.value is None:
                        issues.append(f"{sheet.title}!{cell.coordinate} 的公式缺少缓存值，请重新计算并保存原件")
                    if cell.data_type == "e" or value.data_type == "e":
                        issues.append(f"{sheet.title}!{cell.coordinate} 包含电子表格错误值")
                    if type(display) in (int, float):
                        try:
                            if any(left <= cell.column <= right and top <= row_number <= bottom
                                   for left, top, right, bottom in overridden.get(sheet.title, ())):
                                raise ValueError("conditional number format")
                            display = xlsx_number_text(display, cell.number_format)
                        except (ValueError, ArithmeticError):
                            issues.append(f"{sheet.title}!{cell.coordinate} 的显示格式无法可靠读取，请核对或另存为显示值。")
                            display = None
                    row.append(display)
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
