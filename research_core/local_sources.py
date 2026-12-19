from io import StringIO
import csv
import re
from datetime import date, time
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


_XLSX_AFFIX = r'(?:[$€£¥￥]|"[^"]*"|\[\$[^\]]+\])'
_XLSX_NUMBER_FORMAT = re.compile(
    rf'(?P<prefix>(?:{_XLSX_AFFIX})?\s*)(?P<integer>(?:#,##)?0+)'
    rf'(?:\.(?P<fraction>0*#*))?(?P<exponent>E[+-]0+)?'
    rf'(?P<suffix>\s*(?:%|{_XLSX_AFFIX})?)', re.I)
_XLSX_LAYOUT = re.compile(r'"[^"]*"|\[\$[^\]]+\]|\\.|[_*].')
_XLSX_DATE_PART = re.compile(r'yyyy|yy|mmmm|mmm|mm|m|dd|d|hh|h|ss|s|[ /:.-]|"[^"]*"', re.I)
_XLSX_MONTHS = ("January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December")


def xlsx_calendar_text(value, number_format):
    """Render common calendar tokens at the precision specified by the cell."""
    tokens = _XLSX_DATE_PART.findall(number_format)
    if "".join(tokens) != number_format or not isinstance(value, (date, time)):
        raise ValueError("unsupported XLSX date format")
    result = []
    for i, token in enumerate(tokens):
        code = token[0].lower()
        if code not in "ymdhs":
            result.append(token[1:-1] if code == '"' else token)
            continue
        neighbors = tokens[max(0, i - 2):i] + tokens[i + 1:i + 3]
        if code == "m" and len(token) <= 2 and any(part[0].lower() in "hs" for part in neighbors):
            field = "minute"
        else:
            field = dict(y="year", m="month", d="day", h="hour", s="second")[code]
        if not hasattr(value, field):
            raise ValueError("unsupported XLSX date component")
        number = getattr(value, field)
        if token.lower() in ("mmm", "mmmm"):
            name = _XLSX_MONTHS[number - 1]
            result.append(name[:3] if len(token) == 3 else name)
        else:
            if token.lower() == "yy":
                number %= 100
            result.append(str(number).zfill(len(token)))
    return "".join(result)


def xlsx_number_text(value, number_format):
    """Render numeric display formats without substituting hidden workbook values."""
    if number_format.casefold() == "general" or number_format == "@":
        return value
    sections = re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', number_format)
    if any(re.search(r'\[(?:[<>=])', section) for section in sections):
        raise ValueError("unsupported conditional XLSX format")
    index = 1 if value < 0 and len(sections) > 1 else 2 if not value and len(sections) > 2 else 0
    pattern = re.sub(r'^\[(?:Black|Blue|Cyan|Green|Magenta|Red|White|Yellow|Color\d+)\]', '',
                     sections[index], flags=re.I)
    pattern = _XLSX_LAYOUT.sub(lambda match: '' if match[0][0] in '_*' else match[0], pattern).strip()
    parentheses = pattern.startswith("(") and pattern.endswith(")")
    match = _XLSX_NUMBER_FORMAT.fullmatch(pattern[1:-1] if parentheses else pattern)
    if not match:
        raise ValueError("unsupported XLSX number format")
    prefix, integer, fraction, exponent, suffix = match.groups()
    if exponent and integer != "0":
        raise ValueError("unsupported XLSX scientific format")

    def affix(text):
        text = re.sub(r'\[\$([^\]-]*)(?:-[^\]]+)?\]', r'\1', text)
        return text.replace('"', '')

    fraction = fraction or ""
    places = len(fraction)
    with localcontext() as context:
        value_decimal = abs(Decimal(str(value)))
        context.prec = max(32, value_decimal.adjusted() + places + 5, places + 5)
        if suffix.strip() == "%":
            value_decimal *= 100
        power = value_decimal.adjusted() if exponent and value_decimal else 0
        number = value_decimal.scaleb(-power).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        if exponent and number >= 10:
            number = number.scaleb(-1).quantize(Decimal(1).scaleb(-places))
            power += 1
    whole, _, decimals = format(number, "f").partition(".")
    whole = whole.zfill(integer.count("0"))
    if "," in integer:
        whole = format(int(whole), ",")
    decimals = decimals.rstrip("0").ljust(fraction.count("0"), "0")
    shown = whole + ("." + decimals if decimals else "")
    if exponent:
        sign = "-" if power < 0 else "+" if "+" in exponent else ""
        shown += "E" + sign + str(abs(power)).zfill(len(exponent) - 2)
    shown = affix(prefix) + shown + affix(suffix)
    if parentheses:
        return "(" + shown + ")"
    return "-" + shown if value < 0 and index == 0 else shown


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
                row, dates = [], []
                for index, (cell, value) in enumerate(zip(cells, cached, strict=True)):
                    if cell.data_type == "f" and value.value is None:
                        issues.append(f"{sheet.title}!{cell.coordinate} 的公式缺少缓存值，请重新计算并保存原件")
                    if cell.data_type == "e" or value.data_type == "e":
                        issues.append(f"{sheet.title}!{cell.coordinate} 包含电子表格错误值")
                    display = value.value
                    try:
                        if isinstance(display, (date, time)):
                            display = xlsx_calendar_text(display, cell.number_format)
                            dates.append(index)
                        elif type(display) in (int, float):
                            display = xlsx_number_text(display, cell.number_format)
                        elif display is not None and value.is_date:
                            raise ValueError("unsupported XLSX time format")
                    except (ValueError, ArithmeticError):
                        issues.append(f"{sheet.title}!{cell.coordinate} 的显示格式无法可靠读取，请核对或另存为显示值。")
                        display = None
                    row.append(display)
                if any(value is not None for value in row):
                    row.extend([None] * (width - len(row)))
                    end = get_column_letter(width)
                    unit = {"location": f"{sheet.title}!A{row_number}:{end}{row_number}",
                            "kind": "csv_row", "text": csv_line(row)}
                    if dates:
                        unit["xlsx_dates"] = dates
                    units.append(unit)
        return units, issues
    finally:
        formulas.close()
        if values is not None:
            values.close()
