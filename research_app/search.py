"""Deterministic search over accepted atoms and their existing source metadata."""
import json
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


def search_parts(row, *, source_label="", book=None, origin=None):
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
    return parts


def alternatives(term):
    return next((group for group in ALIASES if term in group), (term,))


def matches_information(row, query, *, source_label="", book=None, origin=None):
    """Search a phrase, with explicit aliases, without mutating evidence or calling AI."""
    term = normalize(query)
    if not term:
        return True
    parts = search_parts(row, source_label=source_label, book=book, origin=origin)
    return any(_matches(alias, normalize(part)) for alias in alternatives(term) for part in parts)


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


# Derived FTS index, never a second source of evidence or a replicated table.
def _book(metadata):
    return {"fields": metadata.get("bibliography", {})}


def register_library_functions(db):
    def index_text(payload, metadata):
        return "\n".join(normalize(part) for part in search_parts(
            json.loads(payload), book=_book(json.loads(metadata))))

    def exact_match(payload, metadata, term):
        return int(matches_information(json.loads(payload), term, book=_book(json.loads(metadata))))

    db.create_function("library_index_text", 2, index_text, deterministic=True)
    db.create_function("library_exact_match", 3, exact_match, deterministic=True)


CURRENT = (
    "FROM atoms a JOIN atom_versions v ON a.version_hash=v.hash "
    "JOIN source_versions s ON v.source_hash=s.hash "
    "JOIN sources d ON s.source_id=d.id AND d.current_hash=s.hash"
)


def install_library_index(db):
    db.execute("CREATE VIRTUAL TABLE atom_search USING fts5(text, tokenize='trigram case_sensitive 1')")
    projection = (
        "SELECT a.rowid,library_index_text(v.payload,s.metadata) FROM atoms a "
        "JOIN atom_versions v ON a.version_hash=v.hash JOIN source_versions s ON v.source_hash=s.hash"
    )
    db.execute(f"""CREATE TRIGGER atom_search_insert AFTER INSERT ON atoms BEGIN
        INSERT INTO atom_search(rowid,text) {projection} WHERE a.rowid=NEW.rowid;
    END""")
    db.execute(f"""CREATE TRIGGER atom_search_update AFTER UPDATE OF version_hash ON atoms
        WHEN OLD.version_hash IS NOT NEW.version_hash BEGIN
        DELETE FROM atom_search WHERE rowid=OLD.rowid;
        INSERT INTO atom_search(rowid,text) {projection} WHERE a.rowid=NEW.rowid;
    END""")
    db.execute("""CREATE TRIGGER atom_search_delete AFTER DELETE ON atoms BEGIN
        DELETE FROM atom_search WHERE rowid=OLD.rowid;
    END""")
    db.execute(f"""CREATE TRIGGER atom_search_metadata AFTER UPDATE OF metadata ON source_versions
        WHEN OLD.metadata IS NOT NEW.metadata BEGIN
        DELETE FROM atom_search WHERE rowid IN
            (SELECT a.rowid FROM atoms a JOIN atom_versions v ON a.version_hash=v.hash WHERE v.source_hash=NEW.hash);
        INSERT INTO atom_search(rowid,text) {projection} WHERE s.hash=NEW.hash;
    END""")


def fts_phrase(term):
    return '"' + term.replace('"', '""') + '"'


def query_library(db, *, query="", source=None, category="全部", period=None,
                  subject=None, subtype=None, event_time=None, published=None,
                  institution=None, tag=None, relation=None, limit=None, offset=0):
    """Indexed long phrases and exact short substrings; structured SQL filters."""
    conditions, args = [], []

    def add(sql, *values):
        conditions.append(sql)
        args.extend(values)

    term = normalize(query)
    if term:
        terms = alternatives(term)
        if all(len(t) >= 3 for t in terms):
            add("a.rowid IN (SELECT rowid FROM atom_search WHERE atom_search MATCH ?)",
                " OR ".join(fts_phrase(t) for t in terms))
        else:
            # FTS5 cannot index one/two-character trigrams. Scan normalized text
            # before decoding candidate payloads; exact semantics are unchanged.
            add("a.rowid IN (SELECT rowid FROM atom_search WHERE " +
                " OR ".join("instr(text,?)>0" for _ in terms) + ")", *terms)
        # Also enforce acronym boundaries; short Chinese words are never excluded.
        add("library_exact_match(v.payload,s.metadata,?)=1", term)
    if source is not None:
        add("s.path=?", source)
    for field, value in (("information_type", None if category == "全部" else category),
                         ("information_subtype", subtype)):
        if value is not None:
            add(f"json_extract(v.payload,'$.{field}')=?", value)
    for field, value in (("reference_period", period), ("event_time", event_time)):
        if value is not None:
            add(f"coalesce(nullif(json_extract(v.payload,'$.{field}'),''),'unknown')=?", value)
    for field, value in (("subjects", subject), ("attribute_tags", tag)):
        if value is not None:
            add(f"EXISTS (SELECT 1 FROM json_each(v.payload,'$.{field}') WHERE value=?)", value)
    if published is not None:
        add("coalesce(nullif(json_extract(v.payload,'$.publication_date'),''),"
            "nullif(json_extract(s.metadata,'$.bibliography.date.value'),''),'unknown')=?", published)
    if institution is not None:
        add("? IN (json_extract(v.payload,'$.original_institution'),"
            "json_extract(v.payload,'$.web_source.publisher'),"
            "json_extract(s.metadata,'$.bibliography.author.value'),"
            "json_extract(s.metadata,'$.bibliography.publisher.value'))", institution)
    if relation is not None:
        add("coalesce((SELECT json_extract(payload,'$.relation') FROM increments "
            "WHERE target_hash=v.hash),'pending')=?", relation)
    sql = "SELECT v.hash,v.payload " + CURRENT
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY a.claim_id"
    if limit is not None:
        if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
            raise ValueError("invalid search page")
        sql += " LIMIT ? OFFSET ?"
        args.extend((limit, offset))
    elif offset:
        raise ValueError("offset requires limit")
    return [(version, json.loads(payload)) for version, payload in db.execute(sql, args)]
