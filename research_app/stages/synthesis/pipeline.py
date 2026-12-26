"""Synthesis pipeline: sectioned synthesis, the synthesis job and publication."""
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from itertools import product
import re

from research_core import common
from research_core import information
from research_core import increments
from research_core import document
from research_core.document.review import without_review_locations, without_review_partition
from research_core.document.validate import cross_section_repeats, repeat_disclosures, unit_statement
from research_app import calls, host, projects, references
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, plan as plan_mod, draft as draft_mod
from research_app.stages.synthesis import patch as patch_mod, repair as repair_mod, review as review_mod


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
    """The accepted candidate a feedback run revises: its receipt, paragraph mapping and affected section."""
    receipt: dict
    mapping: dict
    affected: int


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
        "Account for all and only the supplied section evidence.")
    if prior:
        section_instructions += (
            "\nEarlier parts of the same section already used the supplied prior_headings and stated the supplied "
            "prior_statements. Write a distinct subtheme: do not repeat or paraphrase those headings, and do not "
            "restate those facts.")
    if affected == index:
        section_payload["previous_candidate"] = previous_section(index, previous_large=previous_large, previous_receipt=previous_receipt)["draft"]
        section_payload["feedback"] = [dict(payload["feedback"][-1],
            paragraph=previous_mapping[payload["feedback"][-1]["paragraph"]]["paragraph"])]
    identity = common.key(["structured-section-1", collaboration.execution_key(generate), section_instructions,
                           section_payload, books])
    cached = section_path.is_file()
    inherited = not cached and affected is not None and affected != index
    if cached:
        record = common.load_record(section_path)
        if record["identity"] != identity:
            # The section context (for example the prior headings of a capacity split) changed;
            # rebuild this section instead of reusing a checkpoint from different input.
            cached = False
            inherited = affected is not None and affected != index
    if cached:
        # Same-run split context and reviews need the original draft.
        # A later revision run inherits the accepted result instead.
        result = record.get("initial", record["result"])
    elif inherited:
        result = previous_section(index, previous_large=previous_large, previous_receipt=previous_receipt)
    else:
        candidate, markdown, draft = draft_mod.draft_section(task, subset, books, section_instructions,
            context_mod.unit_scoped(section_payload, subset), generate, root / f"review-{index}",
            section_title=section["title"], section_number=index + 1)
        result = dict(candidate=candidate, draft=draft)
    if cached or inherited:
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
        common.save_record(section_path, dict(identity=identity, result=result))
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
    evidence, task, zh = ctx.evidence, ctx.task, ctx.zh
    draft, dispositions, mapping, summaries = plan_mod.assemble_sections(outline, candidate_sections)
    try:
        body, markdown, _ = document.compile_body(draft, evidence, task)
    except ValueError as exc:
        raise draft_mod.locate_defect(exc, draft, task) from exc
    repeats = document.validate_sections(document.parse_document(markdown, zh=zh), body["paragraphs"],
        {unit["id"]: (unit["statement"], unit["evidence_ids"]) for unit in body["units"]}, evidence)
    return draft, dispositions, mapping, summaries, body, markdown, repeats


def strip(text):
    return re.sub(r"^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)", "", text).strip()


def revalidated(ctx, draft, subset, *, title, part):
    """Validate a repaired section draft against its own evidence and return it as a section record."""
    candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
        draft, subset, ctx.task, ctx.books, section_title=title, importance=part.get("important_evidence"),
        limitations=part.get("limitations", []), allow_open_omissions=True)
    return dict(candidate=candidate, markdown=markdown, draft=normalized)


def repeated_heading_repair(ctx, candidate_sections, outline, message, attempt):
    """Rename only the later subheading that duplicates an earlier section's heading."""
    evidence, generate, root, task = ctx.evidence, ctx.generate, ctx.root, ctx.task
    match = re.fullmatch(r"duplicate section headings: (.+) / (.+)", message)
    if not match:
        return None
    earlier, later = strip(match[1]), strip(match[2])
    for index in reversed(range(len(candidate_sections))):
        section = candidate_sections[index]
        blocks = section["draft"]["blocks"]
        hit = next((i for i, block in enumerate(blocks) if block.get("kind") == "heading"
                    and strip(str(block.get("text", ""))) == later), None)
        if hit is None:
            continue
        subset = {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
        text = (f"This heading duplicates or nearly duplicates the earlier heading「{earlier}」of another part "
                "of the article. Replace it with a distinct, more specific topic phrase; keep the heading's "
                "level and do not change its meaning.")
        defect = draft_mod.SynthesisDefect(text, blocks={hit: [text]})
        title = outline["sections"][index]["title"]
        repaired = repair_mod.targeted_repair(generate, root / f"merge-repair-{index}", section["draft"], defect, subset,
                                   task, section_title=title, attempt=attempt)
        updated = list(candidate_sections)
        updated[index] = revalidated(ctx, repaired, subset, title=title, part=section["draft"])
        return updated
    return None


def repeated_fact_repair(ctx, candidate_sections, outline, repeats, attempt):
    """Remove a pure repeat or patch the repeated portion of a sentence with other evidence."""
    evidence, generate, root, task = ctx.evidence, ctx.generate, ctx.root, ctx.task
    by_section = defaultdict(set)
    for (_, later, _), locations in repeats.items():
        by_section[later].update(eid for _, eid in locations)
    updated = list(candidate_sections)
    for later, pending in by_section.items():
        # A capacity split gives one title several sections; the repeat may sit in any of them.
        indices = [i for i in range(len(candidate_sections)) if outline["sections"][i]["title"] == later]
        for index in indices:
            section = candidate_sections[index]
            blocks = section["draft"]["blocks"]
            repeats, located = defaultdict(set), set()
            for eid in pending:
                for b, block in enumerate(blocks):
                    claims = block.get("claims") if isinstance(block, dict) else None
                    if not isinstance(claims, list):
                        if eid in draft_mod.block_evidence(block):
                            return None  # a table row cannot be removed claim by claim
                        continue
                    for c, claim in enumerate(claims):
                        grown = deepcopy(claim)
                        try:
                            document.cite_quoted_values(grown, claim["text"], evidence)
                        except (KeyError, TypeError, ValueError):
                            continue
                        if eid in grown["evidence_ids"]:
                            repeats[b, c].add(eid)
                            located.add(eid)
            pending -= located
            if not repeats:
                continue
            subset = {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
            part = section["draft"]
            dropped, preserve = set(), set()
            messages, sentences = defaultdict(list), defaultdict(list)
            other_units = [unit for i, row in enumerate(updated) if i != index
                           for unit in row["candidate"]["units"]]
            elsewhere = document.covered_evidence(other_units, evidence)
            for (block, claim), duplicated in sorted(repeats.items()):
                ids = set(blocks[block]["claims"][claim]["evidence_ids"])
                unique = ids - duplicated - elsewhere
                if not unique:
                    dropped.add((block, claim))
                    continue
                preserve.update(unique)
                detail = (f"Sentence {claim}: remove the repeated facts supported by "
                          f"{', '.join(sorted(duplicated))}. Preserve the other facts supported by "
                          f"{', '.join(sorted(unique))} in that same sentence.")
                messages[block].append(detail)
                sentences[block].append(dict(claim=claim, problem=detail))
            if sentences:
                defect = draft_mod.SynthesisDefect("Repeated facts in sentences with unique evidence",
                                        blocks=messages, sentences=sentences)
                try:
                    part = repair_mod.targeted_repair(generate, root / f"merge-repair-{index}", part, defect, subset,
                                           task, section_title=later, attempt=attempt, advisory=True)
                except (host.ModelTransportError, host.OutputTruncated):
                    raise
                except ValueError:
                    return None
                blocks = part["blocks"]
            kept = []
            for b, block in enumerate(blocks):
                if isinstance(block, dict) and isinstance(block.get("claims"), list):
                    claims = [claim for c, claim in enumerate(block["claims"]) if (b, c) not in dropped]
                    if not claims:
                        continue
                    block = dict(block, claims=claims)
                kept.append(block)
            pruned = [block for n, block in enumerate(kept)
                      if not (block.get("kind") == "heading"
                              and (n + 1 == len(kept) or (kept[n + 1].get("kind") == "heading"
                                                          and kept[n + 1]["level"] <= block["level"])))]
            if not any(block.get("kind") != "heading" for block in pruned):
                return None
            try:
                revised = revalidated(ctx, dict(part, blocks=pruned), subset, title=later, part=part)
            except draft_mod.SynthesisDefect:
                if not sentences:
                    raise
                return None
            if preserve - document.covered_evidence(revised["candidate"]["units"], subset):
                return None
            updated[index] = revised
        if pending:
            return None
    return updated


def merge_with_repairs(ctx, candidate_sections, outline, review_notes):
    budget = synthesis_contracts_mod.MERGE_REPEAT_REPAIRS
    for attempt in range(budget + 1):
        try:
            merged = merged_validation(ctx, candidate_sections, outline)
        except ValueError as exc:
            repaired = repeated_heading_repair(ctx, candidate_sections, outline, str(exc), attempt) if attempt < budget else None
            if repaired is None:
                raise
            detail = str(exc)
        else:
            repeats = merged[-1]
            if not repeats or attempt == budget:
                return candidate_sections, merged
            repaired = repeated_fact_repair(ctx, candidate_sections, outline, repeats, attempt)
            if repaired is None:
                return candidate_sections, merged
            locations = defaultdict(list)
            for (prior, later, _), occurrences in repeats.items():
                for location in occurrences:
                    locations[location].append((prior, later))
            detail = "; ".join(dict.fromkeys(
                f"repeated quantitative fact across sections: {prior} / {later} ({unit['id']}, {eid})"
                for unit in merged[4]["units"] for eid in unit["evidence_ids"]
                for prior, later in locations.get((unit["id"], eid), ())))
        if repaired != candidate_sections:
            note = "终稿跨节重复事实已定向修复：" + detail[:200]
            if note not in review_notes:
                review_notes.append(note)
        candidate_sections = repaired


def save_sections(ctx, sections):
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


def reader_finding(issue, *, sections, mapping, task, locations):
    primary, *others = issue["sections"]
    local = {f"P{i:03}" for i in finding_paragraphs(issue, sections, task)}
    paragraphs = [int(pid[1:]) for pid, row in mapping.items()
                  if row["section"] == primary and row["paragraph"] in local]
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
        sentences.setdefault(issue["block"], {})[issue["claim"]] = dict(claim=issue["claim"])
    return draft_mod.SynthesisDefect("AI semantic review findings", blocks=messages,
                           sentences={block: list(rows.values()) for block, rows in sentences.items()})


def generate_repair(index, *, ctx, issues, located, outline, sections):
    evidence, generate, root, task = ctx.evidence, ctx.generate, ctx.root, ctx.task
    # Each repair reads only its own section's draft, so the calls are independent. A failed call is
    # returned, not raised, and handled in section order below exactly as a serial run would.
    section, title = sections[index], outline["sections"][index]["title"]
    subset = {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
    try:
        return repair_mod.targeted_repair(generate, root / f"semantic-repair-{index}", section["draft"], semantic_defect(index, issues=issues, located=located),
                               subset, task, section_title=title, attempt=0, advisory=True)
    except ValueError as exc:
        return exc


def check_abstract(result, *, ctx, abstract_repairs, included):
    evidence, generate, root, zh = ctx.evidence, ctx.generate, ctx.root, ctx.zh
    raw = deepcopy(result)
    try:
        document.draft_fields(result, ("abstract",), label="global abstract")
        repair_mod.abstract_claim_errors(result["abstract"], evidence, included, zh)
    except ValueError as error:
        failure = error
    else:
        return
    # A rejected abstract gets one sentence-level patch with the evidence that holds the reported number.
    if abstract_repairs[0]:
        abstract_repairs[0] -= 1
        patched = repair_mod.repair_global_abstract(generate, root, result["abstract"], evidence, included, zh)
        if patched is not None:
            try:
                repair_mod.abstract_claim_errors(patched, evidence, included, zh)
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
    outline_path = ctx.root / "outline.json"
    if not outline_path.exists():
        common.save_record(outline_path, common.load_record(ctx.previous_large / "outline.json"))
    return Revision(receipt=receipt, mapping=mapping, affected=mapping[feedback["paragraph"]]["section"])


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
    """Advisory review of the sections, then the merged program validation with bounded repeat repairs.

    Returns the sections, the merged document, the process notes and the AI opinions left open.
    """
    before_review = deepcopy(sections)
    sections, review_notes, review_opinions, review_material = review_mod.review_sections(ctx, sections)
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
    repair_note_start = len(review_notes)
    try:
        revised, merged = merge_with_repairs(ctx, sections, outline, review_notes)
        if merged[-1] and sections != before_review:
            original, *_ = plan_mod.assemble_sections(outline, before_review)
            body, markdown, _ = document.compile_body(original, ctx.evidence, ctx.task)
            before_repeats = cross_section_repeats(document.parse_document(markdown, zh=ctx.zh), body["paragraphs"],
                {unit["id"]: (unit["statement"], unit["evidence_ids"]) for unit in body["units"]}, ctx.evidence)
            if merged[-1].keys() - before_repeats.keys():
                del review_notes[repair_note_start:]
                raise ValueError("复核修订引入新的跨节定量重复")
        sections = revised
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
    return sections, merged, review_notes, review_opinions


def global_audit(ctx, outline, sections, merged):
    """One AI audit of the merged body. Returns its findings and the receipt key of the checkpoint."""
    task, evidence, payload, generate, root = ctx.task, ctx.evidence, ctx.payload, ctx.generate, ctx.root
    _, dispositions, _, summaries, _, _, _ = merged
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
    identity = common.key([global_prompt, global_payload, collaboration.execution_key(generate)])
    def validate_global(result):
        common.fields(result, ("issues",), label="global body audit")
        issues = result["issues"]
        for issue in issues:
            common.fields(issue, ("sections", "problem"),
                          ("block", "claim", "type", "evidence_ids", "suggestion"), label="global section issue")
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
                if not slots or claim is None or not 0 <= claim < len(slots):
                    issue["claim"] = None
            if issue.get("type", "other") not in synthesis_contracts_mod.SEMANTIC_ISSUE_TYPES:
                raise ValueError("全局问题类型无效")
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
        _, found = calls.checked_call(
            generate, global_prompt, global_payload, validate_global, attempts=3, error_prefix="全局正文审查校验失败：",
            reject=lambda response, exc: draft_mod.save_rejected(root, "global-audit", response, exc))
        return dict(identity=identity, issues=found), found

    issues = calls.cached(issue_path, audit_global, read=read_global, reused=generate)
    return issues, common.key(dict(identity=identity, issues=issues))


def apply_audit(ctx, outline, sections, merged, issues, review_notes):
    """Repair the located findings section by section; each repair must pass every program check or is dropped.

    Returns the sections, the merged document and the numbers of the findings the repair resolved.
    """
    evidence, root, task, books = ctx.evidence, ctx.root, ctx.task, ctx.books
    # Located AI findings go to the existing bounded targeted repair; the repaired section must pass every
    # program check (section and merged) or the original stays. Findings left unrepaired are disclosed.
    located = {}
    for number, issue in enumerate(issues):
        if issue.get("block") is not None and issue.get("claim") is not None:
            located.setdefault(issue["sections"][0], []).append(number)
    resolved = set()
    # Each located finding funds one attempt. Batch findings in the same section into a single call.
    repair_indices = list(located)

    with ThreadPoolExecutor(max_workers=calls.model_call_slots()) as pool:
        generated = list(pool.map(partial(generate_repair, ctx=ctx, issues=issues, located=located, outline=outline, sections=sections), repair_indices))
    for index, repaired in zip(repair_indices, generated):
        section, title = sections[index], outline["sections"][index]["title"]
        part, subset = section["draft"], {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
        diagnostic_section = index
        try:
            if isinstance(repaired, ValueError):
                raise repaired
            candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
                repaired, subset, task, books, section_title=title, retained=context_mod.retained_evidence(section["candidate"]),
                importance=part.get("important_evidence"), limitations=part.get("limitations", []),
                allow_open_omissions=True)
            diagnostic_section = None
            if normalized["blocks"] == part["blocks"]:
                raise ValueError("定向修改未改动任何正文块")
            trial = list(sections)
            trial[index] = dict(candidate=candidate, markdown=markdown, draft=normalized)
            trial_merged = merged_validation(ctx, trial, outline)
            if trial_merged[-1].keys() - merged[-1].keys():
                raise ValueError("定向修改引入新的跨节定量重复")
        except ValueError as exc:
            reason = (exc.diagnostic(200, section=diagnostic_section)
                      if isinstance(exc, draft_mod.SynthesisDefect) else str(exc)[:200])
            review_notes.append(f"「{title}」AI 语义审查意见的定向修改未通过程序校验，保留原稿：" + reason)
            continue
        sections = trial
        merged = trial_merged
        for number in located[index]:
            block, claim = (issues[number][field] for field in ("block", "claim"))
            old_group, old_position = patch_mod.claim_slots(part["blocks"][block])[claim]
            new_group, new_position = patch_mod.claim_slots(normalized["blocks"][block])[claim]
            old, new = old_group[old_position], new_group[new_position]
            # A finding can be answered in the note alone: a missing report date added, or a wrong note deleted.
            if repair_mod.patch_key(old) != repair_mod.patch_key(new):
                resolved.add(number)
    if repair_indices:
        save_sections(ctx, sections)
    common.save_record(root / "global-resolution.json", dict(resolved=sorted(resolved)), overwrite=True)
    return sections, merged, resolved


def finish(ctx, outline, sections, merged, review_notes, review_opinions, issues, audit_key, resolved):
    """Write the abstract while the limitations are checked, then compile and validate the candidate."""
    task, evidence, books, payload, generate, root, zh = (
        ctx.task, ctx.evidence, ctx.books, ctx.payload, ctx.generate, ctx.root, ctx.zh)
    _, _, _, _, body, markdown, _ = merged
    draft, dispositions, mapping, summaries = plan_mod.assemble_sections(outline, sections)
    open_issues = [issue for number, issue in enumerate(issues) if number not in resolved]
    parsed = document.parse_document(markdown, zh=zh)
    locations = assembled_section_locations(parsed, mapping, zh)
    location_args = dict(sections=sections, mapping=mapping, task=task)
    included = {eid for eid, decision in dispositions.items() if decision["status"] != "omitted"}
    abstract_payload = dict(task=task, scope=payload["scope"], title=outline["title"], sections=summaries)
    abstract_repairs = [synthesis_contracts_mod.SYNTHESIS_ABSTRACT_REPAIRS]
    section_paths = [f"section-{index}.json" for index in range(len(outline["sections"]))]
    # The consistency check edits only draft limitations. Open findings are already the outcome of
    # bounded review and are retained individually, even when their text repeats another finding.
    statements, context = context_mod.opinion_context(body["units"], evidence)
    audit = {}
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="research-limitations") as pool:
        # Unit notices are program-owned and re-derived at compilation, not judged for currency.
        limitations_check = pool.submit(review_mod.current_limitations, [
            text for text in draft["limitations"] if not text.startswith(document.UNIT_PREFIX[zh])], statements, generate,
                                        root / "limitations.json", evidence=context)
        result = collaboration.run(generate,
            "Synthesize global abstract from the accepted section bodies. Return only {abstract:[{text,evidence_ids}]}. "
            "Use only evidence actually supporting accepted body claims. No new facts or conclusions. "
            "If nothing was included, use []. " + synthesis_contracts_mod.ABSTRACT_CLAIMS_RULE,
            abstract_payload, stage="synthesis", checkpoint=root / "abstract-review",
            expected={"abstract": "list"}, audit=audit, validate_result=partial(check_abstract, ctx=ctx, abstract_repairs=abstract_repairs, included=included),
            invalid_output=host.InvalidModelOutput,
            review_scope="Review only the abstract for fidelity to the accepted body, source attribution, "
                         "numerical accuracy, qualifications and exact included-evidence support. "
                         "Do not revise or reopen the accepted body.")
    kept = limitations_check.result()
    draft["abstract"] = result["abstract"]
    other_opinions = [*review_opinions, *collaboration.open_notes(audit)]
    repeats = cross_section_repeats(parsed, body["paragraphs"],
        {unit["id"]: (unit_statement(unit["statement"]), unit["evidence_ids"]) for unit in body["units"]}, evidence)
    kept = [text for text in kept if not text.startswith(document.REPEAT_PREFIX[zh])]
    repeated = repeat_disclosures(repeats, zh)
    review = dict(method="same_context", origin="分节证据及逻辑审查；全局审查凭据 " + audit_key
                  + "；摘要审查凭据 " + audit["receipt_hash"],
                  coverage_note="全部分节逐项处置证据，汇总后程序再次核对完整覆盖",
                  fidelity_note="各节按原始证据审查，汇总阶段复核全局逻辑与摘要", unresolved=[])
    def compile_final(notes, process_notes):
        disclosures = context_mod.finding_disclosures([*notes, *other_opinions])
        final_draft = deepcopy(draft)
        final_draft["limitations"] = [*kept, *process_notes, *disclosures, *repeated]
        candidate, text = document.compile_draft(final_draft, evidence, task, dict(review))
        context_mod.check_finding_disclosures(candidate["limitations"], disclosures)
        candidate["references"] = references.reference_rows(candidate, evidence, books)
        return candidate, text

    notes = [reader_finding(issue, locations=locations, **location_args) for issue in open_issues]
    candidate, markdown = compile_final(notes, review_notes)
    receipt = dict(paragraphs=mapping, section_paths=section_paths,
                   section_hashes=[common.key(section) for section in sections])
    receipt_path = root / "mapping.json"
    if receipt_path.exists():
        previous = common.load_record(receipt_path)
        if {k: v for k, v in previous.items() if k != "draft_hash"} != receipt:
            raise ValueError("分节合并凭据与实际稿件不一致")
        previous_notes = dict.fromkeys(tuple(map(strip_locations, review_notes))
                                       for strip_locations in (without_review_partition, without_review_locations))
        for process_notes, version in product(previous_notes, (None, "partition", "local", "original")):
            if previous["draft_hash"] == common.key(dict(candidate=candidate, markdown=markdown)):
                break
            legacy = notes if version is None else [
                legacy_finding(issue, summaries=summaries, version=version, **location_args) for issue in open_issues]
            candidate, markdown = compile_final(legacy, process_notes)
        if previous["draft_hash"] != common.key(dict(candidate=candidate, markdown=markdown)):
            raise ValueError("分节合并凭据与实际稿件不一致")
    document.validate_candidate(candidate, document.parse_document(markdown, zh=zh), evidence, task)
    if not receipt_path.exists():
        receipt["draft_hash"] = common.key(dict(candidate=candidate, markdown=markdown))
        common.save_record(receipt_path, receipt)
    return candidate, markdown


def run(ctx):
    """Sectioned synthesis in order: outline, sections, review and merge, global audit, repairs, abstract."""
    revision = revision_of(ctx)
    outline = plan_mod.synthesis_outline(ctx, ctx.root / "outline.json")
    sections = build_sections(ctx, outline, revision)
    sections, merged, review_notes, review_opinions = review_and_merge(ctx, outline, sections)
    save_sections(ctx, sections)
    issues, audit_key = global_audit(ctx, outline, sections, merged)
    sections, merged, resolved = apply_audit(ctx, outline, sections, merged, issues, review_notes)
    return finish(ctx, outline, sections, merged, review_notes, review_opinions, issues, audit_key, resolved)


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
                    state.update(synth_run=row["synth_run"], phase="published")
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
        "Synthesize all evidence under this task. Return the structured draft defined below. "
        "The host derives numbering, citation markers, mappings, bibliography and review receipt.\n" + synthesis_contracts_mod.SYNTHESIS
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
