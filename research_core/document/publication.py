"""Document publication: reference entries, credits, length limits and the rendered publication."""
import html
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from research_core.common import reader_location
from research_core.ingest import describe_issue
from research_core.document.syntax import CITE, GROUP, INLINE, NOTE, block_lines, count_length, require
from research_core.document.values import fact_text, known, md_literal, release_date
from research_core.numbers import NUM, normalize_number
from research_core.document.attribution import credit_labels, relay, relay_label, value_position
from research_core.document.claims import render_logic_tree
from research_core.document.compose import PARAGRAPH_LIMIT, prose_parts
from research_core.document.review import limitation_groups, located, without_internal, without_resolved_losses


def reference_entry(r, esc, italic):
    """APA-style entry from known fields only; a missing title uses its bracketed description."""
    kind = r.get('type', 'report')
    title = (esc(r['title']) if kind in {'journal_article', 'chapter'} else italic(esc(r['title']))) if r['title'] else f'[{esc(r["description"])}]'
    if r.get('edition') and kind != 'chapter':
        title += ' (' + esc(r['edition']) + ')'
    d, when = r['date'], r['citation_year']
    if d and len(d) > 4 and kind in {'report', 'webpage'}:
        dt = date.fromisoformat(d + ('-01' if len(d) == 7 else ''))
        when += ', ' + dt.strftime('%B') + (f' {dt.day}' if len(d) == 10 else '')
    entry = f'{esc(r["author"])}. ({esc(when)}). {title}.' if r['author'] else f'{title}. ({esc(when)}).'
    if kind == 'journal_article':
        entry += ' ' + italic(esc(r['container']))
        if r.get('volume'): entry += ', ' + italic(esc(r['volume']))
        if r.get('issue'): entry += '(' + esc(r['issue']) + ')'
        if r.get('pages'): entry += ', ' + esc(r['pages'])
        entry += '.'
    elif kind == 'chapter':
        entry += ' In ' + esc(r['editors']) + ', ' + italic(esc(r['container']))
        extras = ([r['edition']] if r.get('edition') else []) + (['pp. ' + r['pages']] if r.get('pages') else [])
        if extras: entry += ' (' + esc(', '.join(extras)) + ')'
        entry += '.'
    if kind != 'journal_article' and r.get('publisher') and r['publisher'] != r['author']:
        entry += ' ' + esc(r['publisher']) + '.'
    return entry


def cited_institutions(r, evidence, zh):
    """Institutions the reference's cited evidence is attributed to, with their release dates."""
    seen = {}
    for eid in r['evidence_ids']:
        row = evidence[eid]
        citing = relay(row)
        for name in (known(row.get('original_institution')) or '').split('、'):
            if name.strip():
                dates = seen.setdefault(relay_label(citing, name.strip(), zh) if citing else name.strip(), set())
                if release := release_date(row.get('publication_date'), eid):
                    dates.add(release)
    opening, closing, join = ('（', '）', '、') if zh else (' (', ')', ', ')
    return (join if zh else '; ').join(name + (opening + join.join(sorted(dates)) + closing if dates else '')
                                      for name, dates in seen.items())


def credited_growth_series(evidence):
    """Find report rows that reproduce a companion chart's explicitly credited real growth data."""
    reports, sources = {}, {}
    for eid, row in evidence.items():
        institution = row.get('original_institution')
        cells = row['quote'].strip().split('|')
        number = re.fullmatch(rf'({NUM})[%％]', row.get('value_literal') or '')
        if not institution or not number or not row.get('geography') or not row.get('reference_period'):
            continue
        scope = (row['source'], row['geography'], row['reference_period'], Decimal(normalize_number(number[1])))
        subject = cells[1].strip() if len(cells) >= 4 and not cells[0] else ''
        table_growth = subject and re.fullmatch(r'实际(?:增速|增长率)(?:同比变化)?', row.get('indicator') or '')
        anchors = [anchor['quote'].strip() for anchor in row.get('relation_anchors', ())]
        if table_growth and any(re.search(r'数据来源[：:]\s*' + re.escape(institution) + r'(?:[。．.；;\s]|$)', text)
                                for text in anchors):
            sources.setdefault(scope, {}).setdefault(subject, {})[institution] = reader_location(row['location'], True)
        elif any(text.rstrip('：:').strip() == institution for text in anchors):
            prose_growth = not subject and re.search(r'实际(?:增加值)?(?:同比)?(?:增长|上升)\s*'
                                                     + re.escape(row['value_literal']), row['quote'])
            if table_growth or prose_growth:
                reports[eid] = scope, subject, institution
    credits = {}
    for eid, (scope, subject, reporter) in reports.items():
        matching = sources.get(scope, {})
        if not subject:
            subjects = [name for name in matching if name in evidence[eid]['quote']]
            if len(subjects) != 1:
                continue
            subject = subjects[0]
        producers = {name: place for name, place in matching.get(subject, {}).items() if name != reporter}
        if len(producers) == 1:
            producer, location = next(iter(producers.items()))
            credits[eid] = reporter, producer, location
    return credits


def show_data_credits(text, evidence, credits):
    """Distinguish the report from the data producer next to each matched numerical claim."""
    def credit(match):
        statement, citations = match.groups()
        placed = {}
        for eid in CITE.findall(citations):
            if eid in credits and (position := value_position([statement], evidence[eid])):
                placed.setdefault(position[1], set()).add(credits[eid])
        for offset, pair in sorted(placed.items(), reverse=True):
            if len(pair) != 1:
                continue
            reporter, producer, location = next(iter(pair))
            repeats_reporter = statement[offset:].startswith('（' + reporter + '）')
            rest = statement[offset + (len(reporter) + 2 if repeats_reporter else 0):]
            statement = statement[:offset] + f'（{reporter}引用{producer}数据，见{location}）' + rest
        for pairs in placed.values():
            for reporter, _, _ in pairs:
                statement = statement.replace(reporter + '数据显示', reporter + '列示')
        return statement + citations

    return re.sub(r'(.*?)(' + GROUP.pattern + r')', credit, text)


def publication_references(references):
    refs = sorted(references, key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    def citation_key(reference):
        author = reference['author'] or reference['title'] or reference.get('description')
        year = (reference['date'] or 'n.d.')[:4]
        return author, year
    for r in refs:
        groups.setdefault(citation_key(r), []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        author, year = citation_key(r)
        if len(groups[author, year]) > 1:
            year += ('-' if year == 'n.d.' else '') + suffix(positions[id(r)])
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or author}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    return published, by_eid


def citation_parts_for(by_eid, evidence, zh):
    place_join = '、' if zh else ', '
    def citation_parts(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        works = {}
        for eid in eids:
            works.setdefault(by_eid[eid]['number'], (by_eid[eid], {}))[1].setdefault(reader_location(evidence[eid]['location'], zh))
        rows = [(r, list(spots)) for _, (r, spots) in sorted(works.items(), key=lambda item: item[0])]
        def part(r, spots):
            fields_ = [r['citation_author']] + ([] if r['citation_year'] == 'n.d.' and zh else [r['citation_year']])
            return ('，' if zh else ', ').join([*fields_, place_join.join(spots)])
        return eids, [(r, part(r, spots)) for r, spots in rows]
    return citation_parts


def adjoining_attribution(text, eids, evidence, zh):
    """Identify a source-only parenthesis immediately before its own citation."""
    match = re.search(r'（([^（）]+)）$' if zh else r' \(([^()]+)\)$', text)
    if not match:
        return text, ''
    label = match[1].removeprefix('所引资料：' if zh else 'cited material: ')
    if {fact_text(name) for name in re.split(r'[、;；]', label)} <= credit_labels(evidence[eid] for eid in eids):
        return text[:match.start()], match[1] + ('；' if zh else '; ')
    return text, ''


def publication_length(citation_parts, zh):
    opening, closing, part_join = ('（', '）', '；') if zh else ('(', ')', '; ')
    def published_length(text):
        visible = GROUP.sub(lambda match: opening + part_join.join(label for _, label in citation_parts(match)[1])
                            + closing, text)
        visible = NOTE.sub(lambda match: ('〔注' if zh else '[n') + str(int(match[1][1:])) + ('〕' if zh else ']'), visible).replace('**', '')
        return len(re.sub(r'\s+', '', visible)) if zh else count_length(visible, 'words')
    return published_length


def validate_paragraph_lengths(candidate, document, evidence, zh):
    _, by_eid = publication_references(candidate['references'])
    measure = publication_length(citation_parts_for(by_eid, evidence, zh), zh)
    credits = credited_growth_series(evidence) if zh else {}
    for pid, block in document['blocks'].items():
        if block['kind'] == 'table':
            continue
        for line in block_lines(block):
            if NOTE.fullmatch(line):
                continue
            try:
                if block['kind'] == 'paragraph':
                    prose_parts(show_data_credits(line, evidence, credits) if credits else line, zh, length=measure)
                else:
                    require(measure(line) <= PARAGRAPH_LIMIT['han_characters' if zh else 'words'],
                            'published paragraph exceeds length limit; shorten the cited list item')
            except ValueError as exc:
                raise ValueError(f'{pid}: {exc}') from exc
    for paragraph in candidate['abstract'].split('\n\n'):
        prose_parts(CITE.sub('', paragraph), zh, length=measure)


def render_publication(candidate, document, evidence, task, snapshot, *, review_positions=None):
    """Render a clean Markdown and a linked HTML from evidence IDs; the evidence chain stays in JSON."""
    zh = task['language'].lower().startswith('zh')
    published, by_eid = publication_references(candidate['references'])
    data_credits = credited_growth_series(evidence) if zh else {}
    citation_parts = citation_parts_for(by_eid, evidence, zh)
    published_length = publication_length(citation_parts, zh)
    def esc(s): return html.escape(str(s), quote=True)
    def literal(s): return esc(s).replace(r'\|', '&#124;')
    def place(eid): return reader_location(evidence[eid]['location'], zh)
    def locate(eid):
        """A reader locator for an evidence ID named in a note or limitation."""
        if eid in by_eid:
            return by_eid[eid]['citation_author'] + ('' if zh else ', ') + place(eid)
        if eid in evidence:
            return ('原文' if zh else 'source, ') + place(eid)
        return '相关证据' if zh else 'related evidence'
    def punctuate(text):
        text = text.rstrip()
        return text if text.endswith(('。', '！', '？', '.', '!', '?')) else text + ('。' if zh else '.')
    notes = {n['id']: punctuate(located(text, locate)) for n in candidate['notes']
             if (text := without_internal(n['text']))}
    note_order = [n for n in NOTE.findall(document['text']) if n in notes]
    note_num = {n: i for i, n in enumerate(note_order, 1)}
    notices = []
    if snapshot['retrieval_status']=='blocked':
        notices.append('上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    for source, issues in snapshot.get('confirmed_issues', {}).items():
        name = next((r['title'] or r.get('description') for r in candidate['references']
                     if any(evidence[eid]['source'] == source for eid in r['evidence_ids'])), Path(source).name)
        notices.append(f'资料《{name}》有内容未解析，经研究者确认后继续处理：{"；".join(map(describe_issue, issues))}。' if zh else
                       f'Parts of "{name}" were not parsed; the researcher confirmed processing without them: {"; ".join(issues)}.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    limitations = limitation_groups(without_resolved_losses(candidate['limitations'], candidate['dispositions']), list(dict.fromkeys(notices)), locate, zh, review_positions)
    opening, closing = ('（', '）') if zh else ('(', ')')
    part_join, place_join = ('；', '、') if zh else ('; ', ', ')
    def note_label(i): return ('注' if zh else 'n') + str(i)
    def note_html(n):
        if n not in notes:
            return ''
        i = note_num[n]
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{note_label(i)}]</a></sup>'
    def note_md(n):
        if n not in notes:
            return ''
        return ('〔' if zh else '[') + note_label(note_num[n]) + ('〕' if zh else ']')
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated citation per cluster: each cited work with the source positions it supports.
    def citation(match, attribution):
        eids, rows = citation_parts(match)
        label = opening + attribution + part_join.join(text for _, text in rows) + closing
        md_label = opening + md_literal(attribution) + part_join.join(md_literal(text) for _, text in rows) + closing
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,
                                'reference_numbers':[r['number'] for r, _ in rows], 'label': label})
        links = part_join.join(f'<a href="#{r["anchor"]}">{esc(text)}</a>' for r, text in rows)
        return md_label, f'<span class="citation" id="cite-{j}">{opening}{esc(attribution)}{links}{closing}</span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        """(Markdown, HTML) of one original line; generated text is never reprocessed."""
        md, page, end = [], [], 0
        for match in INLINE.finditer(line):
            text = line[end:match.start()]
            attribution = ''
            if not match[1] and not match[2]:
                text, attribution = adjoining_attribution(text, CITE.findall(match[0]), evidence, zh)
            md.append(text); page.append(literal(text))
            if match[1]:
                md.append(note_md(match[1])); page.append(note_html(match[1]))
            elif match[2]:
                inner_md, inner_html = inline(match[2])
                md.append('**' + inner_md + '**'); page.append('<strong>' + inner_html + '</strong>')
            else:
                label, link = citation(match, attribution)
                md.append(label); page.append(link)
            end = match.end()
        md.append(line[end:]); page.append(literal(line[end:]))
        return ''.join(md), ''.join(page)
    indent = '\u3000\u3000' if zh else ''
    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, title = value['level'], value['title']
            md_lines.extend(['#'*level+' '+title, ''])
            html_lines.append(f'<a id="{value["id"]}"></a><h{level}>{esc(title)}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                text = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                paragraphs = [part for paragraph in text.split('\n\n')
                              for part in prose_parts(paragraph, zh, length=published_length)]
                md_lines.extend(['**'+abstract_title+'**', ''])
                for paragraph in paragraphs:
                    md_lines.extend([indent + paragraph, ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2>'
                                  + ''.join('<p>'+literal(p)+'</p>' for p in paragraphs)+'</section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + [''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v[1]}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(v[0] for v in row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text[1]+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text[0] for mark,text in items]
        else:
            lines = []
            for line in block['lines']:
                if data_credits:
                    line = show_data_credits(line, evidence, data_credits)
                for part in prose_parts(line, zh, length=published_length):
                    md_part, html_part = inline(part.lstrip(' \t\u3000') if zh else part)
                    if lines:
                        lines.append('')
                    lines.append(indent + md_part)
                    html_lines.append('<p class="body-paragraph">' + html_part + '</p>')
        if block.get('note'):
            marker = inline(block['note'])
            lines.extend(['', marker[0]])
            html_lines.append('<p class="block-note">'+marker[1]+'</p>')
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    limits_heading='局限与说明' if zh else 'Limitations'
    notes_heading='正文注释' if zh else 'Text notes'
    md_lines.extend(['## '+note_heading, '', '**'+limits_heading+'**', ''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2><h3>{limits_heading}</h3>')
    for group in limitations:
        md_lines.extend([group['topic'], ''] + ['- ' + md_literal(item) for item in group['items']] + [''])
        html_lines.append('<p class="limitation-topic">'+esc(group['topic'])+'</p><ul class="limitations">'
                          + ''.join('<li>'+esc(item)+'</li>' for item in group['items'])+'</ul>')
    if note_order:
        md_lines.extend(['**'+notes_heading+'**', ''])
        html_lines.append(f'<h3>{notes_heading}</h3><ol class="text-notes">')
        for n in note_order:
            i = note_num[n]
            md_lines.append(f'{i}. {md_literal(notes[n])}')
            html_lines.append(f'<li id="note-{i}">{esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></li>')
        md_lines.append('')
        html_lines.append('</ol>')
    html_lines.append('</section>')
    md_lines.extend(['## '+ref_heading, ''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    cited_label = '所引机构：' if zh else 'Cited institutions: '
    for r in published:
        entry_md = reference_entry(r, md_literal, lambda v: '*' + v + '*')
        entry_html = reference_entry(r, esc, lambda v: '<i>' + v + '</i>')
        institutions = cited_institutions(r, evidence, zh)
        md_lines.append(f'{r["number"]}. {entry_md}' + (f' {r["url"]}' if r.get('url') else ''))
        if institutions:
            md_lines.append(f'   {cited_label}{md_literal(institutions)}')
        if r.get('url'): entry_html+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        html_lines.append(f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry_html}</p>')
        if institutions:
            html_lines.append(f'<p class="reference-meta">{esc(cited_label + institutions)}</p>')
        # Exact quote and position of every cited item, without cluttering the reference line.
        detail='<details><summary>'+('原文位置与引文' if zh else 'Source positions and quotes')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]
            meta = (' · '.join(filter(None, [place(eid), e.get('original_institution'), e.get('publication_date')])))
            detail+=f'<li>{esc(meta)}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .limitation-topic{font-weight:600;margin:.9em 0 .3em}.limitations,.text-notes{margin:0 0 1em;padding-left:1.4em}.reference-meta{font-size:.85em;color:#52606b;margin:-.6em 0 .6em 2em}'
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'limitations':limitations, 'logic_tree':tree}
