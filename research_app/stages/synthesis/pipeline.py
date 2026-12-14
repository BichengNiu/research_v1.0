"""Synthesis pipeline: sectioned synthesis, the synthesis job and publication."""
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from functools import partial
import re

import common
import information
import increments
import synthesize
from research_app import calls, host, projects, references, workflow
from research_app.stages.extraction import batches as batches_mod
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, plan as plan_mod, draft as draft_mod
from research_app.stages.synthesis import patch as patch_mod, repair as repair_mod, review as review_mod

def check_synthesis_feedback(folder, feedback):
    """Check that paragraph feedback can use the source draft's section mapping."""
    if feedback and (source_run := feedback[-1].get("source_run")):
        common.run_paths(folder, source_run, "synthesize")
        require_synthesis_mapping(folder / "checkpoints" / source_run / "large")


def require_synthesis_mapping(section_root):
    if section_root is None or not (mapping := section_root / "mapping.json").is_file():
        raise ValueError("旧版未分节草稿不支持段落修订，请重新综合")
    return mapping


def previous_section(index, *, previous_large, previous_receipt):
    name = previous_receipt["section_paths"][index]
    if not re.fullmatch(rf"section-{index}(?:-repair-[12])?\.json", name):
        raise ValueError("无效分节修订记录路径")
    prior = common.load_record(previous_large / name)["result"]
    if common.key(prior) != previous_receipt["section_hashes"][index]:
        raise ValueError("原分节断点与已验收候选稿不一致")
    return prior


def build_section(item, generate, prior=None, *, affected, books, evidence, ids, instructions, outline, payload, previous_large, previous_mapping, previous_receipt, root, task):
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
    if verification := information.restrict_context(payload.get("verification", {}), subset):
        section_payload["verification"] = verification
    if delta := increments.restrict_context(payload.get("increments", {}), subset):
        section_payload["increments"] = delta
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
        candidate, markdown = synthesize.compile_draft(result["draft"], subset, task,
                                                        result["candidate"]["review"], max_heading_level=3)
        candidate["references"] = references.reference_rows(candidate, subset, books)
        if cached and candidate != result["candidate"]:
            raise ValueError("分节结构化内容与已验收证据映射不一致")
        synthesize.validate_candidate(candidate, synthesize.parse_document(markdown,
            zh=task["language"].lower().startswith("zh")), subset, task, body_only=True)
        workflow.note_reused(generate)
        if inherited:
            result = dict(result, candidate=candidate)
    if not cached:
        common.save_record(section_path, dict(identity=identity, result=result))
    return result


def build_group(group, generate, *, affected, books, evidence, ids, instructions, outline, payload, previous_large, previous_mapping, previous_receipt, root, task):
    built, prior = [], {"headings": [], "statements": []}
    for item in group:
        result = build_section(item, generate, prior, affected=affected, books=books, evidence=evidence, ids=ids, instructions=instructions, outline=outline, payload=payload, previous_large=previous_large, previous_mapping=previous_mapping, previous_receipt=previous_receipt, root=root, task=task)
        built.append(result)
        prior["headings"].extend(block["text"] for block in result["draft"]["blocks"]
                                 if block.get("kind") == "heading")
        prior["statements"].extend(unit["statement"] for unit in result["candidate"]["units"])
    return built


def merged_validation(candidate_sections, *, evidence, outline, task, zh):
    draft, dispositions, mapping, summaries = plan_mod.assemble_sections(outline, candidate_sections)
    # The program validator, not the advisory review, blocks cross-section defects.
    body, markdown, _ = synthesize.compile_body(draft, evidence, task)
    synthesize.validate_sections(synthesize.parse_document(markdown, zh=zh), body["paragraphs"],
        {unit["id"]: (unit["statement"], unit["evidence_ids"]) for unit in body["units"]}, evidence)
    return draft, dispositions, mapping, summaries, body, markdown


def repeated_heading_repair(candidate_sections, message, attempt, *, books, evidence, generate, outline, root, task):
    """Rename only the later subheading that duplicates an earlier section's heading."""
    match = re.fullmatch(r"duplicate section headings: (.+) / (.+)", message)
    if not match:
        return None
    strip = lambda text: re.sub(r"^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)", "", text).strip()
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
        part = section["draft"]
        candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
            repaired, subset, task, books, section_title=title, importance=part.get("important_evidence"),
            limitations=part.get("limitations", []), allow_open_omissions=True)
        updated = list(candidate_sections)
        updated[index] = dict(candidate=candidate, markdown=markdown, draft=normalized)
        return updated
    return None


def repeated_fact_repair(candidate_sections, exc, attempt, *, books, evidence, generate, outline, root, task):
    """Remove a pure repeat or patch the repeated portion of a sentence with other evidence."""
    strip = lambda text: re.sub(r"^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)", "", text).strip()
    found = re.findall(r"repeated quantitative fact across sections: ([^;]+?) / ([^;]+?) \(S\d+, (E\w+)\)", str(exc))
    if not found:
        return repeated_heading_repair(candidate_sections, str(exc), attempt, books=books, evidence=evidence, generate=generate, outline=outline, root=root, task=task)
    updated = list(candidate_sections)
    for later in dict.fromkeys(strip(row[1]) for row in found):
        # A capacity split gives one title several sections; the repeat may sit in any of them.
        indices = [i for i in range(len(candidate_sections)) if outline["sections"][i]["title"] == later]
        pending = {eid for _, title, eid in found if strip(title) == later}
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
                            synthesize.cite_quoted_values(grown, claim["text"], evidence)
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
            elsewhere = synthesize.covered_evidence(other_units, evidence)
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
                candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
                    dict(part, blocks=pruned), subset, task, books, section_title=later,
                    importance=part.get("important_evidence"), limitations=part.get("limitations", []),
                    allow_open_omissions=True)
            except draft_mod.SynthesisDefect:
                if not sentences:
                    raise
                return None
            if preserve - synthesize.covered_evidence(candidate["units"], subset):
                return None
            updated[index] = dict(candidate=candidate, markdown=markdown, draft=normalized)
        if pending:
            return None
    return updated


def merge_with_repairs(candidate_sections, *, books, evidence, generate, outline, review_notes, root, task, zh):
    for attempt in range(synthesis_contracts_mod.MERGE_REPEAT_REPAIRS + 1):
        try:
            return candidate_sections, merged_validation(candidate_sections, evidence=evidence, outline=outline, task=task, zh=zh)
        except ValueError as exc:
            repaired = repeated_fact_repair(candidate_sections, exc, attempt, books=books, evidence=evidence, generate=generate, outline=outline, root=root, task=task) if attempt < synthesis_contracts_mod.MERGE_REPEAT_REPAIRS else None
            if repaired is None:
                raise
            candidate_sections = repaired
            review_notes.append("终稿跨节重复事实已定向修复：" + str(exc)[:200])


def save_sections(*, root, sections):
    for index, section in enumerate(sections):
        path = root / f"section-{index}.json"
        if path.is_file():
            record = common.load_record(path)
            if record["result"] != section:
                record.setdefault("initial", record["result"])
                common.save_record(path, dict(record, result=section), overwrite=True)


def numbered(issue, *, outline):
    return re.sub(r"第(\d+)节", lambda match: f"第{int(match[1]) + 1}节"
                  if int(match[1]) < len(outline["sections"]) else match[0], collaboration.open_note(issue))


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


def generate_repair(index, *, evidence, generate, issues, located, outline, root, sections, task):
    # Each repair reads only its own section's draft, so the calls are independent. A failed call is
    # returned, not raised, and handled in section order below exactly as a serial run would.
    section, title = sections[index], outline["sections"][index]["title"]
    subset = {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
    try:
        return repair_mod.targeted_repair(generate, root / f"semantic-repair-{index}", section["draft"], semantic_defect(index, issues=issues, located=located),
                               subset, task, section_title=title, attempt=0, advisory=True)
    except ValueError as exc:
        return exc


def check_abstract(result, *, abstract_repairs, evidence, generate, included, root, zh):
    raw = deepcopy(result)
    try:
        synthesize.draft_fields(result, ("abstract",), label="global abstract")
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


def large_synthesis(task, evidence, books, instructions, payload, generate, root, *, previous_large=None):
    """Plan a global outline, validate sections independently and review the merged draft."""
    ids = list(evidence)
    outline_path = root / "outline.json"
    previous_mapping, affected = {}, None
    previous_receipt = None
    if "previous_candidate" in payload:
        previous_receipt = common.load_record(require_synthesis_mapping(previous_large))
        if previous_receipt["draft_hash"] != common.key(payload["previous_candidate"]):
            raise ValueError("原分节映射与冻结候选稿不一致")
        previous_mapping = previous_receipt["paragraphs"]
        feedback = payload["feedback"][-1]
        if feedback["paragraph"] not in previous_mapping:
            raise ValueError("待修订段落不存在于原分节映射")
        affected = previous_mapping[feedback["paragraph"]]["section"]
        if not outline_path.exists():
            common.save_record(outline_path, common.load_record(previous_large / "outline.json"))
    outline = plan_mod.synthesis_outline(evidence, payload, generate, outline_path)

    section_paths = [f"section-{index}.json" for index in range(len(outline["sections"]))]
    groups = []
    for item in enumerate(outline["sections"]):
        if groups and groups[-1][-1][1]["title"] == item[1]["title"]:
            groups[-1].append(item)
        else:
            groups.append([item])

    sections = [section for group in calls.fan_out(groups, partial(build_group, affected=affected, books=books, evidence=evidence, ids=ids, instructions=instructions, outline=outline, payload=payload, previous_large=previous_large, previous_mapping=previous_mapping, previous_receipt=previous_receipt, root=root, task=task), generate) for section in group]
    before_review = deepcopy(sections)
    sections, review_notes, review_opinions, review_material = review_mod.review_sections(sections, task, evidence, books, payload, generate, root)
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
    zh = task["language"].lower().startswith("zh")

    try:
        sections, merged = merge_with_repairs(sections, books=books, evidence=evidence, generate=generate, outline=outline, review_notes=review_notes, root=root, task=task, zh=zh)
    except (host.ModelTransportError, host.OutputTruncated):
        raise
    except ValueError as exc:
        if sections == before_review:
            raise
        # Advisory review revisions must not break final program validation. Keep the
        # pre-review sections that already passed their own program checks and revalidate.
        sections = before_review
        review_opinions = review_material
        review_notes.append("复核修订引入终稿程序校验失败，已保留复核前原稿：" + str(exc)[:300])
        sections, merged = merge_with_repairs(sections, books=books, evidence=evidence, generate=generate, outline=outline, review_notes=review_notes, root=root, task=task, zh=zh)
    draft, dispositions, mapping, summaries, body, markdown = merged

    save_sections(root=root, sections=sections)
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
    if issue_path.is_file():
        record = common.load_record(issue_path)
        if record["identity"] != identity:
            raise ValueError("全局审查断点与当前分节不一致")
        issues = record["issues"]
        workflow.note_reused(generate)
    else:
        error = ""
        for _ in range(3):
            raw = None
            try:
                result = generate(global_prompt, dict(global_payload, validation_feedback=error))
                raw = deepcopy(result)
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
            except (host.ModelTransportError, host.OutputTruncated):
                raise
            except (ValueError, KeyError, TypeError) as exc:
                if raw is not None:
                    draft_mod.save_rejected(root, "global-audit", raw, exc)
                error = str(exc)
                continue
            break
        else:
            raise ValueError("全局正文审查校验失败：" + error)
        record = dict(identity=identity, issues=issues)
        common.save_record(issue_path, record)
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
        generated = list(pool.map(partial(generate_repair, evidence=evidence, generate=generate, issues=issues, located=located, outline=outline, root=root, sections=sections, task=task), repair_indices))
    for index, repaired in zip(repair_indices, generated):
        section, title = sections[index], outline["sections"][index]["title"]
        part, subset = section["draft"], {eid: evidence[eid] for eid in section["candidate"]["dispositions"]}
        try:
            if isinstance(repaired, ValueError):
                raise repaired
            candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
                repaired, subset, task, books, section_title=title, retained=context_mod.retained_evidence(section["candidate"]),
                importance=part.get("important_evidence"), limitations=part.get("limitations", []),
                allow_open_omissions=True)
            if normalized["blocks"] == part["blocks"]:
                raise ValueError("定向修改未改动任何正文块")
            trial = list(sections)
            trial[index] = dict(candidate=candidate, markdown=markdown, draft=normalized)
            merged = merged_validation(trial, evidence=evidence, outline=outline, task=task, zh=zh)
        except ValueError as exc:
            review_notes.append(f"「{title}」AI 语义审查意见的定向修改未通过程序校验，保留原稿：" + str(exc)[:200])
            continue
        sections = trial
        for number in located[index]:
            block, claim = (issues[number][field] for field in ("block", "claim"))
            old_group, old_position = patch_mod.claim_slots(part["blocks"][block])[claim]
            new_group, new_position = patch_mod.claim_slots(normalized["blocks"][block])[claim]
            if repair_mod.patch_key(old_group[old_position]) != repair_mod.patch_key(new_group[new_position]):
                resolved.add(number)
    if repair_indices:
        draft, dispositions, mapping, summaries, body, markdown = merged
        save_sections(root=root, sections=sections)
    resolution_path = root / "global-resolution.json"
    common.save_record(resolution_path, dict(resolved=sorted(resolved)), overwrite=True)
    global_notes = [numbered(issue, outline=outline) for number, issue in enumerate(issues) if number not in resolved]

    draft, dispositions, mapping, summaries = plan_mod.assemble_sections(outline, sections)
    included = {eid for eid, decision in dispositions.items() if decision["status"] != "omitted"}
    abstract_payload = dict(task=task, scope=payload["scope"], title=outline["title"], sections=summaries)

    zh = task["language"].lower().startswith("zh")
    abstract_repairs = [synthesis_contracts_mod.SYNTHESIS_ABSTRACT_REPAIRS]

    # The consistency check edits only draft limitations. Open findings are already the outcome of
    # bounded review and are retained individually, even when their text repeats another finding.
    statements, context = context_mod.opinion_context(body["units"], evidence)
    audit = {}
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="research-limitations") as pool:
        limitations_check = pool.submit(review_mod.current_limitations, draft["limitations"], statements, generate,
                                        root / "limitations.json", evidence=context)
        result = collaboration.run(generate,
            "Synthesize global abstract from the accepted section bodies. Return only {abstract:[{text,evidence_ids}]}. "
            "Use only evidence actually supporting accepted body claims. No new facts or conclusions. "
            "If nothing was included, use []. " + synthesis_contracts_mod.ABSTRACT_CLAIMS_RULE,
            abstract_payload, stage="synthesis", checkpoint=root / "abstract-review",
            expected={"abstract": "list"}, audit=audit, validate_result=partial(check_abstract, abstract_repairs=abstract_repairs, evidence=evidence, generate=generate, included=included, root=root, zh=zh),
            invalid_output=host.InvalidModelOutput,
            review_scope="Review only the abstract for fidelity to the accepted body, source attribution, "
                         "numerical accuracy, qualifications and exact included-evidence support. "
                         "Do not revise or reopen the accepted body.")
    kept = limitations_check.result()
    draft["abstract"] = result["abstract"]
    opinions = [*global_notes, *review_opinions, *collaboration.open_notes(audit)]
    disclosures = context_mod.finding_disclosures(opinions)
    draft["limitations"] = [*kept, *review_notes, *disclosures]
    review = dict(method="same_context", origin="分节证据及逻辑审查；全局审查凭据 " + common.key(record)
                  + "；摘要审查凭据 " + audit["receipt_hash"],
                  coverage_note="全部分节逐项处置证据，汇总后程序再次核对完整覆盖",
                  fidelity_note="各节按原始证据审查，汇总阶段复核全局逻辑与摘要", unresolved=[])
    candidate, markdown = synthesize.compile_draft(draft, evidence, task, review)
    context_mod.check_finding_disclosures(candidate["limitations"], disclosures)
    candidate["references"] = references.reference_rows(candidate, evidence, books)
    synthesize.validate_candidate(candidate, synthesize.parse_document(markdown, zh=zh), evidence, task)
    receipt = dict(paragraphs=mapping, draft_hash=common.key(dict(candidate=candidate, markdown=markdown)),
                   section_paths=section_paths, section_hashes=[common.key(section) for section in sections])
    receipt_path = root / "mapping.json"
    if receipt_path.exists():
        if common.load_record(receipt_path) != receipt:
            raise ValueError("分节合并凭据与实际稿件不一致")
    else:
        common.save_record(receipt_path, receipt)
    return candidate, markdown


def synthesis_job(folder, state, generate):
    retrieval, run = state["retrieve_run"], state["synth_run"]
    snapshot, evidence = synthesize.upstream(folder, retrieval)
    task = state["task"]
    verification = information.verification_context(folder, evidence, run=retrieval)
    delta = increments.context(folder, retrieval, evidence)
    books_hash = common.key(state["frozen_books"])
    source_context = context_mod.synthesis_source_context(evidence, state["frozen_books"])
    if not state["feedback"]:
        for row in reversed(state.get("history", [])):
            if (row["retrieve_run"] == retrieval and row["task"] == task
                    and row.get("books_hash") == books_hash):
                reused = synthesize._reuse(folder, retrieval, row["synth_run"], task,
                                          verified=(snapshot, evidence))
                if reused["status"] in {"passed", "provisional"}:
                    state.update(synth_run=row["synth_run"], phase="published")
                    return
    _, work = common.run_paths(folder, run, "synthesize")
    if not work.exists():
        synthesize.prepare_snapshot(folder, run, task, snapshot, verification=verification, increment_context=delta,
                                    source_context=source_context)
    else:
        frozen = common.load_record(work / "request.json")
        verification = frozen.get("verification", {})
        delta = frozen.get("increments", {})
        if (frozen["input"] != snapshot or frozen["task"] != task
                or frozen.get("source_context", {}) != source_context):
            raise ValueError("综合冻结输入、任务或来源上下文已变化，请新建运行。")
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
            raise ValueError("修订原稿与当前冻结任务不一致")
        if (previous_request.get("verification", {}) != verification or previous_request.get("increments", {}) != delta
                or previous_request.get("source_context", {}) != source_context):
            raise ValueError("核验、增量或来源上下文已更新，请重新综合而非沿用原稿局部修订。")
        payload["previous_candidate"] = {
            "candidate": projects.read(previous_work / "candidate.json"),
            "markdown": common.read_bytes(previous_work / "candidate.md").decode("utf-8")}
        instructions += ("\nRevise the supplied previous_candidate according to the latest human feedback. "
                         "Preserve unaffected paragraphs, units, citations and evidence dispositions; "
                         "update dependent logic and abstract only where needed.")

    checkpoint = folder / "checkpoints" / run
    candidate, markdown = large_synthesis(task, evidence, state["frozen_books"],
        instructions, payload, generate, checkpoint / "large", previous_large=previous_large)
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
        synthesize.finish(folder, state["synth_run"])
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
    batches_mod.clear_run_checkpoints(folder, state["synth_run"])
    state["phase"] = "published"
