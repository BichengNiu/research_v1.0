"""Extraction passes: block completion, candidate attachment, source context and atom review."""
from collections import defaultdict
from functools import partial
import json
import re

from research_core import common
from research_core import validate
from research_app import host
from research_app.stages.extraction import contracts, protocol, batches


def model_block(row):
    return {key: row[key] for key in ("chunk_id", "location", "kind", "text")}


class BatchReviewError(ValueError):
    """Local semantic failure; other independent batches may still complete."""

    def __init__(self, message, *, chunks=(), documents=None, unit_failure=False, unit_failure_sources=()):
        super().__init__(message)
        self.chunks = chunks
        self.documents = documents or {}
        self.unit_failure = unit_failure or validate.UNIT_CONTEXT_ERROR in message
        self.unit_failure_sources = tuple(unit_failure_sources)


def complete_blocks(chunks, evaluate, on_attempt, failure, accepted=None, save_partial=None, *,
                    on_timeout_split=None, handoff=None):
    """Complete a stage, deferring explicitly handed-off blocks to the next stage."""
    done, errors = dict(accepted or {}), {}
    deferred = set()
    timeout_split_used = False

    def evaluate_pending(pending, attempt, *, timeout=None):
        nonlocal timeout_split_used
        try:
            result = evaluate(pending, done, errors, attempt, **({"timeout": timeout} if timeout else {}))
        except host.ModelTimeoutError as exc:
            if len(pending) > 1 and not timeout_split_used:
                timeout_split_used = True
                middle = len(pending) // 2
                for part, group in enumerate((pending[:middle], pending[middle:]), 1):
                    if on_timeout_split:
                        on_timeout_split(len(pending), part)
                    evaluate_pending(group, attempt, timeout=contracts.ATOM_TIMEOUT_RETRY_SECONDS)
                for row in pending:
                    cid = row["chunk_id"]
                    if cid not in done:
                        deferred.add(cid)
                        errors.setdefault(cid, "超时拆分后仍缺少可校验的结果")
            else:
                for row in pending:
                    cid = row["chunk_id"]
                    deferred.add(cid)
                    errors[cid] = str(exc)
        except host.OutputTruncated as exc:
            if timeout is not None:
                for row in pending:
                    errors[row["chunk_id"]] = str(exc)
                return
            if len(pending) == 1:
                raise BatchReviewError("单个原文块超出模型输出上限，请检查原文块大小", chunks=pending) from exc
            middle = len(pending) // 2
            evaluate_pending(pending[:middle], attempt, timeout=timeout)
            evaluate_pending(pending[middle:], attempt, timeout=timeout)
        except host.InvalidModelOutput as exc:
            for row in pending:
                errors[row["chunk_id"]] = str(exc)
        else:
            done.update(result)
            if save_partial and result and len(done) < len(chunks):
                save_partial(done)

    def outstanding(row):
        cid = row["chunk_id"]
        return cid not in done and (handoff is None or cid not in handoff)

    for attempt in range(3):
        pending = [row for row in chunks if outstanding(row) and row["chunk_id"] not in deferred]
        if not pending:
            break
        on_attempt(attempt, pending)
        evaluate_pending(pending, attempt)
    pending = [row for row in chunks if outstanding(row)]
    if pending:
        raise BatchReviewError(f"{failure} {len(pending)} 个待解决原文块：" + json.dumps(errors, ensure_ascii=False)[:3000],
                               chunks=pending, unit_failure=any(
                                   validate.UNIT_CONTEXT_ERROR in errors.get(row["chunk_id"], "") for row in pending))
    return done


def candidate_pass(document, chunks, context, feedback, generate, *, report_label, on_missing=None,
                   accepted=None, save_partial=None, on_timeout_split=None, spans=None, unit_index=None):
    instructions = contracts.EXTRACT_PROMPT
    related = batches.required_context(chunks)
    compact = protocol.uses_compact_atom_protocol(generate)
    if unit_index is None:
        unit_index = validate.DelimitedUnitIndex(document["chunks"])

    def evaluate(pending, done, errors, attempt, **request_options):
        ids = {row["chunk_id"] for row in pending}
        nearby = context + batches.pending_context(chunks, related, ids)
        request_visible = {row["chunk_id"]: row for row in nearby + pending}
        obj = generate(instructions, {
            "target": [model_block(row) for row in pending],
            "adjacent": [model_block(row) for row in nearby],
            "human_feedback": feedback, "validation_feedback": {cid: errors[cid] for cid in ids if cid in errors},
            "coverage_feedback": {"missing_chunk_ids": [row["chunk_id"] for row in pending]} if attempt else None,
            **({"numeric_tokens": [dict(chunk_id=row["chunk_id"], start=start, token=token)
                                   for row in pending for start, _, token in spans[row["chunk_id"]]]}
               if compact and spans is not None else {}),
        }, **request_options)
        if not isinstance(obj, dict):
            return {}
        reasons, evidence = obj.get("reasons"), obj.get("evidence")
        if not isinstance(reasons, dict) or not isinstance(evidence, list):
            return {}
        by_target = defaultdict(list)
        for row in evidence:
            if not isinstance(row, dict) or not isinstance(row.get("chunk_id"), str) or row["chunk_id"] not in ids:
                return {}
            by_target[row["chunk_id"]].append(row)
        accepted = {}
        for chunk in pending:
            cid = chunk["chunk_id"]
            reason = reasons.get(cid)
            warning = obj.get("extraction_errors", {}).get(cid)
            if warning and not by_target[cid]:
                errors[cid] = warning
                continue
            if not common.nonempty(reason):
                if not by_target[cid]:
                    errors[cid] = "missing or empty extraction reason for this target block"
                    continue
                # Atoms are the block's judgment; only the note is missing, and the source review re-checks it.
                warning = f"{warning + '; ' if warning else ''}首轮未给出理由，请对照原文核查遗漏"
                reason = f"首轮提取 {len(by_target[cid])} 条信息点"
            try:
                if compact and by_target[cid]:
                    candidates = {}
                    rejected = 0
                    first_error = None
                    for row in by_target[cid]:
                        try:
                            candidates.update(attach_candidates([row], document, request_visible, report_label,
                                                                unit_index=unit_index))
                        except (KeyError, TypeError, ValueError) as exc:
                            first_error = first_error or str(exc)
                            rejected += 1
                    if not candidates:
                        raise ValueError(f"候选引文均无法定位，请从原文逐字截取。首个错误：{first_error}")
                    if rejected:
                        warning = f"{warning + '; ' if warning else ''}{rejected} candidate anchors could not be located"
                    if warning:
                        reason += f"；首轮待复查：{warning}"
                else:
                    candidates = attach_candidates(by_target[cid], document, request_visible, report_label,
                                                   unit_index=unit_index)
            except (KeyError, TypeError, ValueError) as exc:
                errors[cid] = str(exc)
            else:
                accepted[cid] = (candidates, reason)
                errors.pop(cid, None)
        return accepted

    def stage(attempt, pending):
        if attempt and on_missing:
            on_missing(missing=len(pending), attempt=attempt)

    result = complete_blocks(chunks, evaluate, stage, "首轮提取仍有", accepted, save_partial,
                             on_timeout_split=on_timeout_split)
    return ({eid: item for chunk in chunks for eid, item in result[chunk["chunk_id"]][0].items()},
            {chunk["chunk_id"]: result[chunk["chunk_id"]][1] for chunk in chunks})


def attach_candidates(raw_candidates, document, visible, report_label, *, unit_index=None):
    candidates = {}
    cells_by_chunk = {}
    document_blocks = None
    if unit_index is None:
        unit_index = validate.DelimitedUnitIndex(document["chunks"])
    for raw in raw_candidates:
        item = dict(raw)
        if not common.nonempty(item.get("summary")):
            raise ValueError("candidate must contain a nonempty source claim")
        chunk = visible[item["chunk_id"]]
        for field in ("original_institution", "publication_date", "reference_period",
                      "value", "unit", "basis", "qualifier"):
            item.setdefault(field, None)
        # Units describe numeric values, not qualitative claims. Numeric anchors still require validation.
        if item["value"] is None:
            item["unit"] = None
        item.setdefault("geography", "unknown")
        item.setdefault("indicator", "unknown")
        item.setdefault("attribute_tags", [])
        item.setdefault("relation_anchors", [])
        if item.get("attribution") is None:
            item.pop("attribution", None)
        item["relation_anchors"] = [
            dict(anchor, quote_start=protocol.exact_offset(visible[anchor["chunk_id"]]["text"], anchor["quote"],
                                                  anchor.get("quote_start")))
            for anchor in item["relation_anchors"]
        ]
        item.update(source=document["source"], source_hash=document["source_hash"],
                    location=chunk["location"], taxonomy_version=common.TAXONOMY_VERSION,
                    status="unverified")
        if web := document.get("web"):
            item["web_source"] = {key: web[key] for key in
                                  ("url", "title", "publisher", "publication_date", "capture_kind")}
        # The display label is host-owned, not an untrusted model field.
        item["report_label"] = report_label
        literal = item.get("value_literal")
        item["quote_start"] = protocol.exact_offset(chunk["text"], item.get("quote"), item.get("quote_start"),
                                           value_start=item.get("value_start"), value_literal=literal)
        if (type(item.get("value_start")) is not int and isinstance(literal, str) and literal
                and item["quote"].count(literal) == 1):
            item["value_start"] = item["quote_start"] + item["quote"].index(literal)
        start = item.get("value_start")
        if item.get("value") is not None and isinstance(literal, str) and type(start) is int:
            value, printed_unit = validate.printed_value(literal)
            column = None
            if not printed_unit and chunk["kind"] == "visual_transcription":
                if document_blocks is None:
                    document_blocks = {row["chunk_id"]: row for row in document["chunks"]}
                column = validate.visual_column_unit(chunk, start, start + len(literal), document_blocks)
            if column and item.get("unit") in (None, "unknown", column[0]) and column[1]["chunk_id"] in visible:
                item["unit"], anchor = column
                if anchor not in item["relation_anchors"]:
                    item["relation_anchors"].append(anchor)
            if printed_unit in ("%", "％") and item["value"] in (literal, value):
                item["value"], item["unit"] = value, "%"
            if printed_unit == "万桶" and item["unit"] == "桶/日" and item["value"] == value:
                item["unit"] = "万桶/日"
            if not printed_unit and item["unit"] is None:
                item["unit"] = "unknown"
            # A bare, explicitly named index has no printed unit. Do not turn an
            # inferred index-point label into a source unit; preserve actual printed units.
            if (not printed_unit and not column and item["unit"] in ("点", "指数点", "index points")
                    and re.search(r"(?<![A-Za-z])(?:PMI|index)(?![A-Za-z])|指数", item["quote"], re.I)
                    and not re.match(r"\s*(?:指数)?点|\s*index points", chunk["text"][start + len(literal):], re.I)
                    and not any(anchor["quote"].strip() == item["unit"] for anchor in item["relation_anchors"])):
                item["unit"] = "unknown"
        start = item.get("value_start")
        if (item.get("value") is not None and common.nonempty(literal) and type(start) is int
                and item["quote_start"] <= start <= item["quote_start"] + len(item["quote"]) - len(literal)
                and chunk["text"][start:start + len(literal)] == literal):
            cid = chunk["chunk_id"]
            if cid not in cells_by_chunk:
                cells_by_chunk[cid] = validate.numeric_cells(chunk["text"], chunk["kind"])
            cell = validate.numeric_cell_bounds(chunk["text"], chunk["kind"], start, start + len(literal),
                                                cells=cells_by_chunk[cid])
            if cell is not None:
                item["qualifier"] = validate.source_numeric_qualifier(item, chunk["text"], *cell)
                # Bare chart cells without a source unit use unknown, not an inferred unit.
                # Preserve supported units and let the unchanged validator reject other defects.
                if (chunk["kind"] == "visual_transcription" and not printed_unit and not column
                        and isinstance(item["unit"], str) and item["unit"] != "unknown"):
                    a, b = item["quote_start"], item["quote_start"] + len(item["quote"])
                    issues = []
                    validate.check_numeric(item, chunk["text"], a, b, issues.append,
                                           chunk["kind"], cells=cells_by_chunk[cid])
                    if validate.UNIT_CONTEXT_ERROR in issues:
                        unknown_issues = []
                        validate.check_numeric(dict(item, unit="unknown"), chunk["text"], a, b,
                                               unknown_issues.append, chunk["kind"], cells=cells_by_chunk[cid])
                        if not unknown_issues:
                            item["unit"] = "unknown"
        attach_source_context(item, chunk, document["chunks"], visible, unit_index=unit_index)
        if (chunk["kind"] in ("csv_row", "tsv_row") and item.get("value") is not None
                and common.nonempty(literal) and type(start) is int and not validate.printed_value(literal)[1]):
            explicit = unit_index.unit(chunk, start, start + len(literal), item["relation_anchors"])
            if (explicit and item["unit"] and explicit[0] == validate.table_unit_name(item["unit"])
                    and item["unit"] not in item["summary"]):
                item["summary"] = summary_with_unit(item)
        item["id"] = validate.evidence_id(item)
        if item["id"] in candidates:
            raise ValueError("AI 返回重复证据")
        candidates[item["id"]] = item
    return candidates


SOURCE_DATE = re.compile(r"\d{4}(?:[—–-]\d{4})?年(?:第[一二三四]季度|[上下]半年|前三季度|\d{1,2}月(?:底|末)?|底|末|全年)?"
                         r"|(?<![\d年])\d{1,2}月(?:底|末)?")
LIST_MARKER = re.compile(r"\s*\d+[.、](?!\d)\s*")
REPORT_MONTH = re.compile(r"\d{4}年\d{1,2}月(?:\d{1,2}日)?")
YEAR_COLUMN = re.compile(r"\d{4}年?[A-Za-z]?")
SUMMARY_PERIOD = re.compile(
    r"(?<!\d)\d{4}年?\s*[-－–—至到/]\s*\d{4}年?(?!\d)"
    r"|(?<!\d)\d{4}(?:[-/.－–—]\d{1,2}(?:[-/.－–—]\d{1,2})?|\s*(?:Q[1-4]|H[12])\b"
    r"|年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)(?!\d)"
    r"|\b(?:Q[1-4]|H[12])\s*\d{4}\b"
    r"|\b(?:Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|Sep\w*|Oct\w*|Nov\w*|Dec\w*)"
    r"\.?\s+\d{1,2}(?:,?\s+\d{4})?\b"
    r"|(?<!\d)\d{1,2}(?:\s*[-—–至到]\s*\d{1,2})?\s*[年月日季度]"
    r"|" + SOURCE_DATE.pattern, re.I)


def summary_with_unit(item):
    """Insert the unit only at an unambiguous value mention outside periods."""
    summary = item["summary"]
    number = re.compile(rf"(?<![\d.,]){re.escape(item['value'])}(?![\d.,])")
    protected = [match.span() for match in SUMMARY_PERIOD.finditer(summary)]
    if period := item.get("reference_period"):
        protected.extend(match.span() for match in re.finditer(re.escape(period), summary))
    values = [match for match in number.finditer(summary)
              if all(match.end() <= lo or match.start() >= hi for lo, hi in protected)]
    if len(values) == 1 and not validate.UNIT_AFTER_VALUE.match(summary, values[0].end()):
        end = values[0].end()
        return summary[:end] + item["unit"] + summary[end:]
    return summary


def row_label(quote):
    return quote.strip().strip("|").split("|")[0].strip()


def value_clause(item):
    """The punctuation-delimited clause of the quote that contains the value."""
    quote, position = item["quote"], item["value_start"] - item["quote_start"]
    left = max(quote.rfind(mark, 0, position) for mark in "，,。；;") + 1
    right = min([i for i in (quote.find(mark, position) for mark in "，,。；;") if i >= 0] or [len(quote)])
    return quote[left:right]


def clause_period(item):
    """The single date of the clause (or table row label) holding the value's only number."""
    quote = item["quote"]
    if validate.TABLE_LINE.fullmatch(quote):
        clause = row_label(quote)
    else:
        clause = value_clause(item)
        if quote.startswith(clause) and (marker := LIST_MARKER.match(clause)):
            clause = clause[marker.end():]
        if len(validate.VALUE.findall(SOURCE_DATE.sub("", clause))) != 1:
            return None
    dates = SOURCE_DATE.findall(clause)
    return dates[0] if len(dates) == 1 else None


def attach_source_context(item, chunk, chunks, visible, *, unit_index=None):
    """Host-owned, deterministic source context: table header, column period and
    indicator, clause period, section-heading provenance and numeric bounds.
    Fills only fields the model left unknown; never invents source text."""
    delimited = (chunk["kind"] in ("csv_row", "tsv_row")
                 and validate.delimited_table(chunk["location"])[0] is not None)
    ordered = (chunks if chunk["kind"] == "text_block" or delimited
               else [row for row in chunks if row["chunk_id"] in visible])
    # host_context returns the complete record; fields it removes must not survive.
    record = validate.host_context(item, chunk, ordered, unit_index=unit_index)
    item.clear()
    item.update(record)
    header = validate.table_header(chunk, item["quote_start"], ordered)
    start = item.get("value_start")
    if item.get("value") is not None and type(start) is int:
        label = validate.header_cell(header, item["quote"], start - item["quote_start"]) if header else None
        if item.get("reference_period") in (None, "unknown"):
            if label and YEAR_COLUMN.fullmatch(label):
                item["reference_period"] = label
            elif period := clause_period(item):
                item["reference_period"] = period
        if label and item.get("indicator") in (None, "unknown"):
            # A header whose first column is 指标 lists indicators by row; otherwise a non-year
            # column names the indicator. Other row labels (地区, 行业) are not indicators.
            if row_label(header["quote"]) == "指标":
                item["indicator"] = row_label(item["quote"])
            elif not YEAR_COLUMN.fullmatch(label):
                item["indicator"] = label
    for field in validate.SOURCE_TEXT_FIELDS:
        value = item.get(field)
        if common.nonempty(value) and not validate.anchored_source_field(item, field):
            # Unprinted provenance is left unspecified rather than invented.
            item[field] = None


def unique_names(text, names):
    """Names printed in text, excluding names contained in a longer printed name."""
    found = {name for name in names if name in text}
    found = {name for name in found if not any(name != other and name in other for other in found)}
    return found


def inherit_document_context(document, bundle):
    """Document-level host inference from the model's own accepted vocabulary.
    A qualitative copy of a numeric record's exact claim in one block is replaced
    by that record; an unattributed record inherits the single known institution its section
    heading names (and that heading's single month date as publication_date when it
    also names the record's institution), and a numeric record of unknown geography the single known
    place named in the value's clause (or its table column header). Review receipts are re-bound to the result."""
    evidence = [dict(row, relation_anchors=list(row.get("relation_anchors", []))) for row in bundle["evidence"]]
    # A qualitative copy of a numeric record's exact claim in the same block is redundant.
    numeric = defaultdict(list)
    for row in evidence:
        if row.get("value") is not None:
            numeric[row["chunk_id"], row["summary"]].append(row["id"])
    redundant = {row["id"]: numeric[row["chunk_id"], row["summary"]] for row in evidence
                 if row.get("value") is None and numeric.get((row["chunk_id"], row["summary"]))}
    removed = {row["id"]: row for row in evidence if row["id"] in redundant}
    evidence = [row for row in evidence if row["id"] not in redundant]
    institutions = {part.strip() for row in evidence for field in ("original_institution", "attribution")
                    if common.nonempty(row.get(field)) and validate.anchored_text(row, row[field])
                    for part in row[field].split("、") if part.strip()}
    places = {row["geography"] for row in evidence if common.nonempty(row.get("geography"))
              and row["geography"] != "unknown" and "、" not in row["geography"]}
    chunks = document["chunks"]
    by_id = {row["chunk_id"]: row for row in chunks}
    for row in evidence:
        heading = validate.section_heading(chunks, row["chunk_id"])
        anchor = heading and dict(chunk_id=heading["chunk_id"], quote=heading["text"], quote_start=0)
        if heading and not common.nonempty(row.get("original_institution")):
            names = unique_names(heading["text"], institutions)
            if len(names) == 1:
                row["original_institution"], = names
                if anchor not in row["relation_anchors"]:
                    row["relation_anchors"].append(anchor)
        if (heading and not common.nonempty(row.get("publication_date")) and common.nonempty(row.get("original_institution"))
                and all(part in heading["text"] for part in row["original_institution"].split("、"))):
            # A heading naming the record's institution and one month date titles that institution's report.
            dates = REPORT_MONTH.findall(heading["text"])
            if len(dates) == 1:
                row["publication_date"], = dates
                if anchor not in row["relation_anchors"]:
                    row["relation_anchors"].append(anchor)
        if row.get("geography") in (None, "unknown") and row.get("value") is not None and type(row.get("value_start")) is int:
            header = validate.table_header(by_id[row["chunk_id"]], row["quote_start"], chunks)
            if header is not None:
                text = validate.header_cell(header, row["quote"], row["value_start"] - row["quote_start"]) or ""
            elif validate.TABLE_LINE.fullmatch(row["quote"]):
                text = ""
            else:
                text = value_clause(row)
            names = unique_names(text, places)
            if len(names) == 1:
                row["geography"], = names
    by_chunk = defaultdict(list)
    for row in evidence:
        by_chunk[row["chunk_id"]].append(row)
    reviews = []
    for review in bundle["reviews"]:
        review = dict(review)
        dropped = [eid for eid in review["final_ids"] if eid in removed]
        if dropped:
            review["final_ids"] = [eid for eid in review["final_ids"] if eid not in removed]
            note = "程序去除与同块数值记录摘要相同的无数值副本"
            review["resolution"] = "\n".join(x for x in (review.get("resolution"), note) if x)
            review["rejected_candidates"] = [*review.get("rejected_candidates", []), *(
                dict({k: removed[eid][k] for k in ("id", "summary", "quote", "quote_start")},
                     decision="replace", reason=note, replacement_ids=redundant[eid]) for eid in dropped)]
        if "review_receipt" in review:
            review["review_receipt"] = validate.review_record_hash(review, by_chunk[review["chunk_id"]])
        reviews.append(review)
    return dict(bundle, evidence=evidence, reviews=reviews)


def review_stage(attempt, pending, *, show_stage):
    show_stage("second_missing" if attempt else "second_pass",
               **({"missing": len(pending), "attempt": attempt} if attempt else {}))


def review_evaluate(pending, done, errors, attempt, *, adjacent, anchor_chunks, bundle, candidate_issues, compact, document, feedback,
             first_by_chunk, first_reasons, generate, group, instructions, numeric_repairs, related, report_label,
             show_stage, tokens_by_chunk, unit_index, **request_options):
    ids = {row["chunk_id"] for row in pending}
    candidates = [row for chunk in pending if chunk["chunk_id"] not in numeric_repairs
                  for row in first_by_chunk[chunk["chunk_id"]].values()]
    visible_atoms = candidates + [atom for cid in ids if cid in numeric_repairs
                                  for atom in numeric_repairs[cid][0].values()]
    linked = {anchor["chunk_id"] for row in visible_atoms for anchor in row["relation_anchors"]}
    nearby = adjacent + batches.pending_context(group, related, ids, linked)
    request_visible = {row["chunk_id"]: row for row in nearby + pending}
    number_ids = {}
    for chunk in pending:
        cid = chunk["chunk_id"]
        if cid in numeric_repairs:
            number_ids[cid] = numeric_repairs[cid][4]
        else:
            number_ids[cid] = list(tokens_by_chunk[cid])
    response = generate(instructions, {
        "chunks": [model_block(row) for row in pending],
        "adjacent": [model_block(row) for row in nearby],
        "first": [{key: value for key, value in row.items() if key not in
                   {"source", "source_hash", "status", "taxonomy_version", "web_source", "report_label", "location"}
                   and value is not None}
                  for row in candidates],
        "numeric_tokens": {index: (dict(tokens_by_chunk[cid][index], evidence_ids=[])
                                    if cid in numeric_repairs else tokens_by_chunk[cid][index])
                           for cid in number_ids for index in number_ids[cid]},
        **({"first_warnings": {cid: first_reasons[cid].split("；首轮待复查：", 1)[1] for cid in ids
                               if cid not in numeric_repairs and "；首轮待复查：" in first_reasons[cid]}}
           if compact and any(cid not in numeric_repairs and "；首轮待复查：" in first_reasons[cid]
                              for cid in ids) else {}),
        **({"numeric_only": [cid for cid in number_ids if cid in numeric_repairs]}
           if ids & numeric_repairs.keys() else {}),
        **({"candidate_issues": {row["id"]: candidate_issues[row["id"]] for row in candidates
                                 if row["id"] in candidate_issues}}
           if any(row["id"] in candidate_issues for row in candidates) else {}),
        "human_feedback": feedback, "validation_feedback": {cid: errors[cid] for cid in ids if cid in errors},
    }, **request_options)
    if not isinstance(response, dict) or not isinstance(response.get("reviews"), dict):
        return {}
    response_errors = response.get("review_errors", {})
    response = response["reviews"]
    show_stage("validate_batch")
    completed = {}
    for chunk in pending:
        cid = chunk["chunk_id"]
        current = first_by_chunk[cid]
        try:
            if cid in response_errors:
                raise ValueError(response_errors[cid])
            if cid not in response:
                raise ValueError("no review was returned for this block; return exactly one review per target block")
            review = response[cid]
            reason, reject, additions, dispositions = (review[k] for k in ("reason", "reject", "add", "numbers"))
            if (not common.nonempty(reason) or not isinstance(reject, dict)
                    or not set(reject) <= current.keys() or not all(map(common.nonempty, reject.values()))
                    or not isinstance(additions, list) or not isinstance(dispositions, dict)):
                raise ValueError("invalid review decisions")
            draft = numeric_repairs.get(cid)
            earlier_unresolved = []
            if draft:
                if reject or not set(dispositions) <= set(number_ids[cid]):
                    raise ValueError("数值补查只能补充指定数值；本块需重新复查。")
                kept, previous_reason, reject, earlier_dispositions, _, earlier_unresolved = draft
                retained = dict(kept)
                reason = previous_reason + "\n" + reason
                dispositions = earlier_dispositions | dispositions
            else:
                retained = {eid: item for eid, item in current.items() if eid not in reject}
            if any(not isinstance(item, dict) or item.get("chunk_id", cid) != cid for item in additions):
                raise ValueError("new evidence must belong to the reviewed chunk")
            numeric_errors = []
            if draft:
                # Validate each requested occurrence independently; keep valid siblings.
                target_positions = {tokens_by_chunk[cid][index]["start"]: index for index in number_ids[cid]}
                numeric_errors = [
                    {"token": tokens_by_chunk[cid][index]["token"], "error": error}
                    for index, error in review.get("numeric_errors", {}).items()
                ]
                added = {}
                for item in additions:
                    index = target_positions.get(item.get("value_start"))
                    if index is None:
                        continue
                    try:
                        atoms = attach_candidates([dict(item, chunk_id=cid)], document,
                                                  request_visible, report_label, unit_index=unit_index)
                        atom, = atoms.values()
                        defects = validate.atom_issues(document, atom, chunk, anchor_chunks, unit_index=unit_index)
                        if defects:
                            raise ValueError("; ".join(defects))
                        if atom["id"] not in retained:
                            added.update(atoms)
                    except (KeyError, TypeError, ValueError) as exc:
                        numeric_errors.append({"token": tokens_by_chunk[cid][index]["token"], "error": str(exc)})
            else:
                added = attach_candidates([dict(item, chunk_id=cid) for item in additions], document,
                                          request_visible, report_label, unit_index=unit_index)
            overlap = retained.keys() & added.keys()
            if overlap and not compact:
                raise ValueError("mark the existing candidate in reject when correcting its fields")
            if overlap:
                # The same ID binds the same quote and claim. Normalize compact review duplicates or revisions.
                reject = dict(reject)
                for eid in sorted(overlap):
                    if retained[eid] == added[eid]:
                        del added[eid]
                    else:
                        reject[eid] = reason
                        del retained[eid]
            final = retained | added
            spans = [(token["start"], token["end"], token["token"]) for token in tokens_by_chunk[cid].values()]
            numbers = validate.number_candidates([chunk], list(final.values()), spans={cid: spans})
            unmapped = {(token["start"], token["end"]) for token in numbers if not token["evidence_ids"]}
            if compact:
                covered = {(token["start"], token["end"]) for token in tokens_by_chunk[cid].values()
                           if any(eid not in candidate_issues for eid in token["evidence_ids"])}
                if len(covered) > 1 and len(unmapped) == len(numbers):
                    raise ValueError("复查移除了本块所有已定位的数值证据。请保留或修正原文明示的量化结果。")
            numeric = []
            for index, decision in dispositions.items():
                token = tokens_by_chunk[cid][index]
                if (token["start"], token["end"]) in unmapped:
                    if validate.unit_bearing(token["token"]):
                        raise ValueError(f"「{token['token']}」带计量单位，是实质数值，不能标为 {decision['decision']}；"
                                         "请在本块该处原文提取为证据，其他段落的相同数值不算覆盖。")
                    if validate.table_value_cell(chunk, token["start"], document["chunks"]):
                        raise ValueError(f"「{token['token']}」位于有表头的表格数据单元格，表头已给出列义，是实质数值，"
                                         f"不能标为 {decision['decision']}；请按表头列名提取为证据。")
                    numeric.append(decision | {k: token[k] for k in ("start", "end", "token")})
            row = dict(chunk_id=cid,
                       first_pass=dict(decision="include" if current else "exclude",
                                       candidates=list(current), reason=first_reasons[cid]),
                       second_pass=dict(decision="include" if final else "exclude",
                                        candidates=list(final), reason=reason),
                       final_ids=list(final), numeric_dispositions=numeric,
                       unresolved=[*earlier_unresolved, *review.get("unresolved", [])])
            if current.keys() != final.keys() or reject:
                row["resolution"] = "\n".join([reason, *(f"{eid}: {why}" for eid, why in reject.items())])
            rejected = [{k: current[eid][k] for k in ("id", "summary", "quote", "quote_start")}
                        | dict(decision="exclude", reason=why) for eid, why in reject.items() if eid not in final]
            if rejected:
                row["rejected_candidates"] = rejected
            result = dict(evidence=list(final.values()), reviews=[row])
            row["review_receipt"] = validate.review_record_hash(row, result["evidence"])
            audit = validate.validate(dict(document, chunks=[chunk]), dict(bundle, **result),
                                      parsed_checksum=bundle["parse_checksum"], anchor_chunks=anchor_chunks,
                                      checked_numbers=numbers, unit_index=unit_index)
            if audit["status"] == "blocked":
                omitted = [token for token in numbers if not token["evidence_ids"]]
                missing = [index for index, token in tokens_by_chunk[cid].items()
                           if (token["start"], token["end"]) in unmapped and index not in dispositions]
                if (compact and missing and audit["issues"] == [
                    f"unadjudicated or extra numeric dispositions: missing {len(missing)}, extra 0"
                ]):
                    numeric_repairs[cid] = (final, reason, reject, dispositions, missing, row["unresolved"])
                    omitted = [dict(tokens_by_chunk[cid][index], evidence_ids=[]) for index in missing]
                detail = {"issues": audit["issues"], "unmapped": omitted, "unresolved": row["unresolved"]}
                if numeric_errors:
                    detail["numeric_errors"] = numeric_errors
                if compact:
                    bad = defaultdict(list)
                    for issue in audit["issues"]:
                        eid, _, problem = issue.partition(": ")
                        if eid in added:
                            bad[eid].append(problem)
                    invalid = [{field: added[eid][field] for field in
                                ("summary", "quote", "subjects", "value", "unit", "value_literal", "relation_anchors")
                                if field in added[eid]} | {"issues": problems}
                               for eid, problems in sorted(bad.items())]
                    if invalid:
                        detail["invalid_additions"] = invalid
                raise ValueError(json.dumps(detail, ensure_ascii=False))
        except (KeyError, TypeError, ValueError) as exc:
            errors[cid] = str(exc)
        else:
            completed[cid] = result
            numeric_repairs.pop(cid, None)
            errors.pop(cid, None)
    return completed


def review_timeout_split(count, part, *, show_stage):
    show_stage("review_timeout_split", split_blocks=count, split_part=part)


def review_atoms(document, group, adjacent, first, first_reasons, bundle, feedback, generate,
                 *, report_label, show_stage, accepted=None, save_accepted=None, spans=None, unit_index=None):
    instructions = contracts.REVIEW_PROMPT
    compact = protocol.uses_compact_atom_protocol(generate)
    pdf = document.get("backend") == "pdf-local"
    if unit_index is None:
        unit_index = validate.DelimitedUnitIndex(document["chunks"])
    if pdf:
        # A paused run may have saved candidates before the host could attach the table unit.
        blocks = {row["chunk_id"]: row for row in group}
        first = {eid: validate.host_context(item, blocks[item["chunk_id"]], document["chunks"], unit_index=unit_index)
                 for eid, item in first.items()}
    first_by_chunk, tokens_by_chunk = defaultdict(dict), defaultdict(dict)
    for eid, row in first.items():
        first_by_chunk[row["chunk_id"]][eid] = row
    for index, token in enumerate(validate.number_candidates(group, list(first.values()), spans=spans), 1):
        tokens_by_chunk[token["chunk_id"]][str(index)] = token
    by_chunk = {row["chunk_id"]: row for row in group}
    anchor_chunks = ({row["chunk_id"]: row for row in document["chunks"]}
                     if pdf or (document.get("backend") == "text"
                                and any(row["kind"] in ("csv_row", "tsv_row") for row in group)) else
                     {row["chunk_id"]: row for row in adjacent} | by_chunk)
    related = batches.required_context(group)
    # Flag machine-detectable problems before the reviewer responds, without
    # making another model call or treating the first pass as accepted.
    candidate_issues = {}
    numeric_repairs = {}
    cells_by_chunk = {}
    for eid, item in first.items():
        cid = item["chunk_id"]
        if cid in (accepted or {}):
            continue
        chunk = by_chunk[cid]
        if item.get("value") is not None and cid not in cells_by_chunk:
            cells_by_chunk[cid] = validate.numeric_cells(chunk["text"], chunk["kind"])
        try:
            issues = validate.atom_issues(document, item, chunk, anchor_chunks,
                                          cells=cells_by_chunk.get(cid), unit_index=unit_index)
        except (KeyError, TypeError, ValueError) as exc:
            issues = [str(exc)]
        if issues:
            candidate_issues[eid] = issues
    for eid in validate.duplicate_summaries(first.values()):
        if first[eid]["chunk_id"] not in (accepted or {}):
            candidate_issues.setdefault(eid, []).append(
                "another candidate in this block has the identical summary; state what this value is "
                "in its own distinct claim, or reject the duplicate")

    # Semantic review and numeric adjudication are separate tasks. A validated
    # semantic draft may enter numeric adjudication even on its last attempt.
    review = partial(review_evaluate, adjacent=adjacent, anchor_chunks=anchor_chunks, bundle=bundle, candidate_issues=candidate_issues, compact=compact, document=document, feedback=feedback, first_by_chunk=first_by_chunk, first_reasons=first_reasons, generate=generate, group=group, instructions=instructions, numeric_repairs=numeric_repairs, related=related, report_label=report_label, show_stage=show_stage, tokens_by_chunk=tokens_by_chunk, unit_index=unit_index)
    verified = complete_blocks(group, review, partial(review_stage, show_stage=show_stage), "原子信息复核仍有", accepted, save_accepted,
                               handoff=numeric_repairs, on_timeout_split=partial(review_timeout_split, show_stage=show_stage))
    if not numeric_repairs:
        return verified
    return complete_blocks(group, review, lambda attempt, pending: review_stage(attempt + 1, pending, show_stage=show_stage),
                           "指定数值补查仍有", verified, save_accepted, on_timeout_split=partial(review_timeout_split, show_stage=show_stage))
