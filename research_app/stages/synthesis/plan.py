"""Synthesis planning: the global outline and section assembly."""
from collections import Counter
from copy import deepcopy
from itertools import groupby
import re

from research_core import common
from research_core import document
from research_app import calls
from research_app.stages import selection as selection_mod
from research_app.stages.source_blocks import source_blocks
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, context as context_mod, patch as patch_mod

def stated_fact(row):
    """Identity of an attributed numeric statement across its text and table extractions."""
    fields = ("value_literal", "original_institution", "indicator", "geography", "reference_period")
    if not all(common.nonempty(row.get(field)) and row[field].strip().casefold() != "unknown" for field in fields):
        return None
    value, institution, indicator, geography, period = (row[field].strip() for field in fields)
    # Normalize whole-year table labels without collapsing quarters, months or ranges.
    annual = re.fullmatch(r"(\d{4})\s*[年eEfF]?", period)
    return value, institution, indicator, geography, annual[1] if annual else period



def section_capacity(payload, rows):
    """(total cost of atom indices, whether such totals together stay within one section request)."""
    costs = [context_mod.synthesis_atom_cost(row) for row in rows]
    prompt_bytes = max(synthesis_contracts_mod.SYNTHESIS_SECTION_PROMPT_RESERVE_BYTES,
                       len(synthesis_contracts_mod.SYNTHESIS.encode("utf-8")))
    overhead = prompt_bytes + len(common.canonical({key: payload[key] for key in ("task", "scope")}))

    def total(items):
        return tuple(map(sum, zip(*(costs[i] for i in items))))

    def fits(*parts):
        """Whether the atom groups together stay within one section request."""
        return context_mod.synthesis_fits(parts, overhead=overhead)

    return costs, total, fits


def compact_atoms(rows):
    """The indexed atom summaries a model plans with."""
    return [dict(index=i, **{k: row[k] for k in
                 ("summary", "original_institution", "subjects", "indicator", "geography", "reference_period", "value",
                  "unit", "qualifier", "information_type") if k in row and row[k] is not None})
            for i, row in enumerate(rows)]


def revision_outline(ctx, outline, target):
    """The outline of a returned section: the model picks the other sections' evidence the request needs there.

    Each evidence item stays in exactly one section, so a picked item moves.
    """
    rows = list(ctx.evidence.values())
    atoms = compact_atoms(rows)
    others = {i for number, section in enumerate(outline["sections"]) if number != target for i in section["items"]}
    if not others:
        return outline
    _, total, fits = section_capacity(ctx.payload, rows)

    def moved(indices):
        return dict(title=outline["title"], sections=[
            dict(title=section["title"], items=[i for i in section["items"] if i not in indices]
                 + (indices if number == target else []))
            for number, section in enumerate(outline["sections"])])

    def validate(result):
        common.fields(result, ("indices",), label="revision evidence")
        indices = result["indices"]
        if (not isinstance(indices, list) or any(type(i) is not int or i not in others for i in indices)
                or len(set(indices)) != len(indices)):
            raise ValueError("indices must list distinct evidence indices of other sections")
        sections = moved(indices)["sections"]
        if not all(section["items"] for section in sections):
            raise ValueError("every section must keep at least one evidence item")
        if not fits(total(sections[target]["items"])):
            raise ValueError("the returned section cannot hold that much evidence; pick only what the request needs")
        return result

    feedback = ctx.payload["feedback"][-1]
    candidate = ctx.payload["previous_candidate"]["candidate"]
    units = {unit["id"]: unit["statement"] for unit in candidate["units"]}
    paragraph = next(row for row in candidate["paragraphs"] if row["id"] == feedback["paragraph"])
    sections = [dict(title=section["title"], atoms=[atoms[i] for i in section["items"]])
                for section in outline["sections"]]

    def choose():
        _, result = calls.checked_call(ctx.generate,
            "A researcher returned one section of a synthesis for revision. Each evidence item belongs to exactly "
            "one section, and the writer of a section reads only its own. Judge which evidence items of the other "
            "sections the researcher's request needs in the returned section. Return {\"indices\":[0]} with their "
            "indices. Pick an item only when the request cannot be met from the returned section's own evidence; "
            "return an empty list otherwise. A picked item leaves its current section, and every section must keep "
            "at least one item.",
            dict(task=ctx.payload["task"], scope=ctx.payload["scope"], request=feedback["note"],
                 returned_paragraph=[units[uid] for uid in paragraph["unit_ids"]],
                 returned_section=sections[target],
                 other_sections=[section for number, section in enumerate(sections) if number != target]),
            validate, attempts=3, error_prefix="退回修订选证校验失败：")
        return result, result

    chosen = calls.cached(ctx.root / "revision-evidence.json", choose, read=validate, reused=ctx.generate)
    return moved(sorted(chosen["indices"]))


def synthesis_outline(ctx, path):
    """Plan semantic topics, assign bounded batches, then allocate section capacity."""
    evidence, payload, generate = ctx.evidence, ctx.payload, ctx.generate
    ids = list(evidence)
    rows = list(evidence.values())
    costs, total, fits = section_capacity(payload, rows)

    blocks = source_blocks(rows, lambda items: fits(total(items)))
    block_of = {i: number for number, items in enumerate(blocks) for i in items}
    order = {i: rank for rank, i in enumerate(block_of)}
    def title(value):
        return (common.nonempty(value) and "\n" not in value and "\r" not in value
                and not re.search(r"[<>#]|" + document.EID, value))
    def validate_outline(outline):
        common.fields(outline, ("title", "sections"), label="synthesis outline")
        if not title(outline["title"]) or not isinstance(outline["sections"], list) or not outline["sections"]:
            raise ValueError("无效综合逻辑结构")
        seen, headings = set(), set()
        previous_title = None
        for section in outline["sections"]:
            common.fields(section, ("title", "items"), label="synthesis section")
            items = section["items"]
            if (not title(section["title"]) or (section["title"] in headings and section["title"] != previous_title)
                    or not isinstance(items, list) or not items
                    or any(type(i) is not int or not 0 <= i < len(ids) for i in items)):
                raise ValueError("无效分节标题或证据索引：" + str(section["title"])[:120])
            duplicate = sorted({i for i, count in Counter(items).items() if count > 1} | seen.intersection(items))
            if duplicate:
                raise ValueError("重复证据索引：" + str(duplicate))
            headings.add(section["title"])
            previous_title = section["title"]
            seen.update(items)
        if missing := set(range(len(ids))) - seen:
            raise ValueError("缺少证据索引：" + str(sorted(missing)))
        return outline

    def fit_sections(outline):
        # The model groups evidence semantically; only the program calculates capacity. A section is cut between
        # source blocks; only a block that alone exceeds a section is cut inside.
        sections = []
        for section in outline["sections"]:
            parts, part, size = [], [], (0, 0)
            for _, group in groupby(section["items"], key=block_of.__getitem__):
                chunk = list(group)
                if part and not fits(size, total(chunk)):
                    parts.append(part)
                    part, size = [], (0, 0)
                for i in chunk:
                    if part and not fits(size, costs[i]):
                        parts.append(part)
                        part, size = [], (0, 0)
                    part.append(i)
                    size = (size[0] + costs[i][0], size[1] + costs[i][1])
            parts.append(part)
            if len(parts) == 1:
                sections.append(section)
                continue
            for items in parts:
                sections.append(dict(title=section["title"], items=items))
        return dict(title=outline["title"], sections=sections)

    if path.is_file():
        outline = validate_outline(common.load_record(path))
        if fit_sections(outline) != outline:
            raise ValueError("已保存综合分节超出容量")
        calls.note_reused(generate)
        return outline
    compact = compact_atoms(rows)
    def checked(checkpoint, prompt, data, validate, call=generate):
        def generate_checked():
            _, result = calls.checked_call(call, prompt, data, validate, attempts=3, error_prefix="综合逻辑架构校验失败：")
            return result, result
        return calls.cached(checkpoint, generate_checked, read=validate, reused=call)

    def validate_topics(result):
        common.fields(result, ("title", "topics"), label="synthesis topics")
        topics = result["topics"]
        if (not title(result["title"]) or not isinstance(topics, list) or not topics
                or not all(title(topic) for topic in topics) or len(set(topics)) != len(topics)):
            raise ValueError("主题标题必须非空、互不重复且不含编号标记")
        return result

    plan = checked(path.with_name("outline-topics.json"),
        "Plan one coherent pyramid-structured synthesis. Return {title:string,topics:[string]}. "
        "Identify a small set of broad topics that together cover all supplied evidence. "
        "The task and confirmed research scope describe the question, not proof of the evidence's coverage. "
        "Do not imply in the title or topics that evidence covers a geography the evidence does not establish; "
        "use a neutral or explicitly qualified title when its geography is unknown. "
        "Use short noun phrases for titles, ideally at most 18 Chinese characters or 8 English words. "
        "Put conclusions in the body. "
        "Combine related indicators and institutions into broader themes; subordinate headings are written within sections. "
        "Group related, duplicate and conflicting assertions under the same topic. "
        "Do not return evidence indices, draft text or capacity calculations.",
        dict(task=payload["task"], scope=payload["scope"], atoms=compact), validate_topics)
    topics = plan["topics"]
    topic_ids = {f"T{i}": topic for i, topic in enumerate(topics, 1)}
    # One stated fact (value, institution, years) extracted from both text and a table belongs to one topic, so a
    # single section states it: blocks sharing it are classified as one unit while the unit still fits a section.
    units, owner = [], {}
    for block in blocks:
        facts = [fact for i in block if (fact := stated_fact(rows[i]))]
        number = next((owner[fact] for fact in facts
                       if fact in owner and fits(total(units[owner[fact]]), total(block))), len(units))
        if number == len(units):
            units.append([])
        units[number].extend(block)
        for fact in facts:
            owner.setdefault(fact, number)
    groups = {key: [] for key in topic_ids}
    if len(topics) == 1:
        groups["T1"] = list(order)
    else:
        grouped = [dict(index=number, atoms=[compact[i] for i in unit]) for number, unit in enumerate(units)]
        # Independent classification batches use the existing bounded model scheduler.
        def classify(bounds, call):
            start, stop = bounds
            data = dict(task=payload["task"], scope=payload["scope"],
                        topics=topic_ids, groups=grouped[start:stop])
            expected = {str(i) for i in range(start, stop)}
            def validate_assignments(result):
                common.fields(result, ("assignments",), label="topic assignments")
                assignments = result["assignments"]
                if not isinstance(assignments, dict):
                    raise ValueError("assignments must be an object keyed by supplied indices")
                if assignments.keys() != expected:
                    raise ValueError("Missing indices: " + str(sorted(expected - assignments.keys()))
                                     + "; unexpected indices: " + str(sorted(assignments.keys() - expected)))
                if any(not isinstance(key, str) or key not in topic_ids for key in assignments.values()):
                    raise ValueError("Unknown topic ID; use one of " + ", ".join(topic_ids))
                return result
            result = checked(path.with_name(f"outline-groups-{start}.json"),
                'Assign each supplied atom group to its best matching topic. Each group holds the atoms of one source '
                'paragraph or table, which stay in one topic. Return {"assignments":{"0":"T1","1":"T2"}}. '
                "Keys must be the actual supplied group indices as strings. Copy the exact topic ID "
                "from the topics object as each value. Assign every group exactly once.",
                data, validate_assignments, call)
            return [(number, result["assignments"][str(number)]) for number in range(start, stop)]

        for batch in calls.fan_out(selection_mod.selection_batches(grouped, max_bytes=90000), classify, generate):
            for number, key in batch:
                groups[key].extend(units[number])
        for items in groups.values():
            items.sort(key=order.__getitem__)
    outline = fit_sections(validate_outline(dict(title=plan["title"], sections=[
        dict(title=topic, items=groups[key]) for key, topic in topic_ids.items() if groups[key]])))
    common.save_record(path, outline)
    return outline


def assemble_sections(outline, sections, evidence=None):
    """Merge reviewed source blocks; derive final numbering only at compilation."""
    draft = dict(title=outline["title"], blocks=[], abstract=[], important_evidence=[],
                 omissions={}, limitations=[])
    dispositions, mapping, summaries, owners = {}, {}, [], set()
    previous_title = None
    for index, section in enumerate(sections):
        candidate, part = section["candidate"], section["draft"]
        # The host supplies the section title; a model or review revision cannot rename it.
        title = (outline["sections"][index]["title"]
                 if index < len(outline["sections"]) else part["title"])
        borrowed = set(section.get('borrowed_evidence', ()))
        if not borrowed <= candidate['dispositions'].keys():
            raise ValueError('借用证据不在本节证据记录中')
        if borrowed:
            if evidence is None:
                raise ValueError('借用证据缺少来源记录')
            sources = {evidence[eid]['source'] for eid in candidate['dispositions'].keys() - borrowed
                       if eid in evidence}
            for eid in borrowed:
                row = evidence.get(eid)
                if (not row or row['source'] not in sources
                        or not (row.get('relevance') == 'necessary_context'
                                or row.get('relevance') == 'direct' and row.get('value') is None)):
                    raise ValueError('借用证据不属于本节同源必要上下文')
        overlap = dispositions.keys() & candidate["dispositions"].keys()
        for eid in overlap:
            row = evidence.get(eid) if evidence is not None else None
            if not row or not (row.get('relevance') == 'necessary_context'
                               or row.get('relevance') == 'direct' and row.get('value') is None) or (
                    eid in owners and eid not in borrowed):
                raise ValueError("分节证据重复")
        for eid, decision in candidate['dispositions'].items():
            if eid not in dispositions:
                dispositions[eid] = dict(decision)
            else:
                prior = dispositions[eid]
                important = prior['important'] or decision['important']
                if decision['status'] == 'included' and prior['status'] != 'included':
                    dispositions[eid] = dict(decision)
                dispositions[eid]['important'] = important
        owners.update(candidate['dispositions'].keys() - borrowed)
        draft["important_evidence"].extend(part["important_evidence"])
        draft["omissions"].update(part["omissions"])
        draft["limitations"].extend(text.replace("本节", f"「{title}」一节") for text in part["limitations"])
        summaries.append(dict(title=title, blocks=patch_mod.without_covers(part["blocks"]), section_index=index))
        if not candidate["paragraphs"]:
            continue
        if title != previous_title:
            draft["blocks"].append(dict(kind="heading", level=2, text=title))
            previous_title = title
        blocks = part["blocks"]
        # Live models may repeat the host-supplied section title as their first heading.
        if blocks and blocks[0]["kind"] == "heading" and blocks[0]["text"].strip() == title.strip():
            blocks = blocks[1:]
        # Merged compilation completes claim citations in place; it must never rewrite the section drafts.
        for block in deepcopy(blocks):
            draft["blocks"].append(dict(block, level=block["level"]+1) if block["kind"] == "heading" else block)
        offset = len(mapping)
        mapping.update({f"P{offset+i:03}": dict(section=index, paragraph=row["id"])
                        for i, row in enumerate(candidate["paragraphs"], 1)})
    draft["limitations"] = list(dict.fromkeys(draft["limitations"]))
    return draft, dispositions, mapping, summaries
