"""Parse editable tables while retaining surrounding image transcription."""
from dataclasses import dataclass
import re

TABLE_TOKENS = re.compile(r"\\[\\|]|[^|\\]+|[\\|]")
DIVIDER_CELL = re.compile(r":?-{3,}:?")


def split_row(line):
    tokens = TABLE_TOKENS.findall(line.strip())
    cells = [""]
    for token in tokens:
        if token == "|":
            cells.append("")
        else:
            cells[-1] += token[1:] if token in (r"\|", r"\\") else token
    if tokens and tokens[0] == "|":
        cells.pop(0)
    if tokens and tokens[-1] == "|" and cells:
        cells.pop()
    return tuple(cell.strip() for cell in cells)


@dataclass(frozen=True)
class Table:
    header: tuple[str, ...]
    alignment: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    original: str | None = None

    def markdown(self, header, rows):
        if self.original is not None and header == self.header and rows == self.rows:
            return self.original

        def row(cells):
            values = [cell.replace("\\", "\\\\").replace("|", r"\|")
                      .replace("\r\n", "<br>").replace("\n", "<br>").replace("\r", "<br>")
                      for cell in cells]
            return "| " + " | ".join(values) + " |"

        return "\n".join([row(header), row(self.alignment), *(row(cells) for cells in rows)])


def split_transcription(text):
    lines = text.splitlines()
    parts = []
    start = index = 0
    while index + 1 < len(lines):
        header = split_row(lines[index])
        alignment = split_row(lines[index + 1])
        if len(header) < 2 or len(header) != len(alignment) or not all(map(DIVIDER_CELL.fullmatch, alignment)):
            index += 1
            continue
        prefix = "\n".join(lines[start:index]).strip()
        if prefix:
            parts.append(prefix)
        end = index + 2
        rows = []
        while end < len(lines):
            cells = split_row(lines[end])
            if len(cells) != len(header):
                break
            rows.append(cells)
            end += 1
        parts.append(Table(header, alignment, tuple(rows), "\n".join(lines[index:end])))
        start = index = end
    tail = "\n".join(lines[start:]).strip()
    if tail:
        parts.append(tail)
    return parts


def _excerpt(text):
    text = " ".join(text.split())
    return text if len(text) <= 24 else text[:24] + "…"


def problems(text):
    """Reasons a transcription must not be saved as reviewed, e.g. a whole table pasted into one cell."""
    issues = []
    tables = 0
    for part in split_transcription(text):
        if isinstance(part, Table):
            tables += 1
            for column, cell in enumerate(part.header, 1):
                if "\t" in cell or "<br>" in cell.lower():
                    issues.append(f"表格 {tables} 第 {column} 列表头含换行或多列内容「{_excerpt(cell)}」，"
                                  "像是把表格数据粘进了表头")
            for row, cells in enumerate(part.rows, 1):
                if any("\t" in cell for cell in cells):
                    issues.append(f"表格 {tables} 第 {row} 行有单元格含多列内容（制表符分隔），像是把整行粘进了一个单元格")
            continue
        for line in part.splitlines():
            stripped = line.strip()
            if stripped.startswith("|") and stripped.endswith("|") and len(split_row(stripped)) >= 2:
                issues.append(f"「{_excerpt(stripped)}」未并入表格：列数与表头不符，或缺少表头分隔行")
            elif "\t" in stripped:
                issues.append(f"「{_excerpt(stripped)}」是制表符分隔的表格内容，请用「粘贴整张表格」预览后写入")
    return issues


def parse_paste(text):
    """Parse a pasted table (tab-separated from Excel/web pages, or Markdown) into one Table."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("粘贴内容为空。")
    if any("|" in line for line in lines) and "\t" not in text:
        parts = split_transcription("\n".join(lines))
        if len(parts) != 1 or not isinstance(parts[0], Table):
            table = next((part for part in parts if isinstance(part, Table)), None)
            if table is None:
                raise ValueError("未识别到 Markdown 表格：需要表头行和分隔行（如 | --- | --- |）。")
            raise ValueError(f"表格之外还有内容，或有行的列数与表头（{len(table.header)} 列）不符："
                             f"「{_excerpt(next(part for part in parts if not isinstance(part, Table)))}」")
        table = parts[0]
    else:
        cells = [tuple(cell.strip() for cell in line.split("\t")) for line in lines]
        header, *rows = cells
        if len(header) < 2:
            raise ValueError("未识别到多列：请从 Excel 或网页表格整表复制（制表符分隔），或粘贴 Markdown 表格。")
        mismatched = [str(number) for number, row in enumerate(rows, 2) if len(row) != len(header)]
        if mismatched:
            raise ValueError(f"第 {'、'.join(mismatched)} 行的列数与表头（{len(header)} 列）不符，请检查是否漏复制或多复制了单元格。")
        table = Table(header, ("---",) * len(header), tuple(rows))
    if not table.rows:
        raise ValueError("只识别到表头，没有数据行。")
    return table
