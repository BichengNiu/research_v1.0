"""Synthesis review: review units and limitations."""
from copy import deepcopy

from research_core import common
from research_app import calls, host
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, draft as draft_mod
from research_app.stages.synthesis import patch as patch_mod
from research_app.stages.synthesis import wire as wire_mod

def current_limitations(limitations, statements, generate, path, *, evidence=None, retained=(), task=None, sections=None):
    """Drop section limitations the final body contradicts and AI review opinions its evidence disproves.

    ``retained`` entries already passed this check; they lead the request as duplicate context only and are kept.
    """
    retained = list(retained)
    keys = {str(i): text for i, text in enumerate([*retained, *limitations], 1)}
    if not limitations:
        return []
    retained_keys = set(list(keys)[:len(retained)])
    data = dict(body=statements, limitations=keys, retained_keys=sorted(retained_keys, key=int))
    if task:
        data["task"] = task
    if sections:
        data["sections"] = sections
    if evidence:
        data["evidence"] = evidence
    identity = common.key([synthesis_contracts_mod.STALE_LIMITATIONS_PROMPT, data, collaboration.execution_key(generate)])

    def checked(result):
        common.fields(result, ("stale",), ("revised",), label="limitation consistency")
        stale = result["stale"]
        if not isinstance(stale, dict) or not stale.keys() <= keys.keys() - retained_keys:
            raise ValueError("stale must map only supplied editable limitation keys")
        kept_keys = keys.keys() - stale.keys()
        for key, row in stale.items():
            common.fields(row, ("kind", "reason"), ("of",), label=f"stale[{key}]")
            if row["kind"] not in ("contradicted", "absent", "duplicate") or not common.nonempty(row["reason"]):
                raise ValueError(f"stale[{key}] needs a valid kind and a specific reason")
            if row["kind"] == "duplicate" and (not isinstance(row.get("of"), str) or row["of"] not in kept_keys):
                raise ValueError(f"stale[{key}].of must point to a supplied key that stays out of stale")
        revised = result.get("revised", {})
        if (not isinstance(revised, dict) or not revised.keys() <= keys.keys() - retained_keys - stale.keys()
                or any(not common.nonempty(value) for value in revised.values())):
            raise ValueError("revised must map editable, retained limitation keys to nonempty text")
        return stale, revised

    def read(record):
        if record["identity"] != identity:
            raise ValueError("限制说明一致性断点与当前稿件不一致")
        return checked(record["result"]), record.get("failure")

    def check_limitations():
        try:
            result, checked_result = calls.checked_call(
                generate, synthesis_contracts_mod.STALE_LIMITATIONS_PROMPT, data, checked, attempts=3,
                error_prefix="限制说明一致性检查校验失败：",
                reject=lambda response, exc: draft_mod.save_rejected(path.parent, "limitations", response, exc))
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except ValueError as exc:
            return None, (({}, {}), '局限一致性复核未完成：' + str(exc)[:300])
        return dict(identity=identity, result=result), (checked_result, None)

    if path.is_file() and common.load_record(path).get("identity") != identity:
        record, checked_result = check_limitations()
        if record is not None:
            common.save_record(path, record, overwrite=True)
        (stale, revised), failure = checked_result
    else:
        (stale, revised), failure = calls.cached(path, check_limitations, read=read)
    return ([revised.get(key, text) for key, text in list(keys.items())[len(retained):] if key not in stale]
            + ([collaboration.OPEN_PREFIX + failure] if failure else []))


def review_unit_groups(sections):
    """Group adjacent sections into a few review units, each within the verdict output capacity."""
    count = len(sections)
    if not count:
        return []
    units = min(4, max(1, -(-count // 3)))
    base, extra = divmod(count, units)
    groups, start = [], 0
    for index in range(units):
        size = base + (1 if index < extra else 0)
        groups.append(list(range(start, start + size)))
        start += size

    costs = [len(common.canonical(section["draft"]["blocks"])) // 2 for section in sections] if count > 1 else []

    def split(group):
        if len(group) == 1 or sum(costs[i] for i in group) <= synthesis_contracts_mod.SYNTHESIS_OUTPUT_TOKENS:
            return [group]
        middle = len(group) // 2
        return split(group[:middle]) + split(group[middle:])

    return [part for group in groups for part in split(group)]


def duplicate_notice(sections, issue, evidence, positions=None, task=None):
    """Describe both original units of a structured duplicate finding."""
    drafts = {index: section['draft'] for index, section in enumerate(sections)}
    def source(place):
        section, block, claim = place['section'], place['block'], place['claim']
        found = patch_mod.sentence_at(drafts, (section, block, claim))
        if found is None:
            raise ValueError('重复意见未能定位两处原文')
        holder, sentence = found
        if claim is None:
            text, notes = str(holder['note']), ''
        else:
            text = ('；'.join(f'{header}：{value}' for header, value in
                             zip(holder['headers'], patch_mod.rendered(sentence, evidence)))
                    if 'cells' in sentence else patch_mod.rendered(sentence, evidence)[0])
            notes = ''.join('；附注：' + note for note in (sentence.get('note'), holder.get('note')) if note)
        where = patch_mod.place_name(holder, (section, block, claim), positions, task)
        return f"{drafts[section]['title']} {where}：{text}{notes}"
    first = dict(section=issue['section'], block=issue['block'], claim=issue.get('claim'))
    return f"审查指出：{source(first)}；{source(issue['other'])}；{issue['problem']}"


def duplicate_finding(sections, issue, evidence):
    """Keep the reviewed locations and their identity until the final draft is available."""
    places = [dict(section=issue['section'], block=issue['block'], claim=issue.get('claim')), issue['other']]
    drafts = {index: section['draft'] for index, section in enumerate(sections)}
    def identity(place):
        found = patch_mod.sentence_at(drafts, (place['section'], place['block'], place.get('claim')))
        if found is None:
            return None
        block, sentence = found
        return common.key([drafts[place['section']]['title'], block, sentence])
    return dict(places=places, identities=[identity(place) for place in places], issue=issue,
                notice=duplicate_notice(sections, issue, evidence))


def final_duplicate_notice(sections, finding, evidence=None, judge=None, positions=None, task=None):
    drafts = {index: section['draft'] for index, section in enumerate(sections)}
    identities, units = [], []
    for place in finding['places']:
        found = patch_mod.sentence_at(drafts, (place['section'], place['block'], place.get('claim')))
        if found is None:
            identities.append(None)
        else:
            block, sentence = found
            identities.append(common.key([drafts[place['section']]['title'], block, sentence]))
            claim = place.get('claim')
            cells = patch_mod.rendered(sentence, evidence)
            row = claim is not None and 'cells' in sentence
            text = (str(block['note']) if claim is None else
                    '；'.join(f'{h}：{c}' for h, c in zip(block['headers'], cells)) if row else cells[0])
            units.append(dict(place=(place['section'], place['block'], claim),
                              title=drafts[place['section']]['title'], row=row, text=text,
                              evidence_ids=(sorted(draft_mod.block_evidence(block)) if claim is None
                                            else sentence.get('evidence_ids', [])),
                              note=sentence.get('note') if claim is not None else None,
                              block_note=block.get('note') if claim is not None else None))
    if identities != finding['identities']:
        historical = '原审查位置已变化或失效，以下为历史记录，须重新核对：' + finding['notice']
        if None in identities or judge is None:
            return historical
        verdict = judge(units)
        if verdict in ('different', 'analysis'):
            return historical
        if verdict == 'oversized':
            return historical + '；原位置现有内容的证据超出单次判断容量，未送交 AI。'
        notice = duplicate_notice(sections, dict(finding['issue'], problem='当前两处内容已重新判断'), evidence,
                                  positions, task)
        label = ('原位置现有内容判为重复' if verdict == 'redundant' else
                 '原位置现有内容判为部分重复' if verdict == 'partial' else '原位置现有内容拿不准')
        return historical + '；' + label + '（未确认与历史位置对应）：' + notice
    # Unchanged since the review, so both places still have a page position.
    return duplicate_notice(sections, finding['issue'], evidence, positions, task)


def review_sections(ctx, sections):
    """Advisory review of merged units; a revision that violates program rules is rejected, never accepted.

    Returns the sections, program process notes, and the AI review opinions left open after bounded revision.
    """
    task, evidence, books, payload, generate, root = ctx.task, ctx.evidence, ctx.books, ctx.payload, ctx.generate, ctx.root
    notes, opinions, material, duplicates = [], [], [], []
    # A unit holds some sections only; the whole article's headings show what the others cover.
    article = [dict(index=index, title=section["draft"]["title"],
                    subheadings=[block["text"] for block in section["draft"]["blocks"] if block.get("kind") == "heading"])
               for index, section in enumerate(sections)]

    def review_unit(item, generate):
        unit_index, group = item
        subset = {eid: evidence[eid] for index in group for eid in sections[index]["candidate"]["dispositions"]}
        allowed, necessary, owned = {}, {}, {}
        for index in group:
            own = {eid: evidence[eid] for eid in sections[index]["candidate"]["dispositions"]}
            owned[index] = set(own) - set(sections[index].get('borrowed_evidence', ()))
            extra = context_mod.source_necessary_evidence(evidence, own)
            necessary.update(extra)
            allowed[index] = set(own) | set(extra)
        unit_sections = [dict(index=index, title=sections[index]["draft"]["title"],
                              blocks=deepcopy(sections[index]["draft"]["blocks"])) for index in group]
        unit_payload = dict(task=task, scope=payload["scope"], sections=unit_sections, article_outline=article,
                            evidence={eid: context_mod.synthesis_evidence_view(row) for eid, row in subset.items()})
        if necessary:
            unit_payload['necessary_source_evidence'] = {
                eid: context_mod.synthesis_evidence_view(row) for eid, row in necessary.items()}
        if paragraphs := context_mod.source_paragraphs(subset):
            unit_payload["paragraphs"] = paragraphs
        unit_payload.update(context_mod.restricted_context(payload, subset))
        if context := context_mod.synthesis_source_context(subset, books):
            unit_payload["source_context"] = context
        if related := context_mod.related_candidates(subset, evidence):
            unit_payload["related_candidates"] = related

        def check(result):
            if not isinstance(result, dict) or set(result) != {"sections"} or not isinstance(result["sections"], list):
                raise ValueError("review revision must contain sections")
            indices = []
            for row in result["sections"]:
                if (not isinstance(row, dict) or set(row) - {"duplicate_evidence"} != {"index", "title", "blocks"}
                        or type(row["index"]) is not int or row["index"] not in group
                        or not isinstance(row["blocks"], list)):
                    raise ValueError("invalid reviewed section: " + repr(row)[:500])
                indices.append(row["index"])
            if sorted(indices) != group:
                raise ValueError("reviewed sections must preserve the supplied section indices")
            return result

        instructions = (
            "Review the supplied merged synthesis sections for material cross-section and within-section "
            "defects: contradictions, nonnumeric duplicate assertions, attribution, coverage, logical support, scope and "
            "uncertainty. Return findings only; do not write or revise the draft.")
        review_scope = (
            "Check material coverage, source fidelity, attribution, numbers, comparability, counterevidence, "
            "uncertainty and logical support across the supplied sections. Allow comparisons jointly supported by "
            "multiple evidence IDs; preserve each value, unit, date, attribution and qualification. Do not hide "
            "unsupported claims in notes, headings or abstracts. Disclose gaps in limitations without inferring "
            "facts about unseen source content. A supported partial answer with explicit limits is valid. "
            "article_outline lists every section title and subheading of the whole article: content that belongs under "
            "another of its sections is written there, so do not report it as missing from the supplied sections. "
            "necessary_source_evidence contains selected original context from the same sources, with locations. "
            "Consider its scope before judging a note or statement; do not infer applicability from source alone. "
            "A table note making a source-based factual assertion needs its own note_evidence_ids. "
            "Report a missing mapping as a table-note issue when the assertion is material; a source label alone "
            "is not a factual assertion. Use available evidence to assess the assertion, and disclose any gap. "
            "Do not review publication formatting or rewrite valid wording. " + synthesis_contracts_mod.SEMANTIC_CHECKS)
        audit = {}
        try:
            result = collaboration.run(
                generate, instructions, unit_payload, stage="synthesis", expected={"sections": "list"},
                checkpoint=root / f"review-unit-{unit_index}", audit=audit,
                initial={"sections": unit_sections}, validate_result=check,
                invalid_output=host.InvalidModelOutput, review_scope=review_scope,
                protocol=wire_mod.REVIEW_EVIDENCE_PROTOCOL,
                patch=patch_mod.ReviewPatch({eid: evidence[eid] for ids in allowed.values() for eid in ids},
                                  books, task["language"].lower().startswith("zh"), section_evidence=allowed,
                                  related=unit_payload.get("related_candidates"), necessary=necessary,
                                  owned_evidence=owned))
        except collaboration.ReviewBlocked as exc:
            return group, None, [collaboration.OPEN_PREFIX + "合并复核未完成：" + collaboration.feedback(exc)[:400]], {}
        return group, result, [], audit

    # Units cover disjoint sections and read only shared evidence, so they run in parallel;
    # their results are applied in unit order, keeping notes and opinions in the serial order.
    for group, result, unit_notes, audit in calls.fan_out(
            enumerate(review_unit_groups(sections)), review_unit, generate):
        notes.extend(unit_notes)
        for name, row in audit.get('duplicate_issues', {}).items():
            snapshot = audit['duplicate_drafts'][name]
            original_sections = list(sections)
            for part in snapshot['sections']:
                index = part['index']
                original_sections[index] = dict(sections[index], draft=dict(sections[index]['draft'],
                                                                            blocks=part['blocks']))
            duplicates.append(duplicate_finding(original_sections, row, evidence))
        if result is None:
            continue
        findings = audit.get("material_issues", {})
        material.extend(collaboration.open_note(row) for row in findings.values())
        failed = set()
        revised = {row["index"]: row for row in result["sections"]}
        for index in group:
            if index not in revised:
                continue
            current = sections[index]
            candidate = dict(current["draft"], blocks=revised[index]["blocks"])
            if removed := [*current["draft"].get("duplicate_evidence", []),
                           *revised[index].get("duplicate_evidence", [])]:
                candidate["duplicate_evidence"] = list(dict.fromkeys(removed))
            section_evidence = {eid: evidence[eid] for eid in current["candidate"]["dispositions"]}
            permitted = context_mod.source_necessary_evidence(evidence, section_evidence)
            cited = {eid for block in candidate['blocks'] for eid in draft_mod.block_evidence(block)}
            foreign = cited - section_evidence.keys()
            if foreign - permitted.keys():
                notes.append(collaboration.OPEN_PREFIX + f"「{current['draft']['title']}」复核引用超出同源必要证据，保留原稿。")
                failed.add(index)
                continue
            section_evidence.update({eid: permitted[eid] for eid in foreign})
            try:
                updated, markdown, normalized, _, _ = draft_mod.validate_draft(
                    candidate, section_evidence, task, books, section_title=current["draft"]["title"],
                    retained=context_mod.retained_evidence(current["candidate"]),
                    importance=current["draft"].get("important_evidence"),
                    limitations=current["draft"].get("limitations", []), allow_open_omissions=True)
            except draft_mod.SynthesisDefect as exc:
                # ReviewPatch only replaces sentences, so these block indices also
                # identify the retained partition. Its compiled paragraph IDs may differ.
                notes.append(collaboration.OPEN_PREFIX + f"「{current['draft']['title']}」复核修订未通过程序校验，"
                             "保留原稿：" + exc.diagnostic(300, section=index))
                failed.add(index)
                continue
            borrowed = set(current.get('borrowed_evidence', ())) | foreign
            sections[index] = dict(candidate=updated, markdown=markdown, draft=normalized,
                                   borrowed_evidence=sorted(borrowed))
        # A rejected section keeps its draft, so the findings located in it stay open. Only a single-section unit
        # may leave a finding's section out.
        unresolved = dict(audit.get("open_issues", {}))
        single = group[0] if len(group) == 1 else None
        for name, row in findings.items():
            section = row.get("section", single)
            # An unlocated finding may carry any value here; collaboration already left it in open_issues.
            if type(section) is int and section in failed:
                unresolved[name] = row
        opinions.extend(collaboration.open_note(row) for row in unresolved.values())
    return sections, notes, opinions, material, duplicates
