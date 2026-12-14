"""Synthesis drafting: draft validation, stored drafts and section units."""
from collections import defaultdict, Counter
from copy import deepcopy
import re
from pathlib import Path

import common
import synthesize
from research_app import host, references, workflow
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod
from research_app.stages.synthesis import repair as repair_mod

class SynthesisDefect(ValueError):
    """A program validation failure located to draft blocks or missing evidence for bounded repair."""

    def __init__(self, message, *, blocks=None, missing=(), suggested=(), documents=(), sentences=None):
        super().__init__(message)
        self.blocks = dict(blocks or {})
        self.missing = list(missing)  # hard: program-required evidence the body does not state
        self.suggested = list(suggested)  # the model's own important_evidence the body does not state
        self.documents = list(documents)
        self.sentences = dict(sentences or {})


class EmptySectionDraft(SynthesisDefect):
    def __init__(self, section, required, *, redrafted=False):
        self.section = section
        result = "redraft returned no body" if redrafted else "draft has no body"
        super().__init__(f"section {section}: {len(required)} required evidence items, {result}",
                         missing=sorted(required))


def program_omissions(evidence, used, covered, important, zh, required=None):
    """Omission reasons derived from fact-level coverage; no model judgment is involved.

    Important evidence the program itself requires is reported as unresolved after bounded correction; important
    evidence only the model reported is a suggestion and is labelled as such.
    """
    reasons = {}
    for eid in sorted(set(evidence) - set(used)):
        if eid in important and eid not in covered:
            suggestion = required is not None and eid not in required
            reasons[eid] = (synthesis_contracts_mod.SUGGESTED_OMISSION if suggestion else synthesis_contracts_mod.UNRESOLVED_OMISSION)[zh] + synthesis_contracts_mod.OMISSION_UNWRITTEN[zh]
        elif eid in covered:
            reasons[eid] = synthesis_contracts_mod.OMISSION_COVERED[zh]
        else:
            reasons[eid] = synthesis_contracts_mod.OMISSION_UNWRITTEN[zh]
    return reasons


def block_evidence(block):
    """Evidence IDs cited anywhere in one draft block."""
    found = set()

    def walk(value):
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str) and re.fullmatch(synthesize.EID, value):
            found.add(value)

    walk(block)
    return found


def locate_defect(exc, draft, task, *, body=None, abstract=False):
    """Map program validation text to the draft blocks a targeted repair must change."""
    message = str(exc)
    blocks = defaultdict(list)
    sentences = defaultdict(list)
    for match in re.finditer(r"block:(\d+):\s*(?:[^;]*)", message):
        blocks[int(match[1])].append(message)
    paragraph_blocks = synthesize.paragraph_blocks(draft, task)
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
    return SynthesisDefect(message, blocks=blocks, documents=documents, sentences=sentences)


def validate_draft(draft, evidence, task, books, *, section_title=None, section_number=None, retained=None,
                   importance=None, limitations=(), allow_open_omissions=True):
    """Validate one draft entirely by program rules; raise a located SynthesisDefect on failure."""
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
        synthesize.draft_fields(revision, ("title", "blocks", "abstract"),
                                ("important_evidence", "omissions", "limitations"), label="synthesis draft")
    except (ValueError, KeyError, TypeError) as exc:
        raise SynthesisDefect(str(exc), documents=["document"]) from exc
    if "limitations" in revision:
        if not isinstance(revision["limitations"], list) or not all(
                isinstance(item, str) for item in revision["limitations"]):
            raise SynthesisDefect("invalid string list: limitations", documents=["document"])
        # A repeated or empty entry is a serialization artifact, like a repeated important-evidence ID.
        revision["limitations"] = list(dict.fromkeys(item for item in revision["limitations"] if item.strip()))
    declared_limitations = ([text for text in
                             synthesize.strings(revision["limitations"], "limitations", allow_empty=True)
                             if not text.startswith((collaboration.OPEN_PREFIX, synthesize.OMISSION_PREFIX[True],
                                                     synthesize.OMISSION_PREFIX[False]))]
                            if "limitations" in revision else [])
    limitations = list(dict.fromkeys([*limitations, *declared_limitations]))
    declared = (synthesize.strings(revision.get("important_evidence", []), "important evidence",
                                   allow_empty=True) if "important_evidence" in revision else [])
    if not set(declared) <= evidence.keys():
        raise SynthesisDefect("unknown important evidence", documents=["document"])
    importance = list(dict.fromkeys([*(importance or []), *declared]))
    revision["limitations"] = list(limitations)
    zh = task["language"].lower().startswith("zh")
    required = {eid for eid, row in evidence.items() if synthesize.required_importance(row)}
    try:
        body, markdown, used = synthesize.compile_body(
            revision, evidence, task, max_heading_level=3 if section_title is not None else 4)
    except (ValueError, KeyError, TypeError) as exc:
        raise locate_defect(exc, revision, task) from exc
    if section_title is not None and required and not body["units"]:
        raise EmptySectionDraft(section_number if section_number is not None else section_title, required)
    if importance is None or not importance:
        # An initial draft that names no important evidence is recorded by its actual citations, disclosed.
        importance = sorted(used)
        limitations = list(dict.fromkeys([*limitations, "初稿未标注重要证据，程序按正文实际引用的证据记录。"]))
    revision["limitations"] = list(limitations)
    revision["important_evidence"] = list(importance)
    covered = synthesize.covered_evidence(body["units"], evidence)
    missing = sorted(required - covered)  # hard: the program's own floor
    suggested = sorted(set(importance) - required - covered)  # the model's own report: advice, never a block
    if retained:
        lost = sorted(eid for eid in retained["included"] - covered
                      if eid in retained["important"] or eid in set(importance) | required)
        if lost:
            raise SynthesisDefect(
                "The revision removed important evidence that the accepted body included. "
                "Keep each item in the body with its attribution: "
                + "; ".join(f"{eid}: {evidence[eid]['summary']}" for eid in lost), missing=lost)
    revision["omissions"] = program_omissions(evidence, used, covered, set(importance) | required, zh, required)
    review = dict(method="same_context", origin="后台语义审查",
                  coverage_note="程序核对全部证据处置与逐主张映射",
                  fidelity_note="独立审查来源、数值、逻辑与摘要支持；关键或争议问题追加复核", unresolved=[])
    try:
        candidate, markdown = synthesize.complete_draft(revision, evidence, task, dict(review), body, markdown, used)
        candidate["references"] = references.reference_rows(candidate, evidence, books)
        synthesize.validate_candidate(candidate, synthesize.parse_document(markdown, zh=zh),
                                      evidence, task, body_only=section_title is not None)
    except (ValueError, KeyError, TypeError) as exc:
        defect = locate_defect(exc, revision, task, body=body,
                               abstract=isinstance(exc, synthesize.InvalidAbstract))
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
    if path.is_file():
        response = common.load_record(path)
        workflow.note_reused(generate)
        return response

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

    error = validation_feedback
    for _ in range(3):
        try:
            response = generate(instructions, dict(payload, validation_feedback=error))
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except host.InvalidModelOutput as exc:
            error = collaboration.feedback(exc)
            continue
        try:
            shape(response)
        except (ValueError, KeyError, TypeError) as exc:
            save_rejected(checkpoint, "draft", response, exc)
            error = collaboration.feedback(exc)
            continue
        common.save_record(path, response)
        return response
    raise ValueError("综合草稿校验失败：" + error)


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


def build_unit(generate, checkpoint, task, evidence, books, instructions, payload, *, section_title,
               section_number=None, max_repairs=synthesis_contracts_mod.SYNTHESIS_MAX_REPAIRS):
    """Draft and validate within the shared repair bound, redrafting an empty section at most once."""
    expected = {"blocks": "list"}
    draft = stored_draft(generate, checkpoint, instructions, payload, expected)
    importance, limitations = None, []
    redrafted = False
    tried = set()
    for attempt in range(max_repairs + 1):
        try:
            candidate, markdown, normalized, importance, limitations = validate_draft(
                draft, evidence, task, books, section_title=section_title, section_number=section_number,
                importance=importance, limitations=limitations,
                allow_open_omissions=attempt == max_repairs)
            return dict(candidate=candidate, markdown=markdown, draft=normalized,
                        importance=importance, limitations=limitations)
        except EmptySectionDraft as exc:
            if redrafted:
                raise EmptySectionDraft(exc.section, exc.missing, redrafted=True) from exc
            if attempt or not max_repairs:
                raise
            draft = stored_draft(generate, checkpoint, instructions, payload, expected,
                                 validation_feedback=str(exc))
            redrafted = True
        except SynthesisDefect as exc:
            if attempt == max_repairs or (not exc.blocks and not exc.missing):
                raise
            try:
                draft = repair_mod.targeted_repair(generate, checkpoint, draft, exc, evidence, task,
                                        section_title=section_title,
                                        attempt=attempt, tried=tried)
            except ValueError:
                if exc.blocks:
                    raise
                # A missing-only repair that cannot produce a usable patch is disclosed, not hidden.
                candidate, markdown, normalized, importance, limitations = validate_draft(
                    draft, evidence, task, books, section_title=section_title, section_number=section_number,
                    importance=importance, limitations=limitations, allow_open_omissions=True)
                return dict(candidate=candidate, markdown=markdown, draft=normalized,
                            importance=importance, limitations=limitations)
    raise AssertionError("unreachable")


def draft_section(task, evidence, books, instructions, payload, generate, checkpoint, *, section_title,
                  section_number):
    """Validate a section before the merged review."""
    if context := context_mod.synthesis_source_context(evidence, books):
        payload = dict(payload, source_context=context)
        instructions += "\n" + synthesis_contracts_mod.SOURCE_CONTEXT_RULE
    unit = build_unit(generate, checkpoint, task, evidence, books, instructions, payload,
                      section_title=section_title, section_number=section_number)
    return unit["candidate"], unit["markdown"], unit["draft"]
