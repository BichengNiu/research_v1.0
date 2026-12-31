"""Reference entries and publication snapshots shared by synthesis and the UI."""
from pathlib import Path
import re

from research_core import common
from research_core import retrieve
from research_core import document
from research_app import host


def report_work(row):
    """(issuer, report title, ISO release date) of a titled institutional report, else None.

    The issuer of a relayed figure's report is the citing institution (ISPI's report citing 摩根大通).
    """
    title = document.known(row.get("report_title"))
    if not title:
        return None
    issuer = document.relay(row) or document.known(row.get("original_institution"))
    return issuer, title, document.release_date(row.get("publication_date"), row["id"])


def upload_work(book):
    """(author, title, ISO date) the user confirmed for an uploaded source."""
    value = {key: field["value"] for key, field in book["fields"].items()}
    date = re.match(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value.get("date", ""))
    return value.get("author"), value.get("title"), date[0] if date else None


def identity_part(part):
    """A bibliography author or title as publication validation compares it."""
    return re.sub(r"\s+", "", part or "").strip("《》").casefold()


def same_work(first, second):
    """Same author and title (normalized as publication validation does) and dates agreeing at their shared
    precision (2026-10 and 2026-10-15), or both undated."""
    (*names, date), (*other_names, other_date) = first, second
    if [identity_part(part) for part in names] != [identity_part(part) for part in other_names]:
        return False
    if not (date and other_date):
        return not (date or other_date)
    return date.startswith(other_date) or other_date.startswith(date)


def reference_rows(candidate, evidence, books):
    included = {eid for unit in candidate["units"] for eid in unit["evidence_ids"]}
    included.update(eid for note in candidate.get('notes', ()) for eid in note.get('evidence_ids', ()))
    groups = {}
    for row in evidence.values():
        if row["id"] in included:
            released = document.release_date(row.get("publication_date"), row["id"])
            groups.setdefault((row["source"], report_work(row), released), []).append(row["id"])
    # Titled sections of a standalone report are the uploaded work itself, not separate entries, unless
    # they are releases whose dates disagree (October and November editions under a year-only upload).
    for source in dict.fromkeys(source for source, _, _ in groups):
        matching = [(work, released) for origin, work, released in groups if origin == source and work
                    and same_work(work, upload_work(books[source]))]
        if matching and all(same_work(first[0], second[0]) for first in matching for second in matching):
            for work, released in matching:
                groups.setdefault((source, None, released), []).extend(groups.pop((source, work, released)))
    references = []
    embedded = {}  # one entry per identical embedded report, whichever uploads quote it
    for (source, work, released), ids in groups.items():
        book = books[source]
        fields = book["fields"]
        value = {key: field["value"] for key, field in fields.items()}
        origins = list(dict.fromkeys(field["source"] for field in fields.values()))
        _, _, date = upload_work(book)
        date = released or date
        label = evidence[ids[0]].get("report_label") or Path(source).name
        if work:
            # A report inside a compilation is its own work, identified from the source text itself.
            issuer, title, released = work
            identity = (identity_part(issuer), identity_part(title), released)
            if identity in embedded:
                reference = embedded[identity]
                reference["evidence_ids"] = [*reference["evidence_ids"], *ids]
                labels = reference["provenance"].split(" · ", 1)[0].split("；")
                if label not in labels:
                    reference["provenance"] = label + "；" + reference["provenance"]
                continue
            embedded[identity] = reference = dict(
                author=issuer, date=released, title=title, evidence_ids=ids, type="report",
                provenance=f"{label} · 汇编内报告：机构、报告标题与发布日期来自原文")
            references.append(reference)
            continue
        reference = dict(author=value.get("author"), date=date,
                         title=value.get("title"), evidence_ids=ids,
                         provenance=label + " · "
                         + ("书目信息来源：" + "、".join(origins) if origins else "用户确认书目信息缺失"))
        if evidence[ids[0]].get("web_source", {}).get("capture_kind") == "article_excerpt":
            reference["provenance"] += " · 网页正文摘录"
        if not reference["title"]:
            reference["description"] = f"标题未注明的上传资料（{source}）"
        if value.get("publisher"):
            reference["publisher"] = value["publisher"]
        source_type = book.get("source_type")
        if source_type in {"book", "report", "webpage"}:
            reference["type"] = source_type
        elif source_type == "journal_article" and value.get("container"):
            reference["type"] = source_type
            reference.update({key: value[key] for key in ("container", "volume", "issue", "pages")
                              if value.get(key)})
        elif source_type == "chapter" and value.get("container") and value.get("editors"):
            reference["type"] = source_type
            reference.update({key: value[key] for key in ("container", "editors", "pages") if value.get(key)})
        if reference.get("type") in {"book", "report", "chapter"}:
            report_number = value.get("report_number") if source_type == "report" else None
            edition = ", ".join(filter(None, (report_number, value.get("version"))))
            if edition:
                reference["edition"] = edition
        url = value.get("url") or (host.works_url(value["doi"]) if host.DOI.fullmatch(value.get("doi", "")) else "")
        if re.fullmatch(r"https?://[^\s]+", url):
            reference["url"] = url
        references.append(reference)
    return references


def publication_view(folder, run, cache):
    """One read-only UI snapshot per session; publication gates still verify full bytes."""
    def signature(runs):
        records = []
        for name in runs:
            path, _ = common.run_paths(folder, name, "retrieve")
            for item in [path, *sorted(path.rglob("*"))]:
                common.safe_path(item)
                stat = item.stat()
                records.append((str(item), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino))
        return tuple(records)

    identity = (str(folder.resolve()), run)
    if cache.get("identity") == identity and cache["signature"] == signature(cache["runs"]):
        return cache["publication"]
    path, _ = common.run_paths(folder, run, "retrieve")
    preview = common.load_record(path / "plan.json")
    catalog_run = preview.get("catalog_run") if preview.get("selection_version") else None
    runs = (run, catalog_run) if catalog_run else (run,)
    before = signature(runs)
    result = retrieve.read_publication(folder, run)
    if result[0].get("selection", {}).get("catalog_run") != catalog_run or signature(runs) != before:
        raise ValueError("资料快照在读取期间变化，请重新打开。")
    cache.update(identity=identity, runs=runs, signature=before, publication=result)
    return result
