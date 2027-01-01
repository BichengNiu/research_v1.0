"""Synthesis repair: targeted repair and abstract repair."""
from copy import deepcopy
import json
import re
from pathlib import Path

from research_core import common
from research_core import document
from research_app import calls, host
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, draft as draft_mod
from research_app.stages.synthesis import patch as patch_mod

def repair_support(evidence, messages, cited):
    """Section evidence whose quote/value/period/title/date contains a reported unsupported number."""
    wanted = set()
    for message in messages:
        # One block message lists every failing sentence of the section ("S002: ...: 91, 2027; S008: ...: 5, 6").
        for numbers in re.findall(r"unsupported numbers in cited sentence: ([^;]+)", message):
            wanted.update(str(number) for number in document.amount_tokens(numbers))
    if not wanted:
        return {}
    candidates = []
    for eid, row in evidence.items():
        if eid in cited:
            continue
        fields = ("quote", "value_literal", "reference_period", "report_title", "publication_date")
        numbers = {str(number) for field in fields
                   for number in document.amount_tokens(str(row.get(field) or ""))}
        if matched := wanted & numbers:
            candidates.append((len(matched), eid))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return {eid: context_mod.synthesis_evidence_view(evidence[eid]) for _, eid in candidates[:12]}


class RepairSkipped(ValueError):
    """The bounded repair is not (or no longer) attempted; the missing items are disclosed instead."""


def locate_missing(draft, evidence, missing):
    """Sentences that state a missing item's complete value literal and name its institution, found by literal match.

    Only a mechanical comparison: the same value-boundary, unit and institution-name checks the compiler uses.
    Qualitative items have no value literal and are never located.
    """
    found = {}
    for eid in missing:
        row = evidence[eid]
        if not document.known(row.get("value_literal")):
            continue
        institution = document.known(row.get("original_institution"))
        for index, block in enumerate(draft["blocks"]):
            slots = patch_mod.claim_slots(block)
            for ordinal, (group, position) in enumerate(slots or ()):
                text = patch_mod.claim_sentence(group[position])
                if document.stated_values(text, row) and (
                        not institution or document.names_institution(text, institution, row.get("quote", ""))):
                    found.setdefault(eid, []).append((index, ordinal))
    return found


def skip_repair(generate, checkpoint, identity, reason):
    """Record a skipped repair in the audit once, however often the same request is met again on resume."""
    path = Path(checkpoint) / "skipped-repairs" / (identity + ".json")
    first = not path.is_file()
    if calls.recorded_refusal(path, generate) is None:
        calls.save_refusal(path, generate, dict(reason=reason))
    if first:
        progress = getattr(generate, "run_progress", None)
        if isinstance(progress, calls.RunProgress):
            progress.record_skipped_repair(reason)
    return RepairSkipped(reason)


def patch_key(row):
    """What a sentence holds after a patch: its text, the evidence it cites and its note."""
    text, note = row["cells"] if "cells" in row else row.get("text"), row.get("note")
    # A draft sentence may hold a note of any JSON type; the key must stay hashable.
    return (text if isinstance(text, str) else json.dumps(text, ensure_ascii=False),
            frozenset(row.get("evidence_ids") or ()),
            note if note is None or isinstance(note, str) else json.dumps(note, ensure_ascii=False),
            json.dumps(row.get("calculations", []), sort_keys=True, ensure_ascii=False))


def targeted_repair(generate, checkpoint, draft, defect, evidence, task, *, section_title, attempt, tried=None,
                    advisory=False, support_context=None, migration=False, additional_evidence=()):
    """Repair failing sentences by patch (and whole malformed blocks) and add missing important evidence.

    tried collects the patches of earlier attempts on the same draft: a sentence that still fails the program check
    after one is not written again with the same text and citations, which the same check would reject again.

    """
    tried = set() if tried is None else tried
    zh = task["language"].lower().startswith("zh")
    indices = sorted(defect.blocks)
    failing, sentence_targets, required, optional, note_targets = [], {}, {}, set(), set()
    cited = set()
    # The required items the request must write, then the model's own suggestions the request may also carry.
    requested = list(defect.missing)
    suggested = [eid for eid in defect.suggested if eid not in requested][
        :max(0, synthesis_contracts_mod.SYNTHESIS_REPAIR_SUGGESTED_LIMIT - len(requested))]

    def claim_rows(block, slots):
        return [dict(claim=ordinal, **patch_mod.claim_view(block, group[position]))
                for ordinal, (group, position) in enumerate(slots)]

    for index in indices:
        block = draft["blocks"][index]
        cited |= draft_mod.block_evidence(block)
        entry = dict(index=index, block=patch_mod.without_covers(block), errors=defect.blocks[index])
        slots = patch_mod.claim_slots(block)
        located = {}
        if slots is not None:
            located = {row["claim"]: row for row in defect.sentences.get(index, []) if row['claim'] is not None}
            if any(row['claim'] is None for row in defect.sentences.get(index, [])):
                note_targets.add(index)
                entry['note_target'] = block.get('note', '')
            for ordinal in patch_mod.failing_claims(block, evidence, zh):
                located.setdefault(ordinal, dict(claim=ordinal))
            if not located and index not in note_targets:
                try:
                    document.compile_block(deepcopy(block), evidence, zh, [], [])
                except (ValueError, KeyError, TypeError):
                    # Every sentence compiles alone but the block does not: the fault is in a block-level
                    # field (for example its note), which no sentence patch can reach.
                    slots = None
        if slots is None:
            entry["mode"] = "block"
            entry["failing_sentences"] = defect.sentences.get(index, [])
        else:
            if located:
                required[index] = set(located)
            # A defect found only at block level (for example an AI finding) lets any sentence of the block change.
            sentence_targets[index] = set(located) or (set() if index in note_targets else set(range(len(slots))))
            entry.update(mode="sentences", patchable_claims=sorted(sentence_targets[index]),
                         claims=claim_rows(block, slots),
                         failing_sentences=[dict(row, statement=row.get("statement",
                                                 patch_mod.claim_sentence(slots[ordinal][0][slots[ordinal][1]])),
                                                 evidence_ids=row.get("evidence_ids",
                                                                      slots[ordinal][0][slots[ordinal][1]].get("evidence_ids", [])),
                                                 **({"previous_patch_failed": True}
                                                    if patch_key(slots[ordinal][0][slots[ordinal][1]]) in tried
                                                    else {}))
                                            for ordinal, row in sorted(located.items())])
        failing.append(entry)
    block_mode = {entry["index"] for entry in failing if entry["mode"] == "block"}
    missing = {eid: evidence[eid]["summary"] for eid in requested}
    optional_items = {eid: evidence[eid]["summary"] for eid in suggested}
    cited |= set(requested) | set(suggested) | (set(additional_evidence) & evidence.keys())
    matched, locations, outline = [], {}, []
    if not indices:
        # Nothing failed: the model has no sentence to fix and no body to see. Give it the body and, for each item
        # the body already states literally, the sentence that can take the missing citation.
        located = locate_missing(draft, evidence, requested + suggested)
        locations = {eid: [dict(block=block, claim=claim) for block, claim in places] for eid, places in located.items()}
        for index in sorted({block for places in located.values() for block, _ in places}):
            block, slots = draft["blocks"][index], patch_mod.claim_slots(draft["blocks"][index])
            ordinals = sorted({claim for places in located.values() for at, claim in places if at == index})
            sentence_targets[index] = set(ordinals)
            optional.add(index)
            cited |= draft_mod.block_evidence(block)
            matched.append(dict(index=index, block=patch_mod.without_covers(block), errors=[], mode="sentences",
                                patchable_claims=ordinals,
                                claims=claim_rows(block, slots), failing_sentences=[]))
    if not indices or requested:
        # A request that also carries failing sentences must still be able to place the missing items: without the
        # body outline the model patches only and the missing items cost a second request.
        for index, block in enumerate(draft["blocks"]):
            slots = patch_mod.claim_slots(block)
            text = (" ".join(patch_mod.claim_sentence(group[position]) for group, position in slots) if slots
                    else str(block.get("text", "")) if isinstance(block, dict) else "")
            outline.append(dict(index=index, kind=block.get("kind") if isinstance(block, dict) else None,
                                text=text[:80]))
    messages = [message for index in indices for message in defect.blocks[index]]
    support = repair_support(evidence, messages, cited)
    # A malformed ID or an empty citation list leaves nothing the model can cite; supply the section's evidence.
    malformed = any("invalid ID" in message or "unknown claim evidence" in message
                    or "invalid string list" in message for message in messages)
    rows = {eid: context_mod.synthesis_evidence_view(evidence[eid]) for eid in sorted(evidence if malformed else cited)
            if eid in evidence}
    rows.update(support)
    prompt = (
        "Repair only the supplied failing blocks of the assigned section. Return only "
        '{"patches":[{"block":0,"claim":0,"text":"","evidence_ids":[]}],"note_patches":[{"block":0,"note":"","evidence_ids":[]}],"replacements":[{"index":0,"block":{}}],'
        '"additions":[{"after":-1,"block":{}}]}. '
        "Each failing block has a mode. For mode sentences, change only sentences: return one patch for every "
        "sentence in failing_sentences, giving block, claim (the sentence number in the block's claims), the new "
        "text and its evidence_ids, with an optional note. A claim shown with cells is a table row: its patch "
        "gives cells, a list of one string per header, instead of text. " + patch_mod.NOTE_RULE + " A patch "
        "must name a claim listed in patchable_claims; never repeat or rewrite an unnamed sentence. For a block with "
        "note_target, use note_patches to replace its actual block note; do not put it in a row or sentence note. "
        "A sourced table note may include evidence_ids from evidence; omit that field for an uncited note. "
        "support_context contains evidence cited by the audit from other sections for interpretation only; "
        "cite only IDs in evidence. "
        "When the block has no "
        "located failing sentence, patch only the sentences the error requires. For mode block, return exactly "
        "one replacement for that block (the block itself is malformed). Do not replace a mode sentences block "
        "and do not patch a mode block block. A failing sentence marked previous_patch_failed was already rewritten "
        "once and still fails: do not write it again with the same text, citations and note. supporting_evidence "
        "lists supplied evidence IDs whose quote, value, period, title or date contains a reported unsupported "
        "number; when the number is factual, cite one of them, otherwise remove the number. Every patched "
        "sentence must cite supplied evidence IDs. Use additions only to "
        "write missing important evidence; cite the supplied evidence IDs and keep each institution's claim "
        "separately attributed. suggested_evidence lists the model's own earlier important items; they are optional, "
        "write them only when they fit and never at the cost of a required item. When failing_blocks is empty, "
        "nothing failed: missing_important_evidence must be written. When failing_blocks is not empty, also write "
        "every missing_important_evidence item in this same response as additions, alongside the patches. "
        "body_outline lists every block with its index; "
        "matched_blocks give the sentences of blocks that already state a missing item's value and institution "
        "literally (missing_locations names them), and only those listed in patchable_claims may be patched, to "
        "cite the missing evidence too while keeping the sentence otherwise as it is. Otherwise return additions "
        "(after = the index of the block to follow, -1 for the start). "
        "Do not remove or rewrite content to address repetition; duplicate findings are recorded for the researcher. "
        "Do not return a complete article. "
        "Follow the shared body-block contract:\n" + collaboration.SYNTHESIS_BLOCK_RULE)
    if migration:
        prompt = prompt.replace("Use additions only to write missing important evidence;",
                                "Use additions to write missing important evidence or move content from a located table row note;")
        prompt = prompt.replace("For a block with note_target, use note_patches to replace its actual block note;",
                                "For a located table, use note_patches to replace its actual block note when needed;")
        prompt += (" For the located table only, you may move content from the flagged row note "
                   "to that table note or a new paragraph immediately after that table. Preserve supported "
                   "substantive information unless the finding calls for its correction or removal. "
                   "Use only supplied section evidence and do not modify unrelated locations.")
    prompt += (" Preserve the source relationship and uncertainty when repairing a claim; "
               "do not change a comparison period or narrow an unknown scope without evidence.")
    payload = dict(task=task, section=section_title, failing_blocks=failing,
                   missing_important_evidence=missing, suggested_evidence=optional_items,
                   matched_blocks=matched, missing_locations=locations, body_outline=outline,
                   evidence=rows, total_blocks=len(draft["blocks"]),
                   supporting_evidence=sorted(support), validation_feedback="")
    if support_context:
        payload['support_context'] = support_context
    identity = common.key(["targeted-repair", collaboration.execution_key(generate), prompt, payload, attempt])
    path = checkpoint / "repairs" / (identity + ".json")
    refused = checkpoint / "refused-repairs" / path.name
    skipped = checkpoint / "skipped-repairs" / path.name
    if not path.is_file() and not indices and (record := calls.recorded_refusal(skipped, generate)):
        calls.note_reused(generate)
        raise RepairSkipped(record["reason"])
    if not path.is_file() and (advisory or not indices) and (record := calls.recorded_refusal(refused, generate)):
        calls.note_reused(generate)
        raise ValueError(record["error"])
    if not indices and len(requested) >= synthesis_contracts_mod.SYNTHESIS_REPAIR_SKIP_MISSING and not path.is_file():
        raise skip_repair(generate, checkpoint, identity, synthesis_contracts_mod.SKIP_LARGE_MISSING)

    def checked(response):
        if (not isinstance(response, dict) or not response
                or not set(response) <= {"patches", "note_patches", "replacements", "additions"}):
            raise ValueError("repair must contain patches, replacements and/or additions")
        patches = response.get("patches", [])
        note_patches = response.get('note_patches', [])
        replacements = response.get("replacements", [])
        additions = response.get("additions", [])
        if advisory and (replacements or additions and not migration):
            raise ValueError("an advisory repair may only patch the supplied sentences")
        if not all(isinstance(value, list) for value in (patches, note_patches, replacements, additions)):
            raise ValueError("patches/replacements/additions must be lists")
        allowed_notes = note_targets | ({i for i in indices if draft["blocks"][i].get("kind") == "table"} if migration else set())
        if (any(not isinstance(row, dict) or not {'block', 'note'} <= set(row)
                or set(row) - {'block', 'note', 'evidence_ids'}
                or type(row['block']) is not int or row['block'] not in allowed_notes
                or not isinstance(row['note'], str)
                or ('evidence_ids' in row and (draft['blocks'][row['block']].get('kind') != 'table'
                    or not row['note'] or not isinstance(row['evidence_ids'], list) or not row['evidence_ids']
                    or any(not isinstance(eid, str) or eid not in evidence for eid in row['evidence_ids'])))
                for row in note_patches)
                or not note_targets <= {row['block'] for row in note_patches}
                or len(note_patches) != len({row['block'] for row in note_patches})):
            raise ValueError('note patches must address every supplied block note exactly once')
        named, rewrites = set(), []
        for row in patches:
            if (not isinstance(row, dict) or type(row.get("block")) is not int or type(row.get("claim")) is not int
                    or row["claim"] not in sentence_targets.get(row["block"], ())
                    or (row["block"], row["claim"]) in named):
                raise ValueError("patch must name a supplied failing sentence exactly once")
            named.add((row["block"], row["claim"]))
            rewrites.append(row)
            group, position = patch_mod.claim_slots(draft["blocks"][row["block"]])[row["claim"]]
            # A wrong shape is reported before a repeat.
            claim = patch_mod.patched_claim(group[position], row, draft["blocks"][row["block"]].get("headers", ()))
            if patch_key(claim) in tried:
                raise ValueError(f"patch {row['block']}:{row['claim']} repeats a sentence that an earlier repair "
                                 "wrote and the program check rejected again; remove each unsupported number, cite "
                                 'a supplied supporting_evidence ID that contains it, or fix or delete ("note": "") '
                                 "a faulty note")
        for index, claims in required.items():
            if unpatched := sorted(claim for claim in claims if (index, claim) not in named):
                raise ValueError("repair must patch every failing sentence: "
                                 + ", ".join(f"{index}:{claim}" for claim in unpatched))
            if not any(block == index for block, _ in named):
                raise ValueError(f"repair must patch a sentence of failing block {index}")
        for index in sentence_targets.keys() - required.keys() - optional - note_targets:
            if not any(block == index for block, _ in named):
                raise ValueError(f"repair must patch a sentence of failing block {index}")
        seen = set()
        clean_replacements = []
        for row in replacements:
            if (not isinstance(row, dict) or set(row) != {"index", "block"}
                    or type(row["index"]) is not int or row["index"] not in block_mode
                    or not isinstance(row["block"], dict) or row["index"] in seen):
                raise ValueError("replacement must name a supplied failing block exactly once")
            seen.add(row["index"])
            clean_replacements.append(row)
        if missing_indices := sorted(block_mode - seen):
            raise ValueError("repair must replace every failing block: " + ", ".join(map(str, missing_indices)))
        clean_additions = []
        for row in additions:
            if (not isinstance(row, dict) or set(row) != {"after", "block"}
                    or type(row["after"]) is not int or not -1 <= row["after"] < len(draft["blocks"])
                    or not isinstance(row["block"], dict)):
                raise ValueError("invalid added block")
            if migration and (row["after"] not in indices
                              or draft["blocks"][row["after"]].get("kind") != "table"
                              or row["block"].get("kind") != "paragraph"):
                raise ValueError("advisory additions must be paragraphs immediately after a located table")
            clean_additions.append(row)
        if not patches and not note_patches and not clean_replacements and not clean_additions:
            raise ValueError("repair returned no blocks")
        return rewrites, note_patches, clean_replacements, clean_additions

    def empty_feedback():
        sentences = "; ".join(f"{entry['index']}:{row['claim']} \"{row.get('statement', '')}\" cites "
                              f"{row.get('evidence_ids', [])}"
                              for entry in failing if entry["mode"] == "sentences"
                              for row in entry["failing_sentences"])
        blocks = ", ".join(str(entry["index"]) for entry in failing if entry["mode"] == "block")
        items = "; ".join(f"{eid}: {summary}" for eid, summary in missing.items())
        return ("Your previous response contained no patches, replacements or additions. "
                + ("You must return at least one patch for each failing sentence (block:claim) " + sentences
                   if sentences else "No sentence is named as failing")
                + ("; replace block(s) " + blocks if blocks else "")
                + (". Missing important evidence to write: " + items
                   + (". Also write them with additions" if indices else
                      ". Return additions (new blocks after a block index of body_outline) or patches of sentences"
                      " listed in patchable_claims that add the missing citation") if items else "")
                + ". Cite only the supplied evidence IDs " + ", ".join(sorted(rows))
                + " (supporting_evidence lists those containing the reported numbers).")

    if path.is_file():
        patches, note_patches, replacements, additions = checked(common.load_record(path))
        calls.note_reused(generate)
    else:
        error = ""
        for _ in range(2):
            calls_before = getattr(getattr(generate, "run_progress", None), "calls", None)
            try:
                response, withdraw = calls.judged_call(generate, prompt, dict(payload, validation_feedback=error))
            except (host.ModelTransportError, host.OutputTruncated):
                raise
            except host.InvalidModelOutput as exc:
                error = collaboration.feedback(exc)
                continue
            # A response replayed from the response cache is not a new model call and is not counted again.
            live = calls_before is not None and generate.run_progress.calls > calls_before
            try:
                patches, note_patches, replacements, additions = checked(response)
            except (ValueError, KeyError, TypeError) as exc:
                withdraw()
                summary = dict(failing_blocks=indices, missing_count=len(requested), suggested_count=len(suggested),
                               feedback_hash=common.key(error))
                draft_mod.save_rejected(checkpoint, "repair", response, exc, summary)
                if isinstance(response, dict) and not any(response.get(key) for key in ("patches", "replacements", "additions")):
                    if live:
                        calls.note_empty_repair(generate)
                    if not indices:
                        # Nothing was reported failing: a second identical question drew no answer in the batch N
                        # runs, so the items are disclosed instead.
                        raise skip_repair(generate, checkpoint, identity, synthesis_contracts_mod.SKIP_EMPTY_RETRY) from exc
                    error = empty_feedback()
                else:
                    error = collaboration.feedback(exc)
                continue
            common.save_record(path, response)
            break
        else:
            message = "定向修复响应无效：" + error
            if advisory or not indices:
                calls.save_refusal(refused, generate, {"error": message})
            raise ValueError(message)
    repaired = patch_mod.apply_patches(draft, patches, sentence_targets)
    for row in note_patches:
        block = repaired['blocks'][row['block']]
        old_note = block.get('note')
        if row['note']:
            block['note'] = row['note']
        else:
            block.pop('note', None)
        if 'evidence_ids' in row:
            block['note_evidence_ids'] = row['evidence_ids']
        elif row['note'] != old_note:
            block.pop('note_evidence_ids', None)
    for row in patches:
        group, position = patch_mod.claim_slots(repaired["blocks"][row["block"]])[row["claim"]]
        tried.add(patch_key(group[position]))
    replaced = {row["index"]: row["block"] for row in replacements}
    blocks = [replaced.get(index, block) for index, block in enumerate(repaired["blocks"])]
    # Insert from the end so earlier insertions never shift later positions; equal positions keep model order.
    for row in sorted(reversed(additions), key=lambda row: row["after"], reverse=True):
        blocks.insert(row["after"] + 1, row["block"])
    repaired["blocks"] = blocks
    return repaired


def abstract_claim_errors(abstract, evidence, included, zh, units):
    """Mechanical check of the whole abstract; the same check, claim by claim, locates the failing sentences."""
    for ordinal, claim in enumerate(abstract):
        if isinstance(claim, dict) and claim.get('evidence_ids') == []:
            raise ValueError(f'abstract claim {ordinal + 1} requires at least one included evidence ID')
    document.validate_abstract(document.render_claims(abstract, evidence, zh), included, evidence, units)


def repair_global_abstract(generate, root, abstract, evidence, included, zh, units):
    """One bounded sentence patch of a rejected global abstract, or None when it cannot be repaired.

    Only the sentences that fail the program check on their own are named; the model gets each with its cited
    evidence and the body evidence that really contains the reported number. Every other sentence stays verbatim.
    """
    if (not isinstance(abstract, list) or not all(isinstance(claim, dict) for claim in abstract)
            or not all(isinstance(claim.get("evidence_ids", []), list) for claim in abstract)):
        return None  # a malformed claim has no sentence to patch; the ordinary retry path handles it
    failing = {}
    for ordinal, claim in enumerate(abstract):
        try:
            abstract_claim_errors([claim], evidence, included, zh, units)
        except (ValueError, KeyError, TypeError) as exc:
            failing[ordinal] = str(exc)
    if not failing:
        return None
    cited = {eid for ordinal in failing for eid in abstract[ordinal].get("evidence_ids", [])
             if isinstance(eid, str) and eid in evidence}
    body = {eid: evidence[eid] for eid in included}
    support = repair_support(body, list(failing.values()), cited)
    empty_citations = any(not abstract[ordinal].get('evidence_ids') for ordinal in failing)
    available = included if empty_citations else cited | set(support)
    rows = {eid: context_mod.synthesis_evidence_view(evidence[eid]) for eid in sorted(available)}
    prompt = (
        "Repair only the abstract sentences named in failing_sentences. Return only "
        '{"patches":[{"claim":0,"text":"","evidence_ids":[]}]}, one patch for every sentence in failing_sentences. '
        "Leave every other sentence unchanged. "
        "supporting_evidence lists included body evidence IDs whose quote, value, period, title or date contains a "
        "reported unsupported number; when the number is factual, cite one of them, otherwise remove the number. "
        "Every patched sentence requires at least one supplied included evidence ID. For an empty citation, "
        "the evidence map includes the body evidence and its source anchors so you can select support. "
        "Cite only supplied evidence IDs and add no new fact.")
    payload = dict(language="zh" if zh else "en",
                   abstract=[dict(claim=ordinal, text=claim.get("text"), evidence_ids=claim.get("evidence_ids"))
                             for ordinal, claim in enumerate(abstract)],
                   failing_sentences=[dict(claim=ordinal, text=abstract[ordinal].get("text"),
                                           evidence_ids=abstract[ordinal].get("evidence_ids"), error=error)
                                      for ordinal, error in sorted(failing.items())],
                   supporting_evidence=sorted(support), evidence=rows, validation_feedback="")

    def apply(response):
        if not isinstance(response, dict) or set(response) != {"patches"} or not isinstance(response["patches"], list):
            raise ValueError("abstract repair must be {patches:[...]}")
        named = []
        for row in response["patches"]:
            if (not isinstance(row, dict) or set(row) != {"claim", "text", "evidence_ids"}
                    or type(row["claim"]) is not int or row["claim"] not in failing or row["claim"] in named
                    or not isinstance(row["text"], str) or not isinstance(row["evidence_ids"], list)):
                raise ValueError("patch must name a failing abstract sentence exactly once")
            named.append(row["claim"])
        if unpatched := sorted(set(failing) - set(named)):
            raise ValueError("abstract repair must patch every failing sentence: " + ", ".join(map(str, unpatched)))
        repaired = deepcopy(abstract)
        for row in response["patches"]:
            repaired[row["claim"]] = dict(text=row["text"], evidence_ids=row["evidence_ids"])
        return repaired

    identity = common.key(["abstract-sentence-repair", collaboration.execution_key(generate), prompt, payload])
    path = Path(root) / "repairs" / (identity + ".json")
    if path.is_file():
        calls.note_reused(generate)
        return apply(common.load_record(path))
    refused = Path(root) / "refused-repairs" / path.name
    if calls.recorded_refusal(refused, generate):
        calls.note_reused(generate)
        return None
    try:
        response, repaired = calls.checked_call(
            generate, prompt, payload, apply, attempts=1, error_prefix="",
            reject=lambda response, exc: draft_mod.save_rejected(root, "abstract-repair", response, exc),
            call_errors=(host.InvalidModelOutput,), check_errors=(ValueError,))
    except (host.ModelTransportError, host.OutputTruncated):
        raise
    except ValueError as exc:
        calls.save_refusal(refused, generate, {"error": str(exc)})
        return None
    common.save_record(path, response)
    return repaired
