"""Persistent, per-project Streamlit workflow around the existing Skills."""
import hashlib
from http.client import HTTPException
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
import json
import os
import re
import sys
from pathlib import Path
from queue import SimpleQueue
import shutil
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from filelock import FileLock, Timeout

from research_app import chatgpt, collaboration, credentials, host

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "research-retrieve" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "skills" / "research-synthesize" / "scripts"))
import common
import ingest
import retrieve
import selection
import synthesize
import validate
sys.path.insert(0, str(ROOT / "skills" / "research-analyze" / "scripts"))
import analyze

WORKER_VERSION = (common.file_digest(Path(__file__)), common.file_digest(Path(collaboration.__file__)))
RETRIEVAL_SCHEMA = ((SCRIPTS.parent / "references" / "schema.md").read_text(encoding="utf-8")
                    .partition("## 提交 result.json\n")[2].partition("## 网页获取\n")[0].strip())
ATOM_SCHEMA = (SCRIPTS.parent / "references" / "atoms.md").read_text(encoding="utf-8")
TAXONOMY = (SCRIPTS.parent / "references" / "taxonomy.md").read_text(encoding="utf-8")
SYNTHESIS = (ROOT / "skills/research-synthesize/references/synthesis.md").read_text(encoding="utf-8")
ANALYSIS_ROOT = ROOT / "skills/research-analyze"
FORMATS = ("docx", "pdf", "html", "txt", "xlsx", "csv")
MAX_PROJECT_SOURCES = 20
MAX_PROJECT_BYTES = 60 * 1024 * 1024
RETRIEVAL_BATCH_SIZE = 8
MAX_RETRIEVAL_WORKERS = 3
UUID = re.compile(r"[a-f0-9]{32}")
SOURCE_TYPES = ("book", "journal_article", "report", "chapter", "webpage", "other")
AI_PROVIDERS = {"deepseek": host, "chatgpt": chatgpt}


def data_root():
    return Path(os.environ.get("RESEARCH_DATA_DIR", ROOT / ".research-data")).resolve()


def owner_folder(owner):
    return data_root() / hashlib.sha256(owner.encode()).hexdigest()


def project_lock(folder, name="write", *, timeout=0):
    # Keep locks outside the project directory so it can be moved while locked on Windows.
    return FileLock(folder.parent / f".{folder.name}.{name}.lock", timeout=timeout)


def purge_deleted_project(folder):
    if folder.resolve() != folder:
        raise ValueError("删除目录的位置无效。")
    if folder.is_dir():
        shutil.rmtree(folder)


def projects(owner):
    folder = owner_folder(owner)
    for removed in (folder / ".deleted-projects").glob("*"):
        if UUID.fullmatch(removed.name):
            try:
                with project_lock(folder / removed.name):
                    purge_deleted_project(removed)
            except (Timeout, OSError, ValueError):
                # A later workbench visit can retry cleanup if a file is still open.
                pass
    entries = []
    for path in folder.glob("*/state.json"):
        if UUID.fullmatch(path.parent.name):
            try:
                entries.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                continue
    return [path for _, path in sorted(entries, reverse=True)]


def delete_project(owner, project_id, *, require_idle=False):
    if not UUID.fullmatch(project_id):
        raise ValueError("项目不存在。")
    workspace = owner_folder(owner)
    folder = workspace / project_id
    removed = workspace / ".deleted-projects" / project_id
    if folder.resolve() != folder or removed.resolve() != removed:
        raise ValueError("项目目录的位置无效。")
    if not workspace.is_dir():
        raise ValueError("项目不存在。")
    with project_lock(folder), project_lock(folder, "credential"):
        state_path = folder / "state.json"
        if state_path.is_file():
            if require_idle and read(state_path)["phase"] in JOBS:
                raise ValueError("项目正在处理，任务结束后才能返回项目设置。")
            removed.parent.mkdir(exist_ok=True)
            folder.rename(removed)
        elif not removed.is_dir():
            raise ValueError("项目不存在或已删除。")
        purge_deleted_project(removed)


def read(path):
    return common.read_json(path)


def read_project(folder):
    path = folder / "state.json"
    try:
        return read(path)
    except (FileNotFoundError, ValueError):
        if path.exists():
            raise
        return None


def save(path, value):
    common.write_json(path, value, overwrite=True)


def save_project_key(folder, key, secret, *, only_if_missing=False):
    with project_lock(folder, "credential", timeout=5):
        if not folder.is_dir():
            raise ValueError("项目不存在或已删除。")
        if only_if_missing:
            existing = read_project_key(folder, secret)
            if existing:
                return existing
        common.atomic(folder / ".deepseek-key", credentials.protect(folder, key, secret))
        return key


def read_project_key(folder, secret):
    try:
        protected = common.read_bytes(folder / ".deepseek-key")
    except (OSError, ValueError):
        return None
    return credentials.unprotect(folder, protected, secret)


def project_input_errors(name, uploads):
    errors = []
    if not name.strip():
        errors.append("请填写项目名称")
    if not uploads:
        errors.append("请上传资料")
    return errors


def upload_inventory(uploads, prefix, *, existing_count=0, existing_size=0):
    if len(uploads) + existing_count > MAX_PROJECT_SOURCES:
        raise ValueError("资料数量超过 20 份，请减少上传文件")
    if sum(len(raw) for _, raw in uploads) + existing_size > MAX_PROJECT_BYTES:
        raise ValueError("资料总大小超过 60 MiB，请减少上传文件")
    inventory = []
    for index, (filename, raw) in enumerate(uploads, 1):
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = Path(filename).suffix.lower().lstrip(".")
        if suffix not in FORMATS:
            raise ValueError(f"不支持「{filename}」的文件格式")
        if not raw:
            raise ValueError(f"「{filename}」是空文件，请重新上传")
        if len(raw) > 20 * 1024 * 1024:
            raise ValueError(f"「{filename}」超过单份 20 MiB 的大小限制")
        if suffix in {"docx", "xlsx"}:
            try:
                with ZipFile(BytesIO(raw)) as archive:
                    if sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024:
                        raise ValueError(f"{filename} 解压后超过 64 MiB")
            except (BadZipFile, OSError) as exc:
                raise ValueError(f"{filename} 无法打开") from exc
        inventory.append(dict(label=filename, source=f"{prefix}/{index:03}.{suffix}",
                              hash=common.digest(raw)))
    return inventory


def resolve_ai_settings(provider, settings=None):
    if provider not in AI_PROVIDERS:
        raise ValueError("不支持的 AI 服务。")
    service = AI_PROVIDERS[provider]
    settings = {} if settings is None else settings
    model_name = settings.get("model_name", service.MODEL)
    reasoning_effort = settings.get("reasoning_effort", service.DEFAULT_REASONING_EFFORT)
    if model_name not in service.MODELS or reasoning_effort not in service.REASONING_EFFORTS:
        raise ValueError("当前 AI 服务不支持所选模型或推理强度。")
    return {"model_name": model_name, "reasoning_effort": reasoning_effort}


def create(owner, name, uploads, online, *, provider='deepseek', api_key=None,
           credential_secret=None, ai_settings=None):
    errors = project_input_errors(name, uploads)
    if errors:
        raise ValueError("\n".join(errors))
    folder = owner_folder(owner) / uuid4().hex
    return create_at(folder, name, uploads, online, provider=provider, api_key=api_key,
                     credential_secret=credential_secret, ai_settings=ai_settings)


def create_at(folder, name, uploads, online, *, provider, api_key, credential_secret, ai_settings=None):
    settings = resolve_ai_settings(provider, ai_settings)
    inventory = upload_inventory(uploads, "sources")
    (folder / "sources").mkdir(parents=True)
    for record, (_, raw) in zip(inventory, uploads, strict=True):
        common.atomic(folder / record["source"], raw)
    if provider == "deepseek" and api_key:
        save_project_key(folder, api_key, credential_secret)
    state = dict(name=name.strip(), sources=inventory, online=online, phase="bibliography_queued",
                 revision=0, books={}, adapters={}, history=[], feedback=[], provider=provider)
    if ai_settings is not None:
        state["ai_settings"] = settings
    save(folder / "state.json", state)
    return folder


def initialize(owner, name, uploads, *, provider, api_key, credential_secret, ai_settings=None):
    """Publish a new project only after its initial bibliography job succeeds."""
    errors = project_input_errors(name, uploads)
    if errors:
        raise ValueError("\n".join(errors))
    if provider == "deepseek" and not api_key:
        raise ValueError("请填写项目的 DeepSeek API Key。")
    workspace = owner_folder(owner)
    workspace.mkdir(parents=True, exist_ok=True)
    destination = workspace / uuid4().hex
    with TemporaryDirectory(prefix=".initializing-", dir=workspace) as temporary:
        # The same owner and project basenames preserve the encryption context after rename.
        folder = Path(temporary) / workspace.name / destination.name
        create_at(folder, name, uploads, True, provider=provider, api_key=api_key,
                  credential_secret=credential_secret, ai_settings=ai_settings)
        work_once(folder, api_key, expected_revision=0)
        state = read_project(folder)
        if state is None:
            raise ValueError("初始化状态丢失，请重试。")
        if state["phase"] == "blocked":
            raise ValueError(state["error"])
        if state["phase"] != "bibliography_review" or len(state["books"]) != len(state["sources"]):
            raise ValueError("初始化未完成，请重试。")
        for source in state["sources"]:
            book = state["books"][source["source"]]
            if book["parse_status"] == "failed":
                raise ValueError(f"「{source['label']}」解析失败：" + "；".join(book["issues"]))
        folder.rename(destination)
    return destination


def activate_upload(folder, state):
    batch = state.get("pending_upload")
    if batch is None:
        return
    if not UUID.fullmatch(batch):
        raise ValueError("补充资料的批次标识无效")
    destination = folder / "sources" / batch
    if not destination.is_dir():
        (folder / ".pending-sources" / batch).replace(destination)
    del state["pending_upload"]


def can_add_sources(state):
    return (
        state["phase"] not in JOBS
        and not state.get("pending_upload")
        and not (state["phase"] == "blocked" and state.get("retry") in
                 {"bibliography_queued", "local_import_queued"})
    )


def append_sources(folder, revision, uploads):
    if not uploads:
        raise ValueError("请选择需要添加的资料")
    with project_lock(folder):
        path = folder / "state.json"
        state = read_project(folder)
        if state is None or state["revision"] != revision:
            raise ValueError("项目已更新，请核对当前资料后重试")
        if not can_add_sources(state):
            raise ValueError("当前资料处理完成后才能再次添加。")
        batch = uuid4().hex
        existing_size = sum(common.source_path(folder / "sources", row["source"]).stat().st_size
                            for row in state["sources"])
        added = upload_inventory(uploads, f"sources/{batch}", existing_count=len(state["sources"]),
                                 existing_size=existing_size)
        stage = folder / ".pending-sources" / batch
        stage.parent.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=folder) as temporary:
            for record, (_, raw) in zip(added, uploads, strict=True):
                common.atomic(Path(temporary) / Path(record["source"]).name, raw)
            Path(temporary).replace(stage)

        for field in ("scope", "task", "frozen_books", "retrieve_run", "synth_run", "correct",
                      "catalog_run", "synthesis_selection",
                      "progress", "parse_issues", "retry", "error", "web_discovery",
                      "analysis_run", "analysis_request", "analysis_revision", "analysis_reply",
                      "analysis_web_query", "analysis_web_url", "analysis_web_results",
                      "analysis_return_phase"):
            state.pop(field, None)
        state.update(sources=state["sources"] + added, pending_upload=batch, feedback=[],
                     phase="bibliography_queued", revision=revision + 1)
        # The worker can finish activating this batch after a restart. Uncommitted files stay outside sources.
        save(path, state)


def mutate(folder, revision, expected, **changes):
    with project_lock(folder):
        path = folder / "state.json"
        state = read_project(folder)
        if state is None or state["revision"] != revision or state["phase"] != expected:
            raise ValueError("运行已更新，请刷新后重试")
        save(path, dict(state, **changes) | {"revision": revision + 1})


def parsed_upload(folder, source, adapter=None):
    return ingest.parse_document((folder / source).read_bytes(), source, adapter)


def bibliographic_blocks(folder, source, document):
    chunks = document["chunks"]
    if len(chunks) > 20:
        clue = re.compile(r"\b(?:doi|isbn|issn|author|publisher|copyright|published by)\b|作者|出版社|版权所有|出版日期|发布机构|©", re.I)
        nearby = [chunk for chunk in chunks[12:-4] if clue.search(chunk["text"])]
        chunks = chunks[:12] + nearby[:4] + chunks[-4:]
    if not source.endswith(".html"):
        return chunks
    from bs4 import BeautifulSoup

    soup = BeautifulSoup((folder / source).read_bytes(), "html.parser")
    head = soup.head
    if not head:
        return chunks
    clues = []
    if head.title:
        clues.append("title: " + head.title.get_text(" ", strip=True))
    for tag in head.find_all("meta"):
        name = tag.get("name") or tag.get("property") or ""
        if name.startswith(("citation_", "article:", "og:", "dc.")) or name in {"author", "publisher"}:
            if tag.get("content"):
                clues.append(name + ": " + tag["content"])
    canonical = head.find("link", rel="canonical")
    if canonical and canonical.get("href"):
        clues.append("canonical URL: " + canonical["href"])
    metadata = [{"chunk_id": f"html-head-{index}", "location": "HTML head",
                "text": clue[:4000]} for index, clue in enumerate(clues[:12])]
    return metadata + chunks[:20 - len(metadata)]


def initialization_progress(folder, state, source, stage, **counts):
    state["initialization_progress"] = dict(source=source, stage=stage, **counts)
    save(folder / "state.json", state)


def pending_chatgpt_image_sources(state):
    if state.get("provider") != "chatgpt" or not chatgpt.local_mode():
        return []
    drafts = state.get("image_drafts", {})
    return [item["source"] for item in state["sources"]
            if item["source"].endswith(".docx") and item["source"] not in drafts]


def prepare_image_drafts(folder, state, source, document=None):
    if not source.endswith(".docx"):
        return False
    drafts = state.setdefault("image_drafts", {})
    if source in drafts:
        return False
    if document is None:
        document = parsed_upload(folder, source)
    entries = {}
    if document["visuals"]:
        source_hash = document["source_hash"]
        reusable = {
            location: entry
            for item in state["sources"] if item["hash"] == source_hash
            for location, entry in drafts.get(item["source"], {}).items() if entry.get("text")
        }
        reviewed = {entry["location"]: entry["media_hash"]
                    for entry in state["adapters"].get(source, {}).get("images", [])}
        pictures = list(ingest.images((folder / source).read_bytes()))
        for index, (meta, raw) in enumerate(pictures, 1):
            location, media_hash = meta["location"], meta["media_hash"]
            if reviewed.get(location) == media_hash:
                continue
            previous = reusable.get(location, {})
            if previous.get("media_hash") == media_hash:
                entries[location] = previous.copy()
                continue
            initialization_progress(folder, state, source, "images", current=index, total=len(pictures))
            try:
                entries[location] = {"media_hash": media_hash,
                                     "text": chatgpt.transcribe_image(raw, **state.get("ai_settings", {}))}
            except ValueError as exc:
                entries[location] = {"media_hash": media_hash, "error": str(exc)}
    drafts[source] = entries
    return True


def bibliography(folder, state, generate):
    image_sources = set(pending_chatgpt_image_sources(state))
    for item in state["sources"]:
        source = item["source"]
        if source in state["books"]:
            if source in image_sources and prepare_image_drafts(folder, state, source):
                save(folder / "state.json", state)
            continue
        initialization_progress(folder, state, source, "parse")
        document = parsed_upload(folder, source)
        blocks = bibliographic_blocks(folder, source, document)
        fields = {}
        suggested_type = None
        if blocks:
            initialization_progress(folder, state, source, "bibliography")
        for offset in range(0, len(blocks), 20):
            group = blocks[offset:offset + 20]
            result = collaboration.run(generate,
                "Read all blocks for bibliographic metadata of the uploaded work itself. "
                'Ignore works cited within it. Return JSON like {"fields":{"title":'
                '{"value":"Report","chunk_id":"CH…","quote":"Title: Report"}}}. '
                "Quote verbatim and omit unknown fields. "
                "Never infer author, publication year or URL from unrelated material. "
                "If the material clearly establishes its publication type, also return source_type "
                "as one of the supplied types. Prefer the publication type over the file format. "
                "If unclear, omit source_type. For paired first and last pages, preserve their exact "
                "combined printed range only when it occurs verbatim in a single block.",
                {"fields": host.FIELDS, "source_types": SOURCE_TYPES, "blocks": group},
                stage="bibliography", checkpoint=folder / "checkpoints" / "bibliography")
            kind = result.get("source_type")
            if suggested_type is None and kind in SOURCE_TYPES:
                suggested_type = kind
            extracted = result.get("fields", result)
            if not isinstance(extracted, dict):
                raise ValueError("AI 返回的书目字段格式错误，请重试。")
            by_id = {row["chunk_id"]: row for row in group}
            for key, entry in extracted.items():
                if key not in host.FIELDS or not isinstance(entry, dict):
                    continue
                block = by_id.get(entry.get("chunk_id"))
                value, quote = entry.get("value"), entry.get("quote")
                if not (block and isinstance(value, str) and value.strip()
                        and isinstance(quote, str) and quote and quote in block["text"]
                        and host.norm(value) and host.norm(value) in host.norm(quote)):
                    continue
                fields.setdefault(key, {"value": value.strip(), "status": "原件提取",
                                        "source": block["location"], "quote": quote})
        candidates, lookup_note = ([], "")
        if state["online"] and set(host.FIELDS) - fields.keys():
            initialization_progress(folder, state, source, "lookup")
            candidates, lookup_note = host.lookup(fields)
            if len(candidates) == 1 and candidates[0]["matched"] and not candidates[0]["conflicts"]:
                for field, value in candidates[0]["fields"].items():
                    fields.setdefault(field, dict(value=value, status="联网校验",
                                                 source=candidates[0]["source"],
                                                 checked=candidates[0]["checked"]))
        candidate_clear = not candidates or (
            len(candidates) == 1 and candidates[0]["matched"] and not candidates[0]["conflicts"]
        )
        confirmed = (document["parse_status"] == "parsed" and bool(fields.get("title"))
                     and bool(fields.get("author") or fields.get("publisher"))
                     and not lookup_note and candidate_clear)
        state["books"][source] = dict(fields=fields, candidates=candidates, note=lookup_note,
                                      issues=document["issues"], parse_status=document["parse_status"],
                                      confirmed=confirmed, auto_confirmed=confirmed)
        if suggested_type:
            state["books"][source]["suggested_source_type"] = suggested_type
        if source in image_sources:
            prepare_image_drafts(folder, state, source, document)
        save(folder / "state.json", state)
    state.pop("initialization_progress", None)
    state["phase"] = "bibliography_review"


def candidate_pass(document, chunks, context, contract, checksum, feedback, generate, *,
                   report_label, validation_feedback=None, on_missing=None):
    instructions = (
        "Perform one fresh semantic extraction pass. Read every target chunk with nearby "
        "context. Return {reasons:{chunk_id:reason}, evidence:[full schema evidence objects]}, "
        "with each reason at most one sentence. "
        "Apply the entire topic contract, including geography, periods, research dimensions, "
        "comparisons, and inclusion or exclusion criteria stated in the subject. Where the "
        "contract defers to the subject and the subject leaves a criterion open, add no restriction. "
        "Use the exact chunk_id for every target, including excluded targets. Do not give reasons "
        "for adjacent chunks. If coverage_feedback is supplied, judge every target named there. "
        "Use only exact quotes and offsets. "
        "Omit id, source identity, location, taxonomy_version, status and web_source (host fills them). "
        "If no report_label is evident, the host will use the uploaded document label. "
        "Use only direct, indirect, or necessary_context for relevance. Give each evidence item "
        "its own nonempty relevance_reason explaining how its quote helps answer the topic. "
        "For indirect or necessary_context evidence, give exact relation anchors in the target "
        "chunks. Include context_for only for necessary_context evidence. "
        "Retain numeric qualifiers and source disagreements. Do not write review records. "
        "If validation_feedback is provided, use it to correct the failed batch against the source.\n" +
        RETRIEVAL_SCHEMA + "\n" + TAXONOMY)
    if contract is None:
        instructions = (
            "Perform one fresh document-wide atomic extraction pass on every target block. "
            "Read adjacent blocks for context and anchor their exact spans if needed. "
            "Extract every substantive source claim, including background, facts, numbers, "
            "attributed views, hypotheses, analytical explanations, definitions, and methods. "
            "Read tables, headings, captions, notes and transcriptions. Preserve denominators, "
            "table headings, scope, conditions, uncertainty, attribution, and negation. "
            "Exclude only structural or non-substantive text, and explain each empty target. "
            "Use the atom fields below. Return {reasons:{chunk_id:reason},evidence:[atom objects]}. "
            "Use coverage and validation feedback to repair missing judgments. "
            "Only use human feedback to correct fidelity or coverage of the source.\n"
            + ATOM_SCHEMA + "\n" + TAXONOMY)
    by_chunk = {row["chunk_id"]: row for row in chunks}
    visible_ids = {row["chunk_id"] for row in context} | by_chunk.keys()
    reasons, raw_candidates = {}, []
    pending = chunks
    for attempt in range(3):
        missing = [row["chunk_id"] for row in pending]
        if attempt and on_missing:
            on_missing(missing=len(missing), attempt=attempt)
        try:
            obj = generate(instructions, {
                **({"topic": contract} if contract is not None else {}),
                "parse_checksum": checksum, "target": pending,
                "adjacent": context + [row for row in chunks if row["chunk_id"] in reasons],
                "human_feedback": feedback, "validation_feedback": validation_feedback,
                "coverage_feedback": {"missing_chunk_ids": missing} if attempt else None,
            })
        except chatgpt.InvalidModelOutput:
            continue
        returned_reasons, returned_evidence = obj.get("reasons"), obj.get("evidence")
        if not isinstance(returned_reasons, dict) or not isinstance(returned_evidence, list):
            continue
        if any(not isinstance(row, dict) or not isinstance(row.get("chunk_id"), str)
               or row["chunk_id"] not in visible_ids for row in returned_evidence):
            continue
        completed = {cid: returned_reasons[cid] for cid in missing if common.nonempty(returned_reasons.get(cid))}
        reasons.update(completed)
        raw_candidates.extend(row for row in returned_evidence if row["chunk_id"] in completed)
        pending = [row for row in pending if row["chunk_id"] not in completed]
        if not pending:
            break
    else:
        locations = "、".join(row["location"] for row in pending)
        raise ValueError(f"自动补查后仍有 {len(pending)} 个原文块缺少提取判断（{locations}）。")
    candidates = {}
    for item in raw_candidates:
        chunk = by_chunk[item["chunk_id"]]
        item.update(source=document["source"], source_hash=document["source_hash"],
                    location=chunk["location"], taxonomy_version=common.TAXONOMY_VERSION,
                    status="unverified")
        if web := document.get("web"):
            item["web_source"] = {key: web[key] for key in
                                  ("url", "title", "publisher", "publication_date", "capture_kind")}
        if not common.nonempty(item.get("report_label")):
            item["report_label"] = report_label
        try:
            validate.locate(chunk["text"], item.get("quote"), item.get("quote_start"))
        except ValueError:
            quote = item.get("quote")
            if not isinstance(quote, str) or not quote.strip():
                raise
            start = chunk["text"].find(quote)
            if start < 0 or chunk["text"].find(quote, start + 1) != -1:
                raise
            item["quote_start"] = start
        literal = item.get("value_literal")
        if isinstance(literal, str) and literal and item["quote"].count(literal) == 1:
            item["value_start"] = item["quote_start"] + item["quote"].index(literal)
        start = item.get("value_start")
        if (item.get("value") is not None and common.nonempty(literal) and type(start) is int
                and item["quote_start"] <= start <= item["quote_start"] + len(item["quote"]) - len(literal)
                and chunk["text"][start:start + len(literal)] == literal):
            cell = validate.numeric_cell_bounds(chunk["text"], chunk["kind"], start, start + len(literal))
            if cell is not None:
                item["qualifier"] = validate.source_numeric_qualifier(item, chunk["text"], *cell)
        item["id"] = validate.evidence_id(contract["hash"] if contract is not None else None, item)
        if item["id"] in candidates:
            raise ValueError("AI 返回重复证据")
        candidates[item["id"]] = item
    return candidates, reasons


def subset_by_chunk(candidates, chunk_id):
    return [item for item in candidates.values() if item["chunk_id"] == chunk_id]


def adjudicate_batch(group, first, second, topic, feedback, generate, validation_feedback, show_stage, *, checkpoint=None):
    instructions = (
        "Compare the two actual passes. Return {reviews:{chunk_id:{final_ids:[],"
        "resolution:string,numeric_dispositions:[],relevance_candidates:[],unresolved:[],"
        "rejected_candidates:[]}}}. Use the exact chunk_id and provide one review for every "
        "supplied chunk, including chunks with zero candidates. Select only supplied IDs. "
        "If no valid resolution is possible report unresolved. Include reasons and original "
        "fields for rejected candidates. Audit all numeric tokens left without evidence after "
        "final selection. Each selected item needs a nonempty relevance_reason and an allowed "
        "relevance value. Address validation_feedback if supplied. "
        "The reference below describes the final file assembled by the host. For this response, "
        "use the reviews object keyed by chunk_id described above.\n" + RETRIEVAL_SCHEMA)
    if topic is None:
        instructions = (
            "Compare the two fresh document-wide passes. For each exact chunk_id return "
            "{reviews:{chunk_id:{final_ids:[],resolution:string,numeric_dispositions:[],"
            "relevance_candidates:[],unresolved:[],rejected_candidates:[]}}}. "
            "Select supplied IDs only. Resolve duplicate paraphrases, retain distinct claims, "
            "and record each discarded candidate and every unmapped number. "
            "Leave relevance_candidates empty. For a substantive unresolved claim, record it "
            "in unresolved. Apply validation_feedback against the source.\n" + ATOM_SCHEMA)
    reviews = {}
    pending = group
    candidates = first | second
    for attempt in range(3):
        ids = {row["chunk_id"] for row in pending}
        if attempt:
            show_stage("adjudication_missing", missing=len(ids), attempt=attempt)
        else:
            show_stage("adjudication")
        selected_candidates = [row for row in candidates.values() if row["chunk_id"] in ids]
        try:
            response = collaboration.run(generate, instructions, {
                "first": [row for row in first.values() if row["chunk_id"] in ids],
                "second": [row for row in second.values() if row["chunk_id"] in ids],
                **({"topic": topic} if topic is not None else {}),
                "chunks": pending, "numeric_tokens": validate.number_candidates(pending, selected_candidates),
                "human_feedback": feedback, "validation_feedback": validation_feedback,
                "coverage_feedback": {"missing_chunk_ids": sorted(ids), "attempt": attempt} if attempt else None,
            }, stage="extraction-adjudication", checkpoint=checkpoint).get("reviews")
        except chatgpt.InvalidModelOutput:
            continue
        if isinstance(response, list):
            # The final-file example also shows reviews as an array of rows.
            by_chunk = {row["chunk_id"]: row for row in response
                        if isinstance(row, dict) and isinstance(row.get("chunk_id"), str)}
            if len(by_chunk) != len(response):
                continue
            response = by_chunk
        if not isinstance(response, dict):
            continue
        for cid in ids:
            row = response.get(cid)
            if not isinstance(row, dict) or not all(isinstance(row.get(field), list) for field in
                    ("final_ids", "numeric_dispositions", "relevance_candidates", "unresolved")):
                continue
            if all(isinstance(eid, str) and eid in candidates and candidates[eid]["chunk_id"] == cid
                   for eid in row["final_ids"]):
                reviews[cid] = row
        pending = [row for row in pending if row["chunk_id"] not in reviews]
        if not pending:
            return reviews
    locations = "、".join(row["location"] for row in pending)
    raise ValueError(f"自动补查后仍有 {len(pending)} 个原文块缺少有效的对照复核记录（{locations}）。")


def extract_batch(document, group, adjacent, topic, checksum, feedback, generate, *,
                  report_label, validation_feedback, show_stage, pass_checkpoint=None, save_pass=save,
                  review_checkpoint=None):
    passes = []
    for name in ("first", "second"):
        path = pass_checkpoint / f"{name}.json" if pass_checkpoint is not None else None
        if path is not None and path.is_file():
            show_stage(f"{name}_reused")
            passes.append(read(path))
            continue
        show_stage(f"{name}_pass")
        candidates, reasons = candidate_pass(document, group, adjacent, topic, checksum, feedback,
                                             generate, report_label=report_label,
                                             validation_feedback=validation_feedback,
                                             on_missing=partial(show_stage, f"{name}_missing"))
        completed = {"candidates": candidates, "reasons": reasons}
        if path is not None:
            save_pass(path, completed)
        passes.append(completed)
    first, second = (entry["candidates"] for entry in passes)
    first_reasons, second_reasons = (entry["reasons"] for entry in passes)
    for item in [*first.values(), *second.values()]:
        if item.get("relevance") in ("direct", "indirect") and item.get("context_for") in (None, []):
            item.pop("context_for", None)
    candidates = first | second
    reviews = adjudicate_batch(group, first, second, topic, feedback, generate, validation_feedback,
                               show_stage, checkpoint=review_checkpoint)
    batch = {"evidence": [], "reviews": []}
    for chunk in group:
        cid = chunk["chunk_id"]
        row = reviews[cid]
        selected = row["final_ids"]
        a_ids = [item["id"] for item in subset_by_chunk(first, cid)]
        b_ids = [item["id"] for item in subset_by_chunk(second, cid)]
        row.update(chunk_id=cid,
                   first_pass=dict(decision="include" if a_ids else "exclude",
                                   candidates=a_ids, reason=first_reasons[cid]),
                   second_pass=dict(decision="include" if b_ids else "exclude",
                                    candidates=b_ids, reason=second_reasons[cid]))
        batch["evidence"].extend(candidates[eid] for eid in selected)
        batch["reviews"].append(row)
    return batch


def retrieval_worker_count():
    try:
        workers = int(os.environ.get("RESEARCH_RETRIEVAL_WORKERS", MAX_RETRIEVAL_WORKERS))
    except ValueError:
        return MAX_RETRIEVAL_WORKERS
    return min(MAX_RETRIEVAL_WORKERS, max(1, workers))


def table_context(chunks):
    tables = {}
    for index, chunk in enumerate(chunks):
        if chunk["kind"] == "table_row" and "/row " in chunk["location"]:
            table = tables.setdefault(chunk["location"].rsplit("/row ", 1)[0], [])
            table.append(index)
    supplementary = {}
    for indexes in tables.values():
        first, end = indexes[0], indexes[-1] + 1
        context = set(indexes[:2])
        if first:
            context.add(first - 1)
        context.update(range(end, min(end + 2, len(chunks))))
        supplementary.update((index, context) for index in indexes)
    return supplementary


def extract_bundle(document, job, topic, feedback, checkpoint, generate, *, report_label, on_progress):
    chunks = document["chunks"]
    batch_size = RETRIEVAL_BATCH_SIZE
    offsets = range(0, len(chunks), batch_size)
    identity = {"atom_version": validate.ATOM_VERSION} if topic is None else {"topic_hash": job["topic_hash"]}
    anchor_chunks = {chunk["chunk_id"]: chunk for chunk in chunks}
    table_blocks = table_context(chunks) if topic is None else {}
    bundle = dict(**identity, parse_checksum=job["parse_checksum"],
                  retrieval_version=common.RETRIEVE_VERSION, review_method="same_context",
                  review_provenance={"origin": "后台 AI 双轮提取、主 Agent 初裁及双子 Agent 审查"},
                  evidence=[], reviews=[])
    paths = {offset: checkpoint / f"{offset}.json" for offset in offsets}
    results = {offset: read(path) for offset, path in paths.items() if path.is_file()}
    pending = iter(offset for offset in offsets if offset not in results)
    events = SimpleQueue()
    active = {}

    def report_progress():
        on_progress("batches", completed_batches=len(results), batches=len(offsets),
                    active_batches=[active[offset] for offset in sorted(active)])

    def process_batch(offset):
        end = offset + batch_size
        group = chunks[offset:end]
        nearby = set(range(max(0, offset - 1), offset)) | set(range(end, min(end + 1, len(chunks))))
        for index in range(offset, min(end, len(chunks))):
            nearby.update(table_blocks.get(index, ()))
        adjacent = [chunks[index] for index in sorted(nearby) if not offset <= index < end]
        validation_feedback = None

        def progress(stage, **details):
            events.put(("stage", offset, dict(stage=stage, **details)))

        def save_pass(path, value):
            # Later steps can normalize candidate fields while the writer saves the original pass.
            events.put(("checkpoint", path, deepcopy(value)))

        batch_number = offset // batch_size + 1
        for retry in range(3):
            show_stage = partial(progress, retry=retry)
            try:
                batch = extract_batch(document, group, adjacent, topic, job["parse_checksum"], feedback,
                                      generate, report_label=report_label,
                                      validation_feedback=validation_feedback, show_stage=show_stage,
                                      pass_checkpoint=checkpoint / f"{offset}-passes" if not retry else None,
                                      save_pass=save_pass,
                                      review_checkpoint=checkpoint / f"{offset}-collaboration")
            except collaboration.ReviewBlocked as exc:
                validation_issues = [str(exc)]
                validation_feedback = {"issues": validation_issues, "review_issues": exc.issues,
                                       "collaboration_attempt": retry + 1}
                continue
            except ValueError as exc:
                raise ValueError(f"第 {batch_number} 批：{exc}") from exc
            show_stage("validate_batch")
            try:
                audit = validate.validate(dict(document, chunks=group), job.get("topic_hash"),
                                          dict(bundle, **batch), parsed_checksum=job["parse_checksum"],
                                          anchor_chunks=anchor_chunks)
            except ValueError as exc:
                validation_issues = [str(exc)]
            else:
                if audit["status"] != "blocked":
                    return batch
                validation_issues = audit["issues"]
            validation_feedback = {"issues": validation_issues, "previous_batch": batch}
        issues = json.dumps(validation_issues, ensure_ascii=False)[:3500]
        raise ValueError(f"第 {batch_number} 批证据复核后仍未通过校验：{issues}")

    def start_next(pool):
        offset = next(pending, None)
        if offset is None:
            return
        active[offset] = dict(stage="pending", batch=offset // batch_size + 1, batches=len(offsets),
                              block_start=offset + 1, block_end=min(offset + batch_size, len(chunks)),
                              blocks=len(chunks))
        future = pool.submit(process_batch, offset)
        future.add_done_callback(lambda finished: events.put(("finished", offset, finished)))

    # Only the project worker writes state and checkpoints. Batch threads call the model and validate.
    workers = min(retrieval_worker_count(), len(offsets) - len(results))
    if workers:
        failure = None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in range(workers):
                start_next(pool)
            report_progress()
            while active:
                event, key, data = events.get()
                if event == "checkpoint":
                    save(key, data)
                    continue
                if event == "stage":
                    active[key].update(data)
                    for field in ("missing", "attempt"):
                        if field not in data:
                            active[key].pop(field, None)
                else:
                    del active[key]
                    try:
                        batch = data.result()
                    except Exception as exc:
                        if failure is None:
                            failure = exc
                    else:
                        save(paths[key], batch)
                        results[key] = batch
                    if failure is None:
                        start_next(pool)
                if active or failure:
                    report_progress()
        if failure is not None:
            raise failure
    report_progress()
    for offset in offsets:
        batch = results[offset]
        bundle["evidence"].extend(batch["evidence"])
        bundle["reviews"].extend(batch["reviews"])
    return bundle


def retrieval_adapters(folder, state):
    adapters = state["adapters"].copy()
    groups = {}
    for row in state["sources"]:
        if row["source"].endswith(".docx"):
            groups.setdefault(row["hash"], []).append(row["source"])
    for source_hash, sources in groups.items():
        if len(sources) < 2 or not any(source in adapters for source in sources):
            continue
        matches = {}
        for source in sources:
            try:
                raw = common.read_bytes(common.source_path(folder / "sources", source))
            except (OSError, ValueError):
                continue  # Retrieve reports unreadable or changed source files during planning.
            if common.digest(raw) == source_hash:
                matches[source] = {meta["location"]: meta["media_hash"] for meta, _ in ingest.images(raw)}
        donors = {}
        for source, images in matches.items():
            adapter = adapters.get(source)
            if not adapter or adapter.get("source_hash") != source_hash:
                continue
            ingest.validate_adapter(adapter, source_hash)
            for entry in adapter["images"]:
                if images.get(entry["location"]) == entry["media_hash"]:
                    donors.setdefault(entry["location"], []).append(entry)
        for source, images in matches.items():
            current = adapters.get(source, {"source_hash": source_hash, "images": []})
            if current["source_hash"] != source_hash:
                continue
            entries = {entry["location"]: entry for entry in current["images"]}
            for location, media_hash in images.items():
                candidates = donors.get(location, [])
                if location in entries or not candidates:
                    continue
                first = candidates[0]
                if first["media_hash"] == media_hash and all(
                    (entry["status"], entry.get("text")) == (first["status"], first.get("text"))
                    for entry in candidates
                ):
                    entries[location] = first
            if len(entries) > len(current["images"]):
                adapters[source] = {"source_hash": source_hash, "images": list(entries.values())}
    return adapters


def sync_web_sources(folder, state):
    store = folder / "library" / "web"
    if not store.exists():
        return
    ingest.recover_web(folder / "sources", store)
    registry = store / "registry.json"
    if not registry.is_file():
        return
    known = {row["source"] for row in state["sources"]}
    for entry in read(registry).values():
        source = "sources/" + entry["path"]
        if source in known or entry["status"] != "parsed":
            continue
        document = parsed_upload(folder, source)
        web = document["web"]
        captured = "网页正文摘录" if web["capture_kind"] == "article_excerpt" else "网页原文"
        fields = {field: {"value": web[key], "status": captured, "source": web["url"]}
                  for field, key in (("title", "title"), ("publisher", "publisher"),
                                     ("date", "publication_date"), ("url", "url")) if web.get(key)}
        book = dict(fields=fields, candidates=[], note="", issues=[], parse_status="parsed",
                    confirmed=True, auto_confirmed=True, source_type="webpage")
        frozen = state.setdefault("frozen_books", state["books"].copy())
        state["sources"].append(dict(source=source, hash=document["source_hash"], label=web["title"], url=web["url"]))
        state["books"][source] = book
        frozen[source] = book
        known.add(source)
    save(folder / "state.json", state)


def discover_web_sources(folder, state, generate, search, adapters):
    if state.get("web_discovery") is not None:
        return
    progress = {"added": 0, "warnings": []}
    remaining = min(3, MAX_PROJECT_SOURCES - len(state["sources"]))
    if remaining <= 0:
        progress["warnings"].append("项目资料已达到 20 份，无法添加网页。")
    else:
        materials = []
        remaining_bytes = MAX_PROJECT_BYTES
        for source in state["sources"]:
            path = source["source"]
            remaining_bytes -= common.source_path(folder / "sources", path).stat().st_size
            document = parsed_upload(folder, path, adapters.get(path))
            if document["parse_status"] != "parsed":
                return  # The normal plan will surface these problems before any web search.
            chunks = document["chunks"]
            step = max(1, len(chunks) // 5)
            materials.append({"title": source["label"], "url": source.get("url"),
                              "excerpts": [row["text"][:900] for row in chunks[::step][:5]]})
        if remaining_bytes <= 0:
            state["web_discovery"] = {"added": 0, "warnings": ["项目资料已达到 60 MiB，无法添加网页。"]}
            save(folder / "state.json", state)
            return
        state["progress"] = {"done": 0, "total": 0, "stage": "web"}
        save(folder / "state.json", state)
        try:
            gaps = collaboration.run(generate,
                "Identify information missing for the research topic, using the excerpts and available source list. "
                "Excerpts are samples, so distinguish an unconfirmed gap from verified absence. "
                "Return a JSON object with a queries array of at most three public web search strings. "
                "Each query must be at most 128 characters. Seek authoritative primary sources. "
                "Avoid including confidential information, exact excerpts or internal filenames in queries. "
                "Return an empty array if no useful supplementation is needed.",
                {"topic": state["scope"], "parsed_materials": materials}, stage="web-gap-planning",
                checkpoint=folder / "checkpoints" / state["retrieve_run"] / "web-gaps").get("queries")
            if not isinstance(gaps, list):
                raise ValueError("AI 未返回有效的联网搜索词。")
            queries = list(dict.fromkeys(query.strip() for query in gaps if common.nonempty(query) and len(query.strip()) <= 128))[:3]
            urls = search(queries) if queries else []
        except (OSError, ValueError) as exc:
            progress["warnings"].append(f"联网搜索未完成，已继续使用项目资料。{exc}")
            urls = []
        seen = {row["url"] for row in state["sources"] if row.get("url")}
        attempted = 0
        for url in urls:
            if attempted >= 8 or progress["added"] >= remaining:
                break
            if not isinstance(url, str):
                continue
            try:
                url = ingest.url_key(url)
            except ValueError:
                continue
            if url in seen or not url.startswith("https://"):
                continue
            seen.add(url)
            attempted += 1
            try:
                raw, destination, http = host.capture_public_html(url)
                destination = ingest.url_key(destination)
                if destination != url and destination in seen:
                    continue
                snapshot = ingest.parse_html(raw, destination, allow_excerpt=True)
                units, issues, _ = ingest.snapshot_units(snapshot)
                capture_size = len(common.canonical(snapshot)) + 1
                if ingest.parse_status(units, issues) != "parsed" or capture_size > remaining_bytes:
                    continue
            except (OSError, ValueError, HTTPException):
                continue
            receipt = ingest.import_web(url, folder / "sources", folder / "library" / "web",
                                        fetcher=lambda _: (raw, destination, http), allow_excerpt=True)
            if receipt["status"] != "parsed":
                raise ValueError("网页快照无法通过资料解析校验。")
            seen.add(destination)
            sync_web_sources(folder, state)
            progress["added"] += 1
            remaining_bytes -= capture_size
        if urls and not progress["added"]:
            progress["warnings"].append("搜索结果中没有可核对且尚未入库的网页正文，已继续使用项目资料。")
    state["web_discovery"] = progress
    save(folder / "state.json", state)


def retrieval_stage(folder, state, source, stage, **details):
    state["progress"]["documents"][source] = {"stage": stage, **details}
    save(folder / "state.json", state)


def retrieve_job(folder, state, generate, *, search=None):
    run = state["retrieve_run"]
    _, lib, final, work = retrieve.roots(folder, run)
    if final.exists():
        plan, audit, _, _ = retrieve.read_publication(folder, run)
        if audit["status"] == "blocked":
            raise ValueError("此检索运行存在未解决问题，请新建检索运行。")
        if "atom_version" in plan:
            state["catalog_run"] = run
        state["phase"] = "evidence_review"
        return
    state["progress"] = {"done": 0, "total": len(state["sources"]), "stage": "plan"}
    save(folder / "state.json", state)
    atoms = state.get("extraction_mode") == "atoms"
    if not atoms:
        registry = folder / "library" / "topics.json"
        registry.parent.mkdir(exist_ok=True)
        save(registry, {"research": {"aliases": [], "contract": state["scope"]}})
    adapter = folder / "adapters.json"
    if not work.exists():
        sync_web_sources(folder, state)
        adapters = retrieval_adapters(folder, state)
        if not atoms and state.get("search_web") and search is not None:
            discover_web_sources(folder, state, generate, search, adapters)
        save(adapter, adapters)
    plan = (retrieve.load_plan(work) if work.exists()
            else retrieve.plan(folder, run, None if atoms else ["research"], adapter,
                               correct=state.get("correct", [])))
    state["parse_issues"] = [{"source": job["source"], "reason": job.get("reason")}
                             for job in plan["jobs"] if job["action"] == "blocked"]
    state["progress"] = {"done": 0, "total": len(plan["jobs"]), "stage": "scan",
                         "documents": {job["source"]: {"stage": "blocked" if job["action"] == "blocked"
                                                       else "pending"} for job in plan["jobs"]}}
    save(folder / "state.json", state)
    if state["parse_issues"]:
        raise ValueError("以下资料尚未完整解析，请处理后新建检索运行")
    filenames = {row["source"]: row["label"] for row in state["sources"]}
    books = state.get("frozen_books", state["books"])
    for job in plan["jobs"]:
        source = job["source"]
        on_progress = partial(retrieval_stage, folder, state, source)
        if job["action"] == "scan" and not (work / (job["key"] + ".json")).is_file():
            on_progress("load")
            doc = retrieve.read_parse(lib, job)
            title = books.get(source, {}).get("fields", {}).get("title", {}).get("value")
            report_label = title.strip() if common.nonempty(title) else filenames.get(source, source)
            checkpoint = folder / "checkpoints" / run / job["key"]
            topic = None if "atom_version" in plan else plan["topics"][0]
            feedback = [note for note in state["feedback"] if note["source"] == source] if atoms else state["feedback"]
            bundle = extract_bundle(doc, job, topic, feedback, checkpoint,
                                    generate, report_label=report_label, on_progress=on_progress)
            on_progress("submit")
            retrieve.commit(folder, run, job["key"], bundle)
        state["progress"]["done"] += 1
        on_progress("reused" if job["action"] == "reuse" else "done")
    state["progress"]["stage"] = "finish"
    save(folder / "state.json", state)
    audit = retrieve.finish(folder, run)
    if audit["status"] == "blocked":
        issues = audit["issues"] + audit.get("report", {}).get("issues", [])
        raise ValueError("检索结果未通过验收。\n" + "\n".join(issues))
    retrieve.verify_run(folder, run)
    if atoms:
        state["catalog_run"] = run
    state["phase"] = "evidence_review"


def evidence_view(folder, state):
    run = state["retrieve_run"]
    _, lib, final, work = retrieve.roots(folder, run)
    if final.exists():
        plan, _, _, _ = retrieve.read_publication(folder, run)
    else:
        plan = retrieve.load_plan(work)
    result = []
    for job in plan["jobs"]:
        if job["action"] == "blocked":
            continue
        if final.exists():
            # Historical quotes survive corrections that replace the live parse cache.
            try:
                doc = retrieve.read_parse(lib, job)
            except (OSError, ValueError):
                doc = {"chunks": []}
            result.append((job, doc, None))
            continue
        if job["action"] == "reuse":
            bundle = common.load_record(retrieve.evidence_path(lib, job))
        else:
            bundle, _ = retrieve.accepted_submission(work, lib, job, run)
        result.append((job, retrieve.read_parse(lib, job), bundle))
    return result


def reference_rows(candidate, evidence, books):
    included = {eid for unit in candidate["units"] for eid in unit["evidence_ids"]}
    groups = {}
    for row in evidence.values():
        if row["id"] in included:
            groups.setdefault(row["source"], []).append(row["id"])
    references = []
    for source, ids in groups.items():
        book = books[source]
        fields = book["fields"]
        value = {key: field["value"] for key, field in fields.items()}
        locations = list(dict.fromkeys(f"{key}: {field['source']}" for key, field in fields.items()))
        date = re.match(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value.get("date", ""))
        reference = dict(author=value.get("author"), date=date[0] if date else None,
                         title=value.get("title"), evidence_ids=ids,
                         provenance=f"{source} · " + ("；".join(locations) or "用户确认书目信息缺失"))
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


def new_selection(folder, catalog_run, objective):
    catalog_path, _ = common.run_paths(folder, catalog_run, "retrieve")
    audit_hash = common.file_digest(catalog_path / "audit.json")[0]
    return dict(run=uuid4().hex, catalog_run=catalog_run, catalog_audit_hash=audit_hash,
                objective=objective.strip())


def prepare_selection(folder, request, generate):
    run, catalog_run = request["run"], request["catalog_run"]
    final, _ = common.run_paths(folder, run, "retrieve")
    if final.exists():
        plan, _, _, _ = retrieve.read_publication(folder, run)
        frozen = plan.get("selection", {})
        if any(frozen.get(field) != request[field] for field in
               ("catalog_run", "catalog_audit_hash", "objective")):
            raise ValueError("研究选证与冻结请求不一致")
        return

    _, _, atoms, audit_hash = selection.catalog(folder, catalog_run)
    if audit_hash != request["catalog_audit_hash"]:
        raise ValueError("资料快照已变化，请重新提交研究问题")
    rows = list(atoms.values())
    decisions = {}
    checkpoint = folder / "checkpoints" / run / "selection"
    for start in range(0, len(rows), 24):
        batch = rows[start:start + 24]
        ids = {row["id"]: row for row in batch}
        path = checkpoint / f"{start}.json"
        if path.exists():
            previous = common.load_record(path)
            if previous["request"] != request:
                raise ValueError("研究选证断点与冻结请求不一致")
            result = previous["decisions"]
            selection.validate_decisions(result, ids)
        else:
            error = ""
            for _ in range(3):
                try:
                    response = collaboration.run(generate,
                        "Select evidence for this research question from already accepted source claims. "
                        "Return {decisions:{id:{role,reason}}} for every provided ID. Roles are direct, "
                        "indirect, necessary_context, or exclude. Include counterevidence, conflicting "
                        "sources, and context needed to interpret accepted claims. Respect the stated "
                        "time, entities and scope. Check every exclusion for overlooked counterevidence. "
                        "Do not edit or invent any claims. Explain every decision.",
                        {"objective": request["objective"], "atoms": batch, "validation_feedback": error},
                        stage="selection", checkpoint=checkpoint / "collaboration")
                    common.fields(response, ("decisions",), label="research selection response")
                    result = response["decisions"]
                    selection.validate_decisions(result, ids)
                    break
                except ValueError as exc:
                    error = str(exc)
            else:
                raise ValueError("选证校验失败：" + error)
            path.parent.mkdir(parents=True, exist_ok=True)
            common.save_record(path, dict(request=request, decisions=result))
        decisions.update(result)
    selection.publish(folder, run, catalog_run, request["objective"], decisions,
                      catalog_hash=request["catalog_audit_hash"])


def synthesis_job(folder, state, generate):
    if state.get("synthesis_selection"):
        prepare_selection(folder, state["synthesis_selection"], generate)
    retrieval, run = state["retrieve_run"], state["synth_run"]
    _, _, final, _ = retrieve.roots(folder, retrieval)
    if not final.exists():
        retrieve.finish(folder, retrieval)
    snapshot, evidence = synthesize.upstream(folder, retrieval)
    task = state["task"]
    _, work = common.run_paths(folder, run, "synthesize")
    if not work.exists():
        synthesize.prepare(folder, retrieval, run, task)
    error = ""
    for _ in range(3):
        try:
            revision = collaboration.run(generate,
                "Synthesize all evidence under this task and contract. Return {markdown,candidate}. "
                "Candidate must match the Skill schema. Leave references empty; host supplies "
                "the frozen bibliography. Check coverage, fidelity, logic and reference support; "
                "report review honestly.\n" + SYNTHESIS,
                {"task": task, "scope": snapshot["topics"], "evidence": evidence,
                 "feedback": state["feedback"], "validation_feedback": error},
                stage="synthesis", checkpoint=folder / "checkpoints" / run / "collaboration")
            candidate, markdown = revision["candidate"], revision["markdown"]
            candidate["review"]["method"] = "same_context"
            candidate["review"]["origin"] = "后台主 Agent 综合及双子 Agent 证据审查"
            candidate["review"].pop("first_context", None)
            candidate["review"].pop("second_context", None)
            candidate["references"] = reference_rows(candidate, evidence, state["frozen_books"])
            document = synthesize.parse_document(markdown, zh=task["language"].lower().startswith("zh"))
            synthesize.validate_candidate(candidate, document, evidence, task)
            synthesize.render_publication(candidate, document, evidence, task, snapshot)
        except (ValueError, KeyError, TypeError) as exc:
            error = str(exc)[:4000]
            continue
        save(work / "candidate.json", candidate)
        common.atomic(work / "candidate.md", markdown.encode())
        state["phase"] = "draft_review"
        return
    raise ValueError("候选稿未通过校验：" + error)


def publish(folder, state, _generate):
    final, _ = common.run_paths(folder, state["synth_run"], "synthesize")
    if not final.exists():
        synthesize.finish(folder, state["synth_run"])
    result = read(final / "synthesis.json")
    previous = [row for row in state["history"] if row["synth_run"] != state["synth_run"]]
    state["history"] = previous + [dict(retrieve_run=state["retrieve_run"],
                                       synth_run=state["synth_run"], task=state["task"],
                                       audit=result["audit"])]
    state["phase"] = "published"



def analysis_prompt(*references):
    return (ANALYSIS_ROOT / "SKILL.md").read_text(encoding="utf-8") + "\n" + "\n".join(
        (ANALYSIS_ROOT / "references" / (name + ".md")).read_text(encoding="utf-8")
        for name in references)


def analysis_payload(folder, request, research, evidence):
    source = request["input"]["synthesis"]
    synthesis = None
    if source:
        final, _ = common.run_paths(folder, source["run"], "synthesize")
        synthesis = (final / "synthesis.md").read_text(encoding="utf-8")
    return dict(task=request["task"], scope=request["input"]["retrieve"]["topics"],
                research=research, evidence=evidence, synthesis=synthesis,
                web_search_available=False)


def analysis_dialogue_job(folder, state, generate):
    run = state["analysis_run"]
    _, work = analyze.paths(folder, run)
    task = state["analysis_request"]
    if not work.exists():
        if task.get("selection"):
            prepare_selection(folder, task["selection"], generate)
        analyze.prepare(folder, task["retrieve_run"], task["synthesis_run"], run, task["task"])
    request, research, evidence = analyze.context(folder, run)
    if (request["task"] != task["task"] or request["input"]["retrieve"]["retrieve_run"] != task["retrieve_run"]
            or (request["input"]["synthesis"] or {}).get("run") != task["synthesis_run"]):
        raise ValueError("分析任务与冻结请求不一致")
    expected = state["analysis_revision"]
    if research["revision"] == expected + 1:
        state["phase"] = "analysis_review"
        state["analysis_revision"] = research["revision"]
        state.pop("analysis_reply", None)
        return
    if research["revision"] != expected or research["confirmed"]:
        raise ValueError("研究对话已更新")
    reply = state.get("analysis_reply")
    if reply:
        question = (research["next_question"] or {}).get("question") or f"修改研究契约（第{expected}轮）"
        research["decisions"].append(dict(question=question, answer=reply))
    response = collaboration.run(generate, analysis_prompt("contract", "dialogue") +
                        "\nOnly return an object with directions, recommendation, proposal, next_question, gaps. "
                        "Respect prior user decisions; no fabricated browsing or user confirmation. "
                        "This private-evidence model call has no web tools; identify supplementation needs explicitly. The researcher may use the separate public-search or URL-capture action.",
                        analysis_payload(folder, request, research, evidence),
                        stage="analysis-dialogue", checkpoint=folder / "checkpoints" / run / f"dialogue-{expected}")
    common.fields(response, ("directions","recommendation","proposal","next_question","gaps"), label="dialogue model response")
    research.update(response, revision=expected+1)
    analyze.write_research(folder, run, research, expected)
    state["analysis_revision"] = research["revision"]
    state.pop("analysis_reply", None)
    state["phase"] = "analysis_review"


def analysis_execute_job(folder, state, generate):
    run = state["analysis_run"]
    final, work = analyze.paths(folder, run)
    if not final.exists():
        request, research, evidence = analyze.context(folder, run)
        expected = state["analysis_revision"]
        if not research["confirmed"]:
            research = analyze.confirm(folder, run, expected)
        elif research["revision"] != expected + 1:
            raise ValueError("分析确认版本不一致")
        payload = analysis_payload(folder, request, research, evidence)
        error = ""
        for _ in range(3):
            try:
                reviewed = collaboration.run(generate, analysis_prompt("contract", "methods") +
                    "\nReturn the complete candidate object exactly as specified. No external facts or invented review. "
                    "Challenge assumptions, alternatives, source dependence and uncertainty.",
                    dict(payload, validation_feedback=error), stage="analysis",
                    checkpoint=folder / "checkpoints" / run / "collaboration")
                review = reviewed["review"]
                review["method"] = "same_context"
                review["origin"] = "应用后台主 Agent 分析及双子 Agent 证据审查"
                review.pop("first_context", None)
                review.pop("second_context", None)
                analyze.validate_candidate(reviewed, evidence)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                error = str(exc)[:4000]
                continue
            common.write_json(work / "candidate.json", reviewed, overwrite=True)
            analyze.finish(folder, run)
            break
        else:
            raise ValueError("分析候选稿未通过验收：" + error)
    checked = analyze.verify(folder, run)
    previous = [x for x in state.get("analysis_history", []) if x["run"] != run]
    state["analysis_history"] = previous + [dict(run=run, objective=state["analysis_request"]["task"]["objective"], status=checked["status"])]
    state["phase"] = "analysis_published"



def analysis_search_job(folder, state, _generate):
    if not state["online"] or state.get("provider") != "chatgpt" or not chatgpt.local_mode():
        raise ValueError("当前宿主不支持通用联网搜索；可输入已知公开网页地址")
    query = state["analysis_web_query"]
    if not isinstance(query,str) or not query.strip() or len(query)>1000:
        raise ValueError("公开检索词不能为空或超过 1000 字符")
    result = chatgpt.generate(
        "Search the public web for the approved query. Prefer primary sources. "
        "Return {results:[{title,url,reason}]}, at most 8; no private project data. "
        "Links are discovery leads, not accepted evidence.",
        {"public_query":query}, public_search=True)
    common.fields(result, ("results",), label="public search")
    rows = common.sequence(result["results"], "public search results")
    if len(rows)>8:
        raise ValueError("网络候选超过限制")
    urls=set()
    for row in rows:
        common.fields(row, ("title","url","reason"), label="search result")
        if not all(common.nonempty(row[k]) for k in ("title","url","reason")):
            raise ValueError("网络候选字段缺失")
        url=ingest.url_key(row["url"])
        if not url.startswith("https://") or url in urls:
            raise ValueError("无效或重复的公开网页地址")
        urls.add(url)
        row["url"]=url
    state["analysis_web_results"]=rows
    state["phase"]=state["analysis_return_phase"]


def analysis_web_job(folder, state, _generate):
    if not state["online"]:
        raise ValueError("项目未授权网络访问")
    url=ingest.url_key(state["analysis_web_url"])
    if not url.startswith("https://"):
        raise ValueError("仅接受明确确认的公开 HTTPS 网页")
    sources, store = folder/"sources", folder/"library/web"
    registry=store/"registry.json"
    existing=common.read_json(registry).get(url) if registry.exists() else None
    existing_source = "sources/"+existing["path"] if existing else None
    if existing_source and any(row["source"]==existing_source for row in state["sources"]):
        raise ValueError("该网页已在项目中；直接使用现有快照或重新检索")
    if len(state["sources"])>=20:
        raise ValueError("资料数量超过限制")
    # Preflight exact captured bytes before changing the corpus. Never fetch from private addresses.
    raw, final_url, http = host.public_html(url)
    preview=ingest.parse_html(raw,final_url)
    units,issues,_=ingest.snapshot_units(preview)
    if ingest.parse_status(units,issues)!="parsed":
        raise ValueError("网页未完整解析，未纳入资料；请上传可授权的完整原件。"+ "；".join(issues))
    existing_size=sum(common.source_path(sources,r["source"]).stat().st_size for r in state["sources"])
    if existing_size+len(common.canonical(preview))+1>60*1024*1024:
        raise ValueError("资料总大小超过限制")
    receipt=ingest.import_web(url,sources,store,fetcher=lambda _:(raw,final_url,http))
    if receipt["status"]!="parsed":
        raise ValueError("网页正式导入失败")
    source="sources/"+receipt["path"]
    document=parsed_upload(folder,source)
    metadata=document["web"]
    fields={}
    for k,value in (("title",metadata.get("title")),("publisher",metadata.get("publisher")),
                    ("date",metadata.get("publication_date")),("url",metadata.get("url"))):
        if common.nonempty(value):
            fields[k]=dict(value=value,status="原件提取",source="网页快照元数据")
    state["sources"].append(dict(label=metadata.get("title") or url,source=source,hash=receipt["source_hash"]))
    state["books"][source]=dict(fields=fields,candidates=[],note="",issues=document["issues"],
                                 parse_status=document["parse_status"],confirmed=False,auto_confirmed=False,
                                 suggested_source_type="webpage")
    for key in ("scope","task","frozen_books","retrieve_run","synth_run","correct","progress","parse_issues",
                "catalog_run","synthesis_selection",
                "analysis_run","analysis_request","analysis_revision","analysis_reply","analysis_web_query",
                "analysis_web_url","analysis_web_results","analysis_return_phase","retry"):
        state.pop(key,None)
    state.update(phase="bibliography_review",feedback=[])


# Treat queued imports written by older versions as AI bibliography jobs.
JOBS = {"local_import_queued": bibliography, "bibliography_queued": bibliography,
        "retrieve_queued": retrieve_job,
        "synthesis_queued": synthesis_job, "publish_queued": publish,
        "analysis_explore_queued": analysis_dialogue_job, "analysis_focus_queued": analysis_dialogue_job,
        "analysis_execute_queued": analysis_execute_job, "analysis_search_queued": analysis_search_job,
        "analysis_web_queued": analysis_web_job}
AI_JOBS = JOBS.keys() - {"publish_queued","analysis_search_queued","analysis_web_queued"}


def work_once(folder, api_key, expected_revision=None):
    try:
        with project_lock(folder):
            path = folder / "state.json"
            state = read_project(folder)
            if state is None:
                return
            phase = state["phase"]
            if phase not in JOBS or (expected_revision is not None and
                                     state["revision"] != expected_revision):
                return
            provider = state.get("provider", "deepseek")
            if phase in AI_JOBS and provider == "deepseek" and not api_key:
                return
            try:
                activate_upload(folder, state)
                if phase in AI_JOBS:
                    settings = state.get("ai_settings", {})
                    if provider == "chatgpt" and chatgpt.local_mode():
                        generate = partial(chatgpt.generate, **settings)
                    elif provider == "deepseek":
                        generate = partial(host.model, api_key=api_key, **settings)
                    else:
                        raise ValueError("???????? DeepSeek API?")
                    generate = collaboration.bounded(generate)
                else:
                    generate = None
                if phase == "retrieve_queued" and state.get("search_web"):
                    search = (partial(chatgpt.search_web, **settings) if provider == "chatgpt"
                              else partial(host.search_web, api_key=api_key))
                    retrieve_job(folder, state, generate, search=search)
                else:
                    JOBS[phase](folder, state, generate)
                state.pop("error", None)
            except Exception as exc:
                state.update(phase="blocked", retry=phase, error=str(exc)[:4000])
            state["revision"] += 1
            save(path, state)
    except Timeout:
        return


class BackgroundWorker:
    """Run jobs outside the Streamlit rerun while keeping credentials in memory."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.lock = Lock()
        self.pending = set()

    def submit(self, folder, api_key, revision):
        with self.lock:
            if folder not in self.pending:
                self.pending.add(folder)
                self.pool.submit(self.run, folder, api_key, revision)

    def run(self, folder, api_key, revision):
        try:
            work_once(folder, api_key, expected_revision=revision)
        finally:
            with self.lock:
                self.pending.remove(folder)
