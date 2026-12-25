"""Extraction batching, checkpoints, document extraction and the retrieve job."""
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from functools import partial
import re
from queue import Empty, SimpleQueue
from threading import Event
from time import monotonic

from research_core import common
from research_core import retrieve
from research_core import validate
from research_app import calls, host, projects
from research_app.stages.extraction import contracts, protocol, passes


def table_context(chunks):
    tables = {}
    for index, chunk in enumerate(chunks):
        if chunk["kind"] == "table_row" and "/row " in chunk["location"]:
            table = tables.setdefault(chunk["location"].rsplit("/row ", 1)[0], [])
            table.append(index)
    supplementary = {}
    visuals = defaultdict(list)
    for index, chunk in enumerate(chunks):
        if chunk["kind"] == "visual_transcription":
            visuals[common.visual_location(chunk["location"])].append(index)
    for indexes in visuals.values():
        if len(indexes) > 1:
            for position, index in enumerate(indexes):
                # Retain the shared header and immediately adjacent segments of
                # the same image; never duplicate the entire transcription.
                supplementary[index] = {indexes[0], *indexes[max(0, position-1):position+2]}
    for indexes in tables.values():
        first, end = indexes[0], indexes[-1] + 1
        context = set(indexes[:2])
        if first:
            context.add(first - 1)
        context.update(range(end, min(end + 2, len(chunks))))
        supplementary.update((index, context) for index in indexes)
    return supplementary


def atom_output_estimate(chunk, number_count):
    # Conservative planning heuristic, not a tokenizer or a claim count.
    return 40 + 2 * len(chunk["text"]) + 120 * number_count


def planned_batches(chunks, required, sizes, outputs, *, output_limit=None, prefer_headings=True):
    """Keep whole documents when they fit; prefer headings only when splitting."""
    output_limit = contracts.ATOM_OUTPUT_TOKENS if output_limit is None else output_limit
    start = 0
    while start < len(chunks):
        end = start
        target_bytes = output = 0
        context = set()
        heading = None
        while end < len(chunks):
            next_context = context | required[end]
            # Budget adjacent context as well as the first-pass candidate payload.
            visible = next_context | {i for i in (start - 1, end + 1) if 0 <= i < len(chunks)}
            next_output = output + outputs[end]
            next_bytes = target_bytes + sizes[end] + sum(sizes[i] for i in visible if not start <= i <= end)
            if end > start and (next_output > output_limit or next_bytes + 4 * next_output > contracts.ATOM_INPUT_BYTES):
                break
            if prefer_headings and end > start and chunks[end]["kind"] == "heading":
                heading = end
            target_bytes += sizes[end]
            output = next_output
            context = next_context
            end += 1
        if end < len(chunks) and heading is not None:
            end = heading
        yield start, end
        start = end


def atom_checkpoint(checkpoint, job, feedback, generate, report_label):
    identity = common.key([contracts.ATOM_CHECKPOINT_VERSION, common.RETRIEVE_VERSION, common.TAXONOMY_VERSION,
        contracts.EXTRACT_PROMPT, contracts.REVIEW_PROMPT, job["parse_checksum"], getattr(generate, "execution_identity", None),
        report_label, feedback, contracts.ATOM_INPUT_BYTES, contracts.ATOM_OUTPUT_TOKENS])
    return checkpoint / identity


# Only explicit figure/table numbers are matched; ambiguous captions are not guessed.
CAPTION_REFERENCE = re.compile(r"(图|表|figure|table)[ \t]*([0-9]+(?:[.－-][0-9]+)*|[一二三四五六七八九十百]+)", re.I)


def caption_context(chunks):
    def label(match):
        kind, number = match.groups()
        return ("图" if kind.lower() in {"图", "figure"} else "表", number.replace("－", "-"))

    captions = defaultdict(list)
    references = {}
    for index, chunk in enumerate(chunks):
        text = chunk["text"].lstrip()
        references[index] = {label(match) for match in CAPTION_REFERENCE.finditer(text)}
        match = CAPTION_REFERENCE.match(text)
        if match and (chunk["kind"] == "heading" or re.match(r"[ \t]*[:：、．–—]|[ \t]+\S", text[match.end():])):
            captions[label(match)].append(index)
    return {index: {captions[key][0] for key in keys if len(captions[key]) == 1}
            for index, keys in references.items() if keys}


def required_context(chunks):
    tables = table_context(chunks)
    captions = caption_context(chunks)
    headings = {}
    heading = None
    for index, chunk in enumerate(chunks):
        # Same section rule as the validator, so batch context names the same issuer.
        if validate.is_section_heading(chunk):
            heading = index
        if heading is not None:
            headings[index] = heading
    return [tables.get(index, set()) | captions.get(index, set()) |
            ({headings[index]} if index in headings else set()) for index in range(len(chunks))]


def pending_context(chunks, required, ids, linked=()):
    # On local retries keep nearby text, explicit relationships and first-pass anchors,
    # not the entire completed portion of the batch.
    nearby = set()
    for index, row in enumerate(chunks):
        if row["chunk_id"] in ids:
            nearby.update(required[index])
            nearby.update(range(max(0, index - 1), min(len(chunks), index + 2)))
        elif row["chunk_id"] in linked:
            nearby.add(index)
    return [chunks[i] for i in sorted(nearby) if chunks[i]["chunk_id"] not in ids]


def batch_context(chunks, *, spans=None, output_limit=None, compact=False):
    required = required_context(chunks)
    sizes = [len(common.canonical(passes.model_block(row))) for row in chunks]
    counts = [len(validate.numeric_spans(row) if spans is None else spans[row["chunk_id"]]) for row in chunks]
    outputs = [atom_output_estimate(row, count) for row, count in zip(chunks, counts)]
    for offset, end in planned_batches(chunks, required, sizes, outputs, output_limit=output_limit,
                                       prefer_headings=not compact):
        group = chunks[offset:end]
        nearby = set()
        if not all(row["kind"] == "visual_transcription" for row in group):
            nearby.update(index for index in (offset - 1, end) if 0 <= index < len(chunks)
                          and chunks[index]["kind"] != "visual_transcription")
        for index in range(offset, end):
            nearby.update(required[index])
        yield offset, end, group, [chunks[index] for index in sorted(nearby) if not offset <= index < end]


def correction_blocks(previous, feedback):
    if previous is None or not feedback:
        return None
    ids = {note.get("evidence") for note in feedback}
    evidence = previous["evidence"]
    affected = {row["chunk_id"] for row in evidence if row["id"] in ids}
    if not affected:
        raise ValueError("待修订证据不存在")
    direct = affected | {anchor["chunk_id"] for row in evidence if row["chunk_id"] in affected
                         for anchor in row.get("relation_anchors", [])}
    return direct | {row["chunk_id"] for row in evidence
                     if any(anchor["chunk_id"] in direct for anchor in row.get("relation_anchors", []))}


def prepare_atom_work(document, job, feedback, checkpoint, generate, report_label, previous=None):
    checkpoint = atom_checkpoint(checkpoint, job, feedback, generate, report_label)
    bundle = dict(atom_version=validate.ATOM_VERSION, parse_checksum=job["parse_checksum"],
                  retrieval_version=common.RETRIEVE_VERSION, review_method="same_context",
                  review_provenance={"origin": "后台直接原文复查及局部修复", "protocol": "direct-review"},
                  evidence=[], reviews=[])
    affected = correction_blocks(previous, feedback)
    retained = {}
    if affected is not None:
        if previous["review_method"] != "same_context":
            raise ValueError("独立复查证据必须由独立宿主修订")
        evidence = defaultdict(list)
        for item in previous["evidence"]:
            evidence[item["chunk_id"]].append(item)
        for row in previous["reviews"]:
            cid = row["chunk_id"]
            if cid not in affected:
                row = dict(row)
                row["review_receipt"] = validate.review_record_hash(row, evidence[cid])
                retained[cid] = dict(evidence=evidence[cid], reviews=[row])
        bundle["review_provenance"]["origin"] = "保留未受影响的原验收记录；局部直接复查修订"
    tasks = []
    chunks = {row["chunk_id"]: row for row in document["chunks"]}
    unit_index = validate.document_unit_index(document, chunks.values())
    spans = {cid: validate.numeric_spans(row) for cid, row in chunks.items()}
    compact = protocol.uses_compact_atom_protocol(generate)
    output_limit = contracts.COMPACT_ATOM_OUTPUT_LIMIT if compact else None
    for offset, end, group, adjacent in batch_context(document["chunks"], spans=spans,
                                                       output_limit=output_limit, compact=compact):
        if affected is not None:
            targets = [row for row in group if row["chunk_id"] in affected]
            if not targets:
                continue
            adjacent = adjacent + [row for row in group if row["chunk_id"] not in affected]
            existing = {row["chunk_id"] for row in targets + adjacent}
            target_ids = {row["chunk_id"] for row in targets}
            linked = {anchor["chunk_id"] for item in previous["evidence"] if item["chunk_id"] in target_ids
                      for anchor in item.get("relation_anchors", [])}
            adjacent += [row for row in document["chunks"] if row["chunk_id"] in linked - existing]
            group = targets
        path = checkpoint / f"{offset}.json"
        record = common.load_record(path) if path.is_file() else {"accepted": {}}
        ids = {row["chunk_id"] for row in group}
        if not (set(record["accepted"]) | set(record.get("first_partial", {}))) <= ids:
            raise ValueError("提取检查点的原文块不匹配")
        # Accepted blocks are judged again by the current table rules; only failures return to the queue.
        accepted = {}
        for cid, result in record["accepted"].items():
            audit = validate.validate(dict(document, chunks=[chunks[cid]]), dict(bundle, **result),
                                      parsed_checksum=job["parse_checksum"], anchor_chunks=chunks,
                                      unit_index=unit_index)
            if audit["status"] != "blocked":
                accepted[cid] = result
        if accepted != record["accepted"]:
            record = dict(record, accepted=accepted)
            common.save_record(path, record, overwrite=True)
        tasks.append(dict(offset=offset, end=end, group=group, adjacent=adjacent, path=path,
                          record=record, spans={cid: spans[cid] for cid in ids}))
    return dict(document=document, job=job, feedback=feedback, report_label=report_label,
                unit_index=unit_index,
                bundle=bundle, tasks=tasks, retained=retained, active={}, failed_batches=set(),
                completed_batches=sum(len(t["record"]["accepted"]) == len(t["group"]) for t in tasks))


class DispatchStopped(RuntimeError):
    pass


def check_stop(*, stopped):
    if stopped.is_set():
        raise DispatchStopped("提取已暂停")


def report_batches(work, *, on_progress):
    on_progress(work["job"], "batches",
        completed_batches=work["completed_batches"],
        batches=len(work["tasks"]), blocks=len(work["document"]["chunks"]),
        batch_ranges=[dict(batch=task["number"], block_start=task["offset"] + 1, block_end=task["end"])
                      for task in work["tasks"]],
        verified_batches=[task["number"] for task in work["tasks"]
                          if len(task["record"]["accepted"]) == len(task["group"])],
        failed_batches=sorted(work["failed_batches"]),
        active_batches=[dict(work["active"][k]) for k in sorted(work["active"])])


def finish_document(work, *, on_done, on_progress):
    if work.get("done") or work["active"] or work["completed_batches"] != len(work["tasks"]):
        return
    blocks = dict(work["retained"])
    for task in work["tasks"]:
        blocks.update(task["record"]["accepted"])
    for row in work["document"]["chunks"]:
        result = blocks[row["chunk_id"]]
        work["bundle"]["evidence"].extend(result["evidence"])
        work["bundle"]["reviews"].extend(result["reviews"])
    report_batches(work, on_progress=on_progress)
    work["bundle"] = passes.inherit_document_context(work["document"], work["bundle"])
    on_done(work["job"], work["bundle"])
    work["done"] = True


def run_batch(work, task, *, call, events, stopped):
    def stage(name, **details):
        events.put(("stage", work, task, dict(stage=name, **details)))
    def checkpoint(record):
        events.put(("checkpoint", work, task, deepcopy(record)))
    group, adjacent, record = task["group"], task["adjacent"], task["record"]
    try:
        if "first" in record:
            stage("first_reused")
            first = record["first"]
        else:
            stage("first_pass")
            candidates, reasons = passes.candidate_pass(work["document"], group, adjacent, work["feedback"], call,
                report_label=work["report_label"], on_missing=partial(stage, "first_missing"),
                on_timeout_split=lambda count, part: stage(
                    "extract_timeout_split", split_blocks=count, split_part=part),
                accepted=record.get("first_partial"), spans=task["spans"], unit_index=work["unit_index"],
                save_partial=lambda partial_first: checkpoint(dict(first_partial=partial_first, accepted=record["accepted"])))
            first = dict(candidates=candidates, reasons=reasons)
            checkpoint(dict(first=first, accepted=record["accepted"]))
        return {"accepted": passes.review_atoms(work["document"], group, adjacent, first["candidates"],
            first["reasons"], work["bundle"], work["feedback"], call,
            report_label=work["report_label"], show_stage=stage, accepted=record["accepted"],
            save_accepted=lambda accepted: checkpoint(dict(first=first, accepted=accepted)),
            spans=task["spans"], unit_index=work["unit_index"])}
    except DispatchStopped:
        raise
    except passes.BatchReviewError as exc:
        raise passes.BatchReviewError(f"第 {task['number']} 批：{exc}", chunks=exc.chunks,
                                      unit_failure=exc.unit_failure) from exc
    except host.ModelTransportError:
        # The type tells the pause page why the run stopped; a ValueError wrapper would hide it.
        stopped.set()
        raise
    except ValueError as exc:
        stopped.set()
        raise ValueError(f"第 {task['number']} 批：{exc}") from exc
    except Exception:
        stopped.set()
        raise


def persist_batch(work, task, record):
    if task["path"].is_file() and task["record"] == record:
        return
    common.save_record(task["path"], record, overwrite=task["path"].exists())
    if len(task["record"]["accepted"]) < len(task["group"]) == len(record["accepted"]):
        work["completed_batches"] += 1
    task["record"] = record


def extract_documents(requests, generate, on_progress, on_done, *, flush_progress=None):
    """One project-level dispatcher, bounded workers, one checkpoint writer."""
    works = [prepare_atom_work(*request[:4], generate, *request[4:]) for request in requests]
    events = SimpleQueue()
    stopped = Event()
    waiting = deque()

    call = calls.bounded(generate, before_call=partial(check_stop, stopped=stopped))
    for index in range(max((len(work["tasks"]) for work in works), default=0)):
        for work in works:
            if index < len(work["tasks"]):
                task = work["tasks"][index]
                task["number"] = index + 1
                if len(task["record"]["accepted"]) != len(task["group"]):
                    waiting.append((work, task))
                else:
                    calls.note_reused(generate)
    if protocol.uses_compact_atom_protocol(generate):
        # Start the longest estimated remaining requests early; publish in source order.
        waiting = deque(sorted(waiting, key=lambda pair: -sum(
            atom_output_estimate(row, len(pair[1]["spans"][row["chunk_id"]]))
            for row in pair[1]["group"] if row["chunk_id"] not in pair[1]["record"]["accepted"])))

    active, failure = 0, None
    batch_failures = []
    review_locations = defaultdict(list)
    unit_failure_sources = set()

    def record_review_failure(work, task, exc):
        source = work["job"].get("source", work["report_label"])
        if exc.unit_failure:
            unit_failure_sources.add(source)
        if task is not None:
            work["failed_batches"].add(task["number"])
        batch_failures.append(f"{source}: {exc}")
        review_locations[source].extend(
            {"page": chunk.get("page"), "row": validate.row_location(chunk), "text": chunk["text"]}
            for chunk in exc.chunks
        )

    def finish_review(work):
        try:
            finish_document(work, on_done=on_done, on_progress=on_progress)
        except retrieve.SubmissionReviewError as exc:
            record_review_failure(work, None, passes.BatchReviewError(str(exc)))

    workers = calls.retrieval_worker_count()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        def start_next():
            nonlocal active
            if not waiting or stopped.is_set():
                return
            work, task = waiting.popleft()
            work["active"][task["offset"]] = dict(stage="pending", batch=task["number"],
                batches=len(work["tasks"]), block_start=task["offset"]+1, block_end=task["end"],
                blocks=len(work["document"]["chunks"]))
            future = pool.submit(partial(run_batch, call=call, events=events, stopped=stopped), work, task)
            future.add_done_callback(lambda result: events.put(("finished", work, task, result)))
            active += 1
        for work in works:
            finish_review(work)
        for _ in range(workers):
            start_next()
        for work in works:
            if not work.get("done"):
                report_batches(work, on_progress=on_progress)
        while active:
            try:
                event, work, task, value = events.get(timeout=.25) if flush_progress else events.get()
            except Empty:
                flush_progress()
                continue
            if event == "checkpoint":
                persist_batch(work, task, value)
                continue
            if event == "stage":
                detail = work["active"][task["offset"]]
                detail.update(value)
                for field in ("missing", "attempt", "split_blocks", "split_part"):
                    if field not in value:
                        detail.pop(field, None)
            else:
                active -= 1
                del work["active"][task["offset"]]
                try:
                    persist_batch(work, task, value.result())
                    finish_review(work)
                except DispatchStopped:
                    pass
                except passes.BatchReviewError as exc:
                    record_review_failure(work, task, exc)
                except Exception as exc:
                    # A batch the provider never answered was not judged; it stays pending.
                    if not isinstance(exc, host.ModelTransportError):
                        work["failed_batches"].add(task["number"])
                    stopped.set()
                    if failure is None:
                        failure = exc
                if failure is None:
                    start_next()
            if not work.get("done"):
                report_batches(work, on_progress=on_progress)
            if event == "finished":
                for other in works:
                    if other is not work and other["active"]:
                        report_batches(other, on_progress=on_progress)
    if failure is not None:
        raise failure
    if batch_failures:
        raise passes.BatchReviewError("以下批次未通过验收；其余已完成批次可继续并复用：\n" + "\n".join(batch_failures),
                                      documents=dict(review_locations),
                                      unit_failure_sources=sorted(unit_failure_sources))


def finish_catalog(folder, state, run):
    projects.clear_run_checkpoints(folder, run)
    state["catalog_run"] = run
    state["phase"] = "evidence_review"


def retrieve_job(folder, state, generate):
    run = state["retrieve_run"]
    state.pop("extraction_issues", None)
    state.pop("extraction_unit_issue", None)
    state.pop("extraction_unit_sources", None)
    _, lib, final, work = retrieve.roots(folder, run)
    if final.exists():
        plan, audit, _, _ = retrieve.read_publication(folder, run, allow_selection=False)
        if audit["status"] == "blocked":
            raise ValueError("此检索运行存在未解决问题，请新建检索运行。")
        finish_catalog(folder, state, run)
        return
    plan = retrieve.load_plan(work) if work.exists() else None
    state["progress"] = {"done": 0, "total": len(state["sources"]), "stage": "plan"}
    projects.save(folder / "state.json", state)
    adapter = folder / "adapters.json"
    if not work.exists():
        projects.save(adapter, state["adapters"])
    if plan is None:
        plan = retrieve.plan(folder, run, adapter_path=adapter, correct=state.get("correct", []))
    state["parse_issues"] = [
        {"source": job["source"], "reason": job.get("reason"),
         # Only an incomplete parse with readable text carries a list the researcher can confirm.
         "issues": retrieve.read_parse(lib, job)["issues"] if job.get("parse_status") == "partial" else []}
        for job in plan["jobs"] if job["action"] == "blocked"]
    state["progress"] = {"done": 0, "total": len(plan["jobs"]), "stage": "scan",
                         "documents": {job["source"]: {"stage": "blocked" if job["action"] == "blocked"
                                                       else "pending"} for job in plan["jobs"]}}
    projects.save(folder / "state.json", state)
    if state["parse_issues"]:
        raise ValueError("以下资料尚未完整解析，请核对未解析内容后确认继续，或更换原件")
    filenames = {row["source"]: row["label"] for row in state["sources"]}
    requests = []
    for job in plan["jobs"]:
        source = job["source"]
        if job["action"] == "scan" and not (work / (job["key"] + ".json")).is_file():
            doc = retrieve.read_parse(lib, job)
            # Extraction identity is independent of editable bibliographic metadata.
            report_label = filenames[source]
            feedback = [note for note in state["feedback"] if note["source"] == source]
            previous = common.load_record(retrieve.evidence_path(lib, job)) if job.get("correction") else None
            requests.append((doc, job, feedback, folder / "checkpoints" / run / job["key"], report_label, previous))
        else:
            state["progress"]["done"] += 1
            state["progress"]["documents"][source] = {"stage": "reused" if job["action"] == "reuse" else "done"}
    last_progress, dirty = 0.0, True

    def flush_progress():
        nonlocal last_progress, dirty
        now = monotonic()
        if dirty and now - last_progress >= .25:
            projects.save(folder / "state.json", state)
            last_progress, dirty = now, False

    def progress(job, stage, **details):
        nonlocal dirty
        state["progress"]["documents"][job["source"]] = {"stage": stage, **details}
        dirty = True
        flush_progress()

    def submit(job, bundle):
        nonlocal last_progress, dirty
        retrieve.commit(folder, run, job["key"], bundle, _plan=plan)
        state["progress"]["done"] += 1
        documents = state["progress"]["documents"]
        documents[job["source"]] = dict(documents[job["source"]], stage="done")
        projects.save(folder / "state.json", state)
        last_progress, dirty = monotonic(), False

    try:
        extract_documents(requests, generate, progress, submit, flush_progress=flush_progress)
    except passes.BatchReviewError as exc:
        state["extraction_issues"] = exc.documents
        state["extraction_unit_sources"] = list(exc.unit_failure_sources)
        raise
    state["progress"]["stage"] = "finish"
    projects.save(folder / "state.json", state)
    audit = retrieve.finish(folder, run, books=state.get("frozen_books", state["books"]))
    if audit["status"] == "blocked":
        issues = audit["issues"] + audit.get("report", {}).get("issues", [])
        raise ValueError("检索结果未通过验收。\n" + "\n".join(issues))
    finish_catalog(folder, state, run)
