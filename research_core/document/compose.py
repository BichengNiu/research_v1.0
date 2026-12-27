"""Document composition: claim rendering, structured blocks and the compiled body and abstract."""
import re

from research_core.common import nonempty, sequence
from research_core.document.syntax import EID, INLINE, MARKER, chinese_number, count_length, ids, require, substantive
from research_core.document.values import claim_citations
from research_core.document.attribution import attributed, attribution_targets, names_institution
from research_core.document.claims import draft_fields, draft_text, markdown_text
from research_core.document.calculation import calculate


# Method narration about comparability, attribution reasoning or source gaps: notes, not findings.
META = re.compile(
    r'原文主语|按正文|归属为.{0,24}?而非|引文为节选|节选|本节|本稿|本文|正文(?:已|未|仅|中|不)'
    r'|未作(?:平均|裁决|换算|统一|排序)|不作(?:平均|裁决|换算|因果|排序)|不构成(?:独立)?(?:佐证|印证)'
    r'|(?:资料|材料|来源|原文)(?:中)?未(?:作|予)?(?:说明|解释|披露|提供)|原始资料未'
    r'|cannot be (?:directly )?(?:compared|combined|averaged)|not directly comparable|the source does not (?:state|explain)')


META_SEGMENT = re.compile(r'[；;]')


META_ASIDE = re.compile(r'[（(]([^（）()]*)[）)]')


META_COMPARISON = re.compile(
    r'不(?:能|宜|应|可)(?:被)?(?:直接|简单)?(?:合并|平均|加总|视为|作为|等同|比较|排序|横比|相互|互相|并入)')


COMPARISON_CONTEXT = re.compile(r'口径|数据|数值|预测|来源|两者|二者')


# A cited source's own judgment: its name or a reference back to it, with a reporting or judging verb.
JUDGMENT_VERB = re.compile(r'认为|指出|强调|表示|建议|呼吁|警告|主张|提出|判断|预计|预期|担忧|提醒|argues?|notes?|warns?|'
                           r'recommends?|expects?|considers?|states?|says?', re.I)


SOURCE_REFERENCE = re.compile(r'该(?:机构|行|组织|银行|报告|公司|部门)|其(?:认为|指出|强调|建议|预计)|'
                              r'\b(?:it|the (?:bank|fund|agency|institution|report))\b', re.I)


def cited_institutions_of(claim, evidence):
    """(institution, quote) of each recorded institution the claim's evidence is attributed to."""
    refs = claim.get('evidence_ids') if isinstance(claim.get('evidence_ids'), list) else []
    return [(part.strip(), evidence[eid]['quote']) for eid in refs if isinstance(eid, str) and eid in evidence
            and nonempty(evidence[eid].get('original_institution'))
            for part in evidence[eid]['original_institution'].split('、') if part.strip()]


def attributes_judgment(text, institutions):
    """The clause reports a cited institution's judgment rather than the author's method narration."""
    names = (any(names_institution(text, name, quote) for name, quote in institutions)
             or SOURCE_REFERENCE.search(text))
    return bool(names and JUDGMENT_VERB.search(text))


def is_method_narration(text, institutions=()):
    return not re.search(r'\d', text) and not attributes_judgment(text, institutions) and bool(
        META.search(text) or (META_COMPARISON.search(text) and COMPARISON_CONTEXT.search(text)))


def split_meta(text, institutions=()):
    """Separate digit-free method narration from a claim: whole clauses and parenthetical asides.

    The first clause always stays, so the claim keeps its subject; a clause stating a number stays
    in the body because its value may be what the citation supports, and a clause reporting a
    cited institution's judgment stays because it is a finding, not the author's narration.
    """
    moved = []
    bold = [(match.start(), match.end()) for match in INLINE.finditer(text) if match[2]]
    def aside(match):
        if not any(start < match.end() and match.start() < end for start, end in bold) and is_method_narration(match[1], institutions):
            moved.append(match[1].strip())
            return ''
        return match[0]
    text = META_ASIDE.sub(aside, text)
    cuts = outside_inline(text, [match.end() for match in META_SEGMENT.finditer(text)])
    segments = [text[start:end - 1] for start, end in zip([0, *cuts], cuts)]
    segments.append(text[cuts[-1] if cuts else 0:])
    kept = [segments[0]]
    for segment in segments[1:]:
        if '**' not in segment and is_method_narration(segment, institutions):
            moved.append(segment.strip().rstrip('。！？；;!?.，,：:'))
        else:
            kept.append(segment)
    separator = '；' if re.search(r'[一-鿿]', text) else '; '
    return separator.join(part.strip() for part in kept).strip(), [part for part in moved if part]


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        draft_fields(claim, ('text','evidence_ids'),
               () if add_unit is None else ('note','covers','calculations'), label='claim')
        statement = draft_text(claim['text'], 'claim')
        formulas = claim.get('calculations', [])
        require(isinstance(formulas, list), 'calculations must be a list')
        for index, formula in enumerate(formulas):
            placeholder = '{calc:' + str(index) + '}'
            require(statement.count(placeholder) == 1, 'calculation placeholder must appear exactly once')
            statement = statement.replace(placeholder, calculate(formula, claim['evidence_ids'], evidence))
        require(not re.search(r'\{calc:[^}]*\}', statement), 'unknown calculation placeholder')
        statement, moved = split_meta(statement, cited_institutions_of(claim, evidence))
        # Method narration moves to the claim's note (never into the draft itself); the abstract omits it.
        note = ('；' if zh else '; ').join([*filter(None, [claim.get('note')]), *moved]) or None
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        # Abstract citations must stay within included body evidence; only body claims gain siblings.
        citations = claim_citations(claim, evidence, statement if add_unit is not None else None)
        if add_unit is not None and (targets := attribution_targets(text, claim['evidence_ids'], evidence, zh)):
            # Body claims carry the attribution of every cited institution; the program supplies omissions.
            statement = text = attributed(text, targets, zh)
        marker = add_unit(claim, statement, note, formulas) if add_unit is not None else ''
        parts.append(markdown_text(text) + citations + marker)
    if not parts:
        return ''
    # Each claim is its own sentence; a semicolon chain reads as one run-on sentence.
    end = '。' if zh else '. '
    return end.join(parts).rstrip() + end.rstrip()


def compile_block(block, evidence, zh, units, notes):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_note(owner, text=None):
        if owner.get('note') is None:
            owner.pop('note', None)
        text = owner.get('note') if text is None else text
        if text is None:
            return ''
        nid = f'N{len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(text, 'note')))
        return '[!' + nid + ']'

    def add_unit(claim, text, note=None, calculations=()):
        uid = f'S{len(units)+1:03}'
        unit = dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'])
        if calculations:
            unit['calculations'] = list(calculations)
        units.append(unit)
        return add_note(claim, note)

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    def with_block_note(value):
        marker = add_note(block)
        return value + ('\n' + marker if marker else '')

    if kind == 'paragraph':
        # A paragraph-wide note belongs to the whole paragraph, not its last claim.
        draft_fields(block, ('kind','claims'), ('note','covers'), label='paragraph')
        return render(block['claims']) + add_note(block)
    if kind in {'ul','ol'}:
        draft_fields(block, ('kind','items'), ('note','covers'), label='list')
        return with_block_note('\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1)))
    if kind == 'table':
        draft_fields(block, ('kind','headers','rows'), ('note','covers'), label='table')
        headers = [markdown_text(draft_text(v,'table header')) for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        data_rows = sequence(block['rows'],'rows')
        require(bool(data_rows), 'table needs data rows')
        for row in data_rows:
            draft_fields(row, ('cells','evidence_ids'), ('note','covers'), label='table row')
            formulas = []
            cells = []
            for cell in sequence(row['cells'], 'table cells'):
                if isinstance(cell, dict):
                    draft_fields(cell, ('calculation',), label='calculated cell')
                    formula = cell['calculation']
                    cells.append(calculate(formula, row['evidence_ids'], evidence))
                    formulas.append(formula)
                else:
                    cells.append(draft_text(cell, 'table cell'))
            require(len(cells)==len(headers), 'table cells must match headers; evidence_ids is separate')
            require(not any(re.search(EID,cell) for cell in cells), 'table cells must not contain evidence IDs')
            # A complete row is the claim, not its last cell. A dash in a
            # nonapplicable column must not invalidate other supported cells.
            statement = ' '.join(cells)
            require(substantive(statement), 'empty claim')
            citations = claim_citations(row, evidence, statement)
            # A header row may name each column's institution; otherwise the last cell carries attribution.
            targets = attribution_targets(' '.join(headers) + ' ' + statement, row['evidence_ids'], evidence, zh)
            if targets:
                cells = attributed(cells, targets, zh)
                statement = ' '.join(cells)
            marker = add_unit(row, statement, calculations=formulas)
            rendered = [markdown_text(cell) for cell in cells]
            rendered[-1] = rendered[-1].rstrip('。！？；;!?.，,：:').rstrip() + citations + marker + ('。' if zh else '.')
            rows.append(rendered)
        return with_block_note('\n'.join('| ' + ' | '.join(row) + ' |' for row in rows))
    raise ValueError('invalid draft block kind')


PARAGRAPH_LIMIT = {'han_characters': 400, 'words': 250}


def outside_inline(text, positions):
    """The break positions not inside a citation group, note marker or bold span of the text."""
    spans = [(match.start(), match.end()) for match in INLINE.finditer(text)]
    return [position for position in positions if not any(start < position < end for start, end in spans)]


def claim_breaks(claims):
    """Indexes of the claims that may start a new paragraph: no bold span runs across their boundary."""
    texts = [claim['text'] for claim in claims]
    ends = [sum(map(len, texts[:index])) for index in range(1, len(texts))]
    allowed = set(outside_inline(''.join(texts), ends))
    return {index for index, end in enumerate(ends, 1) if end in allowed}


def prose_parts(text, zh, *, length=None):
    """Reflow long prose at sentence ends outside inline spans, without changing its citations."""
    metric = 'han_characters' if zh else 'words'
    limit = PARAGRAPH_LIMIT[metric]
    measure = length or (lambda part: count_length(part, metric))
    if measure(text) <= limit:
        return [text]
    boundary = re.compile(r'[。！？](?!\d)' if zh else r'[.!?]\s+')
    cuts = outside_inline(text, [match.end() for match in boundary.finditer(text)])
    sentences = [text[start:end].strip() for start, end in zip([0, *cuts], [*cuts, len(text)]) if text[start:end].strip()]
    groups, group, size = [], [], 0
    joiner = '' if zh else ' '
    for part in sentences:
        part_length = measure(part)
        require(length is None or part_length <= limit, 'published paragraph exceeds length limit; shorten the cited sentence')
        if group and size + part_length > limit:
            groups.append(joiner.join(group))
            group, size = [], 0
        group.append(part)
        size += part_length
    return [*groups, joiner.join(group)]


def heading_levels(blocks):
    """Effective nesting depth (1 = below the title) of each well-formed heading, by block index."""
    levels, stack = {}, []
    for index, block in blocks:
        if isinstance(block, dict) and block.get('kind') == 'heading' and type(block.get('level')) is int:
            while stack and stack[-1] >= block['level']:
                stack.pop()
            stack.append(block['level'])
            levels[index] = len(stack)
    return levels


def without_lone_subheadings(blocks):
    """Drop a section heading that is the only subheading of its parent section; its content belongs to the parent."""
    while True:
        levels = heading_levels(blocks)
        positions = [index for index, _ in blocks if index in levels]
        lone = None
        for parent in positions:
            depth = levels[parent]
            after = positions[positions.index(parent) + 1:]
            children = []
            for index in after:
                if levels[index] <= depth:
                    break
                if levels[index] == depth + 1:
                    children.append(index)
            if len(children) == 1:
                lone = children[0]
                break
        if lone is None:
            return blocks
        blocks = [(index, block) for index, block in blocks if index != lone]


def balanced_groups(claims, metric):
    """Split claims into near-equal consecutive groups; only a single overlong claim exceeds the limit."""
    sizes = [count_length(claim['text'], metric) for claim in claims]
    parts = -(-sum(sizes) // PARAGRAPH_LIMIT[metric])
    if parts <= 1:
        return [claims]
    limit, target, groups, size = PARAGRAPH_LIMIT[metric], sum(sizes) / parts, [[]], 0
    breaks = claim_breaks(claims)
    for index, (claim, length) in enumerate(zip(claims, sizes)):
        if index in breaks and (size + length > limit or (size + length / 2 > target and len(groups) < parts)):
            groups.append([])
            size = 0
        groups[-1].append(claim)
        size += length
    return groups


def well_formed_claims(claims):
    return isinstance(claims, list) and all(isinstance(c, dict) and isinstance(c.get('text'), str) for c in claims)


def balanced_paragraphs(block, metric):
    """Split an overlong paragraph at claim boundaries; the paragraph note stays with the last part."""
    claims = block.get('claims') if isinstance(block, dict) and block.get('kind') == 'paragraph' else None
    if not well_formed_claims(claims):
        return [block]
    groups = balanced_groups(claims, metric)
    if len(groups) == 1:
        return [block]
    blocks = [dict(kind='paragraph', claims=group) for group in groups]
    if 'note' in block:
        blocks[-1]['note'] = block['note']
    return blocks


def draft_heading(block):
    """Validate a draft heading; dropping a lone subheading must not skip its check."""
    if isinstance(block, dict) and block.get('kind') == 'heading':
        draft_fields(block, ('kind','level','text'), label='heading')
        require(type(block['level']) is int and 2 <= block['level'] <= 4, 'invalid heading level')
        draft_text(block['text'], 'heading')


def body_parts(drafted, metric):
    """(draft block index, compiled part) in compile order; a long paragraph yields several parts."""
    return [(index, part) for index, block in without_lone_subheadings(drafted)
            for part in balanced_paragraphs(block, metric)]


def paragraph_blocks(draft, task):
    """Draft block index of each compiled paragraph P001.., so a validation error can name its draft block."""
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    return [index for index, part in body_parts(list(enumerate(sequence(draft['blocks'], 'blocks'))), metric)
            if not (isinstance(part, dict) and part.get('kind') == 'heading')]


def compile_body(draft, evidence, task, *, max_heading_level=4):
    """Compile body blocks once and derive the actual used evidence."""
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    heading_stack = []
    errors = []
    metric = 'han_characters' if zh else 'words'
    drafted = list(enumerate(sequence(draft['blocks'],'blocks')))
    # Headings are validated on the draft's own structure, before a lone subheading is dropped;
    # paragraphs split for length are validated after the split, as each part is compiled.
    for block_index, block in drafted:
        try:
            draft_heading(block)
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f'block:{block_index}: {exc}')
    if errors:
        raise ValueError('; '.join(errors))
    # Readable structure is derived here, never written back into the model draft.
    for block_index, block in body_parts(drafted, metric):
        try:
            if isinstance(block,dict) and block.get('kind') == 'heading':
                requested = block['level']
                # Preserve relative nesting; assign consecutive levels before review.
                while heading_stack and heading_stack[-1] >= requested:
                    heading_stack.pop()
                heading_stack.append(requested)
                level = min(len(heading_stack) + 1, max_heading_level)
                block['level'] = level
                text = draft_text(block['text'],'heading')
                if zh:
                    index = level-2
                    counts[index] += 1
                    counts[index+1:] = [0]*(2-index)
                    prefix = (chinese_number(counts[index])+'、', '（'+chinese_number(counts[index])+'）',
                              str(counts[index])+'. ')[index]
                    text = prefix + text
                lines.append('#'*level+' '+text)
                continue
            start = len(units)
            body = compile_block(block,evidence,zh,units,notes)
            require(len(units)>start, 'empty mapped body block')
            pid = f'P{len(paragraphs)+1:03}'
            paragraphs.append(dict(id=pid,unit_ids=[u['id'] for u in units[start:]]))
            lines.append('<!-- '+pid+' -->\n'+body)
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f'block:{block_index}: {exc}')
    if errors:
        raise ValueError('; '.join(errors))
    used = {eid for unit in units for eid in unit['evidence_ids']}
    return dict(units=units, paragraphs=paragraphs, notes=notes), '\n\n'.join(lines)+'\n', used


def evidence_sections(units, paragraphs, markdown):
    """Index of the first top-level body section citing each evidence ID."""
    section, of_paragraph = -1, {}
    for line in markdown.splitlines():
        if line.startswith('## '):
            section += 1
        elif match := MARKER.fullmatch(line):
            of_paragraph[match[1]] = section
    unit_section = {uid: of_paragraph[p['id']] for p in paragraphs for uid in p['unit_ids']}
    sections = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            sections.setdefault(eid, unit_section[unit['id']])
    return sections


def render_abstract(claims, evidence, zh, units, paragraphs, markdown):
    """One abstract paragraph per body section its claims summarize, each within the paragraph limit."""
    claims = sequence(claims, 'abstract')
    if not well_formed_claims(claims):
        return render_claims(claims, evidence, zh)
    sections = evidence_sections(units, paragraphs, markdown)
    groups, last = [], None
    breaks = claim_breaks(claims)
    for index, claim in enumerate(claims):
        refs = ids(claim.get('evidence_ids'), EID, 'abstract claim')
        cited = [sections[eid] for eid in refs if eid in sections]
        section = min(cited) if cited else last
        if not groups or (section != last and index in breaks):
            groups.append([])
        groups[-1].append(claim)
        last = section
    metric = 'han_characters' if zh else 'words'
    return '\n\n'.join(render_claims(part, evidence, zh) for group in groups for part in balanced_groups(group, metric))
