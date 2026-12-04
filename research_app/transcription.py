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
