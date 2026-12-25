"""Upload parsing, initial publication scan and bibliography identification."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from io import BytesIO
from itertools import islice
from threading import Event, Lock
from time import monotonic
import re
from zipfile import ZipFile

from research_core import common
from research_core import ingest
from research_core import retrieve
from research_app import calls, chatgpt, host, projects, transcription

SOURCE_TYPES = ("book", "journal_article", "report", "chapter", "webpage", "other")


def validate_visual_confirmation(folder, state, source, adapter):
    record = next((item for item in state["sources"] if item["source"] == source), None)
    confirmation_only = "confirmation" in adapter and not adapter.get("images")
    if record is None or not (source.endswith(".docx") or confirmation_only):
        raise ValueError("图片核对资料不存在或格式不支持")
    raw = (folder / source).read_bytes()
    if common.digest(raw) != record["hash"]:
        raise ValueError("原件已变化")
    ingest.validate_adapter(adapter, record["hash"])
    book = state["books"].get(source, {})
    if not isinstance(book.get("images"), list):
        raise ValueError("资料核对记录不完整，请重新初始化资料。")
    expected = {meta["location"]: meta["media_hash"] for meta in book["images"]}
    supplied = {entry["location"]: entry["media_hash"] for entry in adapter["images"]}
    if supplied != expected:
        raise ValueError("请核对所有图片及原件标识")
    for number, entry in enumerate(adapter["images"], 1):
        issues = transcription.problems(entry.get("text", ""))
        if issues:
            raise ValueError(f"图片 {number} 的转录有误，不能保存为已核对：" + "；".join(issues))


def prepare_upload_parse(folder, source, adapter):
    source_file = common.source_path(folder / "sources", source)
    h, size = common.file_digest(source_file)
    row = dict(source=source, source_hash=h, size=size)
    metrics = dict(parsed=0, parse_reused=0, quarantined=0)
    return retrieve.prepare_parse(folder / "library", row, source_file, adapter, metrics), metrics


def parsed_upload(folder, source, adapter=None, *, persist=False):
    """Read Retrieve parse records; persist only under the project writer lock."""
    prepared, metrics = prepare_upload_parse(folder, source, adapter)
    if persist:
        return retrieve.publish_parse(folder / "library", prepared, metrics)[1]
    return prepared[1]


def publication_sample(units):
    """Keep bounded beginning, publication clues and ending, not a full unit list."""
    clue = re.compile(r"\b(?:doi|isbn|issn|author|publisher|copyright|published by)\b|作者|出版社|版权所有|出版日期|发布机构|©", re.I)
    first, middle, last = [], [], deque(maxlen=4)
    for unit in units:
        if not unit["text"].strip():
            continue
        unit = dict(unit, text=unit["text"][:4000])
        if len(first) < 12:
            first.append(unit)
        else:
            if len(last) == last.maxlen and len(middle) < 4 and clue.search(last[0]["text"]):
                middle.append(last[0])
            last.append(unit)
    return first + middle + list(last)


def initial_scan(folder, source, *, include_images=False):
    """Read bounded publication clues and image inventory, without formal parsing."""
    try:
        return _initial_scan(folder / source, include_images=include_images)
    except SourceReadError:
        raise
    except ingest.TextReadError as exc:
        raise SourceReadError(str(exc)) from exc
    except Exception as exc:
        raise SourceReadError("无法读取资料。请检查原件是否损坏、加密或与文件扩展名不符，再重新上传。") from exc


class SourceReadError(ValueError):
    pass


def _initial_scan(path, *, include_images):
    suffix = path.suffix.lower()
    pictures = []
    def unit(location, text):
        return dict(location=location, text=text)
    if suffix == ".docx":
        with ZipFile(path) as archive:
            parts = ingest.word_parts(archive)
            if "word/document.xml" not in parts:
                raise SourceReadError("Word 缺少正文文件，请检查原件后重新上传。")
            root = parts["word/document.xml"]
            if root.find(ingest.W + "body") is None:
                raise SourceReadError("Word 缺少正文，请检查原件后重新上传。")
            def paragraphs():
                for name, part in sorted(parts.items(), key=lambda item: (item[0] != "word/document.xml", item[0])):
                    if not re.fullmatch(r"word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml", name):
                        continue
                    for index, paragraph in enumerate(part.iter(ingest.W + "p"), 1):
                        yield unit(f"{name}/paragraph {index}", ingest.word_text(paragraph))
            units = publication_sample(paragraphs())
            pictures = list(ingest.image_occurrences(archive, parts, include_data=include_images))
    elif suffix == ".pdf":
        import pymupdf
        with pymupdf.open(stream=path.read_bytes(), filetype="pdf") as pdf:
            if not pdf.is_pdf:
                raise SourceReadError("文件内容与 PDF 扩展名不符，请检查原件后重新上传。")
            if pdf.needs_pass:
                raise SourceReadError("PDF 已加密，请解除密码保护后重新上传。")
            indices = sorted(set(range(min(4, len(pdf)))) | set(range(max(0, len(pdf) - 2), len(pdf))))
            units = publication_sample(unit(f"page {index + 1}/line {line}", text)
                for index in indices for line, text in enumerate(pdf[index].get_text().splitlines(), 1))
    elif suffix == ".html":
        from research_core.local_sources import local_html
        with path.open("rb") as stream:
            soup = local_html(stream.read())
        head = soup.head
        clues = []
        if head:
            if head.title:
                clues.append("title: " + head.title.get_text(" ", strip=True))
            for tag in head.find_all("meta"):
                name = tag.get("name") or tag.get("property") or ""
                if (name.startswith(("citation_", "article:", "og:", "dc.")) or name in {"author", "publisher"}) and tag.get("content"):
                    clues.append(name + ": " + tag["content"])
            canonical = head.find("link", rel="canonical")
            if canonical and canonical.get("href"):
                clues.append("canonical URL: " + canonical["href"])
        for tag in soup(["script", "style", "noscript", "head"]):
            tag.decompose()
        metadata = [unit("HTML head", text[:4000]) for text in clues[:12]]
        units = metadata + publication_sample(unit(f"HTML text {i}", str(text))
                    for i, text in enumerate(soup.stripped_strings, 1))[:20-len(metadata)]
    elif suffix == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(BytesIO(path.read_bytes()), read_only=True, data_only=True, keep_links=False)
        try:
            props = [unit("XLSX properties", f"{name}: {getattr(book.properties, name)}")
                     for name in ("title", "creator", "subject", "description")
                     if getattr(book.properties, name)]
            def rows():
                for sheet in book.worksheets:
                    for index, row in enumerate(sheet.iter_rows(max_row=12, max_col=20, values_only=True), 1):
                        if any(v is not None for v in row):
                            yield unit(f"{sheet.title}/row {index}", " | ".join(
                                str(v) if v is not None else "" for v in row))

            units = props + list(islice(rows(), 20 - len(props)))
        finally:
            book.close()
    elif suffix in (*ingest.TEXT_SUFFIXES, ".csv"):
        def consume(stream):
            if suffix == ".csv":
                return publication_sample(unit(location, " | ".join(row))
                    for location, row, _, _ in ingest.delimited_rows(stream, suffix)
                    if any(cell.strip() for cell in row))
            return publication_sample(ingest.text_units(stream, markdown=suffix != ".txt"))
        units = ingest.read_text(lambda encoding: path.open(encoding=encoding, newline=""), consume)
    else:
        raise SourceReadError("不支持的资料格式。")
    blocks = [dict(chunk_id=f"metadata-{index}", location=row["location"], text=row["text"][:4000])
              for index, row in enumerate(units, 1) if row["text"].strip()]
    if not blocks and not pictures:
        raise SourceReadError("资料没有可读取的出版信息线索或正文，请检查原件。")
    return blocks, pictures


_PAGE_CHROME = re.compile(r"cookie|consent|gdpr|breadcrumb|navbar|(^|[-_ ])(nav|menu|footer|sidebar|popup|modal)([-_ ]|$)", re.I)


def html_title_candidate(path):
    """Return the one visible main-content <h1> of a saved page, or None when it is absent or ambiguous."""
    from research_core.local_sources import local_html
    soup = local_html(path.read_bytes())

    def chrome(tag):
        for node in [tag, *tag.parents]:
            label = " ".join([node.get("id") or "", *(node.get("class") or [])])
            if (node.name in {"nav", "footer", "aside", "dialog", "script", "style", "noscript", "template"}
                    or node.has_attr("hidden") or node.get("aria-hidden") == "true"
                    or node.get("role") in {"navigation", "banner", "contentinfo", "dialog", "complementary"}
                    or node.name not in {"html", "body"} and _PAGE_CHROME.search(label)
                    or node.name == "header" and not node.find_parent(["article", "main"])):
                return True
        return False

    found = {}
    for tag in soup.find_all("h1"):
        text = " ".join(tag.get_text(" ", strip=True).split())
        if text and len(text) <= 500 and not chrome(tag):
            found.setdefault(text, bool(tag.find_parent(["article", "main"])))
    for pool in (
            [text for text, in_main in found.items() if in_main], list(found)):
        if len(pool) == 1:
            return pool[0]
    return None


def pending_visuals(state, source):
    completed = {row["location"]: row["media_hash"] for row in state["adapters"].get(source, {}).get("images", [])}
    return [row for row in state["books"].get(source, {}).get("images", [])
            if completed.get(row["location"]) != row["media_hash"]]


def bibliography_ready(book):
    return bool(book.get("confirmed") and isinstance(book.get("images"), list)
                and book.get("source_type") in SOURCE_TYPES)


def extraction_readiness(state):
    books = [row for row in state["sources"] if not bibliography_ready(state["books"].get(row["source"], {}))]
    images = {row["source"]: pending_visuals(state, row["source"]) for row in state["sources"]}
    return books, {source: rows for source, rows in images.items() if rows}


def extract_bibliography(blocks, generate):
    if not blocks:
        return {}, None
    # Limit model input separately from the human-readable preview.
    per_block = min(1200, 16000 // len(blocks))
    blocks = [dict(row, text=row["text"][:per_block]) for row in blocks]
    result = generate(
        "Read the supplied excerpts for bibliographic metadata of the uploaded work itself. "
        'Ignore works cited within it. Return JSON like {"fields":{"title":'
        '{"value":"Report","chunk_id":"metadata-1","quote":"Title: Report"}}}. '
        "Quote verbatim and omit unknown fields. Never infer author, publication year or URL "
        "from unrelated material. If the excerpts establish publication type, return source_type "
        "from the supplied types; otherwise omit it. Preserve a printed page range only when "
        "it occurs verbatim in a single excerpt.",
        {"fields": host.FIELDS, "source_types": SOURCE_TYPES, "blocks": blocks})
    if not isinstance(result, dict) or not isinstance(result.get("fields"), dict):
        raise host.InvalidModelOutput("AI 返回的书目字段格式错误，请重试。")
    by_id = {row["chunk_id"]: row for row in blocks}
    fields = {}
    for key, entry in result["fields"].items():
        if key not in host.FIELDS or not isinstance(entry, dict):
            continue
        block = by_id.get(entry.get("chunk_id"))
        value, quote = entry.get("value"), entry.get("quote")
        if not (block and isinstance(value, str) and value.strip()
                and isinstance(quote, str) and quote and quote in block["text"]
                and host.norm(value) and host.norm(value) in host.norm(quote)):
            continue
        fields[key] = dict(value=value.strip(), status="原件提取",
                           source=block["location"], quote=quote)
    kind = result.get("source_type")
    return fields, kind if kind in SOURCE_TYPES else None


def metadata_confirmed(fields, source_type):
    """Unknown publication type requires human review; missing optional fields stay unknown."""
    if not (source_type in SOURCE_TYPES and fields.get("title")
            and (fields.get("author") or fields.get("publisher"))):
        return False
    if source_type in {"journal_article", "chapter"}:
        return bool(fields.get("author") and fields.get("container"))
    if source_type == "webpage":
        return bool(fields.get("url"))
    return True


def bibliography(folder, state, generate, *, stage=nullcontext, progress=None):
    pending = [item for item in state["sources"] if item["source"] not in state["books"]]
    if not pending:
        state["phase"] = "bibliography_review"
        return
    local_vision = state["provider"] in projects.SUBSCRIPTIONS and chatgpt.local_mode()
    vision = projects.AI_PROVIDERS[state["provider"]]
    scans = {}
    drafts = {row["media_hash"]: row["draft"] for book in state["books"].values()
              for row in book.get("images", []) if "draft" in row}
    stopped = Event()
    failure_lock = Lock()
    failures = []

    def check_stop():
        if stopped.is_set():
            raise RuntimeError("资料初始化已停止")

    def guarded(label, queued_at, function, *args, **kwargs):
        try:
            check_stop()
            with stage(f"{label} (线程排队 {monotonic() - queued_at:.3f}s)"):
                return function(*args, **kwargs)
        except Exception as exc:
            with failure_lock:
                if not stopped.is_set():
                    failures.append(exc)
                    stopped.set()
            raise

    generate = calls.bounded(generate, before_call=check_stop)
    transcribe = calls.bounded(vision.transcribe_image, before_call=check_stop) if local_vision else None
    transcribe_pair = calls.bounded(vision.transcribe_image_pair, before_call=check_stop) if local_vision else None

    def retried(label, function, *args, **kwargs):
        """Retry one malformed model result once; truncation would repeat on the same input."""
        try:
            return function(*args, **kwargs)
        except host.InvalidModelOutput as exc:
            if isinstance(exc, host.OutputTruncated):
                raise
            check_stop()
            with stage(f"重试{label}（AI 返回结构不合规）"):
                return function(*args, **kwargs)

    def transcribe_with_fallback(source, first, second):
        first_index, _, first_raw = first
        second_index, _, second_raw = second
        try:
            return transcribe_pair(first_raw, second_raw, **state["ai_settings"])
        except host.InvalidModelOutput:
            with stage(f"双图输出不完整，改为逐图转录 {source} #{first_index}、#{second_index}"):
                return (retried(f"转录图片 {source} #{first_index}", transcribe, first_raw, **state["ai_settings"]),
                        retried(f"转录图片 {source} #{second_index}", transcribe, second_raw, **state["ai_settings"]))

    pool = ThreadPoolExecutor(max_workers=calls.MAX_MODEL_CALLS)
    tasks = {}
    submitted_images = set(drafts)
    try:
        # Submit each scanned source immediately; no all-source scan barrier.
        for item in pending:
            check_stop()
            source = item["source"]
            with stage(f"扫描资料 {source}"):
                try:
                    blocks, pictures = initial_scan(folder, source, include_images=local_vision)
                except SourceReadError as exc:
                    raise SourceReadError(f"「{item['label']}」{exc}") from None
            scans[source] = (blocks, [meta for meta, _ in pictures])
            check_stop()
            with stage(f"调度资料 {source} ({len(blocks)} 个书目线索，{len(pictures)} 处图片)"):
                book_stage = "识别书目" if blocks else "跳过书目识别（无线索）"
                future = pool.submit(guarded, f"{book_stage} {source}", monotonic(),
                                     retried, f"{book_stage} {source}", extract_bibliography, blocks, generate)
                tasks[future] = ("book", source)
                if local_vision:
                    unique = []
                    for index, (meta, raw) in enumerate(pictures, 1):
                        digest = meta["media_hash"]
                        if digest not in submitted_images:
                            submitted_images.add(digest)
                            unique.append((index, digest, raw))
                    # Pair only overflow images, keeping the remaining first-wave slots independent.
                    available = calls.MAX_MODEL_CALLS - bool(blocks)
                    pairs = min(len(unique) // 2, max(0, len(unique) - available))
                    singles = len(unique) - 2 * pairs
                    for index, digest, raw in unique[:singles]:
                        label = f"转录图片 {source} #{index}"
                        future = pool.submit(guarded, label, monotonic(),
                                             retried, label, transcribe, raw, **state["ai_settings"])
                        tasks[future] = ("image", digest)
                    for offset in range(singles, len(unique), 2):
                        first, second = unique[offset:offset + 2]
                        label = f"合批转录图片 {source} #{first[0]}、#{second[0]}"
                        future = pool.submit(guarded, label, monotonic(), transcribe_with_fallback,
                                             source, first, second)
                        tasks[future] = ("image_pair", (first[1], second[1]))
                    del unique
            del pictures
        metadata = {}
        image_jobs = sum(kind != "book" for kind, _ in tasks.values())
        with stage(f"汇总识别结果 ({image_jobs} 个新图片任务)"):
            for future in as_completed(tasks):
                kind, key = tasks[future]
                if kind == "book":
                    metadata[key] = future.result()
                elif kind == "image_pair":
                    drafts.update(zip(key, future.result(), strict=True))
                else:
                    drafts[key] = future.result()
                for source in list(metadata):
                    blocks, inventory = scans[source]
                    if local_vision and any(meta["media_hash"] not in drafts for meta in inventory):
                        continue
                    with stage(f"核对并合并资料 {source}"):
                        fields, source_type = metadata.pop(source)
                        confirmed = metadata_confirmed(fields, source_type)
                        title = None
                        if "title" not in fields and source.lower().endswith(".html"):
                            title = html_title_candidate(folder / source)
                        if title:  # A candidate stays unconfirmed until the researcher reviews it.
                            fields = fields | dict(title=dict(value=title, status="网页正文一级标题（候选）",
                                                              source="网页正文 <h1>", quote=title))
                        state["books"][source] = dict(fields=fields, candidates=[], note="", preview=blocks,
                            images=[dict(meta, **({"draft": drafts[meta["media_hash"]]} if meta["media_hash"] in drafts else {}))
                                    for meta in inventory], confirmed=confirmed, auto_confirmed=confirmed,
                            source_type=source_type or "other")
                if progress:
                    progress(len(state["books"]), len(state["sources"]),
                             sum(sum(meta["media_hash"] in drafts for meta in inventory)
                                 for _, inventory in scans.values()),
                             sum(len(inventory) for _, inventory in scans.values()))
    except BaseException:
        stopped.set()
        pool.shutdown(wait=False, cancel_futures=True)
        if failures:
            raise failures[0]
        raise
    else:
        pool.shutdown(wait=True)
    state["phase"] = "bibliography_review"


def lookup_book(book):
    """Explicit publication lookup; keep source-anchored fields and expose conflicts."""
    candidates, note = host.lookup(book["fields"])
    fields = book["fields"].copy()
    matched = len(candidates) == 1 and candidates[0]["matched"] and not candidates[0]["conflicts"]
    if matched:
        for field, value in candidates[0]["fields"].items():
            fields.setdefault(field, dict(value=value, status="联网校验",
                                          source=candidates[0]["source"], checked=candidates[0]["checked"]))
    confirmed = bool(metadata_confirmed(fields, book.get("source_type"))
                     and not note and (not candidates or matched))
    return dict(book, fields=fields, candidates=candidates, note=note,
                confirmed=confirmed, auto_confirmed=confirmed)
