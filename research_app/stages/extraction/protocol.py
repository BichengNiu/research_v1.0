"""Compact atom protocol: the model call, number and visual anchoring and offsets."""
from collections import defaultdict
import re

from research_core import common
from research_core import validate
from research_app import chatgpt, claude, host
from research_app.stages.extraction import contracts


def compact_blocks(rows, *, excerpt_ranges, excerpts, short_ids):
    return {short_ids[row["chunk_id"]]: {"kind": row["kind"],
            "excerpts": {key: excerpts[key]["quote"] for _, _, key in excerpt_ranges[row["chunk_id"]]}}
            for row in rows}


def atom_block(row, *, excerpts, numeric_tokens, short_ids):
    source_id = row.get("source_id")
    token = numeric_tokens.get(str(source_id))
    if token is not None:
        return short_ids[token["chunk_id"]]
    excerpt = excerpts.get(str(source_id))
    return excerpt["block"] if excerpt else None


def failed_atom(row, error, *, excerpts, numeric_tokens):
    """A returned atom that could not be expanded, kept so the researcher sees it if nothing recovers it."""
    row = row if isinstance(row, dict) else {}
    value = next((item.get("value") for item in row.get("details", [])
                  if isinstance(item, dict) and item.get("field") == "value"), None)
    source_id = str(row.get("source_id"))
    token, excerpt = numeric_tokens.get(source_id), excerpts.get(source_id)
    if token is not None and value is None:
        value = token["token"]
    return dict(summary=str(row.get("claim") or row.get("source_id") or "未命名信息"), value=value,
                reason=str(error), value_start=token["start"] if token else None,
                quote=excerpt["quote"] if excerpt else None, quote_start=excerpt["start"] if excerpt else None)


def expand_atom(row, block=None, *, anchor_sources, compact, excerpts, numeric_tokens, original_ids, short_ids, source_blocks):
    if not isinstance(row, dict) or {"block", "quote", "number"} & row.keys():
        raise ValueError("source_id is the only primary source locator")
    # Project semantic fields explicitly. Review envelope fields have no
    # place in an evidence record and cannot become persisted atom metadata.
    atom = {key: row[key] for key in ("source_id", "claim", "subjects", "class", "why",
                                      "details", "relation_anchors") if key in row}
    block_key = atom_block(atom, excerpts=excerpts, numeric_tokens=numeric_tokens, short_ids=short_ids)
    if block_key not in compact["target"] or (block is not None and block_key != block):
        raise ValueError(f"atom must belong to its target block, not {block_key!r}")
    cid = original_ids[block_key]
    class_code = atom.pop("class")
    subtype = contracts.COMPACT_SUBTYPES.get(class_code, class_code)
    source_id = atom.pop("source_id")
    if not isinstance(source_id, str):
        raise ValueError("source_id is the only primary source locator")
    number = source_id if source_id in numeric_tokens else None
    excerpt = anchor_sources.get(source_id)
    if excerpt is not None:
        atom.update(quote=excerpt["quote"], quote_start=excerpt["start"])
    for detail in atom.pop("details", []):
        if (not isinstance(detail, dict) or not {"field", "value"} <= detail.keys()
                or (detail.keys() - {"field", "value"}).difference(contracts.COMPACT_ATOM_DETAILS)):
            raise ValueError('details entries must be {"field":"allowed name","value":"source-supported value"}')
        # Sibling fields are additional details, applied after the primary field.
        siblings = ((key, value) for key, value in detail.items() if key not in ("field", "value"))
        for field, value in ((detail["field"], detail["value"]), *siblings):
            if field not in contracts.COMPACT_ATOM_DETAILS:
                raise ValueError("invalid or duplicate atom detail")
            if field not in atom:
                atom[field] = value
            elif atom[field] != value:
                if (field not in ("geography", "attribution", "original_institution")
                        or not (common.nonempty(atom[field]) and common.nonempty(value))):
                    raise ValueError("invalid or duplicate atom detail")
                atom[field] += "、" + value
    atom.update(chunk_id=cid, information_type=contracts.ATOM_PRIMARY_TYPES[subtype], information_subtype=subtype,
                summary=atom.pop("claim"), classification_reason=atom.pop("why"))
    if number is None and atom.get("value") is not None and not common.nonempty(atom.get("value_literal")):
        # Restore a missing numeric anchor only from a unique exact occurrence
        # in the candidate's source quotation; never choose among ambiguous values.
        value = validate.normalize_number(str(atom["value"]))
        quote = atom.get("quote")
        start = exact_offset(source_blocks[cid]["text"], quote, atom.get("quote_start"))
        end = start + len(quote)
        matches = []
        for key, token in numeric_tokens.items():
            if token["chunk_id"] != cid or not start <= token["start"] <= end-len(token["token"]):
                continue
            literal = token["token"]
            printed = validate.FRACTIONS.get(literal) or validate.printed_value(literal)[0]
            if printed is not None and validate.normalize_number(printed) == value:
                matches.append((key, printed_after(source_blocks[cid], token, atom.get("unit"))))
        if len(matches) > 1:
            same_unit = [pair for pair in matches if pair[1]]
            if len(same_unit) == 1:
                matches = same_unit
        if len(matches) == 1:
            number = matches[0][0]
        elif matches:
            raise ValueError("ambiguous numeric occurrence; select its exact number ID")
        else:
            bare = [match for match in validate.VALUE.finditer(quote)
                    if validate.normalize_number(match.group()) == value]
            if len(bare) != 1:
                raise ValueError("numeric claim requires an exact source number ID or value_literal")
            match = bare[0]
            literal = match.group()
            unit = atom.get("unit")
            if common.nonempty(unit) and unit != "unknown" and quote[match.end():].startswith(unit):
                literal += unit
            atom.update(value_literal=literal, value_start=start + match.start())
    if number is None and excerpt is not None and common.nonempty(atom.get("value_literal")) \
            and "value_start" not in atom and excerpt["quote"].count(atom["value_literal"]) > 1:
        # Which occurrence the claim means is semantic; name the candidates instead of guessing.
        literal, start = atom["value_literal"], excerpt["start"]
        ids = [key for key, token in numeric_tokens.items() if token["chunk_id"] == cid
               and token["token"] == literal and start <= token["start"] <= start + len(excerpt["quote"])]
        raise ValueError(f"value_literal {literal!r} occurs more than once in excerpt {source_id}; "
                         f"use its exact number ID{' (' + ' or '.join(ids) + ')' if ids else ''} as source_id")
    if number is not None:
        token = numeric_tokens[number]
        if token["chunk_id"] != cid:
            raise ValueError("numeric token belongs to a different block")
        literal = token["token"]
        chosen = atom.get("value_literal")
        selected_start = token["start"]
        if common.nonempty(chosen) and chosen != literal and ' ' in literal and chosen in literal:
            if (any(s in literal for s in ('\u00a0', '\u202f', '\u2009')) or literal.count(chosen) != 1):
                raise ValueError("numeric literal does not identify a unique part of the source token")
            selected_start += literal.index(chosen)
            literal = chosen
        # The unit printed right after the number belongs to its literal anchor.
        unit = atom.get("unit")
        if literal == token["token"] and printed_after(source_blocks[cid], token, unit) and not validate.printed_value(literal)[1]:
            literal = source_blocks[cid]["text"][token["start"]:source_blocks[cid]["text"].index(
                unit, token["start"] + len(literal)) + len(unit)]
        atom.update(value_literal=literal, value_start=selected_start)
        # The selected numeric occurrence determines its exact source excerpt.
        matching = anchor_sources.get(number)
        if matching is not None and (excerpt is None or not excerpt["start"] <= token["start"] <=
                                     excerpt["start"] + len(excerpt["quote"]) - len(literal)):
            atom.update(quote=matching["quote"], quote_start=matching["start"])
        fraction = literal in validate.FRACTIONS
        value = validate.FRACTIONS[literal] if fraction else validate.printed_value(literal)[0]
        if value is None:
            raise ValueError("unsupported numeric token")
        if atom.get("value") is None:
            atom["value"] = value
        # The unit is the model's reading; only a printed percent sign or a worded fraction fills a silent answer.
        if unit in (None, "", "unknown"):
            atom["unit"] = "比例" if fraction else "%" if token["token"].endswith(("%", "％")) else "unknown"
    if number is None and atom.get("value") is None:
        # Credit ratings, qualitative labels and other codes stay in the
        # claim and verbatim quote, not in the quantitative value anchor.
        atom.pop("value_literal", None)
    if type(atom.get("value")) in (int, float):
        atom["value"] = str(atom["value"])
    if atom.get("value") is not None and not common.nonempty(atom.get("reference_period")):
        year = atom.get("reference_period")
        atom["reference_period"] = str(year) if type(year) is int else "unknown"
    anchors = []
    for anchor in atom.get("relation_anchors", []):
        if isinstance(anchor, str):
            # A candidate ID stands for that candidate's own source excerpt.
            anchor = next((row["quote"] for row in compact.get("first", [])
                           if row["id"] == anchor and isinstance(row["quote"], str)), anchor)
            if anchor not in anchor_sources:
                raise ValueError(f"unknown supporting source ID {anchor!r}; use a listed excerpt or number ID")
            excerpt = anchor_sources[anchor]
            resolved = dict(chunk_id=original_ids[excerpt["block"]], quote=excerpt["quote"],
                            quote_start=excerpt["start"])
            if resolved not in anchors:
                anchors.append(resolved)
        else:
            anchors.append(dict(anchor, chunk_id=original_ids[anchor["chunk_id"]]))
    if anchors:
        atom["relation_anchors"] = anchors
    block = source_blocks[cid]
    if number is not None and not common.nonempty(atom.get("quote")):
        anchor_number_sentence(atom, block["text"], block["kind"])
    if block["kind"] == "visual_transcription":
        anchor_visual_quote(atom, block["text"])
    # Optional metadata must not block a faithful source claim. Never store a date
    # that cannot be located in the model-selected source excerpts.
    if "event_time" in atom and not validate.anchored_event_time(atom):
        del atom["event_time"]
    return atom


def compact_atom_call(instructions, payload, *, model_name, reasoning_effort, api_key=None, progress=None,
                      service="chatgpt", **options):
    extracting = instructions == contracts.EXTRACT_PROMPT
    numeric_only = bool(payload.get("numeric_only"))
    target_key = "target" if extracting else "chunks"
    if numeric_only and set(payload["numeric_only"]) != {row["chunk_id"] for row in payload[target_key]}:
        raise ValueError("numeric repair requests must contain only numeric repair targets")
    targets = {row["chunk_id"]: row for row in payload[target_key]}
    context = {row["chunk_id"]: row for row in payload["adjacent"] if row["chunk_id"] not in targets}
    source_blocks = targets | context
    short_ids = {cid: str(index) for index, cid in enumerate(targets, 1)} | {
        cid: f"c{index}" for index, cid in enumerate(context, 1)}
    original_ids = {key: cid for cid, key in short_ids.items()}
    excerpts = {}
    excerpt_ids = {}
    excerpt_ranges = defaultdict(list)
    for cid, row in source_blocks.items():
        block = short_ids[cid]
        for index, (start, quote) in enumerate(contracts.source_excerpts(row["text"], row["kind"]), 1):
            key = f"{block}.{index}"
            excerpts[key] = dict(block=block, quote=quote, start=start)
            excerpt_ids[cid, start, quote] = key
            excerpt_ranges[cid].append((start, start + len(quote), key))

    compact = dict(target=compact_blocks(targets.values(), excerpt_ranges=excerpt_ranges, excerpts=excerpts, short_ids=short_ids), context=compact_blocks(context.values(), excerpt_ranges=excerpt_ranges, excerpts=excerpts, short_ids=short_ids),
                   taxonomy=contracts.COMPACT_SUBTYPES)
    if payload["human_feedback"]:
        compact["feedback"] = payload["human_feedback"]
    candidate_ids = {row["id"]: f"e{index}" for index, row in enumerate(payload.get("first", []), 1)}
    candidate_keys = {key: eid for eid, key in candidate_ids.items()}
    if payload["validation_feedback"]:
        compact["fix"] = {short_ids[cid]: re.sub(r"E[a-f0-9]{24}|CH[a-f0-9]{24}",
                          lambda match: candidate_ids.get(match[0], short_ids.get(match[0], "invalid prior record")), error)
                          for cid, error in payload["validation_feedback"].items()}
    if extracting:
        tokens = payload.get("numeric_tokens")
        if tokens is None:
            tokens = [dict(chunk_id=row["chunk_id"], start=start, token=token)
                      for row in payload[target_key] for start, _, token in validate.numeric_spans(row)]
        numeric_tokens = {f"n{index}": token for index, token in enumerate(tokens, 1)}
        prompt = (
            'Extract all distinct substantive facts, forecasts, judgments and explanations from target, using context '
            'only for attribution and meaning. Target block IDs are digits; context IDs start with c and are never extraction targets. '
            'Use context excerpts only in relation_anchors. Return {"reasons":{"block key":"short reason"},"evidence":[atoms]}. '
            'Give every target a reason, including headings and blocks with no claims. Cover substantive numbered '
            'values in this pass; dates and labels alone do not require atoms. Keep the reason and why brief. '
            'Put optional fields into details as {field,value}. '
        )
    else:
        # Request-local, typed numeric keys. Retain the original host indices for receipts.
        number_keys = {f"n{index}": key for index, key in enumerate(payload["numeric_tokens"], 1)}
        numeric_tokens = {short: payload["numeric_tokens"][key] for short, key in number_keys.items()}
        prompt = (
            'Recheck each target against first for fidelity and omissions. Return '
            '{"reviews":[{"block":"1","reason":"short reason","edits":[]}]}. '
            'If no candidate remains, explain why the source contains no substantive claim, or add the omitted claims. '
            'The host derives inclusion from retained and added evidence. '
            'Return one review per target. Keep supported candidates unchanged. Only list changes in edits: '
            '{"op":"add","atom":{...}} for a missing or corrected claim, '
            '{"op":"reject","id":"e1","reason":"why"} for an unsupported candidate, or '
            '{"op":"exclude_number","id":"n1","decision":"metadata","reason":"why"} for a non-substantive number '
            '(decision is metadata or context_only). Only if a substantive issue cannot be corrected from the supplied source, '
            'add {"op":"unresolved","reason":"specific remaining issue"}. Do not use unresolved for corrected defects, '
            'empty sources or metadata. Use only IDs belonging to this target; context is for anchors only. '
            'When rejecting a covered number, add a supported correction or exclude it in the same review. '
            'Numbers with retained kept_by candidates are already covered. '
            'Check first_warnings, candidate_issues and fix against the source; correct defects or omit unsupported additions. '
            'IDs mentioned in fix are from the previous request and may have changed; use the current target, first and numbers IDs. '
            'Published levels, percentages, changes, thresholds and forecasts are substantive, even in explanations. '
            'Dates, IDs and labels may be metadata. Preserve qualitative wording such as 加倍 and 翻倍 without inventing a numeral. '
        )
        # Keep source and semantic assertions, not storage metadata or repeated reasoning.
        semantic_fields = {"summary", "subjects", "information_subtype", "value", "unit", "value_literal",
                           "reference_period", "geography", "indicator", "attribution", "original_institution",
                           "publication_date", "event_time", "basis", "qualifier", "attribute_tags"}
        covered_ids = {eid for token in numeric_tokens.values() for eid in token.get("evidence_ids", [])}
        compact["first"] = [dict({key: value for key, value in row.items()
                                  if key in semantic_fields and value not in (None, "", [], "unknown")
                                  and not (key == "value_literal" and row["id"] in covered_ids)},
                                 id=candidate_ids[row["id"]], chunk_id=short_ids[row["chunk_id"]],
                                 quote=excerpt_ids.get((row["chunk_id"], row.get("quote_start"), row["quote"]), row["quote"]),
                                 relation_anchors=[excerpt_ids.get((anchor["chunk_id"], anchor["quote_start"], anchor["quote"]),
                                                                  {"chunk_id": short_ids[anchor["chunk_id"]], "quote": anchor["quote"]})
                                                   for anchor in row.get("relation_anchors", [])])
                            for row in payload["first"]]
        if payload.get("first_warnings"):
            compact["first_warnings"] = {short_ids[cid]: warning for cid, warning in payload["first_warnings"].items()}
        if payload.get("candidate_issues"):
            compact["candidate_issues"] = {candidate_ids[eid]: issues
                                           for eid, issues in payload["candidate_issues"].items()}
        if numeric_only:
            compact["numeric_only"] = [short_ids[cid] for cid in payload["numeric_only"]]
            prompt = (
                'Adjudicate only the requested numeric occurrences in numbers using their source excerpts and context. '
                'Return {"numbers":{"n1":{"decision":"metadata","reason":"year label"},'
                '"n2":{"claim":"source assertion","subjects":["subject"],"class":"t1","why":"brief reason",'
                '"details":[{"field":"indicator","value":"source indicator"},{"field":"geography","value":"source place"}],"relation_anchors":[]}}}. Copy each requested n key exactly once. '
                'For a substantive figure return the atom fields directly as in n2; the key supplies the source and printed value. '
                'An ordinary-space token may be one number or multiple numbers; for multiple numbers, return an array of atoms with exact value and value_literal details. '
                'For a non-substantive figure return decision metadata or context_only and a source-grounded reason. '
                'Use decision unresolved with a reason if the source is genuinely unclear. '
                'Dates and labels may be metadata; reported measurements, estimates and thresholds are substantive. '
                'Details entries are {"field":"geography","value":"中国"}; allowed fields: ' + ", ".join(contracts.COMPACT_ATOM_DETAILS) + '. '
            'Omit value and value_literal unless ordinary spaces make the listed number ambiguous. '
                'Do not repeat accepted claims. Address any fix. '
            )
    if numeric_tokens:
        compact["numbers"] = {key: dict(chunk_id=short_ids[token["chunk_id"]], token=token["token"],
                                       excerpt=next((ref for start, end, ref in excerpt_ranges[token["chunk_id"]]
                                                     if start <= token["start"] and token["start"] + len(token["token"]) <= end), None),
                                       **({"kept_by": [candidate_ids[eid] for eid in token["evidence_ids"]
                                                       if eid in candidate_ids and eid not in payload.get("candidate_issues", {})]}
                                          if token.get("evidence_ids") else {}))
                              for key, token in numeric_tokens.items()}
    # A number ID and its containing excerpt identify the same source passage.
    # Resolve both through a single request-local source map, never by model text.
    anchor_sources = excerpts | {
        key: excerpts[row["excerpt"]] for key, row in compact.get("numbers", {}).items()
        if row["excerpt"] in excerpts
    }
    review_keys = None
    if not extracting:
        review_keys = {key: ([], []) for key in compact["target"]}
        for atom in compact["first"]:
            review_keys[atom["chunk_id"]][0].append(atom["id"])
        for key, token in compact.get("numbers", {}).items():
            review_keys[token["chunk_id"]][1].append(key)
    if api_key is not None and not numeric_only:
        # DeepSeek JSON mode has no constrained schema; state the compact contract explicitly.
        prompt += (
            ' Each atom is {"source_id":"n1","claim":"source claim","subjects":["subject"],'
            '"class":"t1","why":"brief reason",'
            '"details":[{"field":"indicator","value":"source indicator"},{"field":"geography","value":"source place"}],"relation_anchors":[]}. '
            'Copy source_id exactly from numbers or the current target excerpts (for example n1 or 1.1). '
            'Candidate IDs start with e; context IDs start with c and are supporting anchors only. '
            'The class is a taxonomy key. '
            'Each details entry is {"field":"geography","value":"中国"}; field must be one of: ' + ", ".join(contracts.COMPACT_ATOM_DETAILS) + '. '
            'For unknown fields omit the detail; never invent a value. Preserve original source ambiguity '
            'in the claim and qualifier instead of demanding facts not in the source. '
            'Return every target block key exactly once. For normal review blocks use edits:[] when no changes are needed. '
            'Use empty arrays for absent details and relation_anchors; never use strings for arrays. '
            'Keep claim to one concise source-language assertion, why to one short phrase, '
            'and reasons to one short phrase. Do not repeat the original quotation or restate the entire source. '
            'Supply every detail the source supports. With an n ID normally omit value and value_literal but give unit. '
            'With an excerpt ID for an unlisted numeric claim, exact value, unit and printed value_literal are required.'
        )
    prompt += ("" if numeric_only else contracts.COMPACT_SOURCE_FIELDS) + contracts.COMPACT_ATOM_FIELDS
    # DeepSeek's contract above already names the claim language; the subscription first pass needs it here.
    if payload["validation_feedback"] or (extracting and api_key is None):
        prompt += " Write claim in the source language."
    if api_key is not None:
        response = host.model(prompt + "\n" + contracts.TAXONOMY, compact, api_key=api_key,
                              model_name=model_name, reasoning_effort=reasoning_effort, **options)
    else:
        options["output_schema"] = contracts.compact_extraction_schema(compact["target"], numeric_tokens,
                                                             excerpts=excerpts, review_keys=review_keys,
                                                             numeric_only=compact.get("numeric_only", ()))
        subscription = claude if service == "claude" else chatgpt
        response = subscription.generate(prompt, compact,
                                         model_name=model_name, reasoning_effort=reasoning_effort, **options)
    if progress is not None:
        progress.record()

    try:
        if numeric_only:
            rows = response["numbers"]
            if not isinstance(rows, dict):
                raise ValueError("numeric review requires a numbers object")
            reviews = {cid: dict(reason="指定数值补查", add=[], numbers={}, reject={}, unresolved=[])
                       for cid in targets}
            for number, token in numeric_tokens.items():
                cid = token["chunk_id"]
                row = reviews[cid]
                try:
                    result = rows[number]
                    if isinstance(result, list) and ' ' in token['token'] and result:
                        row["add"].extend([expand_atom(dict(item, source_id=number), short_ids[cid], anchor_sources=anchor_sources,
                            compact=compact, excerpts=excerpts, numeric_tokens=numeric_tokens, original_ids=original_ids,
                            short_ids=short_ids, source_blocks=source_blocks) for item in result])
                    elif not isinstance(result, dict):
                        raise ValueError("answer must be an object")
                    elif set(result) == {"decision", "reason"}:
                        if result["decision"] not in ("metadata", "context_only") or not common.nonempty(result["reason"]):
                            raise ValueError("unresolved or invalid numeric exclusion: " + str(result.get("reason")))
                        row["numbers"][number_keys[number]] = result
                    elif "claim" in result and "source_id" not in result:
                        row["add"].append(expand_atom(dict(result, source_id=number), short_ids[cid], anchor_sources=anchor_sources, compact=compact, excerpts=excerpts, numeric_tokens=numeric_tokens, original_ids=original_ids, short_ids=short_ids, source_blocks=source_blocks))
                    else:
                        raise ValueError("return direct atom fields or decision/reason")
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    row.setdefault("numeric_errors", {})[number_keys[number]] = str(exc)
            return {"reviews": reviews, "review_errors": {}}
        if extracting:
            reasons = {original_ids[key]: reason for key, reason in response["reasons"].items()
                       if key in compact["target"]}
            evidence, issues, failed = [], {}, defaultdict(list)
            unassigned = 0
            for row in response["evidence"]:
                block = atom_block(row, excerpts=excerpts, numeric_tokens=numeric_tokens, short_ids=short_ids)
                if block not in compact["target"]:
                    # Extra context-only records cannot enter the catalog.
                    if block not in compact["context"]:
                        unassigned += 1
                    continue
                try:
                    evidence.append(expand_atom(row, anchor_sources=anchor_sources, compact=compact, excerpts=excerpts, numeric_tokens=numeric_tokens, original_ids=original_ids, short_ids=short_ids, source_blocks=source_blocks))
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    failed[original_ids[block]].append(failed_atom(row, exc, excerpts=excerpts, numeric_tokens=numeric_tokens))
            if unassigned:
                if not evidence:
                    raise ValueError("unassigned atoms and no usable target evidence")
                for cid in reasons:
                    issues.setdefault(cid, "unassigned first-pass atom; recheck original for omissions")
            return dict(reasons=reasons, evidence=evidence, extraction_errors=issues, failed_atoms=dict(failed))
        reviews, issues = {}, {}
        rows = response["reviews"]
        if not isinstance(rows, list):
            raise ValueError("reviews must be an array with one entry per target block")
        by_block = defaultdict(list)
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("block"), str) and row["block"] in review_keys:
                by_block[row["block"]].append(row)
        for key in review_keys:
            try:
                if len(by_block[key]) != 1:
                    raise ValueError(f"block {key!r} needs exactly one review; got {len(by_block[key])}")
                row = by_block[key][0]
                if set(row) != {"block", "reason", "edits"}:
                    raise ValueError("review must contain block, reason and edits")
                reason = row["reason"]
                if not common.nonempty(reason) or ("edits" in row and not isinstance(row["edits"], list)):
                    raise ValueError("invalid review reason or edits")
                reject, indexed, additions, unresolved = {}, {}, [], []
                shapes = {"add": {"op", "atom"}, "reject": {"op", "id", "reason"},
                          "exclude_number": {"op", "id", "decision", "reason"},
                          "unresolved": {"op", "reason"}}
                for edit in row["edits"]:
                    if not isinstance(edit, dict) or edit.get("op") not in shapes or set(edit) != shapes[edit["op"]]:
                        raise ValueError("invalid review edit")
                    op = edit["op"]
                    if op == "add":
                        atom = edit["atom"]
                        owner = atom_block(atom, excerpts=excerpts, numeric_tokens=numeric_tokens, short_ids=short_ids) if isinstance(atom, dict) else None
                        if owner != key:
                            raise ValueError(f"source ID {atom.get('source_id') if isinstance(atom, dict) else None!r} does not belong to block {key!r}; use that block's excerpt or number ID")
                        for anchor in atom.get("relation_anchors", []):
                            if anchor not in anchor_sources and anchor not in candidate_keys:
                                raise ValueError(f"unknown supporting source ID {anchor!r}; use a listed excerpt or number ID")
                        additions.append(atom)
                    elif op == "unresolved":
                        if not common.nonempty(edit["reason"]):
                            raise ValueError("unresolved issue needs a specific reason")
                        unresolved.append(edit["reason"])
                    elif op == "reject":
                        eid = edit["id"]
                        if eid not in review_keys[key][0] or eid in reject:
                            owner = next((block for block, (ids, _) in review_keys.items() if eid in ids), None)
                            raise ValueError(f"candidate ID {eid!r} is invalid, repeated, or belongs to block {owner!r}; use a candidate of block {key!r} once")
                        reject[eid] = edit["reason"]
                    else:
                        number = edit["id"]
                        if number not in review_keys[key][1]:
                            owner = next((block for block, (_, ids) in review_keys.items() if number in ids), None)
                            raise ValueError(f"number ID {number!r} belongs to block {owner!r}, not {key!r}; use a listed number for block {key!r}")
                        if number in indexed:
                            raise ValueError(f"duplicate numeric disposition {number!r}")
                        indexed[number] = dict(decision=edit["decision"], reason=edit["reason"])
                indexed = {number_keys[number]: decision for number, decision in indexed.items()}
                expanded, failed = [], []
                for atom in additions:
                    try:
                        expanded.append(expand_atom(atom, key, anchor_sources=anchor_sources, compact=compact, excerpts=excerpts, numeric_tokens=numeric_tokens, original_ids=original_ids, short_ids=short_ids, source_blocks=source_blocks))
                    except (AttributeError, KeyError, TypeError, ValueError) as exc:
                        failed.append(failed_atom(atom, exc, excerpts=excerpts, numeric_tokens=numeric_tokens))
                reviews[original_ids[key]] = dict(reason=reason, add=expanded, failed=failed,
                                                  numbers=indexed,
                                                  reject={candidate_keys[eid]: why for eid, why in reject.items()},
                                                  unresolved=unresolved)
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                issues[original_ids[key]] = f"invalid review response for this block: {exc}"
        return {"reviews": reviews, "review_errors": issues}
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise host.InvalidModelOutput(f"AI 返回的精简提取记录格式不正确：{exc}") from None


def printed_after(block, token, unit):
    """Whether the model's unit is printed right after a numeric token, in the same cell and line."""
    if not common.nonempty(unit) or unit == "unknown" or re.search(r"(?<![A-Za-z])\d", unit):
        return False
    end = token["start"] + len(token["token"])
    _, cell_end = validate.numeric_cell_bounds(block["text"], block["kind"], token["start"], end)
    return re.match(r"[^\S\r\n]*" + re.escape(unit), block["text"][end:cell_end]) is not None


def anchor_number_sentence(atom, text, kind=None):
    """Use the exact sentence containing the supplied original numeric occurrence."""
    start = atom["value_start"]
    left, right = validate.sentence_bounds(text, start, start + len(atom["value_literal"]), kind)
    atom.update(quote=text[left:right], quote_start=left)


def anchor_visual_quote(atom, text):
    """Recover an exact chart row from a numeric position or unique verbatim cells."""
    start, literal, quote = atom.get("value_start"), atom.get("value_literal"), atom.get("quote")
    try:
        exact_offset(text, quote, None, value_start=start, value_literal=literal)
        return
    except ValueError:
        pass
    rows = [(match.start(), match.group()) for match in re.finditer(r"^[ \t]*\|[^\n]*\|[ \t]*$", text, re.M)]
    if type(start) is int and common.nonempty(literal) and text.startswith(literal, start):
        for row_start, row in rows:
            if row_start <= start and start + len(literal) <= row_start + len(row):
                atom.update(quote=row, quote_start=row_start)
                return
    if not common.nonempty(quote) or type(start) is int:
        return
    cells = [cell.strip() for cell in quote.strip().strip("|").split("|")]
    if len(cells) < 2 or not all(cells):
        return
    matching = []
    for row_start, row in rows:
        label, *values = [cell.strip() for cell in row.strip().strip("|").split("|")]
        if cells[0] == label:
            remaining = iter(values)
            if all(cell in remaining for cell in cells[1:]):
                matching.append((row_start, row))
    if len(matching) == 1:
        row_start, row = matching[0]
        atom.update(quote=row, quote_start=row_start)


def uses_compact_atom_protocol(generate):
    identity = getattr(generate, "execution_identity", None)
    return isinstance(identity, list) and identity[-1:] == [contracts.COMPACT_ATOM_PROTOCOL]


def exact_offset(text, quote, offset, *, value_start=None, value_literal=None):
    try:
        return validate.locate(text, quote, offset)[0]
    except ValueError:
        if common.nonempty(quote):
            if (type(value_start) is int and value_start >= 0 and common.nonempty(value_literal)
                    and text.startswith(value_literal, value_start)):
                lo = max(0, value_start + len(value_literal) - len(quote))
                hi = value_start + len(quote)
                start = text.find(quote, lo, hi)
                if start >= 0 and text.find(quote, start + 1, hi) < 0:
                    return start
            start = text.find(quote)
            if start < 0:
                raise ValueError(f"quote is absent from the source block: {quote[:120]!r}") from None
            if text.find(quote, start + 1) == -1:
                return start
            raise ValueError(f"quote repeats in the source block; copy a longer exact excerpt: {quote[:120]!r}") from None
        raise
