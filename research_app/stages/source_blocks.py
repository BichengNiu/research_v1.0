"""Group source evidence into ordered paragraphs and tables."""
from collections import defaultdict
from itertools import groupby
import re


def source_blocks(rows, fits):
    """Positions of ``rows`` grouped by the source unit that stays together, in source order.

    Rows recorded at intake carry ``source_block``, their parsed table or paragraph. Older records have none:
    there the unit is one source location, and a table is the rows under one ``/row N`` prefix or a run of
    consecutive Markdown pipe lines. A block that does not fit one section is grouped by row.
    """
    def source(row):
        return (row["source"], row.get("source_hash", ""))

    def position(i):
        row = rows[i]
        return (source(row), [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", row["location"])],
                row.get("quote_start", 0))

    def piped(row):
        anchors = (anchor["quote"] for anchor in row.get("relation_anchors") or ()
                   if anchor.get("chunk_id") == row.get("chunk_id"))
        return any(quote.lstrip().startswith("|") for quote in (row.get("quote", ""), *anchors))

    def unit(row):
        # A long source unit is stored as several character ranges of the same location.
        return re.sub(r"/chars \d+-\d+$", "", row["location"])

    def line(row):
        return re.match(r"line (\d+)$", unit(row))

    unrecorded = [row for row in rows if "source_block" not in row]
    pipes = {(source(row), int(match[1])) for row in unrecorded if (match := line(row)) and piped(row)}

    def block(row):
        if "source_block" in row:
            return row["source_block"]
        if match := re.match(r"(.+)/row \d+$", unit(row)):
            return match[1]
        if (match := line(row)) and (source(row), int(match[1])) in pipes:
            first = int(match[1])
            while (source(row), first - 1) in pipes:
                first -= 1
            return f"table line {first}"
        return unit(row)

    blocks = defaultdict(list)
    for i in sorted(range(len(rows)), key=position):
        blocks[source(rows[i]), block(rows[i])].append(i)
    result = []
    for items in blocks.values():
        if fits(items):
            result.append(items)
        else:
            result.extend(list(group) for _, group in groupby(items, key=lambda i: unit(rows[i])))
    return result
