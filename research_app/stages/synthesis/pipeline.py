"""Synthesis pipeline: sectioned synthesis, the synthesis job and publication."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from itertools import product
import re

from research_core import common
from research_core import information
from research_core import increments
from research_core import document
from research_core.document.review import paragraph_positions, without_review_locations, without_review_partition
from research_core.document.syntax import DUPLICATE_PREFIX
from research_app import calls, host, projects, references
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, plan as plan_mod, draft as draft_mod
from research_app.stages.synthesis import patch as patch_mod, repair as repair_mod, review as review_mod
from research_app.stages.synthesis import deduplicate as deduplicate_mod
from research_app.stages.synthesis import wire as wire_mod


def previous_section(index, *, previous_large, previous_receipt):
    name = previous_receipt["section_paths"][index]
    if not re.fullmatch(rf"section-{index}(?:-repair-[12])?\.json", name):
        raise ValueError("无效分节修订记录路径")
    prior = common.load_record(previous_large / name)["result"]
    if common.key(prior) != previous_receipt["section_hashes"][index]:
        raise ValueError("原分节断点与已验收候选稿不一致")
    return prior


@dataclass(frozen=True)
class Revision:
    """The accepted candidate a feedback run revises: its receipt, paragraph mapping and affected section.

    moved_out maps a section to the evidence IDs the affected section took over from it.
    """
    receipt: dict
    mapping: dict
    affected: int
    moved_out: dict


def build_section(item, generate, prior=None, *, ctx, outline, revision):
    books, evidence, ids, instructions, payload, root, task = (
        ctx.books, ctx.evidence, ctx.ids, ctx.instructions, ctx.payload, ctx.root, ctx.task)
    previous_large = ctx.previous_large
    previous_receipt = revision.receipt if revision else None
    previous_mapping = revision.mapping if revision else {}
    affected = revision.affected if revision else None
    index, section = item
    subset = {ids[i]: evidence[ids[i]] for i in section["items"]}
    section_path = root / f"section-{index}.json"
    section_payload = {key: payload[key] for key in ("task", "scope")}
    section_payload.update(evidence=subset, feedback=[], section=section["title"],
                           outline=list(dict.fromkeys(row["title"] for row in outline["sections"])))
    if necessary := context_mod.source_necessary_context(evidence, subset):
        section_payload['necessary_source_context'] = necessary
    if prior:
        section_payload.update(prior_headings=prior["headings"],
                               prior_statements=prior["statements"])
    if paragraphs := context_mod.source_paragraphs(evidence, {row["source"] + "#" + row["location"]
                                                  for row in subset.values()}):
        section_payload["paragraphs"] = paragraphs
    section_payload.update(context_mod.restricted_context(payload, subset))
    section_instructions = instructions + (
        "\nWrite only the assigned section body. Its title is supplied by the host; omit title and abstract. "
        "Use at most two levels of subordinate headings (level 2 or 3). "
        "Use brief topic phrases for headings and put the main finding in the first cited body sentence. "
        "Start a paragraph for each distinct argument. Write each evidence-backed claim as one concise sentence. "
        "Account for all and only the supplied section evidence. Preserve the precise uncertainty of every "
        "limitation: if evidence does not establish whether the requested scope applies at all, do not "
        "narrow this to whether its entire scope is covered. Preserve source time relationships.")
    if necessary:
        section_instructions += ("\nThe supplied necessary_source_context contains selected source text assigned "
                                 "to other sections. Use it to interpret this section's evidence, including table "
                                 "notes; do not treat it as a section evidence ID or claim it is missing.")
    if prior:
        section_instructions += (
            "\nEarlier parts of the same section already used the supplied prior_headings and stated the supplied "
            "prior_statements. Write a distinct subtheme: do not repeat or paraphrase those headings, and do not "
            "restate those facts.")
    restore = None
    lost = revision.moved_out.get(index, set()) if revision else set()
    rewrite = affected == index
    if lost and not rewrite:
        # A section that lost evidence is rewritten only when its accepted draft still relies on it.
        prior_result = previous_section(index, previous_large=previous_large, previous_receipt=previous_receipt)
        cited = {eid for block in prior_result["draft"]["blocks"] for eid in draft_mod.block_evidence(block)}
        borrowed = set(prior_result.get("borrowed_evidence", ())) \
            & context_mod.source_necessary_evidence(evidence, subset).keys()
        rewrite = bool(cited - subset.keys() - borrowed)
    if rewrite:
        previous = previous_section(index, previous_large=previous_large, previous_receipt=previous_receipt)["draft"]
        # Every other section is inherited unchanged, so the sentences it keeps for deleted repeats still stand.
        restore = partial(patch_mod.restore_duplicates, previous, patch_mod.duplicate_places(
            {number: previous_section(number, previous_large=previous_large, previous_receipt=previous_receipt)["draft"]
             for number in range(len(outline["sections"])) if number != index}))
        # The records of deleted repeats are the program's: the rewrite gets them back while it is validated.
        section_payload["previous_candidate"] = patch_mod.without_covers(
            {key: value for key, value in previous.items() if key != "duplicate_evidence"})
        if affected == index:
            section_payload["feedback"] = [dict(payload["feedback"][-1],
                paragraph=previous_mapping[payload["feedback"][-1]["paragraph"]]["paragraph"])]
        else:
            # Their IDs are no longer this section's, so the facts are named in words.
            section_payload["moved_out"] = [evidence[eid]["summary"] for eid in sorted(lost)]
            section_instructions += ("\nThe researcher's revision moved the facts in moved_out, with their evidence, "
                                     "to another section. Revise previous_candidate only where it states or relies on "
                                     "them; keep every other sentence and citation unchanged.")
    identity = common.key(["structured-section-1", collaboration.execution_key(generate), section_instructions,
                           section_payload, books])
    cached = section_path.is_file()
    if ctx.committed and not (cached and common.load_record(section_path)["identity"] == identity):
        raise collaboration.CheckpointCorrupt(UNRECORDED)
    inherited = not cached and revision is not None and not rewrite
    if cached:
        record = common.load_record(section_path)
        if record["identity"] != identity:
            # The section context (for example the prior headings of a capacity split) changed;
            # rebuild this section instead of reusing a checkpoint from different input.
            cached = False
            inherited = revision is not None and not rewrite
    if cached:
        # Same-run split context and reviews need the original draft.
        # A later revision run inherits the accepted result instead.
        result = record.get("initial", record["result"])
    elif inherited:
        result = previous_section(index, previous_large=previous_large, previous_receipt=previous_receipt)
    else:
        candidate, markdown, draft = draft_mod.draft_section(task, subset, books, section_instructions,
            context_mod.unit_scoped(section_payload, subset), generate, root / f"review-{index}",
            section_title=section["title"], section_number=index + 1, restore=restore)
        result = dict(candidate=candidate, draft=draft)
    if cached or inherited:
        borrowed = set(result.get('borrowed_evidence', ()))
        permitted = context_mod.source_necessary_evidence(evidence, subset)
        if borrowed - permitted.keys():
            raise ValueError('已保存分节借用的证据不属于同源必要上下文')
        subset.update({eid: permitted[eid] for eid in borrowed})
        if inherited and lost:
            # The draft's bookkeeping follows the evidence to its new section; its blocks stay as accepted.
            draft = result["draft"]
            result = dict(result, draft=dict(draft,
                important_evidence=[eid for eid in draft["important_evidence"] if eid in subset],
                omissions={eid: reason for eid, reason in draft["omissions"].items() if eid in subset}))
        candidate, markdown = document.compile_draft(result["draft"], subset, task,
                                                        result["candidate"]["review"], max_heading_level=3)
        candidate["references"] = references.reference_rows(candidate, subset, books)
        if cached and candidate != result["candidate"]:
            raise ValueError("分节结构化内容与已验收证据映射不一致")
        document.validate_candidate(candidate, document.parse_document(markdown,
            zh=task["language"].lower().startswith("zh")), subset, task, body_only=True)
        calls.note_reused(generate)
        if inherited:
            result = dict(result, candidate=candidate)
    if not cached:
        common.save_record(section_path, dict(identity=identity, result=result), overwrite=section_path.is_file())
    return result


def build_group(group, generate, *, ctx, outline, revision):
    built, prior = [], {"headings": [], "statements": []}
    for item in group:
        result = build_section(item, generate, prior, ctx=ctx, outline=outline, revision=revision)
        built.append(result)
        prior["headings"].extend(block["text"] for block in result["draft"]["blocks"]
                                 if block.get("kind") == "heading")
        prior["statements"].extend(unit["statement"] for unit in result["candidate"]["units"])
    return built


def merged_validation(ctx, candidate_sections, outline):
    evidence, task = ctx.evidence, ctx.task
    draft, dispositions, mapping, summaries = plan_mod.assemble_sections(outline, candidate_sections, evidence)
    try:
        body, markdown, _ = document.compile_body(draft, evidence, task)
    except ValueError as exc:
        raise draft_mod.locate_defect(exc, draft, task) from exc
    return draft, dispositions, mapping, summaries, body, markdown


def revalidated(ctx, draft, section, *, title):
    """Validate a repaired section draft against its own evidence and return it as a section record.

    The repair must keep the important evidence the section's accepted body includes.
    """
    part = section["draft"]
    subset = {eid: ctx.evidence[eid] for eid in section["candidate"]["dispositions"]}
    permitted = context_mod.source_necessary_evidence(ctx.evidence, subset)
    cited = {eid for block in draft['blocks'] for eid in draft_mod.block_evidence(block)}
    foreign = cited - subset.keys()
    if foreign - permitted.keys():
        raise ValueError('分节修订引用超出同源必要证据')
    subset.update({eid: permitted[eid] for eid in foreign})
    candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
        draft, subset, ctx.task, ctx.books, section_title=title,
        retained=context_mod.retained_evidence(section["candidate"]), importance=part.get("important_evidence"),
        limitations=part.get("limitations", []), allow_open_omissions=True)
    return dict(candidate=candidate, markdown=markdown, draft=normalized,
                borrowed_evidence=sorted(set(section.get('borrowed_evidence', ())) | foreign))



def merge_with_repairs(ctx, candidate_sections, outline, review_notes):
    return candidate_sections, merged_validation(ctx, candidate_sections, outline)


def save_sections(ctx, sections):
    if ctx.committed:
        return
    root = ctx.root
    for index, section in enumerate(sections):
        path = root / f"section-{index}.json"
        if path.is_file():
            record = common.load_record(path)
            if record["result"] != section:
                record.setdefault("initial", record["result"])
                common.save_record(path, dict(record, result=section), overwrite=True)


def finding_note(issue, target):
    note = collaboration.open_note(dict(issue, target=target))
    ids = [eid for eid in issue.get("evidence_ids", []) if eid not in note]
    return note + ("。涉及证据：" + "、".join(ids) if ids else "")


def assembled_section_locations(parsed, mapping, zh):
    """Map synthesis partitions to the top-level headings visible in the compiled draft."""
    locations = {}
    current = None
    ordinal = 0
    for kind, row in parsed["order"]:
        if kind == "heading" and row["level"] == 2:
            ordinal += 1
            title = row["title"].partition("、")[2] if zh else row["title"]
            current = ordinal, title
        elif kind == "block" and row in mapping and current is not None:
            locations.setdefault(mapping[row]["section"], current)
    return locations


def finding_paragraphs(issue, sections, task):
    section = sections[issue["sections"][0]]["draft"]
    return [i for i, block in enumerate(document.paragraph_blocks(section, task), 1)
            if block == issue.get("block")]


def finding_position(paragraphs, issue):
    if not paragraphs:
        return ""
    position = "第" + "、".join(map(str, paragraphs)) + "段"
    if len(paragraphs) == 1 and issue.get("claim") is not None:
        position += f"第{issue['claim'] + 1}句"
    return position


def assembled_paragraphs(issue, *, sections, mapping, task):
    """Paragraph numbers in the assembled article of the block the issue locates."""
    local = {f"P{i:03}" for i in finding_paragraphs(issue, sections, task)}
    return [int(pid[1:]) for pid, row in mapping.items()
            if row["section"] == issue["sections"][0] and row["paragraph"] in local]


def duplicate_reasons(dispositions, *, sections, mapping, task, locations, zh):
    """Name where the sentence kept for each deleted repeat stands; without one left, the evidence is unwritten."""
    places = patch_mod.duplicate_places({index: section["draft"] for index, section in enumerate(sections)})
    reasons = {}
    for eid, decision in dispositions.items():
        if decision["status"] != "omitted" or not decision["reason"].startswith(DUPLICATE_PREFIX[zh]):
            continue
        if eid not in places:
            reasons[eid] = synthesis_contracts_mod.OMISSION_UNWRITTEN[zh]
            continue
        index, block, claim = places[eid]
        ordinal, title = locations[index]
        paragraphs = assembled_paragraphs(dict(sections=[index], block=block), sections=sections,
                                          mapping=mapping, task=task)
        if zh:
            position = finding_position(paragraphs, dict(claim=claim)) + ("附注" if claim is None else "")
            where = f"「{title}」（第{ordinal}节{position}）重复。"
        else:
            sentence = "note" if claim is None else f"sentence {claim + 1}"
            where = (f"section {ordinal} “{title}”, paragraph {', '.join(map(str, paragraphs))}, {sentence}.")
        reasons[eid] = DUPLICATE_PREFIX[zh] + where
    return reasons


def reader_finding(issue, *, sections, mapping, task, locations):
    primary, *others = issue["sections"]
    paragraphs = assembled_paragraphs(issue, sections=sections, mapping=mapping, task=task)
    targets = {}
    for index in (primary, *others):
        if location := locations.get(index):
            ordinal, title = location
            position = finding_position(paragraphs, issue) if index == primary else ""
            targets.setdefault(location, f"「{title}」（第{ordinal}节{position}）")
    if any(index not in locations for index in issue["sections"]):
        targets[None] = "涉及未成段的内容"
    return finding_note(issue, "、".join(targets.values()))


def legacy_finding(issue, *, sections, summaries, mapping, task, version):
    """Reconstruct the note text used by receipts written before assembled heading numbering."""
    indices = issue["sections"]
    primary = indices[0]
    local = finding_paragraphs(issue, sections, task)
    if version == "local":
        titles = "、".join(f"「{sections[index]['draft']['title']}」" for index in indices)
        return finding_note(issue, titles + finding_position(local, issue))
    if version == "partition":
        local_ids = {f"P{i:03}" for i in local}
        paragraphs = [int(pid[1:]) for pid, row in mapping.items()
                      if row["section"] == primary and row["paragraph"] in local_ids]
        titles = "、".join(f"「{summaries[index]['title']}」（第{index + 1}节"
                          + (finding_position(paragraphs, issue) if index == primary else "") + "）"
                          for index in indices)
        return finding_note(issue, titles)
    return re.sub(r"第(\d+)节", lambda m: f"第{int(m[1]) + 1}节"
                  if int(m[1]) < len(summaries) else m[0], collaboration.open_note(issue))


def semantic_defect(index, *, issues, located):
    messages, sentences = {}, {}
    for number in located[index]:
        issue = issues[number]
        detail = issue["problem"] + (f"（依据证据：{', '.join(issue['evidence_ids'])}）" if issue.get("evidence_ids") else "")
        if issue.get("suggestion"):
            detail += "建议：" + issue["suggestion"]
        messages.setdefault(issue["block"], []).append(detail)
        sentences.setdefault(issue["block"], {})[issue.get("claim")] = dict(claim=issue.get("claim"))
    return draft_mod.SynthesisDefect("AI semantic review findings", blocks=messages,
                           sentences={block: list(rows.values()) for block, rows in sentences.items()})


def generate_repair(index, *, ctx, issues, located, outline, sections):
    evidence, generate, root, task = ctx.evidence, ctx.generate, ctx.root, ctx.task
    # Each repair reads only the audited drafts, so the calls are independent. A failed call is
    # returned, not raised, and handled in section order below exactly as a serial run would.
    section, title = sections[index], outline["sections"][index]["title"]
    subset = {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
    permitted = context_mod.source_necessary_evidence(evidence, subset)
    named = set()
    for number in located[index]:
        issue = issues[number]
        block = issue.get('block')
        if type(block) is int and 0 <= block < len(section['draft']['blocks']):
            sources = {evidence[eid]['source'] for eid in draft_mod.block_evidence(section['draft']['blocks'][block])
                       if eid in evidence}
            named.update(eid for eid in issue.get('evidence_ids', [])
                         if eid in permitted and permitted[eid]['source'] in sources)
    subset.update({eid: permitted[eid] for eid in named})
    context_ids = {eid for number in located[index] for eid in issues[number].get('evidence_ids', [])} - subset.keys()
    support_context = {eid: context_mod.synthesis_evidence_view(evidence[eid]) for eid in context_ids}
    try:
        repaired = repair_mod.targeted_repair(
            generate, root / f"semantic-repair-{index}", section["draft"],
            semantic_defect(index, issues=issues, located=located), subset, task, section_title=title, attempt=0,
            advisory=True, support_context=support_context, migration=True,
            additional_evidence={eid for number in located[index] for eid in issues[number].get("evidence_ids", [])})
    except ValueError as exc:
        return exc
    return repaired


def check_abstract(result, *, ctx, abstract_repairs, included, units, latest=None):
    evidence, generate, root, zh = ctx.evidence, ctx.generate, ctx.root, ctx.zh
    raw = deepcopy(result)
    if latest is not None:
        latest[:] = [raw]
    try:
        document.draft_fields(result, ("abstract",), label="global abstract")
        repair_mod.abstract_claim_errors(result["abstract"], evidence, included, zh, units)
    except ValueError as error:
        failure = error
    else:
        return
    # A rejected abstract gets one sentence-level patch with the evidence that holds the reported number.
    if abstract_repairs[0]:
        abstract_repairs[0] -= 1
        patched = repair_mod.repair_global_abstract(generate, root, result["abstract"], evidence, included, zh, units)
        if patched is not None:
            try:
                repair_mod.abstract_claim_errors(patched, evidence, included, zh, units)
            except ValueError as again:
                failure = again
            else:
                result["abstract"] = patched
                return
    draft_mod.save_rejected(root, "abstract", raw, failure)
    raise host.InvalidModelOutput(str(failure)) from failure


def revision_of(ctx):
    """Load the accepted candidate a feedback run revises; None for a fresh synthesis."""
    payload = ctx.payload
    if "previous_candidate" not in payload:
        return None
    receipt = common.load_record(projects.require_synthesis_mapping(ctx.previous_large))
    if receipt["draft_hash"] != common.key(payload["previous_candidate"]):
        raise ValueError("原分节映射与已选定的候选稿不一致")
    mapping = receipt["paragraphs"]
    feedback = payload["feedback"][-1]
    if feedback["paragraph"] not in mapping:
        raise ValueError("待修订段落不存在于原分节映射")
    affected = mapping[feedback["paragraph"]]["section"]
    previous_outline = common.load_record(ctx.previous_large / "outline.json")
    outline_path = ctx.root / "outline.json"
    if not outline_path.exists():
        common.save_record(outline_path, plan_mod.revision_outline(ctx, previous_outline, affected))
    moved_out = {number: {ctx.ids[i] for i in set(before["items"]) - set(after["items"])}
                 for number, (before, after) in enumerate(zip(
                     previous_outline["sections"], common.load_record(outline_path)["sections"], strict=True))
                 if set(before["items"]) - set(after["items"])}
    return Revision(receipt=receipt, mapping=mapping, affected=affected, moved_out=moved_out)


def build_sections(ctx, outline, revision):
    """Write every section; sections sharing a title form a group that is written serially, groups in parallel."""
    groups = []
    for item in enumerate(outline["sections"]):
        if groups and groups[-1][-1][1]["title"] == item[1]["title"]:
            groups[-1].append(item)
        else:
            groups.append([item])
    return [section for group in calls.fan_out(groups, partial(build_group, ctx=ctx, outline=outline, revision=revision), ctx.generate)
            for section in group]


def review_and_merge(ctx, outline, sections):
    """Advisory review of the sections, then the merged program validation with bounded heading repairs.

    Returns the sections, the merged document, the process notes and the AI opinions left open.
    """
    before_review = deepcopy(sections)
    sections, review_notes, review_opinions, review_material, duplicates = review_mod.review_sections(ctx, sections)
    reverted = []
    for index, section in enumerate(sections):
        allowed = set(section["candidate"]["dispositions"])
        cited = {eid for block in section["draft"]["blocks"] for eid in draft_mod.block_evidence(block)}
        if cited - allowed:
            original = before_review[index]
            original_allowed = set(original["candidate"]["dispositions"])
            original_cited = {eid for block in original["draft"]["blocks"] for eid in draft_mod.block_evidence(block)}
            if original_cited - original_allowed:
                raise ValueError("分节草稿引用了本节证据集之外的证据："
                                 + ", ".join(sorted(original_cited - original_allowed)[:5]))
            sections[index] = original
            reverted.append(index)
    if reverted:
        review_opinions = review_material
        review_notes.append("复核修订引用了本节证据集之外的证据，已保留复核前原稿："
                            + ", ".join(map(str, reverted)))
    try:
        sections, merged = merge_with_repairs(ctx, sections, outline, review_notes)
    except (host.ModelTransportError, host.OutputTruncated):
        raise
    except ValueError as exc:
        if sections == before_review:
            raise
        # Advisory review revisions must not break final program validation. Keep the
        # pre-review sections that already passed their own program checks and revalidate.
        sections = before_review
        review_opinions = review_material
        reason = exc.diagnostic(300) if isinstance(exc, draft_mod.SynthesisDefect) else str(exc)[:300]
        review_notes.append("复核修订引入终稿程序校验失败，已保留复核前原稿：" + reason)
        sections, merged = merge_with_repairs(ctx, sections, outline, review_notes)
    return sections, merged, review_notes, review_opinions, duplicates


def global_audit(ctx, outline, sections, merged):
    """One AI audit of the merged body. Returns its findings and the receipt key of the checkpoint."""
    task, evidence, payload, generate, root = ctx.task, ctx.evidence, ctx.payload, ctx.generate, ctx.root
    _, dispositions, _, summaries, _, _ = merged
    global_prompt = synthesis_contracts_mod.GLOBAL_AUDIT_PROMPT

    cited_ids = {eid for section in sections for block in section["draft"]["blocks"] for eid in draft_mod.block_evidence(block)}
    global_payload = dict(
        task=task, scope=payload["scope"], title=outline["title"], sections=summaries,
        evidence=context_mod.global_audit_evidence(evidence, cited_ids),
        omitted=[dict(id=eid, summary=evidence[eid]["summary"], decision=decision)
                 for eid, decision in dispositions.items() if decision["status"] == "omitted"])
    for key in ("verification", "increments", "source_context"):
        if payload.get(key):
            global_payload[key] = payload[key]
    issue_path = root / "global-issues.json"
    identity = common.key([global_prompt, global_payload, collaboration.execution_key(generate),
                           wire_mod.REVIEW_EVIDENCE_PROTOCOL])
    def validate_global(result):
        common.fields(result, ("issues",), label="global body audit")
        issues = result["issues"]
        for issue in issues:
            common.fields(issue, ("sections", "problem", "type"),
                          ("block", "claim", "evidence_ids", "suggestion", "other"), label="global section issue")
            indices = issue["sections"]
            if (not isinstance(indices, list) or not indices
                    or any(type(i) is not int or not 0 <= i < len(sections) for i in indices)
                    or len(set(indices)) != len(indices) or not common.nonempty(issue["problem"])):
                raise ValueError("全局问题必须定位到有效分节")
            block, claim = issue.get("block"), issue.get("claim")
            if block is not None and type(block) is not int:
                raise ValueError("全局问题的 block 必须是整数块序号或 null")
            if block is not None and not 0 <= block < len(sections[indices[0]]["draft"]["blocks"]):
                # block only locates the finding; one outside sections[0] leaves it unlocated, not lost.
                issue["block"] = None
            if claim is not None and type(claim) is not int:
                raise ValueError("全局问题的 claim 必须是整数句子序号或 null")
            if issue.get("block") is not None:
                slots = patch_mod.claim_slots(sections[indices[0]]["draft"]["blocks"][block])
                if claim is not None and (not slots or not 0 <= claim < len(slots)):
                    issue["block"] = issue["claim"] = None
            if issue.get("type", "other") not in synthesis_contracts_mod.SEMANTIC_ISSUE_TYPES:
                raise ValueError("全局问题类型无效")
            if issue.get('type') == 'repeated_fact':
                other = issue.get('other')
                drafts = {index: section['draft'] for index, section in enumerate(sections)}
                first = (indices[0], issue.get('block'), issue.get('claim'))
                if (not isinstance(other, dict) or set(other) != {'section', 'block', 'claim'}
                        or any(type(other[key]) is not int for key in ('section', 'block'))
                        or other['claim'] is not None and type(other['claim']) is not int
                        or patch_mod.sentence_at(drafts, first) is None
                        or patch_mod.sentence_at(drafts, (other['section'], other['block'], other['claim'])) is None
                        or first == (other['section'], other['block'], other['claim'])):
                    raise ValueError('重复意见必须提供两处不同的有效原文位置')
            if (not isinstance(issue.get("evidence_ids", []), list)
                    or any(eid not in evidence for eid in issue.get("evidence_ids", []))
                    or not isinstance(issue.get("suggestion", ""), str)):
                raise ValueError("全局问题的 evidence_ids 必须是已提供的证据 ID，suggestion 必须是字符串")
        return issues

    def read_global(record):
        if record["identity"] != identity:
            raise ValueError("全局审查断点与当前分节不一致")
        return record["issues"]

    def audit_global():
        try:
            _, found = calls.checked_call(
                generate, global_prompt, global_payload, validate_global, attempts=3, error_prefix="全局正文审查校验失败：",
                reject=lambda response, exc: draft_mod.save_rejected(root, "global-audit", response, exc))
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except ValueError as exc:
            # Not saved: a failed audit is not a result.
            return None, [dict(sections=[0], problem="全局审查输出未通过格式校验，待研究者复核：" + str(exc)[:300])]
        return dict(identity=identity, issues=found), found

    if issue_path.is_file() and common.load_record(issue_path).get("identity") != identity:
        record, issues = audit_global()
        if record is not None:
            common.save_record(issue_path, record, overwrite=True)
    else:
        issues = calls.cached(issue_path, audit_global, read=read_global, reused=generate)
    return issues, common.key(dict(identity=identity, issues=issues))


def record_duplicates(ctx, outline, sections, judged, uncertain, positions=None):
    """Record suspected numeric duplicates without changing the draft."""
    drafts = {index: section["draft"] for index, section in enumerate(sections)}
    titles = {index: row["title"] for index, row in enumerate(outline["sections"])}
    recorded = {}
    for row in deduplicate_mod.deduplicate(ctx, drafts, titles, judged):
        a, b = row['first'], row['second']
        label = ('模型判为重复' if row['verdict'] == 'redundant' else
                 '模型判为部分重复' if row['verdict'] == 'partial' else '拿不准')
        reason = ('证据超出单次判断容量，未送交 AI' if row['verdict'] == 'oversized' else
                  'AI 未返回判断' if row['verdict'] is None else 'AI 无法确定' if row['verdict'] == 'uncertain' else '')
        def source(unit):
            notes = ''.join(f"；附注：{note}" for note in (unit['note'], unit['block_note']) if note)
            section, number, _ = unit['place']
            where = patch_mod.place_name(drafts[section]['blocks'][number], unit['place'], positions, ctx.task)
            return f"{unit['title']} {where}：{unit['text']}{notes}"
        uncertain.append(f"{label}：{source(a)}；{source(b)}；"
                         f"相同数值：{'、'.join(row['numbers'])}；{reason}")
        recorded[frozenset((a['place'], b['place']))] = len(uncertain) - 1
    return recorded


def record_notices(ctx, outline, sections, merged, judged, duplicates):
    """Write the numeric duplicate checklist for the final sections, without changing the draft."""
    uncertain = []
    # Places are named as the review page counts them, in the merged body that is about to be compiled.
    positions = paragraph_positions(document.parse_document(merged[5], zh=ctx.zh),
                                    plan_mod.assemble_sections(outline, sections, ctx.evidence)[2],
                                    dict(enumerate(sections)), ctx.task)
    # Review and revision can change sentences: only pairs not judged before are asked about.
    recorded = record_duplicates(ctx, outline, sections, judged, uncertain, positions)
    def judge_changed(units):
        prompt = ('Judge whether the two supplied current draft units repeat the same assertion. Return only '
                  '{"verdicts":[{"pair":1,"verdict":"redundant"}]}; verdict is redundant, analysis, '
                  'partial, different, or uncertain. Mark partial when a fact repeats but either unit has unique '
                  'fields. Use each unit’s cited evidence to distinguish scopes and preserve substantive analysis.')
        return deduplicate_mod.judge(ctx, units, [(0, 1)], prompt=prompt)[0]
    for finding in duplicates:
        notice = review_mod.final_duplicate_notice(sections, finding, ctx.evidence, judge_changed,
                                                   positions, ctx.task)
        if notice:
            pair = frozenset((place['section'], place['block'], place.get('claim')) for place in finding['places'])
            if pair in recorded and not notice.startswith('原审查位置已变化或失效'):
                uncertain[recorded[pair]] += '；' + notice
            else:
                uncertain.append(notice)
                if not notice.startswith('原审查位置已变化或失效'):
                    recorded[pair] = len(uncertain) - 1
    common.save_record(ctx.root / "numeric-duplicate-notices.json", dict(notes=list(dict.fromkeys(uncertain))),
                       overwrite=True)


def verify_global_repairs(ctx, index, before, after, issues, numbers):
    """A changed location is not a resolution; assess each finding against both drafts and evidence."""
    relevant = {str(number): issues[number] for number in numbers}
    ids = {eid for issue in relevant.values() for eid in issue.get("evidence_ids", [])}
    ids.update(eid for draft in (before, after) for block in draft["blocks"]
               for eid in draft_mod.block_evidence(block))
    payload = dict(task=ctx.task, issues=relevant, before=before["blocks"], after=after["blocks"],
                   evidence={eid: context_mod.synthesis_evidence_view(ctx.evidence[eid])
                             for eid in sorted(ids) if eid in ctx.evidence})
    necessary = context_mod.source_necessary_evidence(ctx.evidence, payload['evidence'])
    if necessary:
        payload['necessary_source_evidence'] = {eid: context_mod.synthesis_evidence_view(row)
                                                for eid, row in necessary.items()}
    prompt = ("Verify each global review finding against the before and after section and supplied source evidence. "
              "A changed location alone does not resolve a finding. Check that supported substantive information "
              "was preserved or correctly removed, including information moved to other blocks, and that scope and "
              "period relationships remain supported. Return only {\"checks\":{\"issue_id\":"
              "{\"status\":\"resolved|unresolved\",\"reason\":\"source-based reason\"}}}. "
              "Omitted findings remain unresolved; do not infer a resolution.")
    identity = common.key(["global-repair-verification-1", prompt, payload, collaboration.execution_key(ctx.generate)])
    path = ctx.root / "global-repair-verification" / (identity + ".json")
    def check(result):
        common.fields(result, ("checks",), label="global repair verification")
        checks = result["checks"]
        if not isinstance(checks, dict) or not checks.keys() <= relevant.keys():
            raise ValueError("verification checks must name supplied issues")
        for row in checks.values():
            common.fields(row, ("status", "reason"), label="global repair check")
            if row["status"] not in ("resolved", "unresolved") or not common.nonempty(row["reason"]):
                raise ValueError("verification requires status and reason")
        return checks
    def run():
        try:
            result, checks = calls.checked_call(ctx.generate, prompt, payload, check, attempts=2,
                                                error_prefix="Global repair verification failed: ")
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except ValueError:
            return None, {}
        return dict(identity=identity, result=result), checks
    def read(record):
        if record["identity"] != identity:
            raise ValueError("Global repair verification checkpoint mismatch")
        return check(record["result"])
    checks = calls.cached(path, run, read=read, reused=ctx.generate)
    return {int(key) for key, row in checks.items() if row["status"] == "resolved"}


def apply_audit(ctx, outline, sections, merged, issues, review_notes):
    """Repair the located findings section by section; each repair must pass every program check or is dropped.

    Returns the sections, the merged document and the numbers of the findings the repair resolved.
    """
    root = ctx.root
    # Located AI findings go to the existing bounded targeted repair; the repaired section must pass every
    # program check (section and merged) or the original stays. Findings left unrepaired are disclosed.
    located = {}
    for number, issue in enumerate(issues):
        block = issue.get('block')
        note_target = (block is not None and issue.get('claim') is None
                       and sections[issue['sections'][0]]['draft']['blocks'][block].get('kind') == 'table'
                       and 'note' in sections[issue['sections'][0]]['draft']['blocks'][block])
        if issue.get("type") != "repeated_fact" and block is not None and (issue.get("claim") is not None or note_target):
            located.setdefault(issue["sections"][0], []).append(number)
    resolved = set()
    # Each located finding funds one attempt. Batch findings in the same section into a single call.
    repair_indices = list(located)

    with ThreadPoolExecutor(max_workers=calls.model_call_slots()) as pool:
        generated = list(pool.map(partial(generate_repair, ctx=ctx, issues=issues, located=located, outline=outline, sections=sections), repair_indices))
    for index, outcome in zip(repair_indices, generated):
        section, title = sections[index], outline["sections"][index]["title"]
        part = section["draft"]
        diagnostic_section = index
        try:
            if isinstance(outcome, ValueError):
                raise outcome
            repaired = outcome
            updated = revalidated(ctx, repaired, section, title=title)
            diagnostic_section = None
            if updated["draft"]["blocks"] != part["blocks"]:
                trial = list(sections)
                trial[index] = updated
                merged = merged_validation(ctx, trial, outline)
                sections = trial
            else:
                raise ValueError("定向修改未改动任何正文块")
        except ValueError as exc:
            reason = (exc.diagnostic(200, section=diagnostic_section)
                      if isinstance(exc, draft_mod.SynthesisDefect) else str(exc)[:200])
            review_notes.append(f"「{title}」AI 语义审查意见的定向修改未通过程序校验，保留原稿：" + reason)
            continue
        resolved.update(verify_global_repairs(ctx, index, part, updated["draft"], issues, located[index]))
    if repair_indices:
        save_sections(ctx, sections)
    common.save_record(root / "global-resolution.json", dict(resolved=sorted(resolved)), overwrite=True)
    return sections, merged, resolved


# Raised as CheckpointCorrupt: resuming cannot change the outcome, so the researcher starts a new synthesis.
MERGE_MISMATCH = "分节合并凭据与实际稿件不一致"
UNRECORDED = "旧版综合断点缺少当时的步骤记录或回复，无法在不调用 AI 的情况下核对已提交稿件"
MERGE_FIELDS = ("paragraphs", "section_paths", "section_hashes")


def sealed_draft(ctx, seal):
    """The committed draft, or None when none was saved with its receipt.

    sealed.json is the committed state: the draft, its merge receipt and what its closing stage was written from.
    Records are checked before anything is asked or written, and an interrupted write of mapping.json is completed
    from it. The sections are final. Only a new abstract protocol rebuilds, and then only the closing stage.
    """
    path, receipt_path = ctx.root / "sealed.json", ctx.root / "mapping.json"
    if not path.is_file():
        return None
    try:
        sealed = common.load_record(path)
        saved = common.load_record(receipt_path) if receipt_path.is_file() else None
        receipt, (inputs, protocol) = sealed["receipt"], sealed["identity"]
        draft = {name: sealed[name] for name in ("candidate", "markdown")}
        closing = sealed["closing"]
        sections = [common.load_record(ctx.root / name)["result"] for name in receipt["section_paths"]]
        intact = (common.key(draft) == receipt["draft_hash"]
                  and [common.key(section) for section in sections] == receipt["section_hashes"])
        if saved != receipt:
            # Interrupted when the receipt is absent, or is still the one archived just before it was replaced.
            prior = saved and ctx.root / "mapping-revisions" / f"{saved.get('abstract_identity')}.json"
            if saved is None or prior.is_file() and common.load_record(prior) == saved:
                if not intact:
                    raise collaboration.CheckpointCorrupt("综合封存断点不完整：缺少封存凭据，且无法按封存稿核对补写")
                common.save_record(receipt_path, receipt, overwrite=True)
                saved = receipt
        same_merge = all(saved[field] == receipt[field] for field in MERGE_FIELDS)
        same_draft = saved["draft_hash"] == receipt["draft_hash"]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise collaboration.CheckpointCorrupt("综合封存断点已损坏") from exc
    if inputs != seal[0]:
        raise collaboration.CheckpointCorrupt("综合输入与已提交稿件不一致")
    rebuild = protocol != seal[1]
    if not intact or not same_merge or not (rebuild or same_draft):
        raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
    if not rebuild:
        return sealed["candidate"], sealed["markdown"]
    outline = plan_mod.synthesis_outline(replace(ctx, generate=unasked(ctx.generate)), ctx.root / "outline.json")
    return finish(ctx, outline, sections, merged_validation(ctx, sections, outline), seal=seal, **closing)


def unasked(generate):
    """The model call of a step that may only replay: a saved reply is returned, nothing is sent."""
    return calls.replay_only(generate, partial(collaboration.CheckpointCorrupt, UNRECORDED))


def records_only(ctx):
    """A draft committed before it was saved with its receipt: rebuilt from its records and saved replies only.

    Returns the context of that rebuild and the model call of its abstract.
    """
    try:
        receipt = common.load_record(ctx.root / "mapping.json")
        hashes = [common.key(common.load_record(ctx.root / name)["result"]) for name in receipt["section_paths"]]
        intact = hashes == receipt["section_hashes"]
        concluded = list((ctx.root / "abstract-review").glob(receipt.get("abstract_identity", "*") + "/receipt.json"))
    except (ValueError, KeyError, TypeError) as exc:
        raise collaboration.CheckpointCorrupt("综合封存断点已损坏") from exc
    if not intact:
        raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
    replay = unasked(ctx.generate)
    # A concluded abstract review may be redone under a new protocol; an unconcluded one can only be replayed.
    return replace(ctx, committed=True, generate=replay), ctx.generate if concluded else replay


def finish(ctx, outline, sections, merged, review_notes, review_opinions, issues, audit_key, resolved, seal):
    """Write the abstract while the limitations are checked, then compile and validate the candidate."""
    task, evidence, books, payload, generate, root, zh = (
        ctx.task, ctx.evidence, ctx.books, ctx.payload, ctx.generate, ctx.root, ctx.zh)
    _, _, _, _, body, markdown = merged
    draft, dispositions, mapping, summaries = plan_mod.assemble_sections(outline, sections, ctx.evidence)
    open_issues = [issue for number, issue in enumerate(issues)
                   if number not in resolved and issue.get('type') != 'repeated_fact']
    parsed = document.parse_document(markdown, zh=zh)
    locations = assembled_section_locations(parsed, mapping, zh)
    location_args = dict(sections=sections, mapping=mapping, task=task)
    draft["omissions"].update(duplicate_reasons(dispositions, locations=locations, zh=zh, **location_args))
    included = {eid for eid, decision in dispositions.items() if decision["status"] != "omitted"}
    abstract_payload = dict(task=task, scope=payload["scope"], title=outline["title"], sections=summaries)
    abstract_evidence = {eid: row for eid, row in evidence.items() if eid in included}
    abstract_payload['evidence'] = context_mod.source_evidence_context(abstract_evidence, included)
    abstract_repairs = [synthesis_contracts_mod.SYNTHESIS_ABSTRACT_REPAIRS]
    latest_abstract = []
    abstract_notices = []
    section_paths = [f"section-{index}.json" for index in range(len(outline["sections"]))]
    receipt = dict(paragraphs=mapping, section_paths=section_paths,
                   section_hashes=[common.key(section) for section in sections])
    receipt_path = root / "mapping.json"
    previous = common.load_record(receipt_path) if receipt_path.exists() else None
    if previous is not None:
        if {k: v for k, v in previous.items() if k not in {"draft_hash", "abstract_identity"}} != receipt:
            raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
        if "abstract_identity" not in previous:
            # Bind a legacy receipt before a new abstract checkpoint can be created.
            # Multiple completed checkpoints cannot identify which one produced it.
            completed = list((root / "abstract-review").glob("*/receipt.json"))
            if len(completed) == 1:
                identity = common.load_record(completed[0]).get("identity")
                if identity == completed[0].parent.name:
                    previous["abstract_identity"] = identity
                    common.save_record(receipt_path, previous, overwrite=True)
    # The consistency check edits only draft limitations. Open findings are already the outcome of
    # bounded review and are retained individually, even when their text repeats another finding.
    statements, context = context_mod.opinion_context(body["units"], evidence)
    # Limitations may concern selected source material omitted from the body.
    context.update(context_mod.source_evidence_context(evidence, set(evidence)))
    notes = [reader_finding(issue, locations=locations, **location_args) for issue in open_issues]
    abstract_payload['unresolved_review_findings'] = [*review_opinions, *notes]
    audit = {}
    withheld = [text for text in draft["limitations"] if text.startswith("扣下：")]
    # Unit notices are program-owned and re-derived at compilation, not judged for currency.
    editable = [text for text in draft["limitations"] if not text.startswith((document.UNIT_PREFIX[zh], "扣下："))]
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="research-limitations") as pool:
        limitations_check = pool.submit(review_mod.current_limitations, editable, statements,
                                        unasked(generate) if ctx.committed else generate,
                                        root / "limitations.json", evidence=context, retained=[*review_opinions, *notes],
                                        task=task, sections=summaries)
        try:
            result = collaboration.run(generate,
            "Synthesize global abstract from the accepted section bodies. Return only {abstract:[{text,evidence_ids}]}. "
            "Use only evidence actually supporting accepted body claims. No new facts or conclusions. "
            "If nothing was included, use []. " + synthesis_contracts_mod.ABSTRACT_CLAIMS_RULE
            + " Every abstract claim must cite at least one included evidence ID. The supplied evidence maps each "
            "ID to its source text, anchors and scope; use those records to assess and cite support. "
            + " unresolved_review_findings are body statements whose accuracy is still disputed: do not carry "
            "the disputed assertion into the abstract. Do not expand an abbreviation that the accepted body leaves "
            "abbreviated.",
            abstract_payload, stage="synthesis", checkpoint=root / "abstract-review",
            protocol=collaboration.SYNTHESIS_ABSTRACT_PROTOCOL,
            expected={"abstract": "list"}, audit=audit, validate_result=partial(check_abstract, ctx=ctx, abstract_repairs=abstract_repairs, included=included,
                                    units=body["units"], latest=latest_abstract),
            invalid_output=host.InvalidModelOutput,
            review_scope="Review only the abstract for fidelity to the accepted body, source attribution, "
                         "numerical accuracy, qualifications and exact included-evidence support. Report an abstract "
                         "sentence that repeats an assertion disputed in unresolved_review_findings or expands an "
                         "abbreviation the accepted body does not expand. "
                         "Do not revise or reopen the accepted body.")
        except collaboration.ReviewBlocked as exc:
            raw = latest_abstract[-1].get('abstract', []) if latest_abstract else []
            claims = raw if isinstance(raw, list) else []
            accepted = []
            for index, claim in enumerate(claims):
                try:
                    repair_mod.abstract_claim_errors([claim], evidence, included, zh, body["units"])
                except (ValueError, KeyError, TypeError) as error:
                    abstract_notices.append(f'扣下：摘要第 {index + 1} 句：{claim}（{error}）')
                else:
                    accepted.append(claim)
            if not accepted:
                abstract_notices.append('摘要未能生成可核验的句子，留待研究者补充。')
            abstract_notices.append(collaboration.OPEN_PREFIX + '摘要复核未完成：' + str(exc)[:300])
            result = {'abstract': accepted}
            audit['receipt_hash'] = '未完成'
    if included and not result['abstract'] and not abstract_notices:
        abstract_notices.append('摘要未能生成可核验的句子，留待研究者补充。')
    kept = [*withheld, *abstract_notices, *limitations_check.result()]
    draft["abstract"] = result["abstract"]
    other_opinions = [*review_opinions, *collaboration.open_notes(audit)]
    review = dict(method="same_context", origin="分节证据及逻辑审查；全局审查凭据 " + audit_key
                  + "；摘要审查凭据 " + audit["receipt_hash"],
                  coverage_note="全部分节逐项处置证据，汇总后程序再次核对完整覆盖",
                  fidelity_note="各节按原始证据审查，汇总阶段复核全局逻辑与摘要", unresolved=[])
    def compile_final(notes, process_notes):
        disclosures = context_mod.finding_disclosures([*notes, *other_opinions])
        final_draft = deepcopy(draft)
        final_draft["limitations"] = [*kept, *process_notes, *disclosures]
        candidate, text = document.compile_draft(final_draft, evidence, task, dict(review))
        context_mod.check_finding_disclosures(candidate["limitations"], disclosures)
        candidate["references"] = references.reference_rows(candidate, evidence, books)
        return candidate, text

    candidate, markdown = compile_final(notes, review_notes)
    identity = audit.get("identity")
    old_identity = previous.get("abstract_identity") if previous else None
    if any(value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value))
           for value in (identity, old_identity)):
        raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
    changed = bool(identity and old_identity and identity != old_identity)
    archive = root / "mapping-revisions"
    prior_version = archive / (identity + ".json") if changed else None
    check = common.load_record(prior_version) if prior_version and prior_version.exists() else (None if changed else previous)
    if check is not None:
        if (check.get("abstract_identity", identity) != identity
                or {k: v for k, v in check.items() if k not in {"draft_hash", "abstract_identity"}} != receipt):
            raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
        previous_notes = dict.fromkeys(tuple(map(strip_locations, review_notes))
                                       for strip_locations in (without_review_partition, without_review_locations))
        for process_notes, version in product(previous_notes, (None, "partition", "local", "original")):
            if check["draft_hash"] == common.key(dict(candidate=candidate, markdown=markdown)):
                break
            legacy = notes if version is None else [
                legacy_finding(issue, summaries=summaries, version=version, **location_args) for issue in open_issues]
            candidate, markdown = compile_final(legacy, process_notes)
        if check["draft_hash"] != common.key(dict(candidate=candidate, markdown=markdown)):
            raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
    document.validate_candidate(candidate, document.parse_document(markdown, zh=zh), evidence, task)
    if previous is None or changed:
        if changed:
            old_path = archive / (old_identity + ".json")
            if old_path.exists():
                if common.load_record(old_path) != previous:
                    raise collaboration.CheckpointCorrupt(MERGE_MISMATCH)
            else:
                common.save_record(old_path, previous)
        receipt["draft_hash"] = common.key(dict(candidate=candidate, markdown=markdown))
        if identity:
            receipt["abstract_identity"] = identity
    else:
        receipt = previous
    # One atomic write commits the draft with its receipt; mapping.json is then written, or restored, from it.
    closing = dict(review_notes=review_notes, review_opinions=review_opinions, issues=issues, audit_key=audit_key,
                   resolved=sorted(resolved))
    common.save_record(root / "sealed.json", dict(identity=seal, candidate=candidate, markdown=markdown,
                                                  receipt=receipt, closing=closing), overwrite=True)
    if receipt != previous:
        common.save_record(receipt_path, receipt, overwrite=changed)
    return candidate, markdown


def run(ctx):
    """Sectioned synthesis in order: outline, sections, review and merge, global audit, repairs, abstract."""
    revision = revision_of(ctx)
    seal = [common.key([ctx.payload, ctx.books, collaboration.execution_key(ctx.generate)]),
            collaboration.SYNTHESIS_ABSTRACT_PROTOCOL]
    if sealed := sealed_draft(ctx, seal):
        return sealed
    closing_ctx = ctx
    if (ctx.root / "mapping.json").is_file():
        ctx, abstract_generate = records_only(ctx)
        closing_ctx = replace(ctx, generate=abstract_generate)
    outline = plan_mod.synthesis_outline(ctx, ctx.root / "outline.json")
    sections = build_sections(ctx, outline, revision)
    judged, review_notes = {}, []
    # Duplicate notices never enter the draft: a committed run keeps the checklist it was committed with.
    if not ctx.committed:
        record_duplicates(ctx, outline, sections, judged, [])
    sections, merged, notes, review_opinions, duplicates = review_and_merge(ctx, outline, sections)
    review_notes += notes
    save_sections(ctx, sections)
    issues, audit_key = global_audit(ctx, outline, sections, merged)
    for issue in issues:
        if issue.get('type') == 'repeated_fact':
            duplicates.append(review_mod.duplicate_finding(sections, dict(issue, section=issue['sections'][0]),
                                                           ctx.evidence))
    sections, merged, resolved = apply_audit(ctx, outline, sections, merged, issues, review_notes)
    if not ctx.committed:
        record_notices(ctx, outline, sections, merged, judged, duplicates)
    save_sections(ctx, sections)
    return finish(closing_ctx, outline, sections, merged, review_notes, review_opinions, issues, audit_key, resolved,
                  seal)


def synthesis_job(folder, state, generate):
    retrieval, synth_run = state["retrieve_run"], state["synth_run"]
    snapshot, evidence = document.upstream(folder, retrieval)
    task = state["task"]
    verification = information.verification_context(folder, evidence, run=retrieval)
    delta = increments.context(folder, retrieval, evidence)
    books_hash = common.key(state["frozen_books"])
    source_context = context_mod.synthesis_source_context(evidence, state["frozen_books"])
    if not state["feedback"]:
        for row in reversed(state.get("history", [])):
            if (row["retrieve_run"] == retrieval and row["task"] == task
                    and row.get("books_hash") == books_hash):
                reused = document._reuse(folder, retrieval, row["synth_run"], task,
                                          verified=(snapshot, evidence))
                if reused["status"] in {"passed", "provisional"}:
                    state.update(synth_run=row["synth_run"], phase="published", reused_delivery=row["synth_run"])
                    return
    _, work = common.run_paths(folder, synth_run, "synthesize")
    if not work.exists():
        document.prepare_snapshot(folder, synth_run, task, snapshot, verification=verification, increment_context=delta,
                                    source_context=source_context)
    else:
        frozen = common.load_record(work / "request.json")
        verification = frozen.get("verification", {})
        delta = frozen.get("increments", {})
        if (frozen["input"] != snapshot or frozen["task"] != task
                or frozen.get("source_context", {}) != source_context):
            raise ValueError("综合所用的输入、任务或来源上下文已变化，请重新发起。")
    instructions = (
        "Synthesize all evidence under this task. Return the structured draft defined below.\n"
        + synthesis_contracts_mod.SYNTHESIS
        + "\n" + synthesis_contracts_mod.PARAGRAPH_CONTEXT_RULE)
    payload = {"task": task, "scope": snapshot["objective"], "evidence": evidence,
               "feedback": state["feedback"]}
    if paragraphs := context_mod.source_paragraphs(evidence):
        payload["paragraphs"] = paragraphs
    if source_context:
        payload["source_context"] = source_context
    if verification:
        payload["verification"] = verification
        instructions += "\nVerification records are researcher judgments, not additional source evidence. Respect scope, cite original evidence, and do not count documented same-origin records as independent corroboration."
    if delta:
        payload["increments"] = delta
        instructions += "\nIncrement assessments are advisory, not evidence. Synthesize duplicated claims once; preserve all source citations, substantive revisions and disagreements. Treat uncertain novelty or independence as uncertain. Use only supplied evidence as citation support."
    previous_large = None
    if state["feedback"] and (source_run := state["feedback"][-1].get("source_run")):
        previous_large = folder / "checkpoints" / source_run / "large"
        _, previous_work = common.run_paths(folder, source_run, "synthesize")
        previous_request = common.load_record(previous_work / "request.json")
        if previous_request["input"] != snapshot or previous_request["task"] != task:
            raise ValueError("修订原稿与当前已选定的任务不一致")
        if (previous_request.get("verification", {}) != verification or previous_request.get("increments", {}) != delta
                or previous_request.get("source_context", {}) != source_context):
            raise ValueError("核验、增量或来源上下文已更新，请重新综合而非沿用原稿局部修订。")
        payload["previous_candidate"] = {
            "candidate": projects.read(previous_work / "candidate.json"),
            "markdown": common.read_bytes(previous_work / "candidate.md").decode("utf-8")}
        instructions += ("\nRevise the supplied previous_candidate according to the latest human feedback. "
                         "Preserve unaffected paragraphs, units, citations and evidence dispositions; "
                         "update dependent logic and abstract only where needed.")

    checkpoint = folder / "checkpoints" / synth_run
    candidate, markdown = run(context_mod.SynthesisContext(
        task=task, evidence=evidence, books=state["frozen_books"], instructions=instructions, payload=payload,
        generate=generate, root=checkpoint / "large", previous_large=previous_large))
    progress = getattr(generate, "run_progress", None)
    counts = Counter(state.get("model_call_counts", {}))
    if progress:
        counts.update(progress.counts)
    usage = dict(model_calls=state.get("model_calls", 0) + (progress.calls if progress else 0),
                 model_call_counts=dict(counts),
                 empty_repair_responses=state.get("empty_repair_responses", 0)
                 + (progress.empty_repairs if progress else 0),
                 skipped_repairs=dict(Counter(state.get("skipped_repairs", {}))
                                      + (progress.skipped_repairs if progress else Counter())),
                 reused_steps=state.get("reused_steps", 0) + (progress.reused if progress else 0))
    common.save_record(work / "usage.json", usage, overwrite=True)
    projects.save(work / "candidate.json", candidate)
    common.atomic(work / "candidate.md", markdown.encode())
    notices = common.load_record(checkpoint / 'large' / 'numeric-duplicate-notices.json')
    common.atomic(work / 'duplicate-notices.md', document.duplicate_notices_markdown(notices))
    state["phase"] = "draft_review"


def publish(folder, state, _generate):
    final, _ = common.run_paths(folder, state["synth_run"], "synthesize")
    if not final.exists():
        document.finish(folder, state["synth_run"])
    result = projects.read(final / "synthesis.json")
    previous = [row for row in state["history"] if row["synth_run"] != state["synth_run"]]
    state["history"] = previous + [dict(retrieve_run=state["retrieve_run"],
                                       synth_run=state["synth_run"], task=state["task"],
                                       audit=result["audit"], books_hash=common.key(state["frozen_books"]),
                                       service_changes=state.get("service_changes", []),
                                       model_calls=state.get("model_calls", 0),
                                       model_call_counts=state.get("model_call_counts", {}),
                                       empty_repair_responses=state.get("empty_repair_responses", 0),
                                       skipped_repairs=state.get("skipped_repairs", {}),
                                       reused_steps=state.get("reused_steps", 0))]
    projects.clear_run_checkpoints(folder, state["synth_run"])
    state["phase"] = "published"
