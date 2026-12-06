"""Deterministic search over accepted atoms and their existing source metadata."""
import re
import unicodedata

# Only explicit, unambiguous aliases; never infer identities from fuzzy similarity.
ALIASES = (
    ("阿联酋", "阿拉伯联合酋长国", "uae", "united arab emirates"),
    ("国际货币基金组织", "imf", "international monetary fund"),
    ("阿布扎比国家石油公司", "adnoc", "abu dhabi national oil company"),
)
ATOM_TEXT = (
    "id", "claim_id", "summary", "quote", "subjects", "geography", "indicator",
    "original_institution", "attribution", "information_type", "information_subtype",
    "attribute_tags", "reference_period", "event_time", "publication_date", "basis",
    "qualifier", "value", "unit", "value_literal", "report_label", "source_id", "origin_id",
)
SOURCE_TEXT = ("title", "author", "publisher", "url", "date", "language", "doi")


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _matches(term, text):
    # Avoid matching an acronym inside a different English word.
    if term in ("uae", "imf", "adnoc"):
        return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None
    return term in text


def matches_information(row, query, *, source_label="", book=None):
    """Search a phrase, with explicit aliases, without mutating evidence or calling AI."""
    term = normalize(query)
    if not term:
        return True
    alternatives = next((group for group in ALIASES if term in group), (term,))
    fields = (book or {}).get("fields", {})
    parts = [source_label]
    for key in ATOM_TEXT:
        parts.extend(_strings(row.get(key)))
    for key in SOURCE_TEXT:
        entry = fields.get(key, {})
        if isinstance(entry, dict):
            parts.extend(_strings(entry.get("value")))
    web = row.get("web_source") or {}
    for key in ("title", "publisher", "url", "publication_date"):
        parts.extend(_strings(web.get(key)))
    return any(_matches(alias, normalize(part)) for alias in alternatives for part in parts)


def filter_information(rows, *, query="", source=None, category="全部", period=None,
                       subject=None, subtype=None, labels=None, books=None):
    """Combine existing filters and search in one read-only pass, retaining order."""
    labels, books = labels or {}, books or {}
    return [row for row in rows
            if (source is None or row["source"] == source)
            and (category == "全部" or row["information_type"] == category)
            and (subtype is None or row["information_subtype"] == subtype)
            and (period is None or (row.get("reference_period") or "unknown") == period)
            and (subject is None or subject in row.get("subjects", []))
            and matches_information(row, query, source_label=labels.get(row["source"], ""),
                                    book=books.get(row["source"]))]
