"""Synthesis patches: claim slots, reviewed claim patches and the deletion of repeated sentences."""
from copy import deepcopy
from decimal import Decimal
import re
import unicodedata

from research_core import document
from research_core.common import nonempty
from research_core.document.attribution import MAGNITUDE, scaled_amounts
from research_core.document.calculation import calculate
from research_core.document.compose import balanced_paragraphs
from research_core.document.syntax import CELL_SEPARATOR
from research_core.document.validate import unit_statement
from research_core.validate import numeric_spans
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, draft as draft_mod

NOTE_RULE = ('A patch note replaces the sentence\'s note and "note": "" deletes it; an omitted note is kept only when '
             "the sentence's text and citations stay the same.")


def claim_groups(block):
    """The lists holding a block's sentences: paragraph claims, list items or table rows, else None."""
    if not isinstance(block, dict):
        return None
    kind = block.get("kind")
    if kind == "paragraph" and isinstance(block.get("claims"), list):
        return [block["claims"]]
    if (kind in {"ul", "ol"} and isinstance(block.get("items"), list)
            and all(isinstance(item, list) for item in block["items"])):
        return block["items"]
    if kind == "table" and isinstance(block.get("rows"), list):
        return [block["rows"]]
    return None


def claim_slots(block):
    """(container, position) of every claim of a claim-bearing block in reading order, else None.

    A heading or a structurally malformed block has no addressable sentence and can only be replaced whole.
    """
    if (groups := claim_groups(block)) is None:
        return None
    slots = [(group, position) for group in groups for position in range(len(group))]
    if not slots or not all(isinstance(group[position], dict) for group, position in slots):
        return None
    return slots


def claim_sentence(claim):
    cells = claim.get("cells")
    return " ".join(map(str, cells)) if isinstance(cells, list) else str(claim.get("text", ""))


def claim_view(block, claim):
    """A claim as a patch writes it back: a table row as cells under its headers, any other sentence as text, and
    its note, where a finding may have been answered."""
    view = (dict(cells=claim["cells"], headers=block.get("headers")) if "cells" in claim
            else dict(text=claim_sentence(claim)))
    if claim.get("note"):
        view["note"] = claim["note"]
    if claim.get("calculations"):
        view["calculations"] = claim["calculations"]
    return view


def claim_errors(block, evidence, zh):
    """Program error of each claim that fails the existing per-claim compilation on its own, by ordinal."""
    failed = {}
    for ordinal, (group, position) in enumerate(claim_slots(block)):
        trial = deepcopy(block)
        trial.pop("note", None)  # a block-level note is not part of this sentence
        trial.pop("note_evidence_ids", None)
        claim = deepcopy(group[position])
        if block["kind"] == "paragraph":
            trial["claims"] = [claim]
        elif block["kind"] == "table":
            trial["rows"] = [claim]
        else:
            trial["items"] = [[claim]]
        units = []
        try:
            document.compile_block(trial, evidence, zh, units, [])
            for unit in units:  # the same number and direction support the merged draft must pass
                document.validate_claim_support(unit_statement(unit["statement"]), set(unit["evidence_ids"]),
                                                evidence, unit["id"], calculations=unit.get("calculations", ()))
        except (ValueError, KeyError, TypeError) as exc:
            failed[ordinal] = str(exc)
    return failed


def failing_claims(block, evidence, zh):
    """Claims that fail the existing per-claim compilation on their own (a program check, no judgment)."""
    return list(claim_errors(block, evidence, zh))


def sentence_text(block, sentence):
    """Everything a sentence prints: a table row with its column headers, or a claim, with its note."""
    if sentence is block:
        return str(block["note"])
    parts = ([*block.get("headers", ()), *sentence["cells"]] if "cells" in sentence else [sentence.get("text")])
    return CELL_SEPARATOR.join(str(part) for part in (*parts, sentence.get("note")) if part)


def without_covers(value):
    """A block as a model reads it, without the record of the sentences deleted in its favour."""
    if isinstance(value, dict):
        return {key: without_covers(item) for key, item in value.items() if key != "covers"}
    if isinstance(value, list):
        return [without_covers(item) for item in value]
    return value


def sentence_at(drafts, place):
    """(block, sentence) at (section, block, claim), else None; claim None names the block's note."""
    section, block, claim = place
    if section not in drafts or type(block) is not int or not 0 <= block < len(drafts[section]["blocks"]):
        return None
    found = drafts[section]["blocks"][block]
    slots = claim_slots(found)
    if claim is None:
        return (found, found) if slots and nonempty(found.get("note")) else None
    if slots is None or type(claim) is not int or not 0 <= claim < len(slots):
        return None
    group, position = slots[claim]
    return found, group[position]


def place_name(block, place, positions=None, task=None):
    """Where a reader finds a draft sentence or table row: the page's section, paragraph and sentence or row."""
    section, number, claim = place
    position = (positions or {}).get((section, number))
    if position is None:
        return "审查时位置（无当前页面段号）"
    heading, paragraphs = position
    paragraph = paragraphs[-1]  # a note stays with the last part of a split paragraph
    if claim is not None:
        metric = "han_characters" if task["language"].lower().startswith("zh") else "words"
        # A long paragraph is published in parts; count the sentence within the part that holds it.
        for paragraph, part in zip(paragraphs, balanced_paragraphs(block, metric)):
            size = len(claim_slots(part))
            if claim < size:
                break
            claim -= size
    where = (f"第{heading}节" if heading else "") + f"第{paragraph}段"
    return where + ("附注" if claim is None else f"第{claim+1}{'行' if block.get('kind') == 'table' else '句'}")


def sentences(drafts):
    """Every sentence of the drafted sections with the location a deletion names it by."""
    rows = []
    for section, draft in drafts.items():
        for number, block in enumerate(draft["blocks"]):
            slots = claim_slots(block)
            for claim, (group, position) in enumerate(slots or ()):
                view = claim_view(block, group[position])
                view.pop("note", None)
                rows.append(dict(section=section, block=number, claim=claim, **view))
            if slots and nonempty(block.get("note")):
                rows.append(dict(section=section, block=number, claim=None, text=block["note"]))
    return rows


def places_of(draft):
    """(block number, claim, block, sentence) of everything that can hold covers; claim None is the block itself."""
    for number, block in enumerate(draft["blocks"]):
        for claim, (group, position) in enumerate(claim_slots(block) or ()):
            yield number, claim, block, group[position]
        yield number, None, block, block


def duplicate_places(drafts):
    """Evidence ID of each deleted repeated sentence -> (section, block, claim) of the sentence kept for it."""
    places = {}
    for section, draft in drafts.items():
        for number, claim, _, sentence in places_of(draft):
            for eid in sentence.get("covers", {}).get("evidence_ids", ()):
                places.setdefault(eid, (section, number, claim))
    return places


def add_covers(sentence, evidence_ids, numbers):
    covers = sentence.get("covers", dict(evidence_ids=[], numbers=[]))
    sentence["covers"] = dict(evidence_ids=merged(covers["evidence_ids"], evidence_ids),
                              numbers=merged(covers["numbers"], numbers))


def rendered(sentence, evidence=None):
    """The cells of a row, or the text of a claim as one cell, with calculated values written out.

    Without evidence a calculation stays unwritten, so it never counts as a printed number.
    """
    if "cells" in sentence:
        return [cell if not isinstance(cell, dict)
                else calculate(cell["calculation"], sentence["evidence_ids"], evidence) if evidence else ""
                for cell in sentence["cells"]]
    text = sentence.get("text") or ""
    for index, formula in enumerate(sentence.get("calculations", ()) if evidence else ()):
        text = text.replace("{calc:%d}" % index, calculate(formula, sentence["evidence_ids"], evidence))
    return [text]


def quantities(text, column=None):
    """The quantities a text states, scaled by their own or the column header's magnitude.

    Dates and year labels are not quantities.
    """
    text = unicodedata.normalize("NFKC", text)
    found = set()
    for start, end, _ in numeric_spans(dict(text=text, kind="paragraph")):
        magnitude = MAGNITUDE.match(text, end)
        token = text[start:magnitude.end() if magnitude else end]
        found.update(scaled_amounts(token, None if token.endswith("%") else column))
    return found


def printed(block, sentence, evidence=None):
    """The quantities a sentence states in the body: a row's cells under their column headers, or a claim.

    A footnote is not the body; only a block note kept as a sentence of its own states its note.
    """
    if sentence is block:
        return quantities(block.get("note") or "")
    headers = block.get("headers", ()) if "cells" in sentence else [None]
    found = [quantities(str(cell), header) for cell, header in zip(rendered(sentence, evidence), headers)]
    return set().union(*found)


def lost_numbers(covers, block, sentence):
    """The numbers of the deleted repeats that the sentence no longer prints."""
    held = printed(block, sentence)
    return [number for number in covers["numbers"] if Decimal(number) not in held]


def carry_covers(old, new):
    """Give a rewritten draft the covers its predecessor's kept sentences held.

    A record moves to the first sentence (a block note to a block note) that cites the same evidence and still
    prints its numbers. Without one it is dropped, so the deleted evidence reads as unwritten.
    """
    def cited(claim, block, sentence):
        return draft_mod.block_evidence(block) if claim is None else set(sentence["evidence_ids"])

    carried = deepcopy(new)
    for _, claim, block, sentence in places_of(old):
        if not (covers := sentence.get("covers")):
            continue
        wanted = set(covers["evidence_ids"]) | cited(claim, block, sentence)
        for _, at, held, target in places_of(carried):
            if ((at is None) == (claim is None) and (at is not None or nonempty(held.get("note")))
                    and wanted & cited(at, held, target) and not lost_numbers(covers, held, target)):
                add_covers(target, covers["evidence_ids"], covers["numbers"])
                break
    return carried


def merged(*groups):
    return list(dict.fromkeys(item for group in groups for item in group))


def restore_duplicates(old, elsewhere, new):
    """The record of deleted repeats on a rewrite of ``old``, which the model never sees.

    Kept sentences pass their covers on, and evidence deleted from ``old`` stays a duplicate while a sentence is
    kept for it, in the rewrite or in ``elsewhere`` (the evidence IDs kept by other sections).
    """
    draft = carry_covers(old, new)
    standing = elsewhere.keys() | duplicate_places({0: draft}).keys()
    if removed := [eid for eid in old.get("duplicate_evidence", []) if eid in standing]:
        draft["duplicate_evidence"] = merged(draft.get("duplicate_evidence", []), removed)
    return draft


def without_empty_headings(blocks):
    while True:
        kept = [block for position, block in enumerate(blocks)
                if not (block.get("kind") == "heading"
                        and (position + 1 == len(blocks) or (blocks[position + 1].get("kind") == "heading"
                                                             and blocks[position + 1]["level"] <= block["level"])))]
        if len(kept) == len(blocks):
            return kept
        blocks = kept


def patched_claim(old, patch, headers=()):
    """The replacement claim a patch describes, in the same shape as the claim it replaces."""
    shape = ("cells", "evidence_ids", "note") if "cells" in old else ("text", "evidence_ids", "note", "calculations")
    if set(patch) - {"block", "claim", *shape} or not {"evidence_ids", shape[0]} <= set(patch):
        raise ValueError("patch must contain block, claim, " + ", ".join(shape[:2]) + " and optionally note")
    claim = {key: patch[key] for key in shape if key in patch}
    valid = (isinstance(claim["evidence_ids"], list)
             and (isinstance(claim["cells"], list) if "cells" in claim else isinstance(claim["text"], str))
             and isinstance(claim.get("note", ""), str)
             and isinstance(claim.get("calculations", []), list))
    if not valid:
        raise ValueError("patch field types are invalid")
    # Only "note": "" deletes a note; omitting it keeps the note of a sentence left as it was.
    if claim.get("note") == "":
        del claim["note"]
    elif ("note" not in claim and old.get("note") and claim[shape[0]] == old.get(shape[0])
            and set(claim["evidence_ids"]) == set(old.get("evidence_ids") or ())):
        claim["note"] = old["note"]
    if covers := old.get("covers"):
        # Sentences were deleted because this one prints their numbers; a rewrite keeps them.
        if lost := lost_numbers(covers, dict(headers=headers), claim):
            raise ValueError("patch must keep the numbers of the repeated sentences deleted in favour of this one: "
                             + ", ".join(lost))
        claim["covers"] = covers
    return claim


def apply_patches(draft, patches, targets):
    """Replace only the named claims; every other character of the draft must stay as it was."""
    repaired = deepcopy(draft)
    for patch in patches:
        slots = claim_slots(repaired["blocks"][patch["block"]])
        group, position = slots[patch["claim"]]
        group[position] = patched_claim(group[position], patch,
                                        repaired["blocks"][patch["block"]].get("headers", ()))
    for index, block in enumerate(repaired["blocks"]):
        named = {patch["claim"] for patch in patches if patch["block"] == index}
        restored = deepcopy(block)
        if named:
            original = claim_slots(draft["blocks"][index])
            for ordinal, (group, position) in enumerate(claim_slots(restored)):
                if ordinal in named:
                    group[position] = deepcopy(original[ordinal][0][original[ordinal][1]])
        if restored != draft["blocks"][index]:
            raise ValueError("patch changed a sentence it did not name")
        if named and not named <= targets[index]:
            raise ValueError("patch named a sentence outside the failing sentences")
    return repaired


class ReviewPatch:
    """Sentence-level adjudication of a review unit (a draft of blocks, or of sections of blocks).

    The adjudicator sees only the blocks that hold located findings, with the evidence they cite or name and the
    candidate evidence of their sections, and answers with sentence patches. The host replaces only the named
    sentences (apply_patches) and refuses a patch whose sentence fails the existing per-claim program check.
    """
    rule = ('Every critical, major or minor issue must include JSON fields "section", "block" and "claim" '
            'with the exact indices in locations. For a single-section draft, section may be omitted or null. '
            'Use the supplied section index, never its ordinal within the review unit. '
            'Use block and claim for the exact sentence or table row; use claim null for an existing block note. '
            'Classify each issue as type "repeated_fact" '
            'or "other"; for a repeated fact, give other {section, block, claim} identifying the other original. '
            'Repeated facts are recorded for the researcher, never revised or deleted. '
            'A location written only in target does not satisfy this contract.')
    adjudication = (
        'Return only {"patches":[{"section":0,"block":0,"claim":0,"text":"","evidence_ids":[]}], '
        '"note_patches":[{"section":0,"block":0,"note":"","evidence_ids":[]}]}. '
        'Use note_patches only for an explicitly located block note; an empty note deletes it. '
        'For a source-backed table note, include its evidence_ids from that section\'s citable_evidence_ids. '
        "Give one patch for each sentence you revise, naming section (only when the blocks carry one), block and claim "
        "from patchable_claims (issue_claims are the sentences the issues point at; revise a neighbouring sentence of the "
        "same block only when the issue requires it), with the new text, its evidence_ids and an optional note. A claim "
        "shown with cells is a table row: its patch gives cells, a list of one string per header, instead of text. "
        + NOTE_RULE + " Never repeat an unnamed sentence. Fully correct every issue by revising the sentences it concerns; cite only "
        "evidence IDs listed in the block's citable_evidence_ids (its own section) and add no new fact. focus.evidence is the evidence the blocks "
        "cite or the issues name; focus.candidates are the other evidence of the same sections, summarized; "
        "focus.sentences lists every sentence of the supplied sections. "
        "Never remove or rewrite a sentence to address repetition; duplicate findings are recorded for the researcher. "
        " Follow the shared body-block contract:\n" + collaboration.SYNTHESIS_BLOCK_RULE)

    def __init__(self, evidence, books, zh, *, section_evidence=None, related=None, necessary=None,
                 owned_evidence=None):
        self.evidence, self.books, self.zh = evidence, books, zh
        self.section_evidence = section_evidence  # section index -> its own evidence IDs; None for a single unit
        self.shown = {**(related or {}), **evidence}  # candidates outside the unit are readable, not citable
        self.necessary = necessary or {}
        self.owned_evidence = owned_evidence

    def blocks(self, draft):
        if self.section_evidence is not None:
            return {(row["index"], number): block for row in draft["sections"]
                    for number, block in enumerate(row["blocks"])}
        return {(None, number): block for number, block in enumerate(draft["blocks"])}

    def key(self, issue):
        block = issue.get("block")
        if type(block) is not int:
            return None
        return (issue.get("section") if self.section_evidence is not None else None, block)

    def locations(self, draft):
        return [dict(section=section, block=block, last_claim=len(slots) - 1,
                     **({'has_block_note': True} if value.get('note') else {}))
                for (section, block), value in self.blocks(draft).items()
                if (slots := claim_slots(value))]

    def location_error(self, draft, issue):
        section, block, claim = (issue.get(field) for field in ("section", "block", "claim"))
        if (self.section_evidence is not None and type(section) is not int
                or self.section_evidence is None and section is not None
                or type(block) is not int or 'claim' not in issue or claim is not None and type(claim) is not int
                or not self.locatable(draft, issue)):
            return f"invalid section/block/claim {section!r}/{block!r}/{claim!r}"
        if claim is None and not self.blocks(draft)[(section, block)].get('note'):
            return f"no block note at {section!r}/{block!r}"
        if issue.get('type') == 'repeated_fact':
            other = issue.get('other')
            if (not isinstance(other, dict) or set(other) != {'section', 'block', 'claim'}
                    or (self.section_evidence is not None and type(other['section']) is not int)
                    or (self.section_evidence is None and other['section'] is not None)
                    or type(other['claim']) is not int
                    or not self.locatable(draft, other)
                    or (other['section'], other['block'], other['claim']) == (section, block, claim)):
                return 'repeated fact must name a different sentence with other {section, block, claim}'
        return None

    def locatable(self, draft, issue):
        key = self.key(issue)
        slots = claim_slots(self.blocks(draft).get(key)) if key is not None else None
        claim = issue.get("claim")
        return slots is not None and (claim is None or type(claim) is int and 0 <= claim < len(slots))

    def drafts(self, draft):
        """{section: draft} of the unit, the single draft under section None."""
        if self.section_evidence is None:
            return {None: draft}
        return {row["index"]: row for row in draft["sections"]}

    def targets(self, draft, issues):
        """(section, block) -> the sentence numbers a patch may name: any sentence of a block holding a located issue."""
        blocks = self.blocks(draft)
        found = {}
        for issue in issues.values():
            if self.locatable(draft, issue):
                key = self.key(issue)
                found.setdefault(key, set())
                if issue.get('claim') is not None:
                    found[key].update(range(len(claim_slots(blocks[key]))))
        return found

    def flagged(self, draft, issues):
        """(section, block) -> the sentence numbers the located issues point at (None: the whole block)."""
        found = {}
        for issue in issues.values():
            if self.locatable(draft, issue):
                found.setdefault(self.key(issue), set()).add(issue.get("claim"))
        return found

    def citable(self, section):
        return (self.evidence if section is None else
                {eid: self.evidence[eid] for eid in self.section_evidence[section] if eid in self.evidence})

    def focus(self, draft, issues):
        blocks, targets, flagged = self.blocks(draft), self.targets(draft, issues), self.flagged(draft, issues)
        named = {eid for issue in issues.values()
                 for text in (issue.get("problem"), issue.get("evidence"), issue.get("suggestion"), issue.get("target"))
                 if isinstance(text, str) for eid in re.findall(document.EID, text)}
        shown, cited = [], set()
        for (section, number), claims in sorted(targets.items(), key=lambda row: (row[0][0] is None, row[0][0] or 0, row[0][1])):
            block = blocks[(section, number)]
            cited |= draft_mod.block_evidence(block)
            pointed = flagged[(section, number)]
            entry = dict(block=number, kind=block["kind"], patchable_claims=sorted(claims),
                         issue_claims=None if None in pointed else sorted(pointed),
                         block_note=block.get('note'),
                         block_note_evidence_ids=block.get('note_evidence_ids', []),
                         claims=[dict(claim=ordinal, evidence_ids=group[position].get("evidence_ids", []),
                                      **claim_view(block, group[position]))
                                 for ordinal, (group, position) in enumerate(claim_slots(block))])
            if section is not None:
                entry["section"] = section
                entry["citable_evidence_ids"] = sorted(self.section_evidence[section])
            shown.append(entry)
        ids = sorted((cited | named) & self.shown.keys())
        scope = {s for s, _ in targets} - {None}
        pool = {eid for section in scope for eid in self.section_evidence[section]} if scope else (
            set(self.evidence) if self.section_evidence is None else set())
        focus = dict(blocks=shown, sentences=sentences(self.drafts(draft)),
                     block_notes=[dict(section=section, block=number, note=block['note'],
                                       evidence_ids=block.get('note_evidence_ids', []))
                                  for (section, number), block in blocks.items() if block.get('note')],
                     evidence={eid: context_mod.synthesis_evidence_view(self.shown[eid]) for eid in ids},
                     candidates={eid: {key: self.evidence[eid][key] for key in synthesis_contracts_mod.REVIEW_CANDIDATE_FIELDS
                                       if self.evidence[eid].get(key) is not None}
                                 for eid in sorted(pool - set(ids)) if eid in self.evidence})
        sources = {row['source'] for section in scope for row in self.citable(section).values()}
        if not scope:
            sources = {row['source'] for row in self.evidence.values()}
        necessary = {eid: row for eid, row in self.necessary.items() if row['source'] in sources}
        if necessary:
            focus['necessary_source_evidence'] = {eid: context_mod.synthesis_evidence_view(row)
                                                  for eid, row in necessary.items()}
        subset = {eid: self.evidence[eid] for eid in ids if eid in self.evidence}
        if paragraphs := context_mod.source_paragraphs(subset):
            focus["paragraphs"] = paragraphs
        if context := context_mod.synthesis_source_context(subset, self.books):
            focus["source_context"] = context
        return focus

    def apply(self, draft, response, issues):
        if any(issue.get('type') == 'repeated_fact' for issue in issues.values()):
            raise ValueError('重复意见只记录，不修订正文')
        targets = self.targets(draft, issues)
        listing = ", ".join(f"{section if section is not None else '-'}:{block}:{claim}"
                            for (section, block), claims in sorted(targets.items(), key=repr) for claim in sorted(claims))
        if (not isinstance(response, dict) or not set(response) <= {"patches", "note_patches"}
                or not isinstance(response.get("patches", []), list)
                or not isinstance(response.get("note_patches", []), list)
                or not (response.get("patches") or response.get("note_patches"))):
            raise ValueError("adjudication must be {patches:[...]} with at least one patch for section:block:claim in "
                             + listing)
        named = {}
        for row in response.get("patches", []):
            sectioned = self.section_evidence is not None
            key = (row.get("section") if sectioned else None, row.get("block")) if isinstance(row, dict) else None
            claim = row.get("claim") if isinstance(row, dict) else None
            if (key is None or type(key[1]) is not int or type(claim) is not int or key not in targets
                    or claim not in targets[key] or (key, claim) in named):
                raise ValueError("patch must name a supplied sentence exactly once, one of section:block:claim "
                                 + listing)
            if self.owned_evidence is not None and isinstance(row.get('evidence_ids'), list):
                if any(not isinstance(eid, str) for eid in row['evidence_ids']):
                    raise ValueError('claim evidence IDs must be strings')
                original_block = self.blocks(draft)[key]
                group, position = claim_slots(original_block)[claim]
                sources = {self.evidence[eid]['source'] for eid in group[position].get('evidence_ids', ())
                           if eid in self.evidence}
                borrowed = set(row['evidence_ids']) - self.owned_evidence[key[0]]
                if any(eid not in self.evidence or self.evidence[eid]['source'] not in sources for eid in borrowed):
                    raise ValueError('borrowed claim evidence must match an original cited source')
            named[(key, claim)] = {name: value for name, value in row.items() if name != "section"}
        note_targets = {self.key(issue) for issue in issues.values()
                        if issue.get('claim') is None and self.locatable(draft, issue)}
        notes = {}
        for row in response.get('note_patches', []):
            sectioned = self.section_evidence is not None
            key = (row.get('section') if sectioned else None, row.get('block')) if isinstance(row, dict) else None
            fields = {'section', 'block', 'note'} if sectioned else {'block', 'note'}
            if (not isinstance(row, dict) or not fields <= set(row) or set(row) - fields - {'evidence_ids'}
                    or key not in note_targets
                    or key in notes or not isinstance(row['note'], str)):
                raise ValueError('note patch must name a located block note exactly once')
            original = self.blocks(draft)[key]
            if 'evidence_ids' in row:
                refs = row['evidence_ids']
                if (original.get('kind') != 'table' or not row['note'] or not isinstance(refs, list) or not refs
                        or any(not isinstance(eid, str) or eid not in self.citable(key[0]) for eid in refs)):
                    raise ValueError('note evidence must be citable in the located table section')
                if self.owned_evidence is not None:
                    sources = {self.evidence[eid]['source'] for eid in draft_mod.block_evidence(original)
                               if eid in self.evidence}
                    if any(self.evidence[eid]['source'] not in sources
                           for eid in set(refs) - self.owned_evidence[key[0]]):
                        raise ValueError('borrowed note evidence must match a cited table source')
            if original.get('covers') and lost_numbers(original['covers'], original, dict(note=row['note'])):
                raise ValueError('note patch must preserve covered numbers')
            notes[key] = row
        revised = deepcopy(draft)
        holders = ([(row["index"], row) for row in revised["sections"]] if self.section_evidence is not None
                   else [(None, revised)])
        for section, holder in holders:
            rows = [patch for ((key_section, _), _), patch in named.items() if key_section == section and patch]
            if rows:
                holder["blocks"] = apply_patches(
                    holder, rows, {block: claims for (key_section, block), claims in targets.items()
                                   if key_section == section})["blocks"]
            for (key_section, block), patch in notes.items():
                if key_section == section:
                    note = patch['note']
                    original_note = holder['blocks'][block].get('note')
                    if note:
                        holder['blocks'][block]['note'] = note
                    else:
                        holder['blocks'][block].pop('note', None)
                    if 'evidence_ids' in patch:
                        holder['blocks'][block]['note_evidence_ids'] = patch['evidence_ids']
                    elif note != original_note:
                        holder['blocks'][block].pop('note_evidence_ids', None)
        errors = []
        for section, holder in holders:
            for number, block in enumerate(holder["blocks"]):
                claims = {claim for ((key_section, key_block), claim), patch in named.items()
                          if key_section == section and key_block == number and patch}
                if claims:
                    failed = claim_errors(block, self.citable(section), self.zh)
                    errors += [f"patched sentence {section if section is not None else '-'}:{number}:{claim} "
                               f"rejected by the program check: {failed[claim]}" for claim in sorted(claims & failed.keys())]
        if errors:
            raise ValueError("; ".join(errors))
        return revised
