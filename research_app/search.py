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


def matches_information(row, query, *, source_label="", book=None, origin=None):
    """Search a phrase, with explicit aliases, without mutating evidence or calling AI."""
    term = normalize(query)
    if not term:
        return True
    alternatives = next((group for group in ALIASES if term in group), (term,))
    fields = (book or {}).get("fields", {})
    parts = [source_label, (origin or {}).get("origin_reference", ""), (origin or {}).get("origin_id", "")]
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


def related_candidates(atom, rows, *, cache=None):
    """Rank by structured field overlap and explicit aliases; no hard exclusion."""
    def terms(row):
        values = [row.get("indicator"), row.get("geography"), row.get("original_institution"),
                  row.get("attribution"), *row.get("subjects", [])]
        normalized = {normalize(v) for v in values if isinstance(v, str) and normalize(v) not in {"", "unknown"}}
        for group in ALIASES:
            if normalized.intersection(group):
                normalized.update(group)
        text = normalize(row.get("summary", "") + " " + row.get("quote", ""))
        words = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{2}", text))
        return normalized, words
    target, words = terms(atom)
    cache = {} if cache is None else cache
    def score(key):
        row = rows[key]
        if key not in cache:
            cache[key] = terms(row)
        structured, other = cache[key]
        return (4 * len(target & structured) + len(words & other) / max(1, len(words | other)),
                row.get("reference_period") == atom.get("reference_period"))
    return sorted(rows, key=score, reverse=True)


def book_value(book, field):
    return (book or {}).get("fields", {}).get(field, {}).get("value")


def publication_date(row, book):
    return row.get("publication_date") or book_value(book, "date")


def institutions(row, book):
    return {value for value in (row.get("original_institution"), book_value(book, "publisher"),
                                book_value(book, "author"), (row.get("web_source") or {}).get("publisher"))
            if value}


def filter_information(rows, *, query="", source=None, category="全部", period=None,
                       subject=None, subtype=None, labels=None, books=None,
                       event_time=None, published=None, institution=None, origin=None,
                       verification_status=None, verification=None):
    """Combine existing filters and search in one read-only pass, retaining order."""
    labels, books = labels or {}, books or {}
    verification = verification or {}
    judgments, origins = verification.get("judgments", {}), verification.get("origins", {})
    return [row for row in rows
            if (source is None or row["source"] == source)
            and (category == "全部" or row["information_type"] == category)
            and (subtype is None or row["information_subtype"] == subtype)
            and (period is None or (row.get("reference_period") or "unknown") == period)
            and (subject is None or subject in row.get("subjects", []))
            and (event_time is None or (row.get("event_time") or "unknown") == event_time)
            and (published is None or (publication_date(row, books.get(row["source"])) or "unknown") == published)
            and (institution is None or institution in institutions(row, books.get(row["source"])))
            and (origin is None or origins.get(row["id"], {}).get("origin_id", "unknown") == origin)
            and (verification_status is None or judgments.get(row["id"], {}).get("status", "unverified") == verification_status)
            and matches_information(row, query, source_label=labels.get(row["source"], ""),
                                    book=books.get(row["source"]), origin=origins.get(row["id"]))]
