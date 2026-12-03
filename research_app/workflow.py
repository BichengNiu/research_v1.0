"""Persistent, per-project Streamlit workflow around the existing Skills."""
import hashlib
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
import re
import sys
from pathlib import Path
from threading import Lock
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from filelock import FileLock, Timeout

from research_app import chatgpt, host

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "research-retrieve" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "skills" / "research-synthesize" / "scripts"))
import common
import ingest
import retrieve
import synthesize
import validate

SCHEMA = (SCRIPTS.parent / "references" / "schema.md").read_text(encoding="utf-8")
TAXONOMY = (SCRIPTS.parent / "references" / "taxonomy.md").read_text(encoding="utf-8")
SYNTHESIS = (ROOT / "skills/research-synthesize/references/synthesis.md").read_text(encoding="utf-8")
FORMATS = ("docx", "pdf", "html", "txt", "xlsx", "csv")
UUID = re.compile(r"[a-f0-9]{32}")


def data_root():
    return Path(os.environ.get("RESEARCH_DATA_DIR", ROOT / ".research-data")).resolve()


def projects(owner):
    folder = data_root() / hashlib.sha256(owner.encode()).hexdigest()
    return sorted((p for p in folder.glob("*/state.json") if UUID.fullmatch(p.parent.name)),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def read(path):
    return common.read_json(path)


def save(path, value):
    common.write_json(path, value, overwrite=True)


def project_input_errors(name, uploads):
    errors = []
    if not name.strip():
        errors.append("请填写项目名称")
    if not uploads:
        errors.append("请上传资料")
    return errors


def create(owner, name, uploads, online, *, local_only=False, provider='deepseek'):
    errors = project_input_errors(name, uploads)
    if errors:
        raise ValueError("\n".join(errors))
    if len(uploads) > 20:
        raise ValueError("资料数量超过 20 份，请减少上传文件")
    if sum(len(raw) for _, raw in uploads) > 60 * 1024 * 1024:
        raise ValueError("资料总大小超过 60 MiB，请减少上传文件")
    folder = data_root() / hashlib.sha256(owner.encode()).hexdigest() / uuid4().hex
    sources = folder / "sources"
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
        inventory.append(dict(label=filename, source=f"sources/{index:03}.{suffix}",
                              hash=common.digest(raw)))
    sources.mkdir(parents=True)
    for record, (_, raw) in zip(inventory, uploads, strict=True):
        common.atomic(folder / record["source"], raw)
    phase = "local_import_queued" if local_only else "bibliography_queued"
    state = dict(name=name.strip(), sources=inventory, online=online and not local_only, phase=phase,
                 revision=0, books={}, adapters={}, history=[], feedback=[], provider=provider)
    save(folder / "state.json", state)
    return folder


def mutate(folder, revision, expected, **changes):
    with FileLock(folder / ".write.lock", timeout=0):
        path = folder / "state.json"
        state = read(path)
        if state["revision"] != revision or state["phase"] != expected:
            raise ValueError("运行已更新，请刷新后重试")
        save(path, dict(state, **changes) | {"revision": revision + 1})


def parsed_upload(folder, source, adapter=None):
    return ingest.parse_document((folder / source).read_bytes(), source, adapter)


def bibliographic_blocks(folder, source, document):
    if not source.endswith(".html"):
        return document["chunks"]
    from bs4 import BeautifulSoup

    soup = BeautifulSoup((folder / source).read_bytes(), "html.parser")
    head = soup.head
    if not head:
        return document["chunks"]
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
                 "text": clue[:4000]} for index, clue in enumerate(clues[:100])]
    return metadata + document["chunks"]


def bibliography(folder, state, generate):
    local_only = state["phase"] == "local_import_queued"
    for item in state["sources"]:
        source = item["source"]
        if source in state["books"]:
            continue
        document = parsed_upload(folder, source)
        blocks = [] if local_only else bibliographic_blocks(folder, source, document)
        fields = {}
        for offset in range(0, len(blocks), 20):
            group = blocks[offset:offset + 20]
            result = generate(
                "Read all blocks for bibliographic metadata of the uploaded work itself. "
                'Ignore works cited within it. Return JSON like {"fields":{"title":'
                '{"value":"Report","chunk_id":"CH…","quote":"Title: Report"}}}. '
                "Quote verbatim and omit unknown fields. "
                "Never infer author, publication year or URL from unrelated material.",
                {"fields": host.FIELDS, "blocks": group})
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
        if not local_only and state["online"] and set(host.FIELDS) - fields.keys():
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
        save(folder / "state.json", state)
    state["phase"] = "bibliography_review"


def candidate_pass(document, chunks, context, contract, checksum, feedback, generate):
    obj = generate(
        "Perform one fresh semantic extraction pass. Read every target chunk with nearby "
        "context. Return {evidence:[full schema evidence objects], reasons:{chunk_id:reason}}. "
        "Each target must have a reason even if excluded. Use only exact quotes and offsets. "
        "Omit id, source identity, location, taxonomy_version and status (host fills them). "
        "Retain numeric qualifiers and source disagreements. Do not write review records.\n" +
        SCHEMA + "\n" + TAXONOMY,
        {"topic": contract, "parse_checksum": checksum, "target": chunks,
         "adjacent": context, "human_feedback": feedback})
    by_chunk = {row["chunk_id"]: row for row in chunks}
    reasons = obj["reasons"]
    if set(reasons) != set(by_chunk) or any(not isinstance(x, str) or not x.strip() for x in reasons.values()):
        raise ValueError("AI 未逐块记录提取判断")
    candidates = {}
    for item in obj["evidence"]:
        chunk = by_chunk[item["chunk_id"]]
        item.update(source=document["source"], source_hash=document["source_hash"],
                    location=chunk["location"], taxonomy_version=common.TAXONOMY_VERSION,
                    status="unverified")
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
        item["id"] = validate.evidence_id(contract["hash"], item)
        if item["id"] in candidates:
            raise ValueError("AI 返回重复证据")
        candidates[item["id"]] = item
    return candidates, reasons


def subset_by_chunk(candidates, chunk_id):
    return [item for item in candidates.values() if item["chunk_id"] == chunk_id]


def extract_bundle(document, job, topic, feedback, checkpoint, generate):
    chunks = document["chunks"]
    bundle = dict(topic_hash=job["topic_hash"], parse_checksum=job["parse_checksum"],
                  retrieval_version=common.RETRIEVE_VERSION, review_method="same_context",
                  review_provenance={"origin": "后台 AI 两轮逐块提取后对照裁决"},
                  evidence=[], reviews=[])
    for offset in range(0, len(chunks), 8):
        path = checkpoint / f"{offset}.json"
        if path.is_file():
            batch = read(path)
        else:
            group = chunks[offset:offset + 8]
            adjacent = chunks[max(0, offset - 1):offset] + chunks[offset + 8:offset + 9]
            first, first_reasons = candidate_pass(document, group, adjacent, topic,
                                                  job["parse_checksum"], feedback, generate)
            second, second_reasons = candidate_pass(document, group, adjacent, topic,
                                                    job["parse_checksum"], feedback, generate)
            candidates = first | second
            numbers = validate.number_candidates(group, [])
            decision = generate(
                "Compare the two actual passes. Return {reviews:{chunk_id:{final_ids:[],"
                "resolution:string,numeric_dispositions:[],relevance_candidates:[],unresolved:[],"
                "rejected_candidates:[]}}}. Select only supplied IDs; if no valid resolution is "
                "possible report unresolved. Include reasons and original fields for rejected "
                "candidates. Audit all numeric tokens left without evidence after final selection.\n" +
                SCHEMA, {"first": list(first.values()), "second": list(second.values()),
                         "topic": topic, "chunks": group, "numeric_tokens": numbers,
                         "human_feedback": feedback})
            batch = {"evidence": [], "reviews": []}
            for chunk in group:
                cid = chunk["chunk_id"]
                row = decision["reviews"][cid]
                selected = row["final_ids"]
                a, b = subset_by_chunk(first, cid), subset_by_chunk(second, cid)
                a_ids, b_ids = [e["id"] for e in a], [e["id"] for e in b]
                if not set(selected) <= set(a_ids + b_ids):
                    raise ValueError("复核选择了不属于原文块的证据")
                row.update(chunk_id=cid,
                           first_pass=dict(decision="include" if a else "exclude",
                                           candidates=a_ids, reason=first_reasons[cid]),
                           second_pass=dict(decision="include" if b else "exclude",
                                            candidates=b_ids, reason=second_reasons[cid]))
                batch["evidence"].extend(candidates[eid] for eid in selected)
                batch["reviews"].append(row)
            # Recheck the combined result before the Skill accepts a submission.
            partial = dict(bundle, **batch)
            audit = validate.validate(dict(document, chunks=group), job["topic_hash"], partial,
                                      parsed_checksum=job["parse_checksum"])
            if audit["status"] == "blocked":
                raise ValueError(json.dumps(audit["issues"], ensure_ascii=False)[:3500])
            checkpoint.mkdir(parents=True, exist_ok=True)
            save(path, batch)
        bundle["evidence"].extend(batch["evidence"])
        bundle["reviews"].extend(batch["reviews"])
    return bundle


def retrieve_job(folder, state, generate):
    run = state["retrieve_run"]
    registry = folder / "library" / "topics.json"
    registry.parent.mkdir(exist_ok=True)
    save(registry, {"research": {"aliases": [], "contract": state["scope"]}})
    adapter = folder / "adapters.json"
    save(adapter, state["adapters"])
    _, lib, _, work = retrieve.roots(folder, run)
    plan = (retrieve.load_plan(work) if work.exists()
            else retrieve.plan(folder, run, ["research"], adapter,
                               correct=state.get("correct", [])))
    state["parse_issues"] = [{"source": job["source"], "reason": job.get("reason")}
                             for job in plan["jobs"] if job["action"] == "blocked"]
    state["progress"] = {"done": 0, "total": len(plan["jobs"])}
    save(folder / "state.json", state)
    if state["parse_issues"]:
        raise ValueError("以下资料尚未完整解析，请处理后新建检索运行")
    for job in plan["jobs"]:
        if job["action"] == "scan" and not (work / (job["key"] + ".json")).is_file():
            doc = retrieve.read_parse(lib, job)
            checkpoint = folder / "checkpoints" / run / job["key"]
            bundle = extract_bundle(doc, job, plan["topics"][0], state["feedback"], checkpoint, generate)
            retrieve.commit(folder, run, job["key"], bundle)
        state["progress"]["done"] += 1
        save(folder / "state.json", state)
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
            # Published evidence is an immutable export; the live cache can later change.
            result.append((job, retrieve.read_parse(lib, job), None))
            continue
        if job["action"] == "reuse":
            bundle = common.load_record(retrieve.topic_path(lib, job["key"]))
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
        fields = books[source]["fields"]
        value = {key: field["value"] for key, field in fields.items()}
        locations = list(dict.fromkeys(f"{key}: {field['source']}" for key, field in fields.items()))
        date = re.match(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value.get("date", ""))
        reference = dict(author=value.get("author"), date=date[0] if date else None,
                         title=value.get("title"), evidence_ids=ids,
                         provenance=f"{source} · " + ("；".join(locations) or "用户确认书目信息缺失"))
        if not reference["title"]:
            reference["description"] = f"标题未注明的上传资料（{source}）"
        if value.get("publisher"):
            reference["publisher"] = value["publisher"]
        url = value.get("url") or (host.works_url(value["doi"]) if host.DOI.fullmatch(value.get("doi", "")) else "")
        if re.fullmatch(r"https?://[^\s]+", url):
            reference["url"] = url
        references.append(reference)
    return references


def synthesis_job(folder, state, generate):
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
        obj = generate(
            "Synthesize all evidence under this task and contract. Return {markdown,candidate}. "
            "Candidate must match the Skill schema. Leave references empty; host supplies "
            "the frozen bibliography. Report review honestly.\n" + SYNTHESIS,
            {"task": task, "scope": snapshot["topics"], "evidence": evidence, "feedback": state["feedback"],
             "validation_feedback": error})
        try:
            revision = generate(
                "Review this draft against all supplied evidence for coverage, fidelity and "
                "reference support, then correct it. Return {markdown,candidate}. Leave "
                "references empty. Provide actual same_context review observations.\n" + SYNTHESIS,
                {"task": task, "scope": snapshot["topics"], "evidence": evidence,
                 "draft": obj, "feedback": state["feedback"]})
            candidate, markdown = revision["candidate"], revision["markdown"]
            candidate["review"]["method"] = "same_context"
            candidate["review"]["origin"] = "后台 AI 综合后按全部证据逐项复查"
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


JOBS = {"local_import_queued": bibliography, "bibliography_queued": bibliography,
        "retrieve_queued": retrieve_job,
        "synthesis_queued": synthesis_job, "publish_queued": publish}
AI_JOBS = JOBS.keys() - {"local_import_queued", "publish_queued"}


def work_once(folder, api_key, expected_revision=None):
    try:
        with FileLock(folder / ".write.lock", timeout=0):
            path = folder / "state.json"
            state = read(path)
            phase = state["phase"]
            if phase not in JOBS or (expected_revision is not None and
                                     state["revision"] != expected_revision):
                return
            try:
                provider = state.get("provider", "deepseek")
                if phase in AI_JOBS:
                    if provider == "chatgpt" and chatgpt.local_mode():
                        generate = chatgpt.generate
                    elif provider == "deepseek":
                        generate = partial(host.model, api_key=api_key)
                    else:
                        raise ValueError("???????? DeepSeek API?")
                else:
                    generate = None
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
