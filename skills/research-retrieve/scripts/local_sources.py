from io import StringIO
import csv


def csv_line(values):
    stream = StringIO()
    csv.writer(stream, lineterminator="\r\n").writerow(values)
    return stream.getvalue()[:-2]


def html_units(raw):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw, "html.parser")
    body = soup.body or soup
    issues = []
    for element in body.select("script,style,noscript,template"):
        element.decompose()
    if body.select("img,svg,canvas,iframe,object,embed,video"):
        issues.append("HTML media requires visual inspection")
    for element in body.select("table"):
        if element.select("table,[rowspan],[colspan]"):
            issues.append("HTML complex table requires inspection")
    blocks = {"p", "li", "blockquote", "pre", "figcaption", "dt", "dd",
              "h1", "h2", "h3", "h4", "h5", "h6"}
    units = []
    for node in body.find_all(string=True):
        if node.parent.name in {"head", "title"} or node.find_parent("head"):
            continue
        if node.strip() and not node.find_parent(list(blocks | {"tr", "caption"})):
            issues.append("HTML text outside recognized blocks requires inspection")
            break
    for element in body.find_all(list(blocks | {"tr", "caption"})):
        if element.find_parent(list(blocks | {"tr", "caption"})):
            continue
        if element.name == "tr":
            cells = element.find_all(["th", "td"], recursive=False)
            if not cells:
                continue
            text = csv_line([cell.get_text(" ", strip=True) for cell in cells])
            kind = "csv_row"
        else:
            text = element.get_text(" ", strip=True)
            kind = "heading" if element.name in {f"h{n}" for n in range(1, 7)} else "paragraph"
        if text:
            units.append({"location": f"HTML block {len(units) + 1} ({element.name})",
                          "kind": kind, "text": text})
    return units, list(dict.fromkeys(issues))


def xlsx_units(raw):
    from io import BytesIO
    from zipfile import ZipFile
    from openpyxl import load_workbook

    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > 64 * 1024 * 1024:
            raise ValueError("XLSX expanded size exceeds 64 MiB")
        has_drawings = any(entry.filename.startswith("xl/drawings/") for entry in entries)
    formulas = load_workbook(BytesIO(raw), read_only=True, keep_links=False)
    values = None
    units, issues = [], []
    if has_drawings:
        issues.append("XLSX drawings require visual inspection")
    try:
        values = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
        scanned = 0
        for sheet in formulas.worksheets:
            for row_number, (cells, cached) in enumerate(
                zip(sheet.iter_rows(), values[sheet.title].iter_rows(), strict=True), 1
            ):
                scanned += len(cells)
                if scanned > 250_000:
                    raise ValueError("XLSX exceeds 250,000 worksheet cells")
                row = []
                for cell, value in zip(cells, cached, strict=True):
                    if cell.data_type == "f" and value.value is None:
                        issues.append(f"{sheet.title}!{cell.coordinate}: formula has no cached value")
                    if cell.data_type == "e" or value.data_type == "e":
                        issues.append(f"{sheet.title}!{cell.coordinate}: spreadsheet error")
                    row.append(value.value)
                if any(value is not None for value in row):
                    from openpyxl.utils import get_column_letter
                    end = get_column_letter(len(row))
                    units.append({"location": f"{sheet.title}!A{row_number}:{end}{row_number}",
                                  "kind": "csv_row", "text": csv_line(row)})
        return units, issues
    finally:
        formulas.close()
        if values is not None:
            values.close()
