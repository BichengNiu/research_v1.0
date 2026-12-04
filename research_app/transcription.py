"""Parse editable tables while retaining surrounding image transcription."""
from dataclasses import dataclass
from itertools import groupby
import re

TABLE_TOKENS = re.compile(r"\\[\\|]|[^|\\]+|[\\|]")
DIVIDER_CELL = re.compile(r":?-{3,}:?")
LABEL_VALUE_ROW = re.compile(
    r"(?P<label>\S.*?)\s+(?P<value>[+＋\-−－]?(?:[0-9]{1,3}(?:[,，][0-9]{3})+|[0-9]+)"
    r"(?:[.．][0-9]+)?(?:\s*[%％‰])?)"
)
PERCENT_HEADING = re.compile(r".+[（(]\s*[%％‰]\s*[）)]")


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


def split_label_value_rows(lines):
    """Recover consecutive category/value rows from older plain-text chart drafts."""
    pending = []
    for is_data, group in groupby(lines, key=lambda line: bool(LABEL_VALUE_ROW.fullmatch(line.strip()))):
        block = list(group)
        if not is_data or len(block) < 2:
            pending.extend(block)
            continue
        prefix = "\n".join(pending).strip()
        description, _, last_line = prefix.rpartition("\n")
        heading = "数值"
        if PERCENT_HEADING.fullmatch(last_line.strip()):
            heading = last_line.strip()
            prefix = description.strip()
        if prefix:
            yield prefix
        matches = (LABEL_VALUE_ROW.fullmatch(line.strip()) for line in block)
        rows = tuple((match["label"].strip(), match["value"]) for match in matches)
        yield Table(("类别", heading), ("---", "---:"), rows)
        pending.clear()
    tail = "\n".join(pending).strip()
    if tail:
        yield tail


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
        parts.extend(split_label_value_rows(lines[start:index]))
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
    parts.extend(split_label_value_rows(lines[start:]))
    return parts
