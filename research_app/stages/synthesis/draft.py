"""Synthesis drafting: draft validation, stored drafts and section units."""
from collections import defaultdict, Counter
from copy import deepcopy
import json
import re
from pathlib import Path

from research_core import common
from research_core import document
from research_core.document.review import locate_review_blocks
from research_core.document.syntax import ids
from research_core.document.validate import unit_statement
from research_app import calls, host, references
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod
from research_app.stages.synthesis import repair as repair_mod

class SynthesisDefect(ValueError):
    """A program validation failure located to draft blocks or missing evidence for bounded repair."""

    def __init__(self, message, *, blocks=None, missing=(), suggested=(), documents=(), sentences=None,
                 paragraph_blocks=()):
        super().__init__(message)
        self.blocks = dict(blocks or {})
        self.missing = list(missing)  # hard: program-required evidence the body does not state
        self.suggested = list(suggested)  # the model's own important_evidence the body does not state
        self.documents = list(documents)
        self.sentences = dict(sentences or {})
        self.paragraph_blocks = tuple(paragraph_blocks)

    def diagnostic(self, limit, *, section=None):
        return locate_review_blocks(str(self)[:limit], self.paragraph_blocks, section=section)


class EmptySectionDraft(SynthesisDefect):
    def __init__(self, section, required, *, redrafted=False):
        self.section = section
        result = "redraft returned no body" if redrafted else "draft has no body"
        super().__init__(f"section {section}: {len(required)} required evidence items, {result}",
                         missing=sorted(required))


def program_omissions(evidence, used, covered, important, zh, required=None, duplicates=()):
    """Omission reasons derived from fact-level coverage; no model judgment is involved.

    Important evidence the program itself requires is reported as unresolved after bounded correction; important
    evidence only the model reported is a suggestion and is labelled as such.
    """
    reasons = {}
    for eid in sorted(set(evidence) - set(used)):
        if eid in duplicates:
            reasons[eid] = synthesis_contracts_mod.OMISSION_DUPLICATE[zh]
        elif eid in important and eid not in covered:
            suggestion = required is not None and eid not in required
            reasons[eid] = (synthesis_contracts_mod.SUGGESTED_OMISSION if suggestion else synthesis_contracts_mod.UNRESOLVED_OMISSION)[zh] + synthesis_contracts_mod.OMISSION_UNWRITTEN[zh]
        elif eid in covered:
            reasons[eid] = synthesis_contracts_mod.OMISSION_COVERED[zh]
        else:
            reasons[eid] = synthesis_contracts_mod.OMISSION_UNWRITTEN[zh]
    return reasons


def block_evidence(block):
    """Evidence IDs cited anywhere in one draft block; the record of deleted repeats is not a citation."""
    found = set()

    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key != "covers":
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str) and re.fullmatch(document.EID, value):
            found.add(value)

    walk(block)
    return found


def table_note_error(block, evidence):
    """Mechanical citation and number errors in an independently cited table note."""
    if not isinstance(block, dict) or 'note_evidence_ids' not in block:
        return None
    try:
        if block.get('kind') != 'table' or not block.get('note'):
            raise ValueError('note evidence requires a table note')
        refs = ids(block['note_evidence_ids'], document.EID, 'note evidence')
        if not refs <= evidence.keys():
            raise ValueError('unknown note evidence')
        document.validate_claim_support(unit_statement(block['note']), refs, evidence, 'note', source_locators=True)
    except (ValueError, KeyError, TypeError) as exc:
        return str(exc)
    return None


def locate_defect(exc, draft, task, *, body=None, abstract=False):
    """Map program validation text to the draft blocks a targeted repair must change."""
    message = str(exc)
    blocks = defaultdict(list)
    sentences = defaultdict(list)
    for match in re.finditer(r"block:(\d+):\s*(?:[^;]*)", message):
        blocks[int(match[1])].append(message)
    paragraph_blocks = document.paragraph_blocks(draft, task)
    paragraph_index = {f"P{index + 1:03}": block for index, block in enumerate(paragraph_blocks)}
    unit_index, unit_rows, unit_claim = {}, {}, {}
    if body is not None:
        unit_rows = {unit["id"]: unit for unit in body.get("units", [])}
        claims_seen = Counter()
        for paragraph, block in zip(body.get("paragraphs", []), paragraph_blocks):
            for uid in paragraph.get("unit_ids", []):
                # A split paragraph keeps one claim order for its draft block: each unit is one claim.
                unit_index[uid] = block
                unit_claim[uid] = claims_seen[block]
                claims_seen[block] += 1
    for token in set(re.findall(r"\bP\d{3,}\b", message)):
        if token in paragraph_index:
            blocks[paragraph_index[token]].append(message)
    for token in set(re.findall(r"\bS\d{3,}\b", message)):
        if token in unit_index:
            blocks[unit_index[token]].append(message)
            if token in unit_rows:
                sentences[unit_index[token]].append(dict(unit_rows[token], claim=unit_claim[token]))
    for match in re.finditer(r"heading without content: ([^;]+)", message):
        title = re.sub(r"^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)", "", match[1]).strip()
        for index, block in enumerate(draft.get("blocks", [])):
            if (isinstance(block, dict) and block.get("kind") == "heading"
                    and host.norm(re.sub(r"^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)", "",
                                        str(block.get("text", "")))) == host.norm(title)):
                blocks[index].append(message)
    documents = ["abstract"] if abstract else []
    if not blocks and not documents:
        documents = ["document"]
    return SynthesisDefect(message, blocks=blocks, documents=documents, sentences=sentences,
                           paragraph_blocks=paragraph_blocks)


def validate_draft(draft, evidence, task, books, *, section_title=None, section_number=None, retained=None,
                   importance=None, limitations=(), allow_open_omissions=True, restore=None):
    """Validate one draft entirely by program rules; raise a located SynthesisDefect on failure.

    restore adds the records a rewrite of an accepted draft inherits, once its blocks are known to be sound and
    before anything is judged missing.
    """
    revision = deepcopy(draft)
    if section_title is not None:
        revision["title"] = section_title
        revision["abstract"] = []
    if isinstance(revision.get("important_evidence"), list):
        # A repeated or out-of-section ID is a serialization artifact, not a different evidence claim.
        seen, clean = set(), []
        for eid in revision["important_evidence"]:
            if isinstance(eid, str) and eid in evidence and eid not in seen:
                seen.add(eid)
                clean.append(eid)
        revision["important_evidence"] = clean
    try:
        document.draft_fields(revision, ("title", "blocks", "abstract"),
                                ("important_evidence", "omissions", "limitations", "duplicate_evidence"),
                                label="synthesis draft")
    except (ValueError, KeyError, TypeError) as exc:
        raise SynthesisDefect(str(exc), documents=["document"]) from exc
    if "limitations" in revision:
        if not isinstance(revision["limitations"], list) or not all(
                isinstance(item, str) for item in revision["limitations"]):
            raise SynthesisDefect("invalid string list: limitations", documents=["document"])
        # A repeated or empty entry is a serialization artifact, like a repeated important-evidence ID.
        revision["limitations"] = list(dict.fromkeys(item for item in revision["limitations"] if item.strip()))
    declared_limitations = ([text for text in
                             document.strings(revision["limitations"], "limitations", allow_empty=True)
                             if not text.startswith((collaboration.OPEN_PREFIX, *document.OMISSION_PREFIX.values(),
                                                     *document.UNIT_PREFIX.values()))]
                            if "limitations" in revision else [])
    limitations = list(dict.fromkeys([*limitations, *declared_limitations]))
    declared = (document.strings(revision.get("important_evidence", []), "important evidence",
                                   allow_empty=True) if "important_evidence" in revision else [])
    if not set(declared) <= evidence.keys():
        raise SynthesisDefect("unknown important evidence", documents=["document"])
    importance = list(dict.fromkeys([*(importance or []), *declared]))
    revision["limitations"] = list(limitations)
    zh = task["language"].lower().startswith("zh")
    note_errors = {index: error for index, block in enumerate(revision['blocks'])
                   if (error := table_note_error(block, evidence))}
    if note_errors:
        raise SynthesisDefect('invalid table note evidence',
                              blocks={index: [error] for index, error in note_errors.items()},
                              sentences={index: [dict(claim=None)] for index in note_errors})
    try:
        body, markdown, used = document.compile_body(
            revision, evidence, task, max_heading_level=3 if section_title is not None else 4)
    except (ValueError, KeyError, TypeError) as exc:
        raise locate_defect(exc, revision, task) from exc
    if restore:
        revision = restore(revision)
    # Evidence of a deleted repeated sentence is stated by the sentence kept for it, so it is never missing.
    duplicates = set(revision.get("duplicate_evidence", ())) & evidence.keys()
    required = {eid for eid, row in evidence.items() if document.required_importance(row)} - duplicates
    if section_title is not None and required and not body["units"] and not allow_open_omissions:
        raise EmptySectionDraft(section_number if section_number is not None else section_title, required)
    if importance is None or not importance:
        # An initial draft that names no important evidence is recorded by its actual citations, disclosed.
        importance = sorted(used)
        limitations = list(dict.fromkeys([*limitations, "初稿未标注重要证据，程序按正文实际引用的证据记录。"]))
    revision["limitations"] = list(limitations)
    revision["important_evidence"] = list(importance)
    covered = document.covered_evidence(body["units"], evidence)
    covered.update(eid for note in body['notes'] for eid in note.get('evidence_ids', ()))
    missing = sorted(required - covered)  # hard: the program's own floor
    # The model's own report is advice, never a block.
    suggested = sorted(set(importance) - required - covered - duplicates)
    revision["omissions"] = program_omissions(evidence, used, covered, set(importance) | required, zh, required,
                                              duplicates)
    review = dict(method="same_context", origin="后台语义审查",
                  coverage_note="程序核对全部证据处置与逐主张映射",
                  fidelity_note="独立审查来源、数值、逻辑与摘要支持；关键或争议问题追加复核", unresolved=[])
    try:
        candidate, markdown = document.complete_draft(revision, evidence, task, dict(review), body, markdown, used)
        candidate["references"] = references.reference_rows(candidate, evidence, books)
        document.validate_candidate(candidate, document.parse_document(markdown, zh=zh),
                                      evidence, task, body_only=section_title is not None)
    except (ValueError, KeyError, TypeError) as exc:
        defect = locate_defect(exc, revision, task, body=body,
                               abstract=isinstance(exc, document.InvalidAbstract))
        # One bounded repair handles the located blocks and the missing required items together.
        defect.missing, defect.suggested = missing, suggested
        raise defect from exc
    if missing and not allow_open_omissions:
        raise SynthesisDefect("重要证据未写入正文：" + ", ".join(missing), missing=missing, suggested=suggested)
    return candidate, markdown, revision, list(importance), list(limitations)


def stored_draft(generate, checkpoint, instructions, payload, expected, *, validation_feedback=""):
    """Generate one draft, storing the raw response before any program validation."""
    identity = common.key([collaboration.execution_key(generate), instructions, payload, expected])
    if validation_feedback:
        identity = common.key([identity, validation_feedback])
    path = checkpoint / "drafts" / (identity + ".json")

    def shape(response):
        if not isinstance(response, dict):
            raise ValueError("draft must be an object")
        kinds = {"dict": dict, "list": list, "str": str}
        for field, kind in expected.items():
            if not isinstance(response.get(field), kinds[kind]):
                raise ValueError("draft is missing a valid field: " + field)
        if "limitations" in response and not isinstance(response["limitations"], list):
            raise ValueError("draft limitations must be a list")
        return response

    def generate_draft():
        response, _ = calls.checked_call(
            generate, instructions, payload, shape, attempts=3, error_prefix="综合草稿校验失败：",
            feedback=collaboration.feedback, error=validation_feedback,
            reject=lambda response, exc: save_rejected(checkpoint, "draft", response, exc),
            call_errors=(host.InvalidModelOutput,))
        return response, response

    return calls.cached(path, generate_draft, reused=generate)


def save_rejected(checkpoint, stage, response, reason, request=None):
    """Keep a response the program refused, with the reason, content-addressed for offline replay.

    It is a diagnostic record only: nothing reads it back as a reusable result, and it holds model output, never keys.
    A repair also records a summary of its request, so two requests that drew the same response stay distinct.
    """
    path = Path(checkpoint) / "rejected-repairs" / (common.key([stage, response] + ([request] if request else [])) + ".json")
    if not path.is_file():
        record = dict(stage=stage, reason=str(reason)[:2000], response=response)
        if request:
            record["request"] = request
        common.save_record(path, record)


def withhold_invalid(draft, evidence, task, section_title):
    """Remove individually invalid claims after repair, recording their original text and position."""
    from research_app.stages.synthesis import patch as patch_mod

    revised = deepcopy(draft)
    notices, kept = [], []
    zh = task["language"].lower().startswith("zh")

    def withhold(position, content, reason):
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        notices.append(f"扣下：{section_title}，{position}：{text}（{reason}）")

    for block_index, block in enumerate(revised.get("blocks", [])):
        if isinstance(block, dict) and block.get("kind") == "heading":
            kept.append(block)
            continue
        if error := table_note_error(block, evidence):
            withhold(f"块 {block_index} 附注", block.pop('note', ''), error)
            block.pop('note_evidence_ids', None)
        before = len(notices)
        for group in patch_mod.claim_groups(block) or ():
            for position in reversed(range(len(group))):
                if not isinstance(group[position], dict):
                    withhold(f"块 {block_index}", group.pop(position), "不是带证据的语句对象")
        slots = patch_mod.claim_slots(block)
        if not slots and len(notices) == before:
            withhold(f"块 {block_index}", block, "结构不符合正文块契约")
            continue
        errors = patch_mod.claim_errors(block, evidence, zh) if slots else {}
        for ordinal in reversed(list(errors)):
            group, position = slots[ordinal]
            claim = group[position]
            original = patch_mod.claim_sentence(claim)
            reason = errors[ordinal]
            if block.get("kind") == "table" and isinstance(claim.get("cells"), list):
                refs = claim.get("evidence_ids", [])
                rejected = []
                for cell_index, cell in enumerate(claim["cells"]):
                    try:
                        if isinstance(cell, dict):
                            from research_core.document.calculation import calculate
                            calculate(cell['calculation'], refs, evidence)
                        else:
                            document.validate_claim_support(cell, refs, evidence, "cell", tabular=True)
                    except (ValueError, KeyError, TypeError) as exc:
                        if isinstance(cell, dict) or "unsupported numbers" in str(exc):
                            rejected.append((cell_index, cell, str(exc)))
                if rejected:
                    trial = deepcopy(block)
                    trial["rows"] = [deepcopy(claim)]
                    for cell_index, _, _ in rejected:
                        trial["rows"][0]["cells"][cell_index] = "—"
                    if not patch_mod.claim_errors(trial, evidence, zh):
                        for cell_index, cell, error in rejected:
                            claim["cells"][cell_index] = "—"
                            withhold(f"块 {block_index} 行 {ordinal} 列 {cell_index}", cell, error)
                        continue
            del group[position]
            withhold(f"块 {block_index} 项 {ordinal}", original, reason)
        if block.get("kind") in {"ul", "ol"}:
            block["items"] = [item for item in block["items"] if item]
        if patch_mod.claim_slots(block):
            kept.append(block)
        elif block.get("note"):
            withhold(f"块 {block_index} 附注", block["note"], "所在正文块的语句均已扣下")
    revised["blocks"] = patch_mod.without_empty_headings(kept)
    revised["limitations"] = list(dict.fromkeys([*revised.get("limitations", []), *reversed(notices)]))
    return revised, notices


def build_unit(generate, checkpoint, task, evidence, books, instructions, payload, *, section_title,
               section_number=None, max_repairs=synthesis_contracts_mod.SYNTHESIS_MAX_REPAIRS, restore=None):
    """Draft and validate within the shared repair bound, redrafting an empty section at most once."""
    expected = {"blocks": "list"}
    draft = stored_draft(generate, checkpoint, instructions, payload, expected)
    importance, limitations = None, []
    redrafted = False
    missing_attempted = False
    tried = set()
    for attempt in range(max_repairs + 1):
        try:
            candidate, markdown, normalized, importance, limitations = validate_draft(
                draft, evidence, task, books, section_title=section_title, section_number=section_number,
                importance=importance, limitations=limitations,
                allow_open_omissions=attempt == max_repairs or redrafted or missing_attempted, restore=restore)
            return dict(candidate=candidate, markdown=markdown, draft=normalized,
                        importance=importance, limitations=limitations)
        except EmptySectionDraft as exc:
            if attempt or not max_repairs:
                raise
            draft = stored_draft(generate, checkpoint, instructions, payload, expected,
                                 validation_feedback=str(exc))
            redrafted = True
        except SynthesisDefect as exc:
            if attempt == max_repairs:
                withheld, notices = withhold_invalid(draft, evidence, task, section_title)
                if not notices:
                    raise
                candidate, markdown, normalized, importance, limitations = validate_draft(
                    withheld, evidence, task, books, section_title=section_title, section_number=section_number,
                    importance=importance, limitations=limitations, allow_open_omissions=True, restore=restore)
                return dict(candidate=candidate, markdown=markdown, draft=normalized,
                            importance=importance, limitations=limitations)
            if not exc.blocks and not exc.missing:
                raise
            try:
                missing_attempted = missing_attempted or bool(exc.missing)
                draft = repair_mod.targeted_repair(generate, checkpoint, draft, exc, evidence, task,
                                        section_title=section_title,
                                        attempt=attempt, tried=tried)
            except (host.ModelTransportError, host.OutputTruncated):
                raise
            except ValueError:
                if exc.blocks:
                    withheld, notices = withhold_invalid(draft, evidence, task, section_title)
                    if not notices:
                        raise
                    candidate, markdown, normalized, importance, limitations = validate_draft(
                        withheld, evidence, task, books, section_title=section_title, section_number=section_number,
                        importance=importance, limitations=limitations, allow_open_omissions=True, restore=restore)
                    return dict(candidate=candidate, markdown=markdown, draft=normalized,
                                importance=importance, limitations=limitations)
                # A missing-only repair that cannot produce a usable patch is disclosed, not hidden.
                candidate, markdown, normalized, importance, limitations = validate_draft(
                    draft, evidence, task, books, section_title=section_title, section_number=section_number,
                    importance=importance, limitations=limitations, allow_open_omissions=True, restore=restore)
                return dict(candidate=candidate, markdown=markdown, draft=normalized,
                            importance=importance, limitations=limitations)
    raise AssertionError("unreachable")


def draft_section(task, evidence, books, instructions, payload, generate, checkpoint, *, section_title,
                  section_number, restore=None):
    """Validate a section before the merged review."""
    if context := context_mod.synthesis_source_context(evidence, books):
        payload = dict(payload, source_context=context)
        instructions += "\n" + synthesis_contracts_mod.SOURCE_CONTEXT_RULE
    unit = build_unit(generate, checkpoint, task, evidence, books, instructions, payload,
                      section_title=section_title, section_number=section_number, restore=restore)
    return unit["candidate"], unit["markdown"], unit["draft"]
